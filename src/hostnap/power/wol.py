"""Wake-on-LAN: a broadcast nobody answers.

Accepted means only that the packet left the controller. How often to repeat it is decided by
whoever waits for the host.
"""
from __future__ import annotations

import ipaddress
from collections.abc import Sequence

from ..model import BadConfig
from ..ports import Clock, Network
from .common import Driver, fingerprint, parse_mac


def magic_packet(mac: str) -> bytes:
    """Six times FF, then the card's address sixteen times: 102 bytes."""
    return b'\xff' * 6 + parse_mac(mac) * 16


class WakeOnLan(Driver):
    name = 'wol'
    label = 'Wake-on-LAN'
    can_turn_on = True

    def __init__(self, *, network: Network, clock: Clock, mac: str, broadcast: str = '255.255.255.255',
                 ports: Sequence[int] = (9,), interface: str = '') -> None:
        """``broadcast`` is best the host's own subnet broadcast address: the general one leaves
        only through the default route. Never the host's address: while it is off nobody answers
        for it, and the packet would go nowhere."""
        self._packet = magic_packet(mac)
        super().__init__(clock, fingerprint('wol', parse_mac(mac).hex(), broadcast, *ports, interface))
        try:
            ipaddress.IPv4Address(broadcast)
        except ValueError:
            raise BadConfig(f'"{broadcast}" is not a broadcast address.',
                            'For a host at 192.0.2.10/24 it is 192.0.2.255.') from None
        if not ports:
            raise BadConfig('Wake-on-LAN needs a UDP port to send to.', 'The common port is 9.')
        self._network = network
        self._broadcast = broadcast
        self._ports = tuple(ports)
        self._interface = interface

    def turn_on(self) -> None:
        for port in self._ports:
            self._network.send_udp(self._packet, self._broadcast, port, interface=self._interface)
