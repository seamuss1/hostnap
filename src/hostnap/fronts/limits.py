"""Every limit of the wake fronts in one place, and the deadline that applies them.

None of these is a setting: they bound what a slow, broken or hostile client can hold, and no
value of them makes a front do something else.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..ports import Clock


@dataclass(frozen=True)
class Limits:
    # What a client may take before anything is decided. Totals, not per read.
    head_s: float = 10.0
    head_bytes: int = 32 * 1024
    first_message_s: float = 5.0
    # A held body must arrive within this time; one that is passed on may not pause for longer.
    body_s: float = 60.0
    held_bytes: int = 64 * 1024 * 1024     # all held bodies of one front together

    # The service behind the front.
    connect_s: float = 5.0
    probe_s: float = 5.0
    probe_every_s: float = 3.0      # one look at a silent service serves everybody who asks
    settle_s: float = 0.3           # a stand-in that accepts and closes does so within this time
    glance_s: float = 0.4           # how long a request waits for such a look before it is answered
    state_s: float = 1.0            # how old the state read from the store may be
    look_s: float = 1.0             # how often a waiting connection looks again
    heartbeat_s: float = 15.0       # how long a waiting stream sits in silence
    burst_s: float = 10.0           # requests that come together make one demand
    proof_s: float = 30.0           # how long an answer of the service shows that it is up

    # Connections that are passed on.
    half_close_s: float = 30.0      # silence after one side has finished
    answer_s: float = 3600.0        # silence before or within an HTTP answer
    quiet_s: float = 12 * 3600.0    # silence on a TCP connection or WebSocket
    unproven_s: float = 60.0        # silence of a TCP client that has not shown what it wants
    poll_s: float = 90.0            # a request that is open for longer is no poll
    parting_s: float = 2.0          # how long a client may take to read a last answer

    # The listeners.
    rebind_s: float = 60.0          # until a listener that could not open its address tries again
    report_s: float = 3600.0        # between two events about ignored requests


class Deadline:
    def __init__(self, clock: Clock, seconds: float) -> None:
        self._clock = clock
        self._end = clock.monotonic() + seconds

    def left(self) -> float:
        return max(0.0, self._end - self._clock.monotonic())
