"""What the engine and its parts say to each other.

The probes, the GPU claims and the backup window are parts. The engine owns the phase, the idle
clock, the fault ledger, drains, wakes and the drill. A part explains why the host has to stay
on and moves its own work along while it is on. A part that needs the host uses
``holds.demand()``, like everybody else.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .model import Blocker, HostView, Mode, Phase


@dataclass(frozen=True)
class Look:
    """What the engine saw in this tick, the same for every part."""
    view: HostView
    phase: Phase
    now: float                 # wall clock
    mono: float                # monotonic clock, for ages that must survive a clock change
    mode: Mode


class Part(Protocol):
    name: str

    def blockers(self, look: Look) -> list[Blocker]:
        """Every reason of this part to stay on. Called in every tick and every phase, outside any
        transaction. Changes nothing but hostnap's own records, for example that a claim has ended or
        a backup window has opened, and never raises for a failure outside: that is a blocker of
        kind fault."""

    def step(self, look: Look) -> bool:
        """At most one side effect. Called once per tick, only while the host is awake, in any
        mode. True if the part wants the next tick soon."""


class GuestAnswer(Protocol):
    """The gates of the answerer. Every place that starts a guest consults the first before the
    request goes; the engine consults the second before it switches the host on: a guest whose
    address is claimed hands the address back, and the host hands every address back."""

    def before_start(self, vmid: int) -> bool:
        """False: the claimed address is still on the interface, and the start may not go yet."""

    def finish_start(self, vmid: int, confirmed_failed: bool) -> None:
        """The outcome of the start is known. Only a definite failure lifts the hold early."""

    def before_power_on(self) -> bool:
        """False: a claimed address is still on the interface, and the host may not be switched
        on yet."""
