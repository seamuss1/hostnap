"""The Wake-on-LAN front: hears magic packets for machines that cannot hear them.

A guest that is off has no network card, so a packet for it goes nowhere. The controller listens
in its place. Magic packets are not authenticated, so they count as a program's request, unless the
owner sets ``deliberate`` for the front.
"""
from __future__ import annotations

import socket

from ..config import WolFront
from ..model import HostnapError, Phase, Refused
from ..ports import Clock
from ..store import Store
from .classify import magic_mac
from .limits import Limits
from .listener import Listener
from .service import Desk


class WolListener(Listener):
    kind = 'wol'

    def __init__(self, front: WolFront, desk: Desk, store: Store, clock: Clock, limits: Limits, *,
                 host_mac: str = '') -> None:
        """``host_mac`` is the address that hostnap itself wakes the host by, if it does."""
        super().__init__(front, store, clock, limits)
        self._desk = desk
        self._macs = frozenset(front.macs)
        self._ports = front.ports
        self._host_mac = host_mac

    def _bind(self) -> list[socket.socket]:
        """On every address of the controller: a broadcast does not arrive at a single one."""
        sockets: list[socket.socket] = []
        try:
            for port in self._ports:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sockets.append(sock)
                sock.setblocking(False)
                sock.bind(('', port))
        except OSError:
            for sock in sockets:
                sock.close()
            raise
        return sockets

    def _wanted_addresses(self) -> tuple[str, ...]:
        return tuple(f'UDP port {port}' for port in self._ports)

    def _take(self, sock: socket.socket) -> None:
        packet, (peer, _) = sock.recvfrom(2048)
        reason, mac = self._judge(packet, peer)
        if reason:
            self._ignore(reason, peer, about=mac or '')

    def _judge(self, packet: bytes, peer: str) -> tuple[str, str | None]:
        """Why the packet was not acted on, and the address it is for when that is known."""
        if not self._allows(peer):
            return 'source', None
        mac = magic_mac(packet)
        if mac is None:
            return 'malformed', None
        if mac not in self._macs:
            return 'other_address', mac
        try:
            if mac == self._host_mac and self._is_waking():
                return 'own', mac       # our own broadcasts come back to us and must not ask for more
            self._desk.ask(f'a magic packet for {mac} from {peer}')
        except Refused:
            return 'refused', mac
        except HostnapError:
            return 'store', mac
        return '', None

    def _is_waking(self) -> bool:
        with self._store.read() as tx:
            return tx.operation().phase is Phase.WAKING
