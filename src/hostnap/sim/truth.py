"""Simulated time, and the record of what really happened in it.

Nothing here is visible to the code under test. A test reads the ledger, the runs and the
violations afterwards and compares them with what hostnap believes.
"""
from __future__ import annotations

import heapq
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Actor(StrEnum):
    """Who caused something. Only what the controller caused can break one of its promises."""
    CONTROLLER = 'controller'
    OUTSIDER = 'outsider'   # a person or another program
    MAINS = 'mains'         # the electricity went away or came back
    HOST = 'host'           # Proxmox itself, for example its autostart


@dataclass(frozen=True)
class Entry:
    """One line of the ledger."""
    at: float
    actor: Actor
    what: str               # short and stable: 'host.on', 'guest.shutdown', 'mains.cut'
    subject: str
    detail: dict[str, Any]


@dataclass(frozen=True)
class Violation:
    """A promise of DESIGN section 1 or 11 that was broken."""
    at: float
    rule: str               # short and stable: 'guest_forced', 'run_cut', ...
    text: str


@dataclass
class Run:
    """What is true about one run of a job, whatever anybody reports about it."""
    key: str                # a UPID, 'machine:unit' or, for a unit with a file, 'machine:unit:invocation'
    job: str                # the same for every run of one job: 'vzdump:4001', 'machine:command'
    actor: Actor
    started: float
    place: str              # 'host', 'guest:4001' or 'elsewhere': what must stay on for it
    ended: float | None = None
    left_result: bool = False   # it ended well and what it was for exists, not only an exit status
    parts: list[Run] = field(default_factory=list)      # other runs it only started or waited for

    @property
    def active(self) -> bool:
        return self.ended is None

    @property
    def ok(self) -> bool | None:
        """Was the work really done? None while it runs. A run that waits for others is worth no
        more than they are."""
        return None if self.active else self.left_result and all(part.ok for part in self.parts)


@dataclass(order=True)
class Event:
    at: float
    order: int
    action: Callable[[], None] = field(compare=False)
    cancelled: bool = field(default=False, compare=False)

    def cancel(self) -> None:
        self.cancelled = True


class Truth:
    """A clock that moves only when told to, a queue of future events, and the records."""

    def __init__(self, start: float) -> None:
        self.now = start
        self.ledger: list[Entry] = []
        self.violations: list[Violation] = []
        self.runs: dict[str, Run] = {}
        # Requests the simulator could not understand. Each is a gap in the simulator or a bug
        # in the caller; invariants.check() reports them, so neither can hide.
        self.unsupported: list[str] = []
        # How waiting is done. In process it moves the clock; servers.py sleeps instead.
        self.sleeper: Callable[[float], None] = self.advance
        self._queue: list[Event] = []
        self._order = 0
        self._inside_event = False

    # --- time

    def after(self, delay_s: float, action: Callable[[], None]) -> Event:
        self._order += 1
        event = Event(self.now + max(0.0, delay_s), self._order, action)
        heapq.heappush(self._queue, event)
        return event

    def advance(self, seconds: float) -> None:
        self.advance_to(self.now + seconds)

    def advance_to(self, when: float) -> None:
        if self._inside_event:
            raise RuntimeError('an event may not move the clock; schedule another event instead')
        if not math.isfinite(when):
            raise ValueError(f'the time to go to must be a finite number, not {when}')
        self._look()
        while self._queue and self._queue[0].at <= when:
            event = heapq.heappop(self._queue)
            if event.cancelled:
                continue
            self.now = max(self.now, event.at)
            self._inside_event = True
            try:
                event.action()
            finally:
                self._inside_event = False
            self._look()
        self.now = max(self.now, when)

    def _look(self) -> None:
        """Called before time moves and after every event, for a model that has to know since when
        something has been so."""

    @property
    def inside_event(self) -> bool:
        return self._inside_event

    def wait(self, seconds: float) -> None:
        """Time that a caller of a port spends waiting for the other side. Inside an event
        nobody is waiting any more, so no time passes."""
        if seconds > 0 and not self._inside_event:
            self.sleeper(seconds)

    # --- records

    def note(self, actor: Actor, what: str, subject: str = '', **detail: Any) -> None:
        self.ledger.append(Entry(self.now, actor, what, subject, detail))

    def violate(self, rule: str, text: str) -> None:
        self.violations.append(Violation(self.now, rule, text))

    def not_supported(self, text: str) -> None:
        if text not in self.unsupported:
            self.unsupported.append(text)

    def entries(self, what: str, subject: str | None = None, *,
                actor: Actor | None = None) -> list[Entry]:
        return [entry for entry in self.ledger
                if entry.what == what and subject in (None, entry.subject)
                and actor in (None, entry.actor)]

    def begin_run(self, key: str, job: str, actor: Actor, place: str) -> Run:
        run = Run(key, job, actor, self.now, place)
        self.runs[key] = run
        self.note(actor, 'run.start', job, key=key)
        return run

    def end_run(self, run: Run, left_result: bool) -> None:
        if run.active:
            run.ended, run.left_result = self.now, left_result
            self.note(run.actor, 'run.end', run.job, key=run.key, ok=run.ok)
