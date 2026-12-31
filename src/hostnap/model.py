"""The words every part of hostnap shares. Plain data: no I/O, no clock, no imports from
the rest of the package.

Times are POSIX seconds (float, UTC). Durations are seconds and end in ``_s``.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

KEEP_AWAKE_TAG = 'keep-awake'     # a running guest with this tag in Proxmox keeps the host on


class Power(StrEnum):
    """Whether the host has power, as far as anybody can tell."""
    ON = 'on'
    OFF = 'off'
    UNKNOWN = 'unknown'


class Phase(StrEnum):
    """Where a host is in its life. Written to the store before the effect it announces."""
    UNKNOWN = 'unknown'            # not observed yet, or the signals contradict each other
    AWAKE = 'awake'
    DRAINING = 'draining'          # guests are being shut down, one after the other
    POWERING_OFF = 'powering_off'  # the shutdown was asked for, or is about to be
    ASLEEP = 'asleep'
    WAKING = 'waking'              # power-on was asked for, or is about to be
    RESTORING = 'restoring'        # a drain was abandoned: its guests are started again


class Kind(StrEnum):
    """Why a host may not sleep. The kind decides whether time can overrule the reason."""
    IN_USE = 'in_use'   # somebody uses it or said they will: never overruled
    UNSAFE = 'unsafe'   # sleeping now could lose data, or it might not wake: never overruled
    JOB = 'job'         # background work runs: delays sleep, does not restart the idle clock
    FAULT = 'fault'     # broken or unreadable, not in use: overruled after the tolerance


class HookMoment(StrEnum):
    """When one of the owner's own hook programs runs. The moment decides what a failure means."""
    BEFORE_DRAIN = 'before-drain'   # before a drain begins; a failure keeps the host awake as a fault
    BEFORE_STOP = 'before-stop'     # before a guest is asked to stop; a failure cancels the drain
    BEFORE_START = 'before-start'   # before a guest is started; a failure refuses the start
    AFTER_WAKE = 'after-wake'       # after the host is awake again; a failure is told of only


class Role(StrEnum):
    """What a guest means for sleep."""
    SERVICE = 'service'      # goes down and comes back with the host; its traffic counts as use
    ON_DEMAND = 'on_demand'  # while it runs, somebody uses the host
    IGNORE = 'ignore'        # goes down with the host and is never looked at


class Mode(StrEnum):
    OBSERVE = 'observe'  # watch, explain and record what would happen; change nothing
    ARMED = 'armed'      # allowed to put the host to sleep; needs a passed drill


@dataclass(frozen=True)
class Blocker:
    """One reason the host stays awake.

    ``key`` is short and stable ('guest-traffic:101'): the fault clock and the event log
    follow it. ``reason`` is one sentence a person understands without the manual.
    """
    kind: Kind
    key: str
    reason: str
    detail: Mapping[str, Any] = field(default_factory=dict)
    until: float | None = None  # when it ends by itself, if known
    fault_tolerance_s: float | None = None  # override the host default for this fault


@dataclass(frozen=True)
class GuestState:
    vmid: int
    type: str                 # 'qemu' or 'lxc'
    name: str
    status: str               # 'running', 'stopped' or what Proxmox says
    onboot: bool | None = None
    netin: int | None = None  # bytes since the guest started
    netout: int | None = None
    uptime_s: int | None = None
    lock: str | None = None   # 'backup', 'migrate', ...
    agent: bool | None = None
    tags: tuple[str, ...] = ()
    paused: bool = False      # a running VM whose processor is stopped; ACPI does not reach it

    @property
    def running(self) -> bool:
        return self.status == 'running'


@dataclass(frozen=True)
class HostView:
    """One look at a host. ``None`` always means "could not be read", never "no"."""
    at: float
    power: Power
    api: bool                                  # did its Proxmox API answer for this node
    booted_at: float | None = None             # from the node's own uptime, a live read
    quorate: bool | None = None                # None as well when the host is not in a cluster
    guests: tuple[GuestState, ...] | None = None
    tasks: tuple[Mapping[str, Any], ...] | None = None  # Proxmox tasks still running
    watts: float | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Demand:
    """Somebody wants the host on. Stored before the wake starts and dropped at ``expires``."""
    id: str
    source: str     # 'cli:<user>', 'api:<token>', 'claim:<id>', or schedule, backup or front with its name
    reason: str
    created: float
    expires: float


@dataclass(frozen=True)
class Lease:
    """Keep the host on until ``expires``. ``expires`` is None only for an operator's pause."""
    id: str
    owner: str
    reason: str
    created: float
    expires: float | None
    kind: str = 'lease'     # 'lease' or 'pause'


@dataclass(frozen=True)
class Claim:
    """One owner has these GPUs until ``expires``. One row is the whole claim."""
    id: str
    gpus: tuple[str, ...]
    owner: str
    reason: str
    priority: int
    created: float
    expires: float
    guest: int | None = None   # the guest that uses the cards, when the claim names one
    state: str = 'queued'  # 'queued', 'preparing', 'granted', 'released', 'expired', 'failed'


class HostnapError(Exception):
    """A failure with a sentence for the person at the keyboard; ``hint`` says what to do."""

    def __init__(self, message: str, hint: str = '') -> None:
        super().__init__(message)
        self.hint = hint


class Refused(HostnapError):
    """The request was understood and turned down (somebody else holds it, it is unsafe)."""


class Unavailable(HostnapError):
    """The other side did not answer, or not usably. Says nothing about its state.

    ``sent`` is False only when the request certainly had no effect: it never left this machine, or
    whoever got it could not pass it on. ``code`` is a short word for programs where the cause is
    known: 'timeout', 'unreachable', 'pin_mismatch'.
    """

    def __init__(self, message: str, hint: str = '', *, sent: bool = True, code: str = '') -> None:
        super().__init__(message, hint)
        self.sent = sent
        self.code = code


class BadConfig(HostnapError):
    """The configuration cannot be used. The message names the setting."""
