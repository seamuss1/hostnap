"""The TCP front over loopback: it holds a connection until the service is up, passes on every
byte in order, and always gives the place back."""
from __future__ import annotations

import select
import socket
import ssl
import threading
import unittest
from contextlib import suppress
from dataclasses import replace
from ipaddress import ip_network
from pathlib import Path
from unittest import mock

from hostnap import holds
from hostnap.fronts import Fronts
from hostnap.fronts.limits import Limits
from hostnap.fronts.relay import connect, tcp_is_ready
from hostnap.fronts.service import State
from hostnap.model import Phase, Refused
from hostnap.store import StoreBusy
from tests.test_fronts_message import rdp_request
from tests.test_fronts_support import QUICK, FakeService, FrontCase, JumpClock, read_all, until


def echo(sock: socket.socket, service: FakeService) -> None:
    """Sends back what comes, and a last word when the client has finished."""
    data = b''
    while more := sock.recv(65536):
        data += more
        sock.sendall(more)
    if data:
        service.received.append(data)
        sock.sendall(b'.bye')


class AcceptQueue(FrontCase):
    def test_a_burst_connects_before_the_front_accepts_any_of_it(self) -> None:
        front = self.tcp(self.service())
        fronts = Fronts([front], self.host, self.store, self.clock, self.starter, self._nudge,
                        limits=self.limits)
        self.addCleanup(fronts.stop)
        [listener] = fronts.listeners
        # Bind the real socket and leave the accepting thread off until the burst is queued.
        [server] = listener._bind()
        self.addCleanup(server.close)
        peers = set()
        for _ in range(64):
            try:
                client = socket.create_connection(server.getsockname(), timeout=2)
            except OSError as error:
                self.fail(f'Only {len(peers)} of 64 connections queued: {error}')
            self.addCleanup(client.close)
            peers.add(client.getsockname())

        server.settimeout(2)
        accepted = set()
        for _ in range(64):
            client, address = server.accept()
            client.close()
            accepted.add(address)
        self.assertEqual(accepted, peers)


class WhileTheHostSleeps(FrontCase):
    def test_a_connection_is_held_and_then_passed_on_from_its_first_byte(self) -> None:
        service = self.service(echo)
        self.front(self.tcp(service))
        sock = self.connect()
        sock.sendall(b'first ')
        until(self.waiting)
        self.assertEqual(self.demands(), ['a connection from 127.0.0.1'])
        sock.sendall(b'second ')               # while it waits
        self.wake()
        self.assertFalse(select.select([sock], [], [], 0.05)[0])
        service.up()
        self.assertEqual(sock.recv(6, socket.MSG_WAITALL), b'first ')
        sock.sendall(b'third')
        sock.shutdown(socket.SHUT_WR)
        self.assertEqual(read_all(sock), b'second third.bye')
        self.assertEqual(service.received, [b'first second third'])
        self.assert_nobody_left()

    def test_a_silent_scanner_wakes_nothing(self) -> None:
        self.front(self.tcp(self.service()))
        self.assertEqual(read_all(self.connect()), b'')
        self.assertEqual((self.demands(), self.fronts.status()[0].ignored), ([], {'silent': 1}))

    def test_only_the_right_first_message_wakes(self) -> None:
        self.front(self.tcp(self.service(), wake_on='rdp'))
        sock = self.connect()
        sock.sendall(b'GET / HTTP/1.1\r\n\r\n')
        with suppress(ConnectionResetError):
            read_all(sock)
        self.assertEqual(self.demands(), [])
        self.connect().sendall(rdp_request(b'Cookie: mstshash=ada\r\n'))
        until(self.waiting)

    def test_a_first_message_that_trickles_in_is_measured_as_a_whole(self) -> None:
        self.front(self.tcp(self.service(), wake_on='rdp'))
        sock = self.connect()
        with suppress(OSError):
            for byte in rdp_request():
                sock.sendall(bytes([byte]))
                if select.select([sock], [], [], 0.03)[0]:
                    break
        self.assert_nobody_left()
        self.assertEqual((self.demands(), self.fronts.status()[0].ignored), ([], {'silent': 1}))

    def test_somebody_who_waits_uses_the_host(self) -> None:
        self.front(self.tcp(self.service()))
        self.connect().sendall(b'x')
        until(lambda: self.fronts.status()[0].waiting)
        for _ in range(2):
            self.assertEqual([blocker.detail['open'] for blocker in self.tick()], [1])

    def test_everybody_may_wait_for_the_whole_time(self) -> None:
        service = self.service(echo)
        self.front(self.tcp(service, wait_s=600.0))
        first = self.connect()
        first.sendall(b'x')
        until(lambda: self.fronts.status()[0].waiting == 1)
        self.wake()
        self.clock.jump(590)
        second = self.connect()
        second.sendall(b'y')
        until(lambda: self.fronts.status()[0].waiting == 2)
        self.clock.jump(20)
        with self.assertRaises(ConnectionResetError):
            read_all(first)
        self.clock.jump(300)
        service.up()
        self.assertEqual(second.recv(1), b'y')

    def test_with_connect_the_connection_itself_is_enough(self) -> None:
        self.front(self.tcp(self.service(), wake_on='connect'))
        self.connect()
        until(self.waiting)

    def test_strangers_are_neither_served_nor_heard(self) -> None:
        service = self.service(up=True)
        self.front(self.tcp(service, allow=(ip_network('127.0.0.1'),)))
        sock = self.connect('127.0.0.9')
        with suppress(OSError):
            sock.sendall(b'hello')
        with suppress(ConnectionResetError):
            self.assertEqual(read_all(sock), b'')
        self.assertEqual((self.demands(), service.accepted), ([], 0))
        status = self.fronts.status()[0]
        self.assertEqual(status.ignored, {'source': 1})
        self.assertIn('127.0.0.9', status.last_ignored)

    def test_a_client_that_leaves_is_not_connected_later(self) -> None:
        service = self.service(echo)
        self.front(self.tcp(service, wake_on='connect'))
        sock = self.connect()
        until(self.waiting)
        sock.close()
        self.assert_nobody_left()
        self.wake()
        service.up()
        self.assertEqual(service.accepted, 0)

    def test_waiting_ends_when_its_time_is_over_or_the_demand_is_gone(self) -> None:
        self.front(self.tcp(self.service(), wait_s=60.0))
        sock = self.connect()
        sock.sendall(b'x')
        until(lambda: self.fronts.status()[0].waiting)
        self.clock.jump(61)
        with self.assertRaises(ConnectionResetError):
            read_all(sock)
        self.assert_nobody_left()

    def test_a_refused_wake_ends_the_connection(self) -> None:
        self.front(self.tcp(self.service()))
        with self.store.tx() as tx:
            tx.execute("INSERT INTO demands (id, source, reason, created, expires, wakes, state) "
                       "VALUES ('d', 'x', 'x', ?, ?, 1, 'withdrawn')", tx.now, tx.now)
        sock = self.connect()
        sock.sendall(b'x')
        with suppress(ConnectionResetError):
            read_all(sock)
        self.assert_nobody_left()
        self.assertEqual((self.fronts.status()[0].ignored, self.waiting()), ({'refused': 1}, 0))

    def test_stopping_ends_every_connection(self) -> None:
        fronts = self.front(self.tcp(self.service(), wake_on='connect'))
        sock = self.connect()
        until(lambda: fronts.status()[0].waiting)
        listener = self.relay()
        fronts.stop()
        self.assertEqual(listener.visits(), ())
        with suppress(ConnectionResetError):
            self.assertEqual(read_all(sock), b'')


class WhileTheServiceIsUp(FrontCase):
    phase = Phase.AWAKE

    def test_large_amounts_pass_both_ways_at_once(self) -> None:
        self.limits = replace(QUICK, half_close_s=5.0)
        self.front(self.tcp(self.service(echo, up=True)))
        sock = self.connect()
        data = bytes(range(256)) * 8192

        def send() -> None:
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=send)
        thread.start()
        self.assertEqual(read_all(sock), data + b'.bye')
        thread.join()

    def test_a_service_that_speaks_first(self) -> None:
        def greet(sock: socket.socket, service: FakeService) -> None:
            sock.sendall(b'SSH-2.0-x\r\n')
            sock.recv(1)

        self.front(self.tcp(self.service(greet, up=True)))
        self.assertEqual(self.connect().recv(100), b'SSH-2.0-x\r\n')
        self.assertEqual(self.demands(), [])

    def test_an_open_connection_is_use_once_the_client_has_spoken(self) -> None:
        self.front(self.tcp(self.service(echo, up=True)))
        sock = self.connect()
        until(self.relay().visits)
        self.assertEqual(self.tick(), [])                     # it may be a scanner
        sock.sendall(b'x')
        self.assertEqual(sock.recv(1), b'x')
        (blocker,) = self.tick()
        self.assertEqual((blocker.kind, blocker.key), ('in_use', 'front:desktop'))
        self.clock.jump(QUICK.proof_s + 1)
        sock.sendall(b'x')
        self.assertEqual(sock.recv(1), b'x')
        self.assertIs(self.fronts.status()[0].state, State.READY)      # it has just answered
        self.set_phase(Phase.POWERING_OFF)
        for _ in range(2):                                             # and does so to the last
            self.assertIs(self.fronts.status()[0].state, State.ASLEEP)
            sock.sendall(b'x')
            self.assertEqual(sock.recv(1), b'x')
        self.set_phase(Phase.AWAKE)
        self.assertIn('from 127.0.0.1', blocker.reason)
        sock.close()
        self.assert_nobody_left()
        self.tick()
        self.assertEqual(self.tick(), [])

    def test_what_would_not_wake_the_host_is_no_use_while_it_is_on(self) -> None:
        def desktop(sock: socket.socket, service: FakeService) -> None:
            data = sock.recv(100)
            if data == rdp_request():                   # the front asks whether it is ready
                sock.sendall(bytes.fromhex('030000130ed000001234000200080002000000'))
            while data:
                sock.sendall(data)
                data = sock.recv(100)

        self.front(self.tcp(self.service(desktop, up=True), wake_on='rdp'))
        scanner = self.connect()
        scanner.sendall(b'GET / HTTP/1.1')
        self.assertEqual(scanner.recv(14, socket.MSG_WAITALL), b'GET / HTTP/1.1')
        self.assertEqual(self.tick(), [])
        client, request = self.connect(), rdp_request(b'Cookie: mstshash=ada\r\n')
        client.sendall(request[:7])
        self.assertEqual(client.recv(7, socket.MSG_WAITALL), request[:7])
        self.assertEqual(self.tick(), [])
        client.sendall(request[7:])
        self.assertEqual(client.recv(len(request) - 7, socket.MSG_WAITALL), request[7:])
        self.assertEqual([blocker.detail['open'] for blocker in self.tick()], [1])

    def test_whoever_closes_first_the_place_is_free_soon(self) -> None:
        end = threading.Event()
        self.addCleanup(end.set)

        def stubborn(sock: socket.socket, service: FakeService) -> None:
            order = sock.recv(1)
            if order:
                sock.sendall(b'k')
                if order == b'c':
                    sock.shutdown(socket.SHUT_WR)
                end.wait(10)             # stays open whatever the other side does

        self.front(self.tcp(self.service(stubborn, up=True)))
        for first, order in (('client', b'x'), ('service', b'c')):
            with self.subTest(first):
                sock = self.connect()
                sock.sendall(order)
                self.assertEqual(sock.recv(1), b'k')
                self.assertEqual(len(self.relay().visits()), 1)
                if first == 'client':
                    sock.shutdown(socket.SHUT_WR)
                self.assert_nobody_left()

    def test_stopping_does_not_wait_for_a_silent_service(self) -> None:
        def silent(sock: socket.socket, service: FakeService) -> None:
            if sock.recv(1):
                sock.sendall(b'k')
                sock.settimeout(20)
                with suppress(TimeoutError):
                    while True:
                        sock.recv(1)

        self.limits = replace(QUICK, half_close_s=60.0)
        fronts = self.front(self.tcp(self.service(silent, up=True)))
        sock = self.connect()
        sock.sendall(b'x')
        self.assertEqual(sock.recv(1), b'k')
        listener, began = self.relay(), self.clock.monotonic()
        fronts.stop()
        self.assertEqual(listener.visits(), ())
        self.assertLess(self.clock.monotonic() - began, 1)

    def test_a_client_that_never_says_anything_does_not_keep_its_place(self) -> None:
        self.front(self.tcp(self.service(echo, up=True)))
        self.assertEqual(read_all(self.connect()), b'')
        self.assert_nobody_left()

    def test_a_connection_that_is_silent_for_very_long_is_ended(self) -> None:
        self.front(self.tcp(self.service(echo, up=True)))
        sock = self.connect()
        sock.sendall(b'x')
        sock.recv(1)
        self.clock.jump(11 * 3600)
        sock.sendall(b'y')
        self.assertEqual(sock.recv(1), b'y')
        self.clock.jump(13 * 3600)
        sock.shutdown(socket.SHUT_WR)
        self.assert_nobody_left()

    def test_while_the_host_drains_the_client_must_mean_it(self) -> None:
        self.front(self.tcp(self.service(echo, up=True)))
        self.set_phase(Phase.DRAINING)
        self.assertEqual(read_all(self.connect()), b'')
        self.assertEqual(self.demands(), [])
        sock = self.connect()
        sock.sendall(b'x')
        self.assertEqual(sock.recv(1), b'x')
        self.assertEqual(len(self.demands()), 1)

    def test_a_client_is_served_even_if_its_demand_cannot_be_saved(self) -> None:
        self.front(self.tcp(self.service(echo, up=True)))
        self.set_phase(Phase.DRAINING)
        for error in (StoreBusy('locked'), Refused('no')):
            with mock.patch.object(holds, 'demand', side_effect=error):
                sock = self.connect()
                sock.sendall(b'x')
                self.assertEqual(sock.recv(1), b'x')
        self.assertEqual(self.fronts.status()[0].ignored, {})

    def test_a_service_that_breaks_off_is_seen_to_break_off(self) -> None:
        def broken(sock: socket.socket, service: FakeService) -> None:
            if sock.recv(1):
                sock.sendall(b'half')
                sock.recv(1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b'\1\0\0\0\0\0\0\0')

        self.front(self.tcp(self.service(broken, up=True)))
        sock = self.connect()
        sock.sendall(b'x')
        self.assertEqual(sock.recv(4, socket.MSG_WAITALL), b'half')
        sock.sendall(b'y')
        with self.assertRaises(ConnectionResetError):
            self.assertEqual(sock.recv(1), b'')


class BehindAStandIn(FrontCase):
    """Something accepts and closes at once while the service is away."""
    phase = Phase.AWAKE
    limits = replace(QUICK, settle_s=0.3)        # or a busy machine makes the stand-in look patient

    def setUp(self) -> None:
        super().setUp()
        self.app_is_up = True

        def stand_in(sock: socket.socket, service: FakeService) -> None:
            if self.app_is_up:
                echo(sock, service)

        self.front(self.tcp(self.service(stand_in, up=True)))
        with self.connect() as sock:
            sock.sendall(b'x')
            self.assertEqual(sock.recv(1), b'x')
        self.assert_nobody_left()
        self.app_is_up = False

    def assert_held_until_ready(self) -> None:
        sock = self.connect()
        sock.sendall(b'y')
        until(lambda: self.fronts.status()[0].waiting == 1)
        self.app_is_up = True
        self.assertEqual(sock.recv(1), b'y')

    def test_nothing_is_believed_after_a_sleep(self) -> None:
        self.set_phase(Phase.ASLEEP)
        self.set_phase(Phase.AWAKE)
        self.assert_held_until_ready()

    def test_a_connection_without_an_answer_raises_doubt(self) -> None:
        sock = self.connect()               # its guest was restarted a moment ago
        with suppress(OSError):
            sock.sendall(b'x')
            self.assertEqual(read_all(sock), b'')
        self.assert_nobody_left()
        self.assert_held_until_ready()


class Readiness(unittest.TestCase):
    """An open port is not yet a service."""

    def ready(self, wake_on: str, answer: bytes | None, *, close: bool = False) -> bool:
        def serve(sock: socket.socket, service: FakeService) -> None:
            if answer is not None:
                sock.recv(2000)
                sock.sendall(answer)
            if not close:
                sock.recv(1)

        service = FakeService(serve)
        self.addCleanup(service.down)
        service.up()
        limits = Limits(connect_s=1, probe_s=0.2, settle_s=0.3 if close else 0.05)
        return tcp_is_ready(service.address, wake_on, JumpClock(), limits)

    def test_a_stand_in_that_accepts_and_closes_is_not_ready(self) -> None:
        for wake_on in ('first_bytes', 'connect', 'rdp', 'tls'):
            self.assertFalse(self.ready(wake_on, None, close=True), wake_on)

    def test_a_machine_that_vanishes_is_noticed(self) -> None:
        service = FakeService(echo)
        self.addCleanup(service.down)
        service.up()
        sock = connect(service.address, 1)
        assert sock is not None
        with sock:
            self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 1)
            idle, every, tries = (sock.getsockopt(socket.IPPROTO_TCP, option) for option in
                                  (socket.TCP_KEEPIDLE, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT))
            self.assertLessEqual(idle + every * tries, 120)

    def test_a_service_that_waits_for_the_client_is_ready(self) -> None:
        self.assertTrue(self.ready('first_bytes', None))

    def test_remote_desktop_has_to_answer_as_such(self) -> None:
        self.assertTrue(self.ready('rdp', bytes.fromhex('030000130ed000001234000200080002000000')))
        self.assertFalse(self.ready('rdp', b'HTTP/1.1 400 Bad Request\r\n\r\n'))
        self.assertFalse(self.ready('rdp', None))

    def test_tls_has_to_answer_as_such(self) -> None:
        self.assertTrue(self.ready('tls', b'\x15\x03\x03\x00\x02\x02\x28'))      # even with a refusal
        self.assertFalse(self.ready('tls', b'HTTP/1.1 400 Bad Request\r\n\r\n'))

    def test_a_real_tls_server(self) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(Path(__file__).parent / 'tls' / 'server.pem')

        def serve(sock: socket.socket, service: FakeService) -> None:
            context.wrap_socket(sock, server_side=True).close()

        service = FakeService(serve)
        self.addCleanup(service.down)
        service.up()
        self.assertTrue(tcp_is_ready(service.address, 'tls', JumpClock(), QUICK))


if __name__ == '__main__':
    unittest.main()
