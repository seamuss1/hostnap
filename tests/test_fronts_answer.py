"""The fronts on a claimed address: while hostnap answers for the address of a sleeping machine,
the fronts that target the address listen on it, where the service was."""
from __future__ import annotations

import socket
import time
from unittest import mock

from hostnap.config import HostPort
from hostnap.fronts.listener import RelayListener
from hostnap.model import HostnapError
from tests.test_fronts_support import FakeService, FrontCase, read_all, until

CLAIMED = '127.0.0.2'       # every address of 127.0.0.0/8 is this machine's: no interface is changed


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((CLAIMED, 0))
        return int(sock.getsockname()[1])


class OnAClaimedAddress(FrontCase):
    def setUp(self) -> None:
        super().setUp()
        self.target = HostPort(CLAIMED, free_port())

    def sleeping(self, **settings: object) -> None:
        """A tcp front on the controller address for a service on the claimed address."""
        self.front(self.tcp(self.service(), target=self.target, wake_on='connect', **settings))

    def there(self) -> RelayListener:
        (listener,) = self.fronts.claim_listeners()
        assert isinstance(listener, RelayListener)
        return listener

    def visit(self, target: HostPort | None = None) -> socket.socket:
        target = target or self.target
        sock = socket.create_connection((target.host, target.port), 5, ('127.0.0.1', 0))
        self.addCleanup(sock.close)
        return sock

    def refused(self, target: HostPort) -> bool:
        try:
            socket.create_connection((target.host, target.port), 2).close()
        except ConnectionRefusedError:
            return True
        return False

    def test_the_front_listens_on_the_address_at_the_port_of_the_service(self) -> None:
        self.sleeping()
        self.assertTrue(self.refused(self.target))
        self.fronts.bind_address(CLAIMED)
        self.assertEqual(list(self.there().addresses), [self.target])
        self.assertEqual(self.there().name, f'desktop-{CLAIMED}')
        self.visit()
        until(lambda: self.there().status().waiting == 1)
        self.assertEqual(len(self.demands()), 1, 'the visitor on the claimed address wakes the host')

    def test_one_demand_serves_the_controller_address_and_the_claimed_one(self) -> None:
        self.sleeping()
        self.fronts.bind_address(CLAIMED)
        self.visit()
        self.connect()
        until(lambda: self.there().status().waiting == 1 and self.relay().status().waiting == 1)
        self.assertEqual(len(self.demands()), 1)
        self.assertEqual([one.name for one in self.fronts.status()], ['desktop', f'desktop-{CLAIMED}'])

    def test_giving_the_address_back_cuts_the_visitors_and_ends_the_listening(self) -> None:
        self.sleeping()
        self.fronts.bind_address(CLAIMED)
        held = self.visit()
        until(lambda: self.there().status().waiting == 1)
        self.fronts.unbind_address(CLAIMED)
        self.assertEqual(read_all(held), b'', 'the connection is closed')
        self.assertEqual(self.fronts.claim_listeners(), ())
        self.assertTrue(self.refused(self.target))
        self.assertEqual(len(self.fronts.status()), 1)

    def test_only_the_fronts_of_the_address_listen_there(self) -> None:
        other = self.service()
        self.front(self.tcp(self.service(), target=self.target, wake_on='connect'),
                   self.tcp(other, name='render', wake_on='connect'))
        self.fronts.bind_address(CLAIMED)
        self.assertEqual([one.name for one in self.fronts.claim_listeners()], [f'desktop-{CLAIMED}'])
        self.fronts.bind_address('127.0.0.3')
        self.assertEqual(len(self.fronts.claim_listeners()), 1, 'no front targets that address')

    def test_binding_twice_leaves_one_listener(self) -> None:
        self.sleeping()
        self.fronts.bind_address(CLAIMED)
        self.fronts.bind_address(CLAIMED)
        self.assertEqual(len(self.fronts.claim_listeners()), 1)
        self.assertFalse(self.there().problem)

    def test_a_front_that_cannot_listen_there_leaves_nothing_open(self) -> None:
        second = HostPort(CLAIMED, free_port())
        self.front(self.tcp(self.service(), target=self.target, wake_on='connect'),
                   self.tcp(self.service(), name='render', target=second, wake_on='connect'))
        taken = socket.socket()
        self.addCleanup(taken.close)
        taken.bind((second.host, second.port))
        taken.listen(1)
        with self.assertLogs(level='WARNING'), self.assertRaises(HostnapError) as raised:
            self.fronts.bind_address(CLAIMED)
        self.assertIn('"render" cannot listen on the claimed address', str(raised.exception))
        self.assertEqual(self.fronts.claim_listeners(), ())
        self.assertTrue(self.refused(self.target), 'the first front let go of its port')

    def test_a_stop_closes_the_listeners_on_claimed_addresses(self) -> None:
        self.sleeping()
        self.fronts.bind_address(CLAIMED)
        self.fronts.stop()
        self.assertEqual(self.fronts.claim_listeners(), ())
        self.assertTrue(self.refused(self.target))

    def test_a_front_never_takes_its_own_listener_for_the_service(self) -> None:
        """The host is on and the guest behind the address is not. A connection to the target would
        reach hostnap's own listener on the claimed address, which accepts: the front would hand
        its visitors to itself, round and round."""
        self.sleeping()
        self.wake()
        self.fronts.bind_address(CLAIMED)
        with mock.patch.object(self.there(), 'serve', wraps=self.there().serve) as served:
            self.connect()
            until(lambda: self.relay().status().waiting == 1)
            for _ in range(20):
                self.tick()
                time.sleep(0.02)
            self.assertEqual(served.call_count, 0, 'nothing of hostnap connected to the claimed address')
            self.assertEqual(self.relay().status().waiting, 1, 'the visitor is still waiting')

    def test_a_front_behind_another_address_goes_on_reaching_its_service(self) -> None:
        service = FakeService(lambda sock, _: sock.sendall(b'the service\n'))
        self.addCleanup(service.down)
        self.front(self.tcp(service, wake_on='connect'),
                   self.tcp(self.service(), name='render', target=self.target, wake_on='connect'))
        self.wake()
        self.fronts.bind_address(CLAIMED)
        service.up()
        sock = self.connect()
        self.tick()
        self.assertEqual(read_all(sock), b'the service\n')
