"""The client against the real server, and against servers that misbehave."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import socket
import threading
import time
import unittest
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest import mock

from hostnap import client as client_module
from hostnap.claim_run import ClaimClient
from hostnap.claims import ClaimRequest, ClaimStatus
from hostnap.client import Client, DayLine, EventPage, NotReachable, Status, UsageReport, from_json, to_json
from hostnap.engine import Drill, Reason, SleepRequest
from hostnap.model import BadConfig, HostnapError, Kind, Phase, Refused, Unavailable
from hostnap.store import Severity
from tests.test_api import QUICK, ServerCase, snapshot


class ClientTest(ServerCase):
    """Every method, over the socket."""

    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.path, timeout_s=5)

    def test_looking(self) -> None:
        self.lab.engine.snapshot = snapshot(
            self.lab.clock.now(),
            reasons=(Reason(Kind.IN_USE, 'traffic:4001', 'media is in use.', 1.0, True, None),),
            sleep_request=SleepRequest('done', 1.0, 'ada'),
            drill=Drill('passed', 1.0, 'ada', 'x', off_s=81.5),
        )
        self.lease()
        self.claim()
        status = self.client.status()
        self.assertIsInstance(status, Status)
        self.assertEqual(
            (status.host, status.phase, status.reasons[0].kind), ('titan', Phase.AWAKE, Kind.IN_USE)
        )
        self.assertEqual(status.claims[0].claim.gpus, ('card0',))
        assert status.drill is not None
        self.assertEqual(status.drill.off_s, 81.5)
        self.assertEqual(from_json(Status, json.loads(json.dumps(to_json(status)))), status)
        page = self.client.events(limit=2)
        self.assertEqual((len(page.events), page.events[-1].severity), (2, Severity.INFO))
        self.assertEqual(self.client.events(after=page.next), EventPage((), page.next, False))
        self.assertEqual(
            {one.cause for one in self.client.events(cause='lease-acquired').events}, {'lease-acquired'}
        )
        self.assertIsInstance(self.client.report(2.5), UsageReport)
        self.assertIn('host.name', {one.path for one in self.client.config()})
        self.assertIn('hostnap_phase{phase="awake"} 1', self.client.metrics())
        self.assertTrue(self.client.healthy())
        self.lab.engine.snapshot = snapshot(0)
        self.assertFalse(self.client.healthy())

    def test_waking_and_sleeping(self) -> None:
        self.lab.phase(Phase.ASLEEP)
        state = self.client.wake('a film', 1200, person=True)
        self.assertEqual((state.state, state.demand.source), ('waiting', 'cli:root'))
        self.assertEqual(self.client.demand(state.demand.id).demand, state.demand)
        self.assertEqual(self.client.sleep().state, 'waiting')
        self.assertTrue(self.client.pause('rack', until_resumed=True).too_late)
        self.assertEqual((self.client.resume(), self.client.resume()), (True, False))
        self.lab.phase(Phase.AWAKE)
        self.assertEqual(self.client.drill('titan').state, 'waiting')
        self.client.arm('titan')
        self.client.disarm()
        self.assertEqual([what for what, _ in self.lab.engine.asked], ['sleep', 'drill', 'arm', 'disarm'])
        self.client.notify_test()
        self.assertEqual(len(self.lab.notifier.sent), 1)

    def test_leases(self) -> None:
        lease = self.client.acquire_lease('ada', 'copy', 600)
        self.assertEqual(self.client.leases(), (lease,))
        renewed = self.client.renew_lease(lease.id, 7200)
        self.assertGreater(renewed.expires or 0, lease.expires or 0)
        self.assertEqual(self.client.release_lease(lease.id).id, lease.id)
        with self.assertRaises(Refused):
            self.client.renew_lease(lease.id, 600)

    def test_claims_as_claim_run_needs_them(self) -> None:
        client: ClaimClient = self.client
        request = ClaimRequest(('card0', 'card1'), 'ada', 'training', 3600.0, 120.0, 7, 4002, False, 'job-1')
        status = client.acquire(request)
        self.assertIsInstance(status, ClaimStatus)
        self.assertEqual(
            (status.claim.gpus, status.claim.priority, status.claim.guest), (('card0', 'card1'), 7, 4002)
        )
        self.assertEqual(client.acquire(request).claim, status.claim)
        self.assertEqual(client.find(status.claim.id).claim, status.claim)
        with self.assertRaisesRegex(Refused, 'still waits'):
            client.renew(status.claim.id, 3600)
        self.assertEqual([one.claim for one in self.client.claims()], [status.claim])
        self.assertEqual(client.release(status.claim.id).claim.state, 'released')
        with self.assertRaisesRegex(Refused, 'no claim with this id'):
            client.find('c-0')

    def test_each_claim_gets_a_request_id_of_its_own(self) -> None:
        for _ in range(2):
            self.client.acquire(ClaimRequest(('card0',), 'ada', 'training', 3600))
        self.assertEqual(self.count('claims'), 2)

    def test_waiting_for_a_claim_may_take_longer_than_other_calls(self) -> None:
        status = self.client.acquire(ClaimRequest(('card0',), 'ada', 'training', 3600))
        self.assertEqual(Client(self.path, timeout_s=0.3).find(status.claim.id, 0.6).claim, status.claim)

    def test_any_number_may_be_asked_for(self) -> None:
        """Whoever computes the time that is left gets all the digits of a float."""
        for days in (7 / 3, 1 / 3, 90.0, 7):
            self.assertAlmostEqual(self.spanned(days), days * 86400, delta=0.01)
        status = self.client.acquire(ClaimRequest(('card0',), 'ada', 'training', 3600))
        for wait_s in (0.1 / 3, 1e-5, -0.25, 0):
            self.assertEqual(self.client.find(status.claim.id, wait_s).claim, status.claim)
        for days in (float('nan'), float('inf'), 1e-5, 1e9, -7):
            with self.subTest(days), self.assertRaisesRegex(Refused, 'from 0.01 to 90'):
                self.client.report(days)

    def spanned(self, days: float) -> float:
        report = self.client.report(days)
        return report.until - report.since

    def test_a_wait_is_never_longer_than_the_daemon_allows(self) -> None:
        status = self.client.acquire(ClaimRequest(('card0',), 'ada', 'training', 3600))
        with mock.patch.object(self.client, '_request', wraps=self.client._request) as asked:
            self.client.release(status.claim.id)
            self.client.find(status.claim.id, float('inf'))
        _, target, _, timeout_s = asked.call_args.args
        self.assertTrue(target.endswith('?wait_s=50.0'), target)
        self.assertEqual(timeout_s, 55)

    def test_backups(self) -> None:
        window_id = self.client.backup_run('nightly', ['guests'])
        window = self.client.backup_windows(5)[0]
        self.assertEqual((window.id, window.name, len(window.runs)), (window_id, 'nightly', 2))

    def test_errors_come_back_as_what_they_were(self) -> None:
        for sent, kind in (
            (Refused('No.', 'Do that.'), Refused),
            (BadConfig('No.', 'Do that.'), BadConfig),
            (Unavailable('No.', 'Do that.'), Unavailable),
        ):
            self.lab.notifier.problem = sent
            with self.assertRaises(HostnapError) as caught:
                self.client.notify_test()
            self.assertIs(type(caught.exception), kind)
            self.assertEqual((str(caught.exception), caught.exception.hint), ('No.', 'Do that.'))
        self.lab.engine.turned_down = RuntimeError()
        with self.assertRaises(Unavailable) as caught_mistake:
            self.client.sleep()
        self.assertNotIsInstance(caught_mistake.exception, NotReachable)
        with self.assertRaisesRegex(Refused, 'exclude each other'):
            self.client.pause('x', 60, until_resumed=True)

    def test_ids_cannot_lead_elsewhere(self) -> None:
        self.lease()
        for one in ('', '../leases', 'x/renew', '?', 'a b'):
            with self.subTest(one), self.assertRaises(Refused):
                self.client.release_lease(one)
        self.assertEqual(self.count('leases'), 1)

    def test_over_http_with_a_token(self) -> None:
        reader = Client(f'http://127.0.0.1:{self.port}', 'token-read')
        self.assertEqual(reader.status().host, 'titan')
        with self.assertRaisesRegex(Refused, 'right "wake"'):
            reader.wake('x')
        with self.assertRaisesRegex(Refused, 'needs a token'):
            Client(f'http://127.0.0.1:{self.port}/').status()


class BusyTest(ServerCase):
    """A daemon without a free place answers without listening, and that answer must arrive."""

    limits = replace(QUICK, request_s=10.0, connections_each=2)

    def test_a_busy_daemon_is_not_taken_for_one_that_is_gone(self) -> None:
        for connect, server, room in (
            (self.unix, self.path, self.server._socket.room),
            (self.tcp, f'http://127.0.0.1:{self.port}', self.network.room),
        ):
            silent = [connect() for _ in range(2)]
            self.until(lambda room=room: room.connections._taken.total() == 2)
            client = Client(server, 'token-all', timeout_s=5)
            for _ in range(40):
                with self.assertRaises(Unavailable) as caught:
                    client.acquire(ClaimRequest(('card0',), 'ada', 'x' * 20000, 3600))
                error = caught.exception
                self.assertEqual((type(error), error.code, error.sent), (Unavailable, 'busy', False))
            for sock in silent:
                sock.close()
        self.assertEqual(self.count('claims'), 0)


class TroubleTest(unittest.TestCase):
    """What the command line tells apart by its exit code: nobody there, or a no."""

    def serve(self, behave: Callable[[socket.socket], None]) -> str:
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)

        def run() -> None:
            client, _ = listener.accept()
            with client, contextlib.suppress(OSError):
                behave(client)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return f'http://127.0.0.1:{listener.getsockname()[1]}'

    def fails(self, client: Client, code: str, *, sent: bool) -> NotReachable:
        with self.assertRaises(NotReachable) as caught:
            client.status()
        self.assertEqual((caught.exception.code, caught.exception.sent), (code, sent))
        self.assertTrue(caught.exception.hint)
        return caught.exception

    def test_nobody_there(self) -> None:
        missing = Client('/nonexistent/api.sock')
        self.assertIn('does not answer', str(self.fails(missing, 'unreachable', sent=False)))
        with socket.create_server(('127.0.0.1', 0)) as closed:
            url = f'http://127.0.0.1:{closed.getsockname()[1]}'
        self.fails(Client(url), 'unreachable', sent=False)

    def test_not_allowed(self) -> None:
        with mock.patch.object(client_module.socket.socket, 'connect', side_effect=PermissionError(13, 'x')):
            error = self.fails(Client('/run/hostnap/api.sock'), 'not_allowed', sent=False)
        self.assertIn('group "hostnap"', error.hint)

    def test_silence(self) -> None:
        url = self.serve(lambda sock: time.sleep(1))
        began = time.monotonic()
        self.fails(Client(url, timeout_s=0.2), 'timeout', sent=True)
        self.assertLess(time.monotonic() - began, 0.9)

    def test_an_answer_that_trickles_in_does_not_get_more_time(self) -> None:
        for start in (b'HTTP/1.1 200 OK\r\nX: ', b'HTTP/1.1 200 OK\r\nContent-Length: 9000\r\n\r\n'):

            def trickle(sock: socket.socket, start: bytes = start) -> None:
                sock.sendall(start)
                for _ in range(100):
                    sock.sendall(b'a')
                    time.sleep(0.03)

            url, began = self.serve(trickle), time.monotonic()
            self.fails(Client(url, timeout_s=0.3), 'timeout', sent=True)
            self.assertLess(time.monotonic() - began, 1.5)

    def test_a_connection_that_breaks(self) -> None:
        self.fails(Client(self.serve(lambda sock: sock.recv(10000) and None)), 'closed', sent=True)

    def test_somebody_else(self) -> None:
        answers = [
            b'HTTP/1.1 200 OK\r\n\r\n<html>',
            b'HTTP/1.1 200 OK\r\n\r\n{"phase": "awake"}',
            b'HTTP/1.1 302 Found\r\nLocation: http://192.0.2.1/\r\nContent-Length: 0\r\n\r\n',
            b'HTTP/1.1 502 Bad Gateway\r\n\r\n<html>',
            b'HTTP/1.1 403 Forbidden\r\n\r\n{"error": "no"}',
            b'HTTP/1.1 200 OK\r\n\r\n' + b'[' * 100000,
        ]
        for answer in answers:

            def give(sock: socket.socket, answer: bytes = answer) -> None:
                sock.recv(10000)
                sock.sendall(answer)

            with self.subTest(answer[:60]):
                self.fails(Client(self.serve(give)), 'bad_answer', sent=True)

    def test_an_endless_answer(self) -> None:
        def pour(sock: socket.socket) -> None:
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
            while True:
                sock.sendall(b'x' * 65536)

        with mock.patch.object(client_module, 'MAX_ANSWER_BYTES', 100_000):
            self.fails(Client(self.serve(pour)), 'bad_answer', sent=True)

    def test_a_token_is_never_shown(self) -> None:
        client = Client('http://127.0.0.1:1', 'hunter2')
        self.assertNotIn('hunter2', repr(client))
        self.assertNotIn('hunter2', repr(self.fails(client, 'unreachable', sent=False)))
        for bad in ('hunter2\n', 'hunter 2', 'hunter2\u00e9'):
            with self.assertRaises(BadConfig) as caught:
                Client('http://127.0.0.1:1', bad)
            self.assertNotIn('hunter', str(caught.exception) + caught.exception.hint)

    def test_addresses(self) -> None:
        for url in (
            'ftp://192.0.2.1',
            'http://',
            'http://192.0.2.1/v1',
            'http://192.0.2.1:x',
            'http://[::1',
            'http://ada:hunter2@192.0.2.1',
        ):
            with self.subTest(url), self.assertRaises(BadConfig) as caught:
                Client(url)
            self.assertNotIn('hunter2', str(caught.exception))


class ShapeTest(unittest.TestCase):
    def test_what_a_newer_daemon_adds_is_passed_over(self) -> None:
        page = to_json(EventPage((), 5, False))
        self.assertEqual(from_json(EventPage, {**page, 'new': {'x': 1}}), EventPage((), 5, False))

    def test_the_report_round_trip_carries_days(self) -> None:
        """The days of the report travel over the same road as the rest of it, and a daemon that
        does not know them leaves the report readable: no days, rather than a broken report."""
        made = UsageReport(100.0, 200.0, {'asleep': 100.0}, {'': 100.0}, 2, 1, 0, (),
                           (DayLine('2026-03-02', 3600.0, 7200.0, 0.0, {'traffic:4001': 7200.0}),))
        self.assertEqual(from_json(UsageReport, json.loads(json.dumps(to_json(made)))), made)
        old = {one: value for one, value in to_json(made).items() if one != 'days'}
        self.assertEqual(from_json(UsageReport, old).days, ())

    def test_what_does_not_fit_is_refused(self) -> None:
        for value in (
            [],
            None,
            {},
            {'events': [], 'next': '5', 'more': False},
            {'events': [], 'next': True, 'more': 1},
            {'events': {}, 'next': 5, 'more': False},
            {'events': [None], 'next': 5, 'more': False},
        ):
            with self.subTest(str(value)), self.assertRaises(ValueError):
                from_json(EventPage, value)

    def test_every_documented_shape_survives_the_journey(self) -> None:
        """A type that ``from_json`` cannot read would only show when a user needs it."""
        shapes = [
            one
            for one in vars(client_module).values()
            if dataclasses.is_dataclass(one)
            and isinstance(one, type)
            and one.__module__ == client_module.__name__
            and one.__name__[0] != '_'
        ]
        self.assertGreater(len(shapes), 15)
        for shape in shapes:
            with self.subTest(shape.__name__):
                made = example(shape)
                self.assertEqual(from_json(shape, json.loads(json.dumps(to_json(made)))), made)


def example(kind: Any) -> Any:
    """Some value of this type, with something in every list."""
    from collections.abc import Mapping
    from enum import Enum
    from types import UnionType
    from typing import get_args, get_origin, get_type_hints

    if dataclasses.is_dataclass(kind) and isinstance(kind, type):
        hints = get_type_hints(kind)
        return kind(**{one.name: example(hints[one.name]) for one in dataclasses.fields(kind)})
    if get_origin(kind) is tuple:
        return (example(get_args(kind)[0]),)
    if get_origin(kind) is Mapping:
        return {'key': example(get_args(kind)[1])}
    if get_origin(kind) is UnionType:
        return example(get_args(kind)[0])
    if isinstance(kind, type) and issubclass(kind, Enum):
        return next(iter(kind))
    return {str: 'x', int: 3, float: 2.5, bool: True, Any: 1}[kind]


if __name__ == '__main__':
    unittest.main()
