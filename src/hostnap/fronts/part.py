"""All fronts together, and what the engine hears from them.

Front threads never touch the host. They leave a demand in the store, and with it the wish for a
guest; ``Fronts.step`` fulfils that wish in the engine's thread, where nothing else is changing
the host at the same moment.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol

from .. import claims, holds
from ..config import FrontConfig, HostConfig, HttpFront, TcpFront, WolFront, WolPower
from ..holds import WakeLimits
from ..hooks import HookFailed, HookPassed, HookRunner
from ..model import Blocker, GuestState, HookMoment, HostnapError, Kind, Refused, Unavailable
from ..parts import GuestAnswer, Look
from ..ports import Clock
from ..store import FINAL_CLAIMS, Store, Tx, decode
from .http import HttpListener
from .limits import Limits
from .listener import FrontStatus, Listener, RelayListener, Visit
from .message import HeaderRules
from .relay import http_is_ready, tcp_is_ready
from .service import Desk, Service, guest_key
from .tcp import TcpListener
from .wol import WolListener

START_AGAIN_S = 60.0
MAX_STARTS = 3
_LIMITS = Limits()


class GuestStarter(Protocol):
    """``pve.PveClient`` fits."""

    def start_guest(self, vmid: int, type: str) -> str | None:
        """Returns a task, or None if the guest runs already."""


@dataclass
class _Built:
    """One front as it was built: its listener, and the service and desk it shares with any
    listener that answers on a claimed address."""
    front: FrontConfig
    listener: Listener
    rules: HeaderRules
    desk: Desk | None = None
    service: Service | None = None


class Fronts:
    """The engine's part for the fronts, and the daemon's handle on their threads."""
    name = 'fronts'

    def __init__(self, fronts: Sequence[FrontConfig], host: HostConfig, store: Store, clock: Clock,
                 starter: GuestStarter, nudge: Callable[[], None], *,
                 rules: Mapping[str, HeaderRules] | None = None, limits: Limits = _LIMITS,
                 hooks: HookRunner | None = None, answer: GuestAnswer | None = None) -> None:
        """``nudge`` asks the engine for a tick now. ``rules`` maps the name of an HTTP front to
        what its service is told about clients; the default suits clients that connect directly.
        ``hooks``: the owner's own programs at the fixed moments; without them the guest is
        started without asking. ``answer``: the answerer's start gate for claimed addresses."""
        self._host = host
        self._store = store
        self._clock = clock
        self._nudge = nudge
        self._limits = limits
        self._answer = answer
        self._look: Look | None = None
        self._previous_mono = clock.monotonic()
        times: dict[int, float] = {}
        for front in fronts:
            if front.guest is not None and front.claim_s:
                times.setdefault(front.guest, front.claim_s)     # the first front that names a time wins
        self._starts = _GuestStarts(host, store, starter, hooks, times, answer)
        self._guests = tuple(dict.fromkeys(front.guest for front in fronts if front.guest is not None))
        self._claims: tuple[tuple[str, Listener], ...] = ()
        self._built = tuple(self._build(front, (rules or {}).get(front.name, HeaderRules()))
                            for front in fronts)
        self.listeners = tuple(built.listener for built in self._built)
        self._started = False

    def _build(self, front: FrontConfig, rules: HeaderRules) -> _Built:
        wake = self._host.wake
        desk = Desk(front.name, front.guest, self._store, self._clock, self._limits,
                    WakeLimits(wake.linger_s, wake.cooldown_s, wake.automatic_per_day, wake.quiet_s),
                    self._nudge, deliberate=front.deliberate)
        shared = (self._store, self._clock, self._limits)
        if isinstance(front, WolFront):
            power = self._host.power
            return _Built(front, WolListener(front, desk, *shared,
                                             host_mac=power.mac if isinstance(power, WolPower) else ''),
                          rules)
        if isinstance(front, HttpFront):
            probe = partial(http_is_ready, front.target, front.ready_path, self._clock, self._limits)
        elif isinstance(front, TcpFront):
            probe = partial(tcp_is_ready, front.target, front.wake_on, self._clock, self._limits)
        else:
            raise TypeError(f'{type(front).__name__} is not a kind of front')
        service = Service(desk, front.target, probe, front.wait_s, self._host.name, *shared,
                          lambda: self._look, partial(self._answers_on, front.target.host),
                          partial(self._would_wait_for, front.guest))
        listener = (HttpListener(front, service, *shared, rules) if isinstance(front, HttpFront)
                    else TcpListener(front, service, *shared))
        return _Built(front, listener, rules, desk, service)

    def start(self) -> None:
        """Never raises for a front that cannot listen; ``status`` says so, and it tries again."""
        self._started = True
        for listener in (*self.listeners, *self.claim_listeners()):
            listener.start()

    def stop(self) -> None:
        """Ends every connection and waits for the threads."""
        self._started = False
        claims, self._claims = self._claims, ()
        for _, listener in claims:
            listener.stop()
        for listener in self.listeners:
            listener.stop()

    # -- answering on a claimed address ----------------------------------------------------------

    def bind_address(self, address: str) -> None:
        """Open every front that targets this address on the address itself, on the port of the
        target: a client that uses the machine's own address finds the front where the service
        was. The listener shares the front's service, desk and allow list, so one demand serves
        both. Raises when a listener cannot open, and then none stays open."""
        self.unbind_address(address)
        opened: list[Listener] = []
        try:
            for built in self._built:
                front = built.front
                if not isinstance(front, TcpFront | HttpFront) or front.target.host != address:
                    continue
                shared = (self._store, self._clock, self._limits)
                service = built.service
                assert service is not None
                named = f'{front.name}-{address}'
                there = dataclasses.replace(front, name=named, listen=front.target)
                claim: Listener = (HttpListener(there, service, *shared, built.rules)
                                   if isinstance(there, HttpFront) else TcpListener(there, service, *shared))
                opened.append(claim)
                if self._started:
                    claim.start()
                    if claim.problem:
                        raise HostnapError(f'The front "{front.name}" cannot listen on the claimed '
                                           f'address {address}: {claim.problem}')
        except BaseException:
            for claim in opened:
                claim.stop()
            raise
        self._claims = (*self._claims, *((address, claim) for claim in opened))

    def unbind_address(self, address: str) -> None:
        """Close the listeners that answer on this address. Closing cuts every connection they
        have accepted: after the release "the owner is off" may no longer be true."""
        gone = [claim for one, claim in self._claims if one == address]
        for claim in gone:
            claim.stop()
        self._claims = tuple((one, claim) for one, claim in self._claims if one != address)

    def _would_wait_for(self, vmid: int | None, tx: Tx) -> str:
        return '' if vmid is None or self._look is None else self._starts.would_wait_for(tx, vmid, self._look)

    def _answers_on(self, address: str) -> bool:
        return any(one == address for one, _ in self._claims)

    def claim_listeners(self) -> tuple[Listener, ...]:
        """The listeners that answer on claimed addresses. They count as use, exactly like a
        visit on the controller address."""
        return tuple(claim for _, claim in self._claims)

    def _all(self) -> tuple[Listener, ...]:
        return (*self.listeners, *self.claim_listeners())

    def status(self) -> tuple[FrontStatus, ...]:
        return tuple(listener.status() for listener in self._all())

    def is_visited(self, vmid: int) -> bool:
        """Is a connection open to this guest, even one that is silent? Then nobody else may take the guest
        away. May be called from any thread."""
        return any(listener.relay.guest == vmid and listener.visits()
                   for listener in self._all() if isinstance(listener, RelayListener))

    def used_since(self, vmid: int, moment: float) -> bool:
        """Was a front that names this guest used after this moment of the monotonic clock, or is a
        connection open to it? A guest that a person reads through a front is in use, even when the
        pages are small and the connection has gone again. May be called from any thread."""
        return self.is_visited(vmid) or any(
            listener.relay.guest == vmid and listener.used_since(moment)
            for listener in self._all() if isinstance(listener, RelayListener))

    # -- the engine's part --

    def blockers(self, look: Look) -> list[Blocker]:
        """Connections that show use, and any use since the look before this one."""
        if self._look is None or look.mono != self._look.mono:
            self._previous_mono = self._look.mono if self._look else self._previous_mono
            self._look = look
        found = []
        for listener in self._all():
            if listener.problem:
                found.append(Blocker(Kind.FAULT, f'front-down:{listener.name}',
                                     f'The front "{listener.name}" is out of service. {listener.problem}'))
            if isinstance(listener, RelayListener):
                visits = [visit for visit in listener.visits()
                          if visit.shows_use(look.mono, self._limits.poll_s)]
                if visits:
                    found.append(self._in_use(listener.name, visits, look))
                elif listener.used_since(self._previous_mono):
                    found.append(Blocker(Kind.IN_USE, f'front:{listener.name}',
                                         f'Somebody has just used the service behind the front '
                                         f'"{listener.name}".'))
        return found

    @staticmethod
    def _in_use(name: str, visits: Sequence[Visit], look: Look) -> Blocker:
        peers = sorted({visit.peer for visit in visits})
        shown = ', '.join(peers[:3]) + (f' and {len(peers) - 3} more' if len(peers) > 3 else '')
        count = 'A connection is' if len(visits) == 1 else f'{len(visits)} connections are'
        return Blocker(Kind.IN_USE, f'front:{name}',
                       f'{count} open through the front "{name}", from {shown}.',
                       {'open': len(visits), 'peers': peers[:20],
                        'longest_s': round(max(0.0, look.mono - min(visit.began for visit in visits)))})

    def step(self, look: Look) -> bool:
        """Start at most one guest that a front was asked for."""
        busy = False
        for vmid in self._guests:
            acted, soon = self._starts.advance(vmid, look)
            busy = busy or soon
            if acted:
                return True
        return busy


class _GuestStarts:
    """Fulfils the wishes for guests. A wish lives as long as the demand it came with, so it
    survives a crash and never outlives the interest in it."""

    def __init__(self, host: HostConfig, store: Store, starter: GuestStarter,
                 hooks: HookRunner | None = None, claim_times: Mapping[int, float] | None = None,
                 answer: GuestAnswer | None = None) -> None:
        self._host = host
        self._store = store
        self._starter = starter
        self._hooks = hooks
        self._answer = answer
        self._claim_times = claim_times or {}
        self._sent_at: dict[int, float] = {}      # monotonic, only to leave a start some time

    def advance(self, vmid: int, look: Look) -> tuple[bool, bool]:
        """Was a request sent, and is the next look wanted soon?"""
        guest = next((guest for guest in look.view.guests or () if guest.vmid == vmid), None)
        with self._store.read() as tx:
            if tx.get(guest_key(vmid)) is None:
                return False, False
        with self._store.tx() as tx:
            wish = tx.get(guest_key(vmid), {})
            if not self._is_open(tx, vmid, wish, guest):
                return False, False
            if look.view.guests is None:
                return False, True
            if guest is None:
                self._give_up(tx, vmid, wish, f'Guest {vmid} does not exist on {self._host.name}.')
                return False, False
            obstacle, card = self._obstacle(tx, guest, look)
            claim = self._claim_of(tx, wish)
            if claim is not None and claim.claim.state not in FINAL_CLAIMS:
                obstacle = claim.note or obstacle       # the claim knows more than the front sees
            if obstacle != wish.get('busy', ''):
                wish = {**{key: value for key, value in wish.items() if key != 'busy'},
                        **({'busy': obstacle} if obstacle else {})}
                tx.put(guest_key(vmid), wish)
            if 'claim' in wish:
                # A claim of this wish is at work on the cards: it stops the holder and starts the
                # guest. The front itself asks for nothing while it does.
                if claim is not None and claim.claim.state == 'failed':
                    self._give_up(tx, vmid, wish, claim.note)
                    return False, False
                if claim is None or claim.claim.state in FINAL_CLAIMS:
                    tx.delete(guest_key(vmid))      # somebody released it, or its time is over
                    self._sent_at.pop(vmid, None)
                    self._forget_hooks(tx, vmid)
                    return False, False
                return False, True
            if card and vmid in self._claim_times:
                try:
                    self._claim_card(tx, vmid, wish)
                except Refused as refusal:
                    self._give_up(tx, vmid, wish, f'{self._name(vmid)} got no card: {refusal}')
                    return False, False
                return False, True
            if obstacle or look.mono - self._sent_at.get(vmid, float('-inf')) < START_AGAIN_S:
                return False, True
            if wish.get('starts', 0) >= MAX_STARTS:
                self._give_up(tx, vmid, wish, f'{self._name(vmid)} did not start in {MAX_STARTS} attempts.')
                return False, False
            starts = wish.get('starts', 0)
        if (hooked := self._before_start(vmid, starts, look.mono)) is not None:
            return hooked
        if self._answer is not None and not self._answer.before_start(vmid):
            # The claimed address is still on the interface: the start is withheld, the next look
            # tries again, and it does not count as one of the guest's starts.
            return False, True
        with self._store.tx() as tx:
            wish = tx.get(guest_key(vmid), {})
            if not self._is_open(tx, vmid, wish, guest):
                return False, False        # the wish ended while the hook ran; there is no start
            tx.put(guest_key(vmid), {**wish, 'starts': starts + 1})
        self._send(guest, look.mono)
        return True, True

    def _before_start(self, vmid: int, starts: int, mono: float) -> tuple[bool, bool] | None:
        """The owner's program before the start request, or ``None`` when the start may go. A hook
        that fails makes the try count as one start, and the next one comes after START_AGAIN_S, as
        a start that did not work. After MAX_STARTS the wish is given up, with the sentence of the
        hook. A hook that ran asks for the next tick, which looks at the host again before it acts."""
        if self._hooks is None:
            return None
        verdict = self._hooks.step(HookMoment.BEFORE_START, vmid, f'front:{vmid}', starts)
        if isinstance(verdict, HookFailed):
            with self._store.tx() as tx:
                wish = tx.get(guest_key(vmid), {})
                if not wish:
                    return False, False
                starts += 1
                if starts >= MAX_STARTS:
                    self._give_up(tx, vmid, wish, verdict.reason)
                else:
                    self._sent_at[vmid] = mono
                    tx.put(guest_key(vmid), {**wish, 'starts': starts})
            return False, True
        if isinstance(verdict, HookPassed) and not verdict.ran:
            return None
        return False, True

    def _is_open(self, tx: Tx, vmid: int, wish: Mapping[str, Any], guest: GuestState | None) -> bool:
        if not wish:
            return False
        if guest is not None and guest.running:
            tx.delete(guest_key(vmid))
            self._sent_at.pop(vmid, None)
            self._forget_hooks(tx, vmid)
            if wish.get('starts'):
                tx.event('guest-started', f'{self._name(vmid)} was started for a client of a front.',
                         {'guest': vmid})
            return False
        if wish['demand'] not in _live(tx):
            tx.delete(guest_key(vmid))
            self._forget_hooks(tx, vmid)
            self._let_go(tx, wish)
            if wish.get('told'):
                # Not started, but not missed either. An on-demand guest may now stay off for weeks.
                tx.event('fault-cleared', f'Nobody asks for {self._name(vmid)} any more.',
                         {'key': f'guest:{vmid}', 'guest': vmid})
            return False
        return 'failed' not in wish

    def _forget_hooks(self, tx: Tx, vmid: int) -> None:
        """The wish is over: its hook records go with it, so the ``meta`` table does not grow."""
        if self._hooks is not None:
            self._hooks.forget(tx, None, f'front:{vmid}')

    def _send(self, guest: GuestState, mono: float) -> None:
        self._sent_at[guest.vmid] = mono
        try:
            self._starter.start_guest(guest.vmid, guest.type)
        except Unavailable:
            pass          # it may have arrived; the next looks tell, and a start may be repeated
        except HostnapError as error:
            if self._answer is not None:
                # A start Proxmox refused certainly failed: the hold may lift for newer evidence.
                self._answer.finish_start(guest.vmid, True)
            with self._store.tx() as tx:
                wish = tx.get(guest_key(guest.vmid))
                if wish:
                    self._give_up(tx, guest.vmid, wish, f'{self._name(guest.vmid)} did not start: {error}')

    def _give_up(self, tx: Tx, vmid: int, wish: Mapping[str, Any], why: str) -> None:
        self._sent_at.pop(vmid, None)
        tx.put(guest_key(vmid), {'demand': wish['demand'], 'failed': why, 'failed_at': tx.now, 'told': True})
        if not wish.get('told'):
            tx.event('guest-start-failed', f'{why} A front was asked for it.', {'guest': vmid})

    def would_wait_for(self, tx: Tx, vmid: int, look: Look) -> str:
        """What a start would wait for if somebody asked for the guest now, or ''. A card that the
        front would claim is nothing to wait for."""
        guest = next((one for one in look.view.guests or () if one.vmid == vmid), None)
        if guest is None:
            return ''
        why, card = self._obstacle(tx, guest, look)
        return '' if card and vmid in self._claim_times else why

    def _obstacle(self, tx: Tx, guest: GuestState, look: Look) -> tuple[str, bool]:
        """Why the guest cannot be started now, though it may be possible later, and whether it is
        a graphics card that it waits for. Only for a card is a claim of any use."""
        name = self._name(guest.vmid)
        if guest.lock:
            return f'{name} has to wait: Proxmox is working on it ({guest.lock}).', False
        if guest.status != 'stopped':
            return f'{name} cannot be started now: Proxmox says "{guest.status}".', False
        cards = {gpu.name: gpu.guests for gpu in self._host.gpus if guest.vmid in gpu.guests}
        running = {one.vmid for one in look.view.guests or () if one.status != 'stopped'}
        for card, users in cards.items():
            other = next((vmid for vmid in users if vmid in running), None)
            if other is not None:
                return f'{name} has to wait: {self._name(other)} is using the graphics card {card}.', True
        for row in tx.query("SELECT gpus, owner, guest FROM claims WHERE state = 'preparing' "
                            "OR (state = 'granted' AND expires > ?)", tx.now):
            if row['guest'] == guest.vmid:
                continue
            if taken := cards.keys() & set(decode(row['gpus'])):
                return (f'{name} has to wait: {row["owner"]} has claimed the graphics card {min(taken)}.',
                        True)
            # The claim need not name all cards of its guest, but the guest takes them all.
            if taken := {card for card, users in cards.items() if row['guest'] in users}:
                return (f'{name} has to wait: {self._name(row["guest"])} gets the graphics card '
                        f'{min(taken)} with the claim of {row["owner"]}.', True)
        return '', False

    def _claim_card(self, tx: Tx, vmid: int, wish: Mapping[str, Any]) -> None:
        """One claim for this wish, so that the cards come from whoever holds them instead of the
        guest waiting for ever. The request id is made from the demand, so one demand makes one
        claim, however many looks come by it. Raises Refused if the claim cannot be made."""
        cards = tuple(card.name for card in self._host.gpus if vmid in card.guests)
        demand = holds.find_demand(tx, wish['demand']).demand
        made = claims.acquire(tx, claims.ClaimRequest(
            cards, demand.source, demand.reason, self._claim_times[vmid], guest=vmid,
            op_id=f'front-{vmid}-{demand.id}'), self._host)
        tx.put(guest_key(vmid), {**wish, 'claim': made.claim.id})

    def _claim_of(self, tx: Tx, wish: Mapping[str, Any]) -> claims.ClaimStatus | None:
        """The claim of this wish as it is now. None: the wish has none, or it is long over and
        forgotten."""
        if 'claim' not in wish:
            return None
        try:
            return claims.find(tx, wish['claim'])
        except Refused:
            return None

    def _let_go(self, tx: Tx, wish: Mapping[str, Any]) -> None:
        """Nobody asks for the guest any more. A claim that has not got its cards yet is given
        back, so that no holder is stopped for a guest nobody waits for. One that has them is left
        alone: the guest is starting, and its time is the owner's setting."""
        claim = self._claim_of(tx, wish)
        if claim is not None and claim.claim.state in ('queued', 'preparing'):
            claims.release(tx, claim.claim.id)

    def _name(self, vmid: int) -> str:
        known = self._host.guest(vmid)
        return f'Guest {vmid} ({known.name})' if known else f'Guest {vmid}'


def _live(tx: Tx) -> set[str]:
    return {one.id for one in holds.live_demands(tx)}
