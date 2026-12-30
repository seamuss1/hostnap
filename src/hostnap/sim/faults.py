"""Things that go wrong between hostnap and the rest of the world, and the one place where every
simulated interface applies them.

The two that matter most look the same to the caller: a request that never arrived, and one that
was carried out but whose answer was lost.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

from ..model import Unavailable
from ..ports import Answer

if TYPE_CHECKING:
    from .truth import Truth

PATIENCE_S = 10.0           # an answer slower than this is taken for none


class Effect(StrEnum):
    LOSE_REPLY = 'lose_reply'   # carried out, but the answer never comes
    DROP = 'drop'               # sent, never arrived; the caller cannot tell it from the above
    REFUSE = 'refuse'           # no connection: certainly not sent
    SLOW = 'slow'               # carried out and answered after ``seconds``
    STATUS = 'status'           # answered with an HTTP ``status`` instead of being carried out
    GARBAGE = 'garbage'         # answered with something that is not JSON, not carried out


@dataclass
class Fault:
    """``match`` is a pattern over names such as 'pve POST /nodes/titan/status', 'ipmi chassis
    power status', 'ssh nas *', 'redfish GET *', 'plug *', 'ping 192.0.2.20', 'udp *'."""
    match: str
    effect: Effect
    times: int | None = 1       # None: until removed
    seconds: float = 0.0
    status: int = 500

    @property
    def silences(self) -> bool:
        """Does it leave the caller without a usable answer?"""
        return self.effect is not Effect.SLOW or self.seconds >= PATIENCE_S


class Faults:
    def __init__(self) -> None:
        self._active: list[Fault] = []

    def add(self, match: str, effect: Effect | str, *, times: int | None = 1, seconds: float = 0.0,
            status: int = 500) -> Fault:
        fault = Fault(match, Effect(effect), times, seconds, status)
        self._active.append(fault)
        return fault

    def remove(self, fault: Fault) -> None:
        if fault in self._active:
            self._active.remove(fault)

    def clear(self) -> None:
        self._active.clear()

    @property
    def active(self) -> bool:
        return bool(self._active)

    def silence(self, name: str) -> bool:
        """Would this question go without a usable answer now? Uses up nothing."""
        return any(fault.silences and fnmatchcase(name, fault.match) for fault in self._active)

    def take(self, name: str) -> Fault | None:
        """The first fault that applies to this request, counted as used."""
        for fault in self._active:
            if fnmatchcase(name, fault.match):
                if fault.times is not None:
                    fault.times -= 1
                    if fault.times <= 0:
                        self._active.remove(fault)
                return fault
        return None


@dataclass(frozen=True)
class Reply:
    """An answer and the time the other side takes to give it."""
    answer: Answer
    delay_s: float = 0.0


def exchange(truth: Truth, faults: Faults, name: str, timeout_s: float, reachable: bool,
             handle: Callable[[], Reply]) -> Answer:
    """One request over HTTP(S), as the client sees it. A server calls this with an infinite
    ``timeout_s``: it does not know how patient its client is, and closes the connection."""
    patience_s = timeout_s if math.isfinite(timeout_s) else 0.0
    fault = faults.take(name)
    effect = fault.effect if fault else None
    if effect is Effect.REFUSE or not reachable:
        truth.wait(min(3.0, patience_s))
        raise Unavailable(f'No connection for {name}.', sent=False, code='unreachable')
    if effect is Effect.DROP:
        truth.wait(patience_s)
        raise Unavailable(f'No answer to {name}.', sent=True, code='timeout')
    if fault is not None and effect in (Effect.STATUS, Effect.GARBAGE):
        status = fault.status if effect is Effect.STATUS else 200
        return Answer(status, 'simulated failure', None, {})
    reply = handle()
    delay_s = reply.delay_s + (fault.seconds if fault is not None and effect is Effect.SLOW else 0.0)
    if effect is Effect.LOSE_REPLY or delay_s >= timeout_s:
        truth.wait(patience_s)
        raise Unavailable(f'No answer to {name}.', sent=True, code='timeout')
    truth.wait(delay_s)
    return reply.answer
