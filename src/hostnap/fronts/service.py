"""One service behind a front: is it up, why not, and the one way to ask for it.

Any number of connections may ask at the same moment. They share one look at the store and one
probe of the service, and they make one demand.
"""
from __future__ import annotations

import socket
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from .. import holds
from ..config import HostPort
from ..holds import DemandState, WakeLimits
from ..model import HostnapError, Phase, Refused
from ..parts import Look
from ..ports import Clock
from ..store import Store, StoreError, Tx
from .limits import Limits
from .relay import connect

OFF = (Phase.ASLEEP, Phase.POWERING_OFF)
ON = (Phase.AWAKE, Phase.DRAINING, Phase.RESTORING)
_FAILURE_SHOWN_S = 3600.0


class State(StrEnum):
    READY = 'ready'
    ASLEEP = 'asleep'              # the host or the guest is off, and nobody asked for it
    WAKING = 'waking'
    BUSY = 'busy'                  # the guest must wait for something another one uses
    FAILED = 'failed'
    UNAVAILABLE = 'unavailable'    # no answer, and no reason known
    UNCHECKED = 'unchecked'        # the host is on, and there is no recent answer or silence to go by


@dataclass(frozen=True)
class View:
    """What a front tells about its service. ``over`` means that waiting is no use."""
    state: State
    text: str
    elapsed_s: float | None = None
    over: bool = False
    phase: Phase = Phase.UNKNOWN
    since: float = 0.0             # when the host entered this phase

    @property
    def stretch(self) -> tuple[Phase, float]:
        """Tells one night's sleep from the next: no two phases of the host have the same."""
        return self.phase, self.since


@dataclass(frozen=True)
class _Proof:
    """The service has answered in its own protocol."""
    at: float                      # monotonic
    stretch: tuple[Phase, float]   # the host's phase at that time; it proves nothing about another


def guest_key(vmid: int) -> str:
    """Where a front leaves the wish for a guest, for the engine's thread to fulfil."""
    return f'front-guest:{vmid}'


class Desk:
    """Asks for the host, and for the guest if the front names one, in one transaction."""

    def __init__(self, name: str, guest: int | None, store: Store, clock: Clock, limits: Limits,
                 wake_limits: WakeLimits, nudge: Callable[[], None], *, deliberate: bool = False) -> None:
        """``deliberate``: the owner says that only people use this front. Its requests are then
        explicit, so no limit on automatic wakes holds them back. They stay a program's in every
        other way: a burst is one request, and a guest that failed is not started again at once."""
        self.source = f'front:{name}'
        self.guest = guest
        self._deliberate = deliberate
        self._store = store
        self._clock = clock
        self._limits = limits
        self._wake_limits = wake_limits
        self._nudge = nudge
        self._lock = threading.Lock()
        self._asked_at: float | None = None
        self._refusal: Refused | None = None
        self._kept_at: float | None = None

    def ask(self, reason: str, *, person: bool = False) -> bool:
        """Raises Refused if the guards say no, StoreError if nothing could be saved. A burst of
        requests is one demand and gets one answer. ``person`` is for a button somebody pressed:
        it is never held back. Returns whether this call started the wake: false when it joined
        one under way, or when the burst merged it into one."""
        with self._lock:
            now = self._clock.monotonic()
            if not person and self._asked_at is not None and now - self._asked_at < self._limits.burst_s:
                if self._refusal is not None:
                    raise Refused(str(self._refusal), self._refusal.hint)
                return False
            self._refusal = None
            try:
                with self._store.tx() as tx:
                    state = holds.demand(tx, self.source, reason, explicit=person or self._deliberate,
                                         person=person, limits=self._wake_limits)
                    self._want_guest(tx, state, person=person)
            except Refused as refusal:
                self._asked_at, self._refusal = now, refusal
                raise
            self._asked_at = now
            started = not state.joined
        self._nudge()
        return started

    def keep(self) -> None:
        """For a client that still waits although the host is on: the demand, and with it the wish
        for the guest, must not end before the client's patience does. Does nothing while the host
        is off, so that waiting never wakes it a second time."""
        with self._lock:
            now = self._clock.monotonic()
            if self._kept_at is not None and now - self._kept_at < self._wake_limits.linger_s / 4:
                return
            self._kept_at = now
            with self._store.tx() as tx:
                if tx.operation().phase not in ON:
                    return
                lapsed = all(one.source != self.source for one in holds.live_demands(tx))
                state = holds.demand(tx, self.source, 'a client is still waiting', explicit=False,
                                     limits=self._wake_limits)
                # Without a wish the guest has been started. Whoever stops it after that means it.
                if self.guest is not None and (lapsed or tx.get(guest_key(self.guest)) is not None):
                    self._want_guest(tx, state, person=False)

    def _want_guest(self, tx: Tx, state: DemandState, *, person: bool) -> None:
        """A program that keeps asking must not start a broken guest again and again."""
        if self.guest is None:
            return
        wish = tx.get(guest_key(self.guest), {})
        new: dict[str, Any] = {'demand': state.demand.id}
        if 'failed' in wish:
            if not person and tx.age(wish['failed_at']) < self._wake_limits.cooldown_s:
                new = {**wish, **new}
            else:
                new['told'] = True      # the owner has been told; see GuestStarts
        elif wish and wish['demand'] in {one.id for one in holds.live_demands(tx)}:
            new = {**wish, **new}
        tx.put(guest_key(self.guest), new)


class Service:
    def __init__(self, desk: Desk, target: HostPort, probe: Callable[[], bool], wait_s: float,
                 host: str, store: Store, clock: Clock, limits: Limits,
                 look: Callable[[], Look | None],
                 answered_here: Callable[[], bool] = lambda: False,
                 obstacle: Callable[[Tx], str] = lambda tx: '') -> None:
        """``answered_here``: is the address of the target on this machine now, because hostnap
        answers for it? Then a connection to the target would reach hostnap's own listener.
        ``obstacle``: why the guest would have to wait if somebody asked for it now, or ''."""
        self._answered_here = answered_here
        self._obstacle = obstacle
        self._desk = desk
        self._target = target
        self._wait_s = wait_s
        self._host = host
        self._store = store
        self._clock = clock
        self._limits = limits
        self._look = look
        self._probe = _SharedProbe(probe, clock, limits.probe_every_s)
        self._lock = threading.Lock()
        self._view: View | None = None
        self._viewed_at = 0.0
        self._proof: _Proof | None = None
        self._proof_lock = threading.Lock()
        self._stretch = View(State.UNAVAILABLE, '').stretch      # as last read from the store
        self._waiting_since: float | None = None   # somebody asked, and it has not answered yet
        self._answered_at: float | None = None

    def ask(self, reason: str, *, person: bool = False) -> bool:
        """Asks the desk, and returns whether this call started the wake."""
        started = self._desk.ask(reason, person=person)
        now = self._clock.monotonic()
        with self._lock:
            if person or self._waiting_since is None or now - self._waiting_since > self._wait_s:
                self._waiting_since = now
            self._view = None
        return started

    def keep_asking(self) -> None:
        """Somebody is still waiting. If this cannot be saved, there is time to try again."""
        with suppress(HostnapError):
            self._desk.keep()

    def ready(self, patience_s: float) -> bool:
        """Does the service answer? A host that is known to be off is not asked: it would not
        even refuse, and everybody would wait for nothing.

        A proof is good for a short time and for one phase of the host. Something in front of the
        service may accept connections long before the service itself is back, so nobody is sent
        there on the strength of what was true yesterday."""
        found = self._from_store()
        if found.phase in OFF or self._answered_here():
            return False
        with self._proof_lock:         # once for each change, or one would discard another's new check
            if self._proof is not None and self._proof.stretch != found.stretch:
                self._proof = None
                self._probe.forget()
            proof = self._proof
        if proof is not None:
            if self._is_fresh(proof):
                return True
            # Most likely it is well and was only left alone: do not turn a client away because the
            # check takes a moment.
            patience_s = max(patience_s, self._limits.probe_s)
        answers = self._probe.ask(patience_s)
        if answers:
            self._prove(found.stretch)
        elif answers is False:
            self._proof = None
        return bool(answers)

    def connect(self) -> socket.socket | None:
        """A connection for one client. None means that the service is not ready after all. That it
        accepts proves nothing."""
        if self._answered_here():
            return None                 # the listener behind that address is hostnap itself
        sock = connect(self._target, self._limits.connect_s)
        if sock is None:
            self._proof = None
            self._probe.deny()
        return sock

    def answered(self) -> None:
        """A client has just received something usable from it."""
        self._prove(self._stretch)

    def doubt(self) -> None:
        """A client was treated as by a service that is not there: closed without an answer, or
        "bad gateway". It may be just that request, so the next one asks again at once."""
        self._proof = None
        self._probe.forget()

    def _prove(self, stretch: tuple[Phase, float]) -> None:
        self._answered_at = self._clock.monotonic()
        self._proof = _Proof(self._answered_at, stretch)
        self._waiting_since = None

    def _is_fresh(self, proof: _Proof) -> bool:
        return self._clock.monotonic() - proof.at < self._limits.proof_s

    def view(self) -> View:
        """What is known, without asking the service."""
        found, proof = self._from_store(), self._proof
        if found.phase in OFF or (proof is not None and proof.stretch != found.stretch):
            proof = None
        if proof is not None and self._is_fresh(proof):
            return replace(found, state=State.READY, text='The service is running.', elapsed_s=None,
                           over=False)
        # An old proof is no news, good or bad. Only what is known about the guest says more.
        quiet = (found.state is State.UNAVAILABLE and not self._probe.is_recent(self._limits.proof_s)
                 if proof is None else not found.over and found.state is not State.BUSY)
        if quiet and found.phase in ON:
            return replace(found, state=State.UNCHECKED, elapsed_s=None,
                           text=f'{self._host} is on. The service is checked when somebody asks for it.')
        return found

    def _from_store(self) -> View:
        """At most one read a second, however many ask."""
        with self._lock:
            now = self._clock.monotonic()
            if self._view is None or now - self._viewed_at >= self._limits.state_s:
                self._viewed_at = now
                try:
                    with self._store.read() as tx:
                        self._view = self._read(tx)
                except StoreError:
                    if self._view is None:
                        return View(State.UNAVAILABLE, 'hostnap cannot read its own records.')
                self._stretch = self._view.stretch
            return self._view

    def _read(self, tx: Tx) -> View:
        operation = tx.operation()
        phase = operation.phase
        row = tx.query_one('SELECT id FROM demands WHERE source = ? ORDER BY created DESC LIMIT 1',
                           self._desk.source)
        mine = holds.find_demand(tx, row['id']) if row else None
        if phase in ON:
            state = self._while_on(tx, mine)
        else:
            state = self._while_off(tx, phase, mine)
        return View(*state, phase=phase, since=operation.started)

    def _while_off(self, tx: Tx, phase: Phase, mine: DemandState | None,
                   ) -> tuple[State, str, float | None, bool]:
        waiting = holds.waiting(tx)
        if waiting:
            elapsed = tx.age(waiting[0].created)
            note = next((state.note for one in waiting if (state := holds.find_demand(tx, one.id)).note), '')
            failed_at = tx.query("SELECT max(failed_at) AS at FROM demands WHERE state = 'waiting'")[0]['at']
            if note and not holds.asked_since(tx, failed_at):     # else it is being tried again right now
                return (State.FAILED, f'{self._host} did not start: {note} hostnap keeps trying.',
                        elapsed, False)
            return State.WAKING, f'{self._host} is starting. This takes a few minutes.', elapsed, False
        if phase is Phase.WAKING:
            return State.WAKING, f'{self._host} is starting. This takes a few minutes.', None, False
        if mine is not None and mine.state == 'expired' and mine.note \
                and tx.age(mine.demand.expires) < _FAILURE_SHOWN_S:
            return State.FAILED, f'{self._host} did not start: {mine.note}', None, True
        if phase is Phase.UNKNOWN:
            return State.UNAVAILABLE, f'It is not known yet whether {self._host} is on.', None, False
        return State.ASLEEP, f'{self._host} is asleep.', None, True

    def _while_on(self, tx: Tx, mine: DemandState | None) -> tuple[State, str, float | None, bool]:
        wish: dict[str, Any] = tx.get(guest_key(self._desk.guest), {}) if self._desk.guest else {}
        if 'failed' in wish:
            return State.FAILED, wish['failed'], None, True
        if 'busy' in wish:
            return State.BUSY, wish['busy'], None, False
        guest = self._guest_status()
        if mine is None or mine.demand.id not in {one.id for one in holds.live_demands(tx)}:
            if guest == 'stopped':
                if why := self._obstacle(tx):
                    return State.BUSY, why, None, True
                return State.ASLEEP, f'{self._host} is on, but this service is switched off.', None, True
            return State.UNAVAILABLE, f'{self._host} is on, but the service does not answer.', None, False
        since = self._answered_at if self._waiting_since is None else self._waiting_since
        elapsed = tx.age(mine.demand.created) if since is None else self._clock.monotonic() - since
        if elapsed > self._wait_s:
            what = 'Its guest is running, but the' if guest == 'running' else 'The'
            # Not over: somebody who came later than the first one still has time left.
            return State.FAILED, f'{what} service does not answer.', elapsed, False
        return State.WAKING, f'{self._host} is on. The service is starting.', elapsed, False

    def _guest_status(self) -> str:
        look = self._look()
        guests = (look.view.guests if look else None) or ()
        return next((guest.status for guest in guests if guest.vmid == self._desk.guest), '')


class _SharedProbe:
    """Runs one probe at a time in a thread of its own. Whoever asks waits for its result, but
    only as long as they like."""

    def __init__(self, probe: Callable[[], bool], clock: Clock, every_s: float) -> None:
        self._probe = probe
        self._clock = clock
        self._every_s = every_s
        self._changed = threading.Condition()
        self._running = False
        self._result = False
        self._round = 0               # results of an earlier round are out of date
        self._done_at: float | None = None

    def ask(self, patience_s: float) -> bool | None:
        """None if there is no result yet, or none that still counts."""
        with self._changed:
            if not self._running and not self._is_recent(self._every_s):
                thread = threading.Thread(target=self._run, args=(self._round,), name='front-probe',
                                          daemon=True)
                try:
                    thread.start()
                except RuntimeError:         # the system has no thread left; the next one asks again
                    return None
                self._running = True         # it cannot finish before this lock is free
            if self._running:
                self._changed.wait_for(lambda: not self._running, patience_s)
            return None if self._running or self._done_at is None else self._result

    def is_recent(self, seconds: float) -> bool:
        with self._changed:
            return self._running or self._is_recent(seconds)

    def forget(self) -> None:
        with self._changed:
            self._result, self._done_at = False, None
            self._round += 1

    def deny(self) -> None:
        """Somebody has just found out without this probe that nothing answers."""
        with self._changed:
            self._result, self._done_at = False, self._clock.monotonic()
            self._round += 1

    def _is_recent(self, seconds: float) -> bool:
        return self._done_at is not None and self._clock.monotonic() - self._done_at < seconds

    def _run(self, started_in: int) -> None:
        result = False
        try:
            result = self._probe()
        except (OSError, ValueError, HostnapError):
            pass     # whatever is wrong with the service, it is not ready
        finally:
            with self._changed:
                self._running = False
                if started_in == self._round:
                    self._result, self._done_at = result, self._clock.monotonic()
                self._changed.notify_all()
