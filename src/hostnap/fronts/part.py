"""All fronts together, and what the engine hears from them.

Front threads never touch the host. They leave a demand in the store, and with it the wish for a
guest; ``Fronts.step`` fulfils that wish in the engine's thread, where nothing else is changing
the host at the same moment.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any, Protocol

from .. import holds
from ..config import FrontConfig, HostConfig, HttpFront, TcpFront, WolFront, WolPower
from ..holds import WakeLimits
from ..hooks import HookFailed, HookPassed, HookRunner
from ..model import Blocker, GuestState, HookMoment, HostnapError, Kind, Unavailable
from ..parts import Look
from ..ports import Clock
from ..store import Store, Tx, decode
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


class Fronts:
    """The engine's part for the fronts, and the daemon's handle on their threads."""
    name = 'fronts'

    def __init__(self, fronts: Sequence[FrontConfig], host: HostConfig, store: Store, clock: Clock,
                 starter: GuestStarter, nudge: Callable[[], None], *,
                 rules: Mapping[str, HeaderRules] | None = None, limits: Limits = _LIMITS,
                 hooks: HookRunner | None = None) -> None:
        """``nudge`` asks the engine for a tick now. ``rules`` maps the name of an HTTP front to
        what its service is told about clients; the default suits clients that connect directly.
        ``hooks``: the owner's own programs at the fixed moments; without them the guest is
        started without asking."""
        self._host = host
        self._store = store
        self._clock = clock
        self._nudge = nudge
        self._limits = limits
        self._look: Look | None = None
        self._previous_mono = clock.monotonic()
        self._starts = _GuestStarts(host, store, starter, hooks)
        self._guests = tuple(dict.fromkeys(front.guest for front in fronts if front.guest is not None))
        self.listeners = tuple(self._build(front, (rules or {}).get(front.name, HeaderRules()))
                               for front in fronts)

    def _build(self, front: FrontConfig, rules: HeaderRules) -> Listener:
        wake = self._host.wake
        desk = Desk(front.name, front.guest, self._store, self._clock, self._limits,
                    WakeLimits(wake.linger_s, wake.cooldown_s, wake.automatic_per_day), self._nudge)
        shared = (self._store, self._clock, self._limits)
        if isinstance(front, WolFront):
            power = self._host.power
            return WolListener(front, desk, *shared,
                               host_mac=power.mac if isinstance(power, WolPower) else '')
        if isinstance(front, HttpFront):
            probe = partial(http_is_ready, front.target, front.ready_path, self._clock, self._limits)
        elif isinstance(front, TcpFront):
            probe = partial(tcp_is_ready, front.target, front.wake_on, self._clock, self._limits)
        else:
            raise TypeError(f'{type(front).__name__} is not a kind of front')
        service = Service(desk, front.target, probe, front.wait_s, self._host.name, *shared,
                          lambda: self._look)
        if isinstance(front, HttpFront):
            return HttpListener(front, service, *shared, rules)
        return TcpListener(front, service, *shared)

    def start(self) -> None:
        """Never raises for a front that cannot listen; ``status`` says so, and it tries again."""
        for listener in self.listeners:
            listener.start()

    def stop(self) -> None:
        """Ends every connection and waits for the threads."""
        for listener in self.listeners:
            listener.stop()

    def status(self) -> tuple[FrontStatus, ...]:
        return tuple(listener.status() for listener in self.listeners)

    def is_visited(self, vmid: int) -> bool:
        """Is a connection open to this guest, even one that is silent? Then nobody else may take the guest
        away. May be called from any thread."""
        return any(listener.relay.guest == vmid and listener.visits()
                   for listener in self.listeners if isinstance(listener, RelayListener))

    def used_since(self, vmid: int, moment: float) -> bool:
        """Was a front that names this guest used after this moment of the monotonic clock, or is a
        connection open to it? A guest that a person reads through a front is in use, even when the
        pages are small and the connection has gone again. May be called from any thread."""
        return self.is_visited(vmid) or any(
            listener.relay.guest == vmid and listener.used_since(moment)
            for listener in self.listeners if isinstance(listener, RelayListener))

    # -- the engine's part --

    def blockers(self, look: Look) -> list[Blocker]:
        """Connections that show use, and any use since the look before this one."""
        if self._look is None or look.mono != self._look.mono:
            self._previous_mono = self._look.mono if self._look else self._previous_mono
            self._look = look
        found = []
        for listener in self.listeners:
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
                 hooks: HookRunner | None = None) -> None:
        self._host = host
        self._store = store
        self._starter = starter
        self._hooks = hooks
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
            obstacle = self._obstacle(tx, guest, look)
            if obstacle != wish.get('busy', ''):
                wish = {**{key: value for key, value in wish.items() if key != 'busy'},
                        **({'busy': obstacle} if obstacle else {})}
                tx.put(guest_key(vmid), wish)
            if obstacle or look.mono - self._sent_at.get(vmid, float('-inf')) < START_AGAIN_S:
                return False, True
            if wish.get('starts', 0) >= MAX_STARTS:
                self._give_up(tx, vmid, wish, f'{self._name(vmid)} did not start in {MAX_STARTS} attempts.')
                return False, False
            starts = wish.get('starts', 0)
        if (hooked := self._before_start(vmid, starts, look.mono)) is not None:
            return hooked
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
            with self._store.tx() as tx:
                wish = tx.get(guest_key(guest.vmid))
                if wish:
                    self._give_up(tx, guest.vmid, wish, f'{self._name(guest.vmid)} did not start: {error}')

    def _give_up(self, tx: Tx, vmid: int, wish: Mapping[str, Any], why: str) -> None:
        self._sent_at.pop(vmid, None)
        tx.put(guest_key(vmid), {'demand': wish['demand'], 'failed': why, 'failed_at': tx.now, 'told': True})
        if not wish.get('told'):
            tx.event('guest-start-failed', f'{why} A front was asked for it.', {'guest': vmid})

    def _obstacle(self, tx: Tx, guest: GuestState, look: Look) -> str:
        """Why the guest cannot be started now, though it may be possible later."""
        name = self._name(guest.vmid)
        if guest.lock:
            return f'{name} has to wait: Proxmox is working on it ({guest.lock}).'
        if guest.status != 'stopped':
            return f'{name} cannot be started now: Proxmox says "{guest.status}".'
        cards = {gpu.name: gpu.guests for gpu in self._host.gpus if guest.vmid in gpu.guests}
        running = {one.vmid for one in look.view.guests or () if one.status != 'stopped'}
        for card, users in cards.items():
            other = next((vmid for vmid in users if vmid in running), None)
            if other is not None:
                return f'{name} has to wait: {self._name(other)} is using the graphics card {card}.'
        for row in tx.query("SELECT gpus, owner, guest FROM claims WHERE state = 'preparing' "
                            "OR (state = 'granted' AND expires > ?)", tx.now):
            taken = cards.keys() & set(decode(row['gpus']))
            if taken and row['guest'] != guest.vmid:
                return f'{name} has to wait: {row["owner"]} has claimed the graphics card {min(taken)}.'
        return ''

    def _name(self, vmid: int) -> str:
        known = self._host.guest(vmid)
        return f'Guest {vmid} ({known.name})' if known else f'Guest {vmid}'


def _live(tx: Tx) -> set[str]:
    return {one.id for one in holds.live_demands(tx)}
