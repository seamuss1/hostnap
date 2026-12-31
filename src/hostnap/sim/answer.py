"""The claim interface of a simulated world.

It outlives the hostnap process, as the real interface does: an address a dead process left on it
is still there, and the next start removes it. When an owner comes on, it probes for its address
from the owner's own MAC; while an owner is on, it answers the probes of anyone else. The tests of
days and crashes run the answerer against it, as against the real kernel in the netns tests.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence

from ..answer import frames
from ..answer.manager import AnswerTarget
from ..model import HostnapError
from .world import World


class SimAnswerNet:
    """``ports.AnswerNet`` against one world. ``configure`` tells it which addresses have owners
    to watch; everything else is the interface itself."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.interface = 'claim0'
        self.mac = '00:00:5e:00:53:fe'
        self.management_mac = '00:00:5e:00:53:fd'
        self.table = 2070
        self._on: dict[str, float] = {}           # address -> when the kernel drops it by itself
        self._out: list[bytes] = []               # every frame hostnap sent, for the tests to read
        self._in: deque[bytes] = deque()          # frames waiting for hostnap
        self._targets: list[AnswerTarget] = []
        self._announced: set[str] = set()         # owners that have probed since they came on

    def configure(self, targets: Sequence[AnswerTarget]) -> None:
        self._targets = list(targets)

    # --- the interface -------------------------------------------------------------------------

    def claim_mac(self) -> str:
        return self.mac

    def our_macs(self) -> frozenset[str]:
        return frozenset({self.mac, self.management_mac})

    def selftest(self) -> list[str]:
        return []

    def addresses(self) -> frozenset[str]:
        """What is on the interface now. An address nobody renewed has ended its life: the kernel
        dropped it, whether hostnap runs or not."""
        now = self.world.now
        self._on = {address: until for address, until in self._on.items() if until > now}
        return frozenset(self._on)

    def add_address(self, address: str, valid_lft: int) -> None:
        if address in self.addresses():
            raise HostnapError(f'{address} is already on the claim interface.')
        self._on[address] = self.world.now + valid_lft

    def renew_address(self, address: str, valid_lft: int) -> None:
        # "ip addr change" puts back an address whose life has ended, as the kernel does.
        self._on[address] = self.world.now + valid_lft

    def remove_address(self, address: str) -> None:
        self._on.pop(address, None)         # an address that is already gone is removed

    def remove_all(self) -> None:
        self._on.clear()

    def owner_is_on(self, address: str) -> bool:
        """Is the machine that owns this address running now? Then nobody else may answer for it."""
        return any(target.address == address and self._owner_is_on(target) for target in self._targets)

    def send(self, frame: bytes) -> None:
        self._out.append(frame)
        # While an owner is on, it answers a probe for its address: the claimer must let go.
        arp = frames.parse_arp(frame[14:])
        if arp is not None and arp.kind == frames.PROBE:
            owner = self._owner_of(arp.target_ip)
            if owner is not None:
                self._in.append(frames.ethernet(
                    frames.BROADCAST, owner, frames.ETHERTYPE_ARP,
                    frames.arp_frame(owner, arp.target_ip, arp.sender_mac, frames.ARP_REPLY,
                                     target_mac=arp.sender_mac)))

    def recv(self, timeout_s: float = 1.0) -> bytes | None:
        self._watch_owners()
        return self._in.popleft() if self._in else None

    def close(self) -> None:
        pass

    # --- the owners ------------------------------------------------------------------------------

    def _owner_of(self, address: str) -> str | None:
        for target in self._targets:
            if target.address == address and self._owner_is_on(target):
                return self._owner_mac(target)
        return None

    def _owner_mac(self, target: AnswerTarget) -> str:
        if target.mac:
            return target.mac
        if target.guest is None:
            return self.world.host.mac
        return f'00:00:5e:00:53:{target.guest % 256:02x}'

    def _owner_is_on(self, target: AnswerTarget) -> bool:
        if target.guest is None:
            return self.world.host.kernel_runs
        guest = self.world.guests.get(target.guest or 0)
        return guest is not None and guest.running

    def _watch_owners(self) -> None:
        """An owner that comes on probes for its address, as RFC 5227 says every machine does."""
        for target in self._targets:
            mac = self._owner_mac(target)
            if self._owner_is_on(target):
                if target.address not in self._announced:
                    self._announced.add(target.address)
                    self._in.append(frames.ethernet(
                        frames.BROADCAST, mac, frames.ETHERTYPE_ARP,
                        frames.arp_frame(mac, '0.0.0.0', target.address, frames.ARP_REQUEST)))
            else:
                self._announced.discard(target.address)
