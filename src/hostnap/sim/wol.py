"""The network between the controller and the host: ping, TCP probes and magic packets."""
from __future__ import annotations

from ipaddress import ip_address, ip_network

from .faults import Effect
from .truth import Actor
from .world import World

SYNC = b'\xff' * 6


def parse_magic(payload: bytes) -> tuple[str, bytes] | None:
    """The MAC address and the optional password of a magic packet; None for anything else.
    Like a network card, it finds the pattern anywhere in the payload."""
    start = payload.find(SYNC)
    while start >= 0:
        mac = payload[start + 6:start + 12]
        end = start + 6 + 16 * 6
        if len(mac) == 6 and payload[start + 6:end] == mac * 16:
            return ':'.join(f'{byte:02X}' for byte in mac), payload[end:]
        start = payload.find(SYNC, start + 1)
    return None


def receive_magic(world: World, payload: bytes) -> bool:
    """A packet arrived at the host's network card. True if it was meant for it."""
    parsed = parse_magic(payload)
    host = world.host
    if parsed is None or parsed[0].upper() != host.mac.upper():
        return False
    world.wake_packets += 1
    if host.wol_armed and not host.unplugged:
        world.power_on(Actor.CONTROLLER, 'wol')
    return True


class SimNetwork:
    """``ports.Network`` in process."""

    def __init__(self, world: World, *, segment: str = '192.0.2.0/24') -> None:
        self.world = world
        self._segment = ip_network(segment)
        self.sent: list[tuple[bytes, str, int, str]] = []

    def ping(self, address: str, timeout_s: float = 2.0) -> bool | None:
        return self._probe(f'ping {address}', self.world.answers_ping(address), timeout_s, silent=True)

    def port_open(self, address: str, port: int, timeout_s: float = 2.0) -> bool | None:
        # A machine that is up refuses a closed port at once; one that is off says nothing.
        silent = not self.world.answers_ping(address)
        return self._probe(f'tcp {address}:{port}', self.world.accepts_tcp(address, port), timeout_s,
                           silent=silent)

    def _probe(self, name: str, truth: bool, timeout_s: float, *, silent: bool) -> bool | None:
        fault = self.world.faults.take(name)
        if not self.world.probes_work or (fault is not None and fault.effect is Effect.STATUS):
            return None
        if fault is not None or not truth:
            self.world.wait(timeout_s if silent or fault is not None else 0.0)
            return False
        return True

    def send_udp(self, payload: bytes, address: str, port: int, *, interface: str = '') -> None:
        """A sleeping host has no address any more, so only a broadcast reaches its card."""
        self.sent.append((payload, address, port, interface))
        fault = self.world.faults.take(f'udp {address}:{port}')
        broadcasts = (ip_address('255.255.255.255'), self._segment.broadcast_address)
        if fault is None and ip_address(address) in broadcasts:
            receive_magic(self.world, payload)
