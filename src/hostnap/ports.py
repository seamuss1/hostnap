"""Everything hostnap needs from outside the process, as protocols.

The real ones live in ``system.py``, ``pve.py`` and ``power/``; the simulated ones in
``sim/``. All other modules get them passed in and never reach outside by themselves
(tests/test_architecture.py checks that). None of these calls retries anything that could
have taken effect; the caller decides what a lost answer means.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .model import Power


class Clock(Protocol):
    def now(self) -> float:
        """Wall clock, POSIX seconds."""

    def monotonic(self) -> float:
        """Never goes back within one boot of the controller."""

    def boot_id(self) -> str:
        """Identity of the controller's present boot."""

    def synchronised(self) -> bool:
        """False while the wall clock cannot be trusted for schedules."""


@dataclass(frozen=True)
class Answer:
    status: int               # HTTP status; 595 to 599 are pveproxy's own "next hop failed"
    reason: str
    body: Any                 # decoded JSON, or None when empty or not JSON
    headers: Mapping[str, str]


class Transport(Protocol):
    """One HTTPS server. Checks the certificate before it sends a credential."""

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                headers: Mapping[str, str] | None = None, timeout_s: float = 10.0) -> Answer:
        """Raises ``model.Unavailable`` with ``sent`` set to False (nothing left this machine),
        or True (the other side may have acted), and ``code``: 'pin_mismatch', 'certificate',
        'timeout', 'unreachable' and others. ``params`` go into the query of a GET and into the
        body of anything else: as JSON when ``headers`` say ``Content-Type: application/json``,
        else form-encoded. Redirects are never followed."""


@dataclass(frozen=True)
class Finished:
    code: int | None          # None when it was killed at the time limit
    out: str
    err: str


class Runner(Protocol):
    """Starts processes: ssh, ipmitool, custom checks, notification commands."""

    def run(self, argv: Sequence[str], *, stdin: str = '', env: Mapping[str, str] | None = None,
            timeout_s: float = 20.0) -> Finished:
        """No shell. ``env`` is added to a minimal environment. The whole process group is gone
        when this returns. Raises ``model.Unavailable`` if the program cannot be started."""


class Network(Protocol):
    def ping(self, address: str, timeout_s: float = 2.0) -> bool | None:
        """True for a reply, False for silence, None if the probe itself is broken."""

    def port_open(self, address: str, port: int, timeout_s: float = 2.0) -> bool | None:
        """True if accepted, False for silence or refusal, None if the probe is broken."""

    def send_udp(self, payload: bytes, address: str, port: int, *, interface: str = '') -> None:
        """One datagram, broadcast allowed."""


@dataclass(frozen=True)
class Reading:
    """What one source says about power. ``reason`` is a short code ('login_refused',
    'pin_mismatch', 'timeout', ...), never raw output, never a secret."""
    source: str
    power: Power
    at: float
    reason: str = ''
    watts: float | None = None
    changing: bool = False    # the source says it is on its way up or down


class AnswerNet(Protocol):
    """The claim interface: its addresses, its frames, and what the kernel says about it.

    The real one runs ``ip`` and reads ``/proc`` (``system.LinuxAnswerNet``); a simulated world
    stands in for both. Every method raises ``model.HostnapError`` when it cannot do its work;
    the answerer decides what a failure means."""

    def claim_mac(self) -> str:
        """The MAC of the interface that carries claimed addresses. Raises when there is none."""

    def our_macs(self) -> frozenset[str]:
        """Every MAC this controller owns. Frames from them are our own and are ignored."""

    def selftest(self) -> list[str]:
        """Every reason the kernel would not answer for a claimed address, in plain sentences.
        Empty when the interface is fit. The answerer claims nothing while it is not."""

    def addresses(self) -> frozenset[str]:
        """The IPv4 addresses now on the claim interface, for the reconciliation at a start."""

    def add_address(self, address: str, valid_lft: int) -> None:
        """Put the /32 on the claim interface with a finite life, and its policy rule."""

    def renew_address(self, address: str, valid_lft: int) -> None:
        """Give the address a new finite life."""

    def remove_address(self, address: str) -> None:
        """Take one address and its rule off the claim interface."""

    def remove_all(self) -> None:
        """Take every claimed address and every rule off the claim interface."""

    def send(self, frame: bytes) -> None:
        """One Ethernet frame, out through the claim interface."""

    def recv(self, timeout_s: float = 1.0) -> bytes | None:
        """One Ethernet frame in, or None when none came within the time."""

    def close(self) -> None:
        """Nothing is left open."""


class Notifier(Protocol):
    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        """Best effort. A failure is recorded and never changes a decision."""
