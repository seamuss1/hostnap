"""The claim manager: when an address is taken, kept and handed back.

One ``AnswerTarget`` per ``[[answer.address]]`` in the configuration. The manager is pure: every
effect goes through the ``AnswerNet`` port and every time through the ``Clock`` port, so the same
code runs against a real kernel and against a simulated world. The timings are constants, as in
``fronts/limits.py``; none of them is a setting.

The rules it carries, in one line each:
- claim only on affirmative, fresh proof that the owner is off; anything else is "no";
- a guest whose network card was heard in the last half minute is not taken for stopped;
- three probes one second apart, wait two seconds, then take, and announce exactly once;
- the kernel address carries a finite ``valid_lft``, so a dead daemon loses the address;
- the lease follows the scope the claim has now, and is judged at the moment of the act;
- a conflict releases and backs off a minute; a probe for a claimed address releases at once;
- every failure on the way to the claim backs off a minute, so one address writes at most one
  ``answer-failed`` event a minute;
- release on any doubt, close the listeners before removing the address.
"""
from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from ..model import HostnapError
from ..ports import AnswerNet, Clock
from . import frames

# Timings. None of these is a setting: they bound what the RFC allows and what the kernel needs,
# and no other value makes the answerer do something else.
PROBE_NUM = 3
PROBE_INTERVAL_S = 1.0
ANNOUNCE_WAIT_S = 2.0
CONFLICT_BACKOFF_S = 60.0
VALID_LFT_MARGIN_S = 2       # the kernel drops the address 2 s after the lease ends
HEARD_S = 30.0               # a guest whose card was heard this lately is not taken for stopped
PENDING_START_S = 2400.0     # a start may take this long to show itself; longer than any budget
HOST_LEASE_S = 25.0
GUEST_LEASE_S = 6.0
HOST_RENEW_S = 5.0
GUEST_RENEW_S = 2.0
TICK_S = 0.5

HOST_SCOPE = 'host'
GUEST_SCOPE = 'guest'


class State(StrEnum):
    IDLE = 'idle'        # nothing claimed; waiting for affirmative proof
    PROBING = 'probing'  # sending the RFC 5227 probes
    WAITING = 'waiting'  # the probes are done; listening before the take
    HELD = 'held'        # the address is on the interface and the lease runs
    BACKOFF = 'backoff'  # after a conflict, waiting out the rate limit


@dataclass(frozen=True)
class AnswerTarget:
    """One ``[[answer.address]]``. Scope follows from ``guest``; the timings follow from the
    scope the claim has now, not from the target."""
    address: str
    mac: str = ''                # the owner's NIC address; any frame from it ends the claim
    guest: int | None = None

    @property
    def scope(self) -> str:
        return GUEST_SCOPE if self.guest is not None else HOST_SCOPE


def lease_s(scope: str) -> float:
    """How long an address claimed in this scope lives."""
    return GUEST_LEASE_S if scope == GUEST_SCOPE else HOST_LEASE_S


def renew_s(scope: str) -> float:
    """How often the life of an address claimed in this scope is renewed."""
    return GUEST_RENEW_S if scope == GUEST_SCOPE else HOST_RENEW_S


def valid_lft(scope: str) -> int:
    """The finite life given to an address claimed in this scope."""
    return math.ceil(lease_s(scope)) + VALID_LFT_MARGIN_S


@dataclass(frozen=True)
class Verdict:
    """What the engine says about one address now. Anything less than a plain yes is "no"."""
    ok: bool
    scope: str = HOST_SCOPE
    reason: str = ''


@dataclass(frozen=True)
class Note:
    """One thing worth writing to the event log. The Answerer writes them; the manager does not."""
    cause: str
    text: str
    detail: dict = field(default_factory=dict)


@dataclass
class ClaimStatus:
    """One line of ``hostnap answer status`` and of the web page."""
    address: str
    scope: str
    state: str
    lease_left_s: float | None = None
    problem: str = ''
    guest: int | None = None      # of the guest whose address it is; None: the host's own


class Listeners(Protocol):
    """The fronts behind a claimed address. ``bind`` raises when it cannot listen."""

    def bind(self, address: str) -> None: ...

    def unbind(self, address: str) -> None: ...


@dataclass
class _Claim:
    target: AnswerTarget
    state: State = State.IDLE
    probes: int = 0
    next_at: float = 0.0
    wait_until: float = 0.0
    lease_until: float = 0.0
    renew_at: float = 0.0
    backoff_until: float = 0.0
    on_interface: bool = False      # the address is on the interface, held or straying
    ok: bool = False                # the last verdict, once holds are judged against it
    evidence: bool = False          # what the engine said, before holds
    scope: str = HOST_SCOPE
    reason: str = ''
    ok_since: float | None = None   # when the current run of affirmative verdicts began
    heard_at: float | None = None   # when the owner's own card was last on the wire


@dataclass
class _Hold:
    """A guest start is pending for this long; the address stays handed back."""
    until: float
    failed_at: float | None = None


class ClaimManager:
    """The state of every claimed address. One lock guards it all: the capture thread, the tick
    thread and the engine thread meet here, and ``release_for_start`` holds and releases under
    one lock so that the hold-off is in place before the address is free."""

    def __init__(self, targets: Sequence[AnswerTarget], net: AnswerNet, clock: Clock,
                 listeners: Listeners | None = None) -> None:
        self._net = net
        self._clock = clock
        self._listeners = listeners
        self._lock = threading.RLock()
        self._claims: dict[str, _Claim] = {target.address: _Claim(target, scope=target.scope)
                                           for target in targets}
        self._targets = {target.address: target for target in targets}
        self._holds: dict[int, _Hold] = {}
        # (address, asker mac, asker ip). Under a flood the oldest questions are dropped.
        self._queued: deque[tuple[str, str, str]] = deque(maxlen=256)
        self._strays: set[str] = set()       # on the interface, not held: removal failed, retry
        self._problems: list[str] = []       # what the self-test said; it disables every claim
        self._suspended = False              # OBSERVE mode: record what would be answered
        self._claim_mac = ''
        self._our_macs: frozenset[str] = frozenset()
        self._started = False

    # --- what the engine feeds ---------------------------------------------------------------

    def start(self) -> list[Note]:
        """The self-test, then the reconciliation with what a previous run left. A failed self-test
        disables every claim and is recorded as a refusal; the daemon carries on without claiming."""
        with self._lock:
            notes: list[Note] = []
            try:
                self._claim_mac = self._net.claim_mac()
                self._our_macs = self._net.our_macs()
                problems = self._net.selftest()
            except HostnapError as error:
                problems = [str(error)]
            if problems:
                self._problems = list(problems)
                notes.append(Note('answer-failed',
                                  'The answerer claims nothing: ' + '; '.join(problems) + '.',
                                  {'problems': problems}))
                return notes
            self._problems = []
            self._started = True
            notes += self._reconcile()
            return notes

    def tick(self, verdicts: Mapping[str, Verdict]) -> list[Note]:
        """One pass. Each address is judged at its own time: the clock is read at every act, so a
        slow pass never renews on stale evidence."""
        notes: list[Note] = []
        with self._lock:
            if not self._started:
                return notes
            if self._suspended:
                # A removal the kernel refused is tried again at every tick, suspended or not.
                notes += self._retry_strays()
                return notes
            for address in sorted(self._claims):
                notes += self._advance(self._claims[address], verdicts.get(address))
            notes += self._answer_queued()
            notes += self._retry_strays()
        return notes

    def _advance(self, claim: _Claim, verdict: Verdict | None) -> list[Note]:
        now = self._clock.monotonic()
        # The evidence is what the engine says, before any hold is judged against it: a definite
        # failure lifts the hold only for evidence newer than the failure itself.
        evidence = verdict is not None and verdict.ok
        if evidence != claim.evidence:
            claim.ok_since = now if evidence else None
        claim.evidence = evidence
        scope = verdict.scope if verdict is not None else claim.target.scope
        if verdict is not None and scope != claim.scope:
            # A change of scope releases instead of carrying over; host scope wins over guest scope.
            claim.scope = scope
            return self._release(claim, f'The scope changed to {scope}.')
        ok = evidence and not self._hold_blocks(claim)
        claim.ok, claim.reason = ok, verdict.reason if verdict is not None else ''
        if ok and claim.state in (State.IDLE, State.BACKOFF) and self._heard_lately(claim, now):
            ok = claim.ok = False
            claim.reason = 'The network card of the guest was heard a moment ago.'
        if claim.state is State.HELD:
            return self._advance_held(claim, ok, now)
        if claim.state in (State.PROBING, State.WAITING):
            if not ok:
                claim.state, claim.probes = State.IDLE, 0     # nothing was added yet
            elif claim.state is State.PROBING:
                return self._advance_probe(claim, now)
            else:
                return self._advance_waiting(claim, now)
        if not ok:
            return []
        if claim.state is State.BACKOFF and now < claim.backoff_until:
            return []
        claim.state, claim.probes = State.PROBING, 0
        return self._advance_probe(claim, now)

    @staticmethod
    def _heard_lately(claim: _Claim, now: float) -> bool:
        """Proxmox may call a guest stopped that still talks. The host needs no such rest: its power
        was proven off."""
        return claim.scope == GUEST_SCOPE and claim.heard_at is not None and now - claim.heard_at < HEARD_S

    def _hold_blocks(self, claim: _Claim) -> bool:
        vmid = claim.target.guest
        if vmid is None:
            return False
        hold = self._holds.get(vmid)
        if hold is None:
            return False
        if claim.scope == HOST_SCOPE:
            # The engine says the host is proven off: no start is under way on it.
            del self._holds[vmid]
            return False
        now = self._clock.monotonic()
        if now >= hold.until:
            del self._holds[vmid]
            return False
        # A definite failure permits a retry on newer affirmative evidence.
        retry_warranted = (hold.failed_at is not None and claim.ok_since is not None
                           and claim.ok_since >= hold.failed_at)
        return not retry_warranted

    def _advance_held(self, claim: _Claim, ok: bool, now: float) -> list[Note]:
        if not ok:
            return self._release(claim, claim.reason or 'The proof that the owner is off has ended.')
        if now >= claim.lease_until:
            # A renewal after expiry is refused: the address goes, and the claim starts again.
            return self._release(claim, 'The lease expired before it could be renewed.')
        if now >= claim.renew_at:
            return self._renew(claim, now)
        return []

    def _advance_probe(self, claim: _Claim, now: float) -> list[Note]:
        """Three probes one second apart, then two seconds of listening, then the take."""
        if claim.probes > 0 and now < claim.next_at:
            return []
        try:
            self._net.send(frames.ethernet(
                frames.BROADCAST, self._claim_mac, frames.ETHERTYPE_ARP,
                frames.probe_frame(self._claim_mac, claim.target.address)))
        except HostnapError as error:
            return [self._back_off(claim, f'A probe could not be sent: {error}')]
        claim.probes += 1
        if claim.probes >= PROBE_NUM:
            claim.state = State.WAITING
            claim.wait_until = self._clock.monotonic() + ANNOUNCE_WAIT_S
        else:
            claim.next_at = self._clock.monotonic() + PROBE_INTERVAL_S
        return []

    def _back_off(self, claim: _Claim, why: str) -> Note:
        """A failure on the way to the claim backs off a minute, the RFC 5227 rate limit: one
        address writes at most one ``answer-failed`` event a minute, however often the tick comes."""
        self.hold_off(claim.target.address, self._clock.monotonic() + CONFLICT_BACKOFF_S)
        return self._failed(claim, why)

    def _advance_waiting(self, claim: _Claim, now: float) -> list[Note]:
        if now < claim.wait_until:
            return []
        return self._take(claim, now)

    def _take(self, claim: _Claim, now: float) -> list[Note]:
        """Add the address with a finite life, open the fronts on it, and announce exactly once."""
        address = claim.target.address
        try:
            self._net.add_address(address, valid_lft(claim.scope))
        except HostnapError as error:
            return [self._back_off(claim, f'The address could not be added: {error}')]
        claim.on_interface = True
        try:
            if self._listeners is not None:
                self._listeners.bind(address)
        except Exception as error:
            # A listener that fails to open releases the claim and backs off a minute.
            self._remove(claim, 'The address was removed after a listener failed.')
            claim.on_interface = False
            self.hold_off(address, self._clock.monotonic() + CONFLICT_BACKOFF_S)
            return [self._failed(claim, f'No front could listen on {address}: {error}')]
        try:
            self._net.send(frames.ethernet(
                frames.BROADCAST, self._claim_mac, frames.ETHERTYPE_ARP,
                frames.announce_frame(self._claim_mac, address)))
        except HostnapError as error:
            # The address is on the interface and the fronts are open on it: give it all back.
            self._remove(claim, 'The address was removed after the announce could not be sent.')
            claim.on_interface = False
            self.hold_off(address, self._clock.monotonic() + CONFLICT_BACKOFF_S)
            return [self._failed(claim, f'The announce could not be sent: {error}')]
        claim.state = State.HELD
        claim.lease_until = self._clock.monotonic() + lease_s(claim.scope)
        claim.renew_at = self._clock.monotonic() + renew_s(claim.scope)
        return [Note('address-claimed', f'{address} is answered for: the owner is off.',
                     {'address': address, 'scope': claim.scope, 'valid_lft': valid_lft(claim.scope),
                      'lease_s': lease_s(claim.scope)})]

    def _renew(self, claim: _Claim, now: float) -> list[Note]:
        """The lifetime is renewed only while the proof still holds, and judged at this moment."""
        if now >= claim.lease_until:
            return self._release(claim, 'The lease expired before it could be renewed.')
        try:
            self._net.renew_address(claim.target.address, valid_lft(claim.scope))
        except HostnapError as error:
            return self._release(claim, f'The lifetime could not be renewed: {error}')
        claim.lease_until = self._clock.monotonic() + lease_s(claim.scope)
        claim.renew_at = self._clock.monotonic() + renew_s(claim.scope)
        return []

    # --- frames from the wire ----------------------------------------------------------------

    def on_arp(self, arp: frames.Arp) -> list[Note]:
        """One ARP message. A who-has is queued and judged when it is answered, not when it
        arrives; a probe, an announce or a reply from another machine is a conflict at once. A
        sender that speaks from a claimed address is another machine using the address, whatever
        the message asks for."""
        notes: list[Note] = []
        with self._lock:
            if arp.sender_mac in self._our_macs or arp.sender_mac == self._claim_mac:
                return notes
            # Every kind of message: a sender that speaks from a claimed address is a conflict.
            sender = self._claims.get(arp.sender_ip)
            if sender is not None and sender.state in (State.HELD, State.PROBING, State.WAITING):
                notes += self._conflict(sender, f'{arp.sender_mac} sends from {arp.sender_ip}.')
                return notes
            if arp.kind == frames.PROBE:
                # A probe for a claimed address is never answered and releases at once: a booting
                # owner that got a reply would treat its own address as taken.
                claim = self._claims.get(arp.target_ip)
                if claim is not None and claim.state in (State.HELD, State.PROBING, State.WAITING):
                    notes += self._conflict(claim, f'A probe for {claim.target.address} came from '
                                                   f'{arp.sender_mac}.')
            elif arp.kind == frames.WHO_HAS:
                claim = self._claims.get(arp.target_ip)
                if claim is not None and claim.state is State.HELD:
                    self._queued.append((claim.target.address, arp.sender_mac, arp.sender_ip))
            return notes

    def on_ipv4(self, src_mac: str, ip: frames.Ipv4) -> list[Note]:
        """An IPv4 datagram whose source is a claimed address, from another MAC, releases the claim."""
        with self._lock:
            claim = self._claims.get(ip.src)
            if claim is None or src_mac in self._our_macs or src_mac == self._claim_mac:
                return []
            if claim.state in (State.HELD, State.PROBING, State.WAITING):
                return self._conflict(claim, f'{src_mac} sends from {ip.src}.')
            return []

    def on_mac(self, mac: str) -> list[Note]:
        """The owner's own MAC on the wire releases the claim, whatever the frame said."""
        with self._lock:
            notes: list[Note] = []
            for target in self._targets.values():
                if target.mac and mac == target.mac:
                    claim = self._claims[target.address]
                    claim.heard_at = self._clock.monotonic()
                    if claim.state in (State.HELD, State.PROBING, State.WAITING):
                        notes += self._conflict(claim, f'The owner of {target.address} is on the wire.')
            return notes

    def hold_off(self, address: str, until: float) -> None:
        """Claim nothing for this address until ``until``, a moment of the monotonic clock."""
        with self._lock:
            claim = self._claims.get(address)
            if claim is not None:
                claim.state = State.BACKOFF
                claim.backoff_until = until

    def _conflict(self, claim: _Claim, why: str) -> list[Note]:
        """A conflict releases and backs off a minute, the RFC 5227 rate limit. A conflict while
        probing aborts without ever adding the address."""
        probing = claim.state in (State.PROBING, State.WAITING)
        notes = self._release(claim, why)
        self.hold_off(claim.target.address, self._clock.monotonic() + CONFLICT_BACKOFF_S)
        notes.append(Note('address-conflict', f'{claim.target.address}: {why} The answerer keeps '
                                              f'away for {CONFLICT_BACKOFF_S:g} s.',
                          {'address': claim.target.address, 'probing': probing}))
        return notes

    def _answer_queued(self) -> list[Note]:
        """Answer the who-has messages that arrived, judged at this moment: only while the claim
        is held and the lease runs, and only unicast to the asker."""
        notes: list[Note] = []
        while self._queued:
            address, asker_mac, asker_ip = self._queued.popleft()
            claim = self._claims.get(address)
            now = self._clock.monotonic()
            if claim is None or claim.state is not State.HELD or now >= claim.lease_until:
                continue
            try:
                # Unicast to the asker, from the claim MAC: a broadcast answer would tell every
                # machine on the LAN that the address is taken.
                self._net.send(frames.ethernet(
                    asker_mac, self._claim_mac, frames.ETHERTYPE_ARP,
                    frames.reply_frame(self._claim_mac, address, asker_mac, asker_ip)))
            except HostnapError as error:
                notes.append(self._failed(claim, f'A reply could not be sent: {error}'))
        return notes

    # --- releasing ---------------------------------------------------------------------------

    def release(self, address: str, why: str) -> list[Note]:
        """Give one address back. The listeners close before the address is removed."""
        with self._lock:
            claim = self._claims.get(address)
            if claim is None:
                return []
            return self._release(claim, why)

    def release_all(self, why: str) -> list[Note]:
        """Give every address back, whatever the state. Stopping the daemon releases everything."""
        with self._lock:
            notes: list[Note] = []
            for address in sorted(self._claims):
                notes += self._release(self._claims[address], why)
            for stray in sorted(self._strays):
                notes += self._drop_stray(stray)
            return notes

    def suspend(self) -> list[Note]:
        """The transition to OBSERVE: release every claim and claim nothing until told to resume."""
        with self._lock:
            self._suspended = True
            return self.release_all('hostnap is watching only and claims nothing.')

    def resume(self) -> None:
        with self._lock:
            self._suspended = False

    def _release(self, claim: _Claim, why: str, *, cause: str = 'address-released') -> list[Note]:
        was = claim.on_interface
        claim.state = State.IDLE
        claim.probes, claim.on_interface = 0, False
        claim.lease_until = claim.renew_at = 0.0
        if not was:
            return []
        notes, dropped = self._remove(claim, why)
        if dropped:
            # Only a release the kernel took back is recorded: a stray gets its note when the
            # retry at a later tick finally removes it.
            notes.append(Note(cause, f'{claim.target.address} is given back: {why.rstrip(".")}.',
                              {'address': claim.target.address, 'why': why}))
        return notes

    def _remove(self, claim: _Claim, why: str) -> tuple[list[Note], bool]:
        """Close the listeners first, then remove the address. A failed removal is retried every
        tick until it works."""
        notes: list[Note] = []
        try:
            if self._listeners is not None:
                self._listeners.unbind(claim.target.address)
        except Exception as error:
            notes.append(self._failed(claim, f'The listeners on {claim.target.address} did not '
                                             f'close: {error}'))
        dropped = self._drop(claim.target.address)
        if not dropped:
            self._strays.add(claim.target.address)
            notes.append(self._failed(claim, f'{claim.target.address} is still on the interface; '
                                             f'the removal is tried again.'))
        return notes, dropped

    def _drop(self, address: str) -> bool:
        try:
            self._net.remove_address(address)
        except HostnapError:
            return False
        self._strays.discard(address)
        return True

    def _retry_strays(self) -> list[Note]:
        notes: list[Note] = []
        for stray in sorted(self._strays):
            if self._drop(stray):
                notes.append(Note('address-released',
                                  f'{stray} was removed from the claim interface.',
                                  {'address': stray}))
        return notes

    def _drop_stray(self, stray: str) -> list[Note]:
        if self._drop(stray):
            return [Note('address-released', f'{stray} was removed from the claim interface.',
                         {'address': stray})]
        return []

    def _reconcile(self) -> list[Note]:
        """Remove everything a previous run left on the interface. A failed removal is retried
        every tick."""
        try:
            left = self._net.addresses()
        except HostnapError as error:
            return [self._note_problem(f'The claim interface could not be read: {error}')]
        notes: list[Note] = []
        for address in sorted(left):
            claim = self._claims.get(address)
            claim_on = claim is not None and claim.on_interface
            if claim_on:
                continue
            if self._drop(address):
                notes.append(Note('address-released',
                                  f'{address} was left by a previous run and was removed.',
                                  {'address': address}))
            else:
                self._strays.add(address)
                notes.append(self._note_problem(f'{address} could not be removed from the claim '
                                                f'interface; the removal is tried again.'))
        return notes

    def _note_problem(self, text: str) -> Note:
        return Note('answer-failed', text, {})

    def _failed(self, claim: _Claim, why: str) -> Note:
        return Note('answer-failed', f'{claim.target.address}: {why}', {'address': claim.target.address})

    # --- the start gate ----------------------------------------------------------------------

    def hold_start(self, vmid: int) -> None:
        """A start of this guest is pending: its address stays handed back for PENDING_START_S."""
        with self._lock:
            self._holds[vmid] = _Hold(until=self._clock.monotonic() + PENDING_START_S)

    def start_seen(self, vmid: int) -> None:
        """The guest runs: its start has shown itself, and from here on its status says whether
        the address is its own. The hold has done its work."""
        with self._lock:
            self._holds.pop(vmid, None)

    def finish_start(self, vmid: int, confirmed_failed: bool) -> None:
        """Only a start known to have failed ends the hold early, and then only for newer
        affirmative evidence. An unknown or timed-out outcome never ends it."""
        with self._lock:
            hold = self._holds.get(vmid)
            if hold is not None and confirmed_failed:
                hold.failed_at = self._clock.monotonic()

    def release_for_start(self, vmid: int) -> tuple[bool, list[Note]]:
        """Hand the guest's address back before its start is asked for. The hold-off and the
        release happen under one lock, and only a confirmed release lets the request proceed."""
        with self._lock:
            self.hold_start(vmid)
            notes: list[Note] = []
            address = next((one.address for one in self._targets.values() if one.guest == vmid), None)
            if address is None:
                return True, notes
            claim = self._claims[address]
            if claim.state is not State.HELD:
                notes += self._remove_stray(claim, address)
                return address not in self._strays, notes
            notes += self._release(claim, f'Guest {vmid} is being started; its address is handed back.')
            return address not in self._strays, notes

    def release_for_power_on(self) -> tuple[bool, list[Note]]:
        """Hand every address back before the host is switched on, under one lock. Only when no
        claimed address is left on the interface may the host be switched on."""
        with self._lock:
            notes = self.release_all('The host is being switched on.')
            return not self._strays, notes

    def _remove_stray(self, claim: _Claim, address: str) -> list[Note]:
        if claim.on_interface or address in self._net_addresses():
            notes, _ = self._remove(claim, 'The address is on the interface while a start is pending.')
            return notes
        return []

    def _net_addresses(self) -> frozenset[str]:
        try:
            return self._net.addresses()
        except HostnapError:
            return frozenset()

    # --- reading ------------------------------------------------------------------------------

    def holds(self) -> dict[str, AnswerTarget]:
        """Every address the manager holds now, with its target."""
        with self._lock:
            return {address: claim.target for address, claim in self._claims.items()
                    if claim.state is State.HELD}

    def scope_of(self, address: str) -> str:
        with self._lock:
            claim = self._claims.get(address)
            return claim.scope if claim is not None else ''

    def status(self) -> tuple[ClaimStatus, ...]:
        with self._lock:
            now = self._clock.monotonic()
            found = []
            for address in sorted(self._claims):
                claim = self._claims[address]
                problem = ''
                if self._problems:
                    problem = '; '.join(self._problems)
                elif address in self._strays:
                    problem = 'the address is still on the interface'
                elif claim.state is State.BACKOFF and now < claim.backoff_until:
                    problem = f'backs off for {claim.backoff_until - now:.0f} s'
                elif not claim.ok and not problem and claim.state is State.IDLE:
                    problem = claim.reason
                found.append(ClaimStatus(address, claim.scope, str(claim.state),
                                         max(0.0, claim.lease_until - now) if claim.on_interface
                                         else None,
                                         problem, guest=claim.target.guest))
            return tuple(found)
