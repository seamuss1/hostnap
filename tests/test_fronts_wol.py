"""Magic packets for machines that are off."""
from __future__ import annotations

import socket
import unittest
from ipaddress import ip_network
from typing import Any

from hostnap import holds
from hostnap.config import WolFront
from hostnap.fronts.listener import REASONS
from hostnap.model import GuestState, Phase
from tests.test_fronts_support import LOOPBACK, FrontCase, until

GUEST_MAC = '00:00:5e:00:53:43'
HOST_MAC = '00:00:5e:00:53:20'


def packet(mac: str, repeats: int = 16) -> bytes:
    return b'\xff' * 6 + bytes.fromhex(mac.replace(':', '')) * repeats


def guest(vmid: int, status: str = 'stopped') -> GuestState:
    return GuestState(vmid, 'qemu', f'guest-{vmid}', status)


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

    def test_a_broadcast_is_heard(self) -> None:
        """Most programs that wake a machine send to the broadcast address."""
        self.front(self.wol())
        self.sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sender.sendto(packet(GUEST_MAC), ('127.255.255.255', self.listener().addresses[0].port))
        until(self.waiting)

    def knock(self, phase: Phase) -> None:
        """A packet for the guest, which wakes nothing in this phase, and the next tick."""
        self.set_phase(phase)
        self.front(self.wol(guest=4002))
        self.send(packet(GUEST_MAC))
        until(self.waiting)
        with self.store.read() as tx:
            self.assertEqual(tx.query('SELECT sum(wakes) FROM demands')[0][0], 0)
        self.tick([guest(4002)])

    def test_a_packet_starts_the_guest_of_a_host_that_is_on(self) -> None:
        self.knock(Phase.AWAKE)
        self.assertEqual(self.starter.started, [4002])

    def test_a_packet_while_the_host_wakes_joins_that_wake(self) -> None:
        self.knock(Phase.WAKING)
        self.assertEqual(self.starter.started, [])

    def test_other_packets_wake_nothing_and_say_why(self) -> None:
        self.front(self.wol())
        self.send(packet(GUEST_MAC, repeats=15))
        self.send(packet('00:00:5e:00:53:99'))
        until(lambda: self.ignored('malformed') and self.ignored('other_address'))
        self.assertEqual(self.fronts.status()[0].last_ignored,
                         f'127.0.0.1 (for 00:00:5e:00:53:99): {REASONS["other_address"]}')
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
        self.assertEqual(self.fronts.status()[0].last_ignored,
                         f'127.0.0.1 (for {HOST_MAC}): {REASONS["own"]}')
        self.assertEqual(self.demands(), [])
        self.set_phase(Phase.ASLEEP)          # from somebody else this time
        self.send(packet(HOST_MAC))
        until(self.waiting)

    def test_a_held_back_packet_names_its_sender_and_the_machine_it_is_for(self) -> None:
        self.front(self.wol())
        with self.store.tx() as tx:
            state = holds.demand(tx, 'schedule', 'a schedule is due', explicit=False)
            holds.withdraw(tx, state.demand.id)
        self.send(packet(GUEST_MAC))
        until(lambda: self.ignored('refused'))
        self.assertEqual(self.fronts.status()[0].last_ignored,
                         f'127.0.0.1 (for {GUEST_MAC}): {REASONS["refused"]}')
        self.assertEqual(self.demands(), ['a schedule is due'])

    def held_back(self) -> None:
        """An automatic wake a moment ago, and the host asleep again with nobody having used it: the
        cooldown and the quiet time both say no to the next automatic wake."""
        with self.store.tx() as tx:
            state = holds.demand(tx, 'schedule', 'a schedule is due', explicit=False)
            holds.withdraw(tx, state.demand.id)

    def test_a_deliberate_front_is_not_held_back(self) -> None:
        """The wake button of a game client: a person pressed it, and waits in front of a screen."""
        self.front(self.wol(guest=4002, deliberate=True))
        self.held_back()
        self.send(packet(GUEST_MAC))
        until(self.waiting)
        self.assertEqual(self.ignored('refused'), 0)
        with self.store.read() as tx:
            row = tx.query_one('SELECT automatic FROM demands WHERE source = ?', 'front:magic')
        self.assertFalse(row['automatic'])      # it does not use up the daily limit either

    def test_a_deliberate_front_still_takes_a_burst_as_one_wake(self) -> None:
        self.front(self.wol(guest=4002, deliberate=True))
        self.send(packet(GUEST_MAC), times=16)
        until(self.waiting)
        self.send(b'end')
        until(lambda: self.ignored('malformed'))
        self.assertEqual(self.nudges, 1)

    def test_a_deliberate_front_still_keeps_strangers_out(self) -> None:
        self.front(self.wol(deliberate=True, allow=(ip_network('192.0.2.0/24'),)))
        self.send(packet(GUEST_MAC))
        until(lambda: self.ignored('source'))
        self.assertEqual(self.demands(), [])

    def test_a_wol_front_claims_a_card_for_its_guest(self) -> None:
        self.front(self.wol(guest=4002, claim_s=600.0))
        self.send(packet(GUEST_MAC))
        until(self.waiting)
        self.wake()
        self.tick([guest(4002), guest(4003, 'running')])
        with self.store.read() as tx:
            row = tx.query_one('SELECT owner, guest, state FROM claims')
        self.assertEqual((row['owner'], row['guest'], row['state']),
                         ('front:magic', 4002, 'preparing'))
        self.assertEqual(self.starter.started, [])       # the claim starts the guest, not the front


if __name__ == '__main__':
    unittest.main()
