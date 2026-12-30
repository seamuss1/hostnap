"""Magic packets for machines that are off."""
from __future__ import annotations

import socket
import unittest
from ipaddress import ip_network
from typing import Any

from hostnap.config import WolFront
from hostnap.model import Phase
from tests.test_fronts_support import LOOPBACK, FrontCase, until

GUEST_MAC = '00:00:5e:00:53:43'
HOST_MAC = '00:00:5e:00:53:20'


def packet(mac: str, repeats: int = 16) -> bytes:
    return b'\xff' * 6 + bytes.fromhex(mac.replace(':', '')) * repeats


class MagicPackets(FrontCase):
    def setUp(self) -> None:
        super().setUp()
        self.sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.sender.close)

    def wol(self, **settings: Any) -> WolFront:
        return WolFront(**{'name': 'magic', 'macs': (GUEST_MAC, HOST_MAC), 'ports': (0,), 'allow': LOOPBACK,
                           **settings})

    def send(self, data: bytes, times: int = 1) -> None:
        for _ in range(times):
            self.sender.sendto(data, ('127.0.0.1', self.listener().addresses[0].port))

    def ignored(self, reason: str) -> int:
        return self.fronts.status()[0].ignored.get(reason, 0)

    def test_a_burst_is_one_wake(self) -> None:
        self.front(self.wol(guest=4002))
        self.send(packet(GUEST_MAC), times=16)
        until(self.waiting)
        self.send(b'end')
        until(lambda: self.ignored('malformed'))
        self.assertEqual(self.demands(), [f'a magic packet for {GUEST_MAC} from 127.0.0.1'])
        self.assertEqual(self.nudges, 1)

    def test_other_packets_wake_nothing_and_say_why(self) -> None:
        self.front(self.wol())
        self.send(packet(GUEST_MAC, repeats=15))
        self.send(packet('00:00:5e:00:53:99'))
        until(lambda: self.ignored('malformed') and self.ignored('other_address'))
        self.assertIn('another machine', self.fronts.status()[0].last_ignored)
        self.assertEqual(self.demands(), [])

    def test_a_packet_from_elsewhere_wakes_nothing(self) -> None:
        self.front(self.wol(allow=(ip_network('192.0.2.0/24'),)))
        self.send(packet(GUEST_MAC))
        until(lambda: self.ignored('source'))
        self.assertEqual(self.demands(), [])

    def test_hostnaps_own_packets_do_not_ask_for_more(self) -> None:
        self.set_phase(Phase.WAKING)
        self.front(self.wol())
        self.send(packet(HOST_MAC), times=3)
        until(lambda: self.ignored('own') == 3)
        self.assertEqual(self.demands(), [])
        self.set_phase(Phase.ASLEEP)          # from somebody else this time
        self.send(packet(HOST_MAC))
        until(self.waiting)


if __name__ == '__main__':
    unittest.main()
