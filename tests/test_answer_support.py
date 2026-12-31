"""What the tests of the answerer share: a claim interface that can be told to fail, a clock that
jumps, and a manager already started. No tests of its own."""
from __future__ import annotations

import time
import uuid
from collections import deque

from hostnap.answer import frames
from hostnap.answer.manager import AnswerTarget, ClaimManager, Verdict
from hostnap.model import HostnapError

NOON = 1_800_000_000.0

CLAIM = '00:00:5e:00:53:fe'       # the card of the claim interface
MANAGEMENT = '00:00:5e:00:53:fd'  # the card of the management interface
OWNER = '00:00:5e:00:53:01'       # the card of the machine whose address is claimed
THIRD = '00:00:5e:00:53:aa'       # another machine on the LAN, with nothing to do with the claim
ADDRESS = '192.0.2.41'
OTHER = '192.0.2.77'
ASKER = '192.0.2.99'
VMID = 101


class FakeClock:
    """The monotonic clock only: the manager never reads the wall time."""

    def __init__(self) -> None:
        self.mono = 1000.0
        self._boot = uuid.uuid4().hex[:32]

    def now(self) -> float:
        return NOON + self.mono

    def monotonic(self) -> float:
        return self.mono

    def boot_id(self) -> str:
        return self._boot

    def synchronised(self) -> bool:
        return True

    def advance(self, seconds: float) -> None:
        self.mono += seconds


class FakeNet:
    """The claim interface of the tests. Every fault a real kernel has is a switch here."""

    def __init__(self) -> None:
        self.on: dict[str, int] = {}          # address -> the valid_lft of its last add
        self.sent: list[bytes] = []
        self.incoming: deque[bytes] = deque()
        self.claim = CLAIM
        self.macs = frozenset({CLAIM, MANAGEMENT})
        self.problems: list[str] = []
        self.adds: list[tuple[str, int]] = []
        self.renews: list[tuple[str, int]] = []
        self.fail_add = False
        self.fail_renew = False
        self.fail_remove = False
        self.fail_send = False

    # --- the interface -------------------------------------------------------------------------

    def claim_mac(self) -> str:
        return self.claim

    def our_macs(self) -> frozenset[str]:
        return self.macs

    def selftest(self) -> list[str]:
        return list(self.problems)

    def addresses(self) -> frozenset[str]:
        return frozenset(self.on)

    def add_address(self, address: str, valid_lft: int) -> None:
        if self.fail_add:
            raise HostnapError('the kernel says no.')
        if address in self.on:
            raise HostnapError(f'{address} is already on the claim interface.')
        self.on[address] = valid_lft
        self.adds.append((address, valid_lft))

    def renew_address(self, address: str, valid_lft: int) -> None:
        if self.fail_renew:
            raise HostnapError('the kernel will not give a new life.')
        if address not in self.on:
            raise HostnapError(f'{address} is not on the claim interface.')
        self.on[address] = valid_lft
        self.renews.append((address, valid_lft))

    def remove_address(self, address: str) -> None:
        if self.fail_remove:
            raise HostnapError('the kernel will not let it go.')
        if address not in self.on:
            raise HostnapError(f'{address} is not on the claim interface.')
        del self.on[address]

    def remove_all(self) -> None:
        self.on.clear()

    # --- the frames ------------------------------------------------------------------------------

    def send(self, frame: bytes) -> None:
        if self.fail_send:
            raise HostnapError('the interface will not send.')
        self.sent.append(frame)

    def recv(self, timeout_s: float = 1.0) -> bytes | None:
        if self.incoming:
            return self.incoming.popleft()
        if timeout_s > 0:
            time.sleep(min(timeout_s, 0.02))     # the capture loop must not spin hot
        return None

    def close(self) -> None:
        pass

    # --- what the tests read ----------------------------------------------------------------------

    def kinds(self) -> list[str | None]:
        """The kind of every ARP message that was sent, in order."""
        found = []
        for frame in self.sent:
            ethernet = frames.parse_ethernet(frame)
            arp = frames.parse_arp(ethernet.payload) if ethernet else None
            found.append(arp.kind if arp else None)
        return found


class Listeners:
    """The fronts behind a claimed address: what was bound and what was closed."""

    def __init__(self, fails: bool = False, fails_unbind: bool = False) -> None:
        self.bound: list[str] = []
        self.unbound: list[str] = []
        self.fails = fails
        self.fails_unbind = fails_unbind

    def bind(self, address: str) -> None:
        if self.fails:
            raise OSError('the port is taken')
        self.bound.append(address)

    def unbind(self, address: str) -> None:
        if self.fails_unbind:
            raise OSError('the front will not let go')
        self.unbound.append(address)


def started(net: FakeNet, clock: FakeClock, *targets, listeners=None) -> ClaimManager:
    """A manager whose self-test passed and that found nothing left by a previous run."""
    manager = ClaimManager(targets, net, clock, listeners)
    manager.start()
    return manager


def say(target: AnswerTarget, ok: bool = True, reason: str = '') -> dict[str, Verdict]:
    """What the engine would say about this target right now. The scope follows the target."""
    return {target.address: Verdict(ok, target.scope, reason)}


def host_target(address: str = ADDRESS) -> AnswerTarget:
    return AnswerTarget(address, mac=OWNER)


def guest_target(address: str = ADDRESS, vmid: int = VMID) -> AnswerTarget:
    return AnswerTarget(address, mac=OWNER, guest=vmid)


def take_it(manager: ClaimManager, clock: FakeClock, target: AnswerTarget) -> None:
    """Three probes a second apart, two seconds of listening, then the take. The address ends up
    on the interface and held."""
    manager.tick(say(target))
    clock.advance(1.0)
    manager.tick(say(target))
    clock.advance(1.0)
    manager.tick(say(target))
    clock.advance(2.0)
    manager.tick(say(target))
