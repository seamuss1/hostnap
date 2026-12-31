"""The controller's side of the simulation: its clocks and all its ports in one bundle."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..ports import AnswerNet, Clock, Network, Notifier, Runner, Transport
from .answer import SimAnswerNet
from .ipmi import SimRunner
from .plug import PlugApi, PlugTransport
from .pve import PveApi, PveTransport, Token
from .redfish import RedfishApi, RedfishTransport
from .wol import SimNetwork
from .world import World


class SimClock:
    """``ports.Clock``. The controller's idea of the time may be wrong; the world's is not."""

    def __init__(self, world: World) -> None:
        self._world = world
        self._booted = world.now - 3600.0
        self._boots = 1
        self.in_sync = True

    def now(self) -> float:
        return self._world.now + self._world.clock_error

    def monotonic(self) -> float:
        return self._world.now - self._booted

    def boot_id(self) -> str:
        return hashlib.sha256(f'controller boot {self._boots}'.encode()).hexdigest()[:32]

    def synchronised(self) -> bool:
        return self.in_sync

    def jump(self, seconds: float) -> None:
        """The wall clock is set to another time; the monotonic clock does not notice."""
        self._world.clock_error += seconds

    def reboot(self) -> None:
        self._boots += 1
        self._booted = self._world.now


@dataclass
class SimNotifier:
    """``ports.Notifier``: keeps what would have reached a person."""
    sent: list[tuple[str, str, Mapping[str, Any]]] = field(default_factory=list)

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        self.sent.append((subject, text, event))


@dataclass
class SimPorts:
    """Everything a hostnap process needs from outside, wired to one world. The fields are typed
    as the protocols, because ``crash.Lifeline.guard`` puts its own objects around them."""
    clock: Clock
    pve: Transport
    redfish: Transport
    plug: Transport
    runner: Runner
    network: Network
    notifier: Notifier
    answer: AnswerNet | None = None


@dataclass
class Simulation:
    """A world and its interfaces. They outlive the hostnap process, as in reality."""
    world: World
    clock: SimClock
    pve: PveApi
    redfish: RedfishApi
    plug: PlugApi
    runner: SimRunner
    network: SimNetwork
    notifier: SimNotifier
    answer: SimAnswerNet

    def ports(self) -> SimPorts:
        return SimPorts(self.clock, PveTransport(self.pve), RedfishTransport(self.redfish),
                        PlugTransport(self.plug), self.runner, self.network, self.notifier,
                        answer=self.answer)


def simulate(world: World, *, member: str | None = None, tokens: list[Token] | None = None,
             release: str = '9.1') -> Simulation:
    """Connect a controller to a world. It asks ``member``: by default the first peer, or the
    host itself when that stands alone."""
    asked = member or (world.peers[0].name if world.peers else world.host.name)
    return Simulation(world, SimClock(world), PveApi(world, asked, tokens=tokens, release=release),
                      RedfishApi(world), PlugApi(world), SimRunner(world), SimNetwork(world),
                      SimNotifier(), SimAnswerNet(world))
