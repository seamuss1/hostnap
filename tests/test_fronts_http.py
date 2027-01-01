"""The HTTP front over loopback: who wakes the host, what a browser sees meanwhile, and that a
request reaches the service once and unchanged."""
from __future__ import annotations

import json
import re
import select
import socket
import threading
import unittest
from contextlib import suppress
from dataclasses import replace
from ipaddress import ip_network
from typing import Any
from unittest import mock

from hostnap import holds
from hostnap.fronts import HeaderRules, State
from hostnap.fronts.message import Body, as_chunk
from hostnap.model import Phase
from hostnap.store import StoreBusy
from tests.test_fronts_support import QUICK, FakeService, FrontCase, read_all, read_request, until

PAGE = ('User-Agent: Mozilla/5.0 (X11)', 'Accept: text/html,*/*;q=0.8')
RUN = (('POST', '/run'),)


def read_marked(sock: socket.socket, mark: bytes, timeout_s: float = 5.0) -> bytes:
    """Reads until ``mark`` has arrived: for answers that come in pieces."""
    sock.settimeout(timeout_s)
    data = b''
    while mark not in data:
        more = sock.recv(65536)
        if not more:
            break
        data += more
    return data


class HttpCase(FrontCase):
    def send(self, line: str, *headers: str, body: bytes = b'', host: str = 'media.example') -> socket.socket:
        sock = self.connect()
        head = '\r\n'.join([f'{line} HTTP/1.1', f'Host: {host}', *headers, '', ''])
        sock.sendall(head.encode() + body)
        return sock

    def ask(self, line: str, *headers: str, body: bytes = b'') -> tuple[int, str, bytes]:
        return self.parts(read_all(self.send(line, *headers, body=body)))

    def parts(self, raw: bytes) -> tuple[int, str, bytes]:
        head, _, body = raw.partition(b'\r\n\r\n')
        self.assertRegex(head, rb'\AHTTP/1\.1 \d{3} ')
        return int(head[9:12]), head.decode(), body

    def status(self) -> dict[str, Any]:
        return json.loads(self.ask('GET /.hostnap/status')[2])


class WhileTheHostSleeps(HttpCase):
    def test_noise_is_answered_at_once_and_wakes_nothing(self) -> None:
        self.front(self.http(self.service()))
        for line, *headers in (('GET /health', *PAGE), ('HEAD /', *PAGE), ('GET /favicon.ico',),
                               ('GET /', *PAGE, 'Purpose: prefetch'), ('GET /version.json',),
                               ('GET /strange',), ('POST /form',),
                               ('GET /ws', 'Connection: Upgrade', 'Upgrade: websocket')):
            with self.subTest(line):
                began = self.clock.monotonic()
                status, head, _ = self.ask(line, *headers)
                self.assertLess(self.clock.monotonic() - began, 0.5)
                self.assertEqual(status, 503)
                self.assertIn('Retry-After: 10', head)
                self.assertIn('X-Hostnap-State: asleep', head)
                self.assertIn('Cache-Control: no-store', head)
        self.assertEqual((self.demands(), self.nudges), ([], 0))
        self.assertEqual(self.fronts.status()[0].ignored, {'passive': 8})

    def test_a_person_gets_the_page_and_the_host_wakes_once(self) -> None:
        self.front(self.http(self.service()))
        for _ in range(3):
            status, head, body = self.ask('GET /?key=private', *PAGE)
            self.assertEqual(status, 503)
            self.assertIn('Content-Type: text/html', head)
            self.assertIn(b'titan is starting', body)
        self.assertEqual(self.demands(), ['a page was opened from 127.0.0.1'])    # and no key in it
        self.assertEqual(self.nudges, 1)

    def test_the_service_is_not_probed_while_the_host_is_off(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        self.ask('GET /', *PAGE)
        self.ask('GET /health')
        self.status()
        self.assertEqual(service.accepted, 0)

    def test_the_open_page_never_wakes_the_host_again(self) -> None:
        self.front(self.http(self.service()))
        self.ask('GET /', *PAGE)
        self.assertEqual(self.status()['state'], 'waking')
        with self.store.tx() as tx:
            holds.wake_failed(tx, 'the power button did nothing.')
        found = self.status()
        self.assertEqual(found['state'], 'failed')
        self.assertIn('the power button did nothing', found['text'])
        self.clock.jump(5000)          # the demand has ended, and the tab is still open
        for _ in range(20):
            self.assertEqual(self.status()['state'], 'failed')
        self.assertEqual((len(self.demands()), self.waiting()), (1, 0))
        self.clock.jump(4000)
        self.assertEqual(self.status()['state'], 'asleep')

    def test_the_button_is_a_persons_wish(self) -> None:
        self.front(self.http(self.service()))
        self.ask('GET /', *PAGE)
        with self.store.tx() as tx:
            holds.wake_failed(tx, 'no.')
            failed = tx.now
        status, _, body = self.ask('POST /.hostnap/wake', 'X-Hostnap: wake', 'Origin: http://media.example')
        self.assertEqual((status, json.loads(body)['state']), (202, 'waking'))    # not still "failed"
        with self.store.read() as tx:
            self.assertTrue(holds.asked_since(tx, failed))

    def test_the_button_works_only_from_the_page_itself(self) -> None:
        self.front(self.http(self.service()))
        for line, expected, *headers in (
            ('GET /.hostnap/wake', 405, 'X-Hostnap: wake'), ('POST /.hostnap/wake', 403),
            ('POST /.hostnap/wake', 403, 'X-Hostnap: wake', 'Origin: http://evil.example'),
            ('POST /.hostnap/wake', 403, 'X-Hostnap: wake', 'Sec-Fetch-Site: cross-site'),
            ('POST /.hostnap/status', 405), ('GET /.hostnap/other', 404),
        ):
            self.assertEqual(self.ask(line, *headers)[0], expected, (line, headers))
        self.assertEqual(self.demands(), [])

    def test_the_page_of_another_site_is_turned_away(self) -> None:
        self.front(self.http(self.service(), wake_paths=RUN))
        self.assertEqual(self.ask('POST /run', 'Origin: http://evil.example')[0], 403)
        status, _, body = self.ask('GET /', *PAGE, 'Sec-Fetch-Site: cross-site', 'Sec-Fetch-Mode: navigate')
        self.assertEqual(status, 503)
        self.assertIn(b'titan is asleep', body)           # with a button, but not woken
        self.assertEqual(self.demands(), [])

    def test_limits_for_automatic_wakes_are_explained(self) -> None:
        with self.store.tx() as tx:
            state = holds.demand(tx, 'front:other', 'x', explicit=False)
            holds.withdraw(tx, state.demand.id)
        self.front(self.http(self.service()))
        for _ in range(2):
            status, _, body = self.ask('GET /', *PAGE)
            self.assertEqual(status, 503)
            self.assertIn(b'held back', body)
        self.assertEqual(self.fronts.status()[0].ignored, {'refused': 2})
        self.assertEqual(self.waiting(), 0)

    def test_the_quiet_time_after_an_idle_sleep_holds_for_pages_but_not_for_the_button(self) -> None:
        self.host = replace(self.host, wake=replace(self.host.wake, quiet_s=600.0))
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=Phase.ASLEEP, cause='idle', started=tx.now))
        self.front(self.http(self.service()))
        code, _, body = self.ask('GET /', *PAGE)
        self.assertEqual((code, self.demands()), (503, []))
        self.assertIn(b'has just gone to sleep because nobody used it', body)
        self.assertEqual(self.ask('POST /.hostnap/wake', 'X-Hostnap: wake')[0], 202)
        self.assertEqual(self.waiting(), 1)

    def test_the_status_says_what_the_wake_is_at_and_how_long_it_takes(self) -> None:
        self.front(self.http(self.service()))
        self.ask('GET /', *PAGE)
        self.clock.jump(40)
        seen = self.status()
        self.assertEqual((seen['state'], seen['text']),
                         ('waking', 'titan is starting. This takes a few minutes.'))
        self.assertIn(seen['elapsed_s'], range(40, 46))
        self.wake()
        self.clock.jump(20)
        seen = self.status()
        self.assertEqual((seen['state'], seen['text']), ('waking', 'titan is on. The service is starting.'))
        self.assertIn(seen['elapsed_s'], range(60, 71))

    def test_when_nothing_can_be_recorded_the_client_is_told(self) -> None:
        self.front(self.http(self.service()))
        with mock.patch.object(holds, 'demand', side_effect=StoreBusy('locked')):
            status, _, body = self.ask('GET /', *PAGE)
        self.assertEqual((status, self.nudges), (503, 0))
        self.assertIn(b'could not record', body)

    def test_programs_get_an_answer_they_can_read(self) -> None:
        self.front(self.http(self.service(), wake_paths=RUN))
        status, head, body = self.ask('POST /run', 'Accept: application/json')
        self.assertEqual((status, json.loads(body)['state']), (503, 'waking'))
        self.assertIn('application/json', head)
        self.assertEqual(self.ask('HEAD /')[2], b'')


class ThePage(HttpCase):
    def test_it_needs_nothing_from_elsewhere_and_escapes_what_it_shows(self) -> None:
        self.front(self.http(self.service()))
        self.ask('GET /', *PAGE)
        with self.store.tx() as tx:
            holds.wake_failed(tx, '</script><img onerror=alert(1)>"')
        _, head, raw = self.ask('GET /', *PAGE)
        body = raw.decode()
        self.assertNotIn('<img', body)
        self.assertNotIn('{{', body)
        self.assertIsNone(re.search(r'https?://|(?:src|href)=|@import|url\(', body))
        self.assertIn('prefers-color-scheme: dark', body)
        nonce = re.search(r"script-src 'nonce-([\w-]+)'", head)
        assert nonce is not None
        self.assertEqual(body.count(f'nonce="{nonce[1]}"'), 2)
        self.assertIn("default-src 'none'", head)

    def test_it_reloads_only_when_the_service_is_ready(self) -> None:
        self.front(self.http(self.service()))
        body = self.ask('GET /', *PAGE)[2].decode()
        self.assertNotIn('http-equiv', body)
        self.assertEqual(re.findall(r'if \((.*)\) \{ location\.reload', body),
                         ["now.state === 'ready' && !reloadedLately()", "button === 'open'"])

    def test_the_wake_route_says_whether_it_joined(self) -> None:
        self.front(self.http(self.service()))
        first = json.loads(self.ask('POST /.hostnap/wake', 'X-Hostnap: wake')[2])
        second = json.loads(self.ask('POST /.hostnap/wake', 'X-Hostnap: wake')[2])
        self.assertEqual((first['state'], first['joined']), ('waking', False))
        self.assertEqual((second['state'], second['joined']), ('waking', True))
        self.assertEqual(len(self.demands()), 1)

    def test_the_status_json_says_when_waiting_is_no_use(self) -> None:
        self.front(self.http(self.service()))
        self.assertTrue(self.status()['over'])          # asleep: the page offers the wake button
        self.ask('POST /.hostnap/wake', 'X-Hostnap: wake')
        found = self.status()
        self.assertEqual((found['state'], found['over']), ('waking', False))


class WhileTheServiceIsUp(HttpCase):
    phase = Phase.AWAKE

    def test_requests_are_passed_on_in_both_directions(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        status, head, body = self.ask('GET /a//b?x=1', *PAGE, 'Remote-User: admin', 'Cookie: a=b')
        self.assertEqual((status, body), (200, b'hello'))
        self.assertIn('X-From: service', head)
        self.assertTrue(service.received[0].startswith(b'GET /a//b?x=1 HTTP/1.1\r\n'))
        self.assertIn(b'X-Forwarded-For: 127.0.0.1\r\n', service.received[0])
        self.assertNotIn(b'admin', service.received[0])
        self.assertEqual(self.demands(), [])             # nothing to wake

    def test_header_rules_are_applied(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service), rules=HeaderRules(stripped=('X-Mine',)))
        self.ask('GET /', 'X-Mine: 1', 'Remote-User: ada')
        self.assertIn(b'Remote-User: ada', service.received[0])
        self.assertNotIn(b'X-Mine', service.received[0])

    def test_noise_is_passed_on_but_is_not_use(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        self.tick()
        for line, *headers in (('GET /health',), ('GET /api/poll',), ('HEAD /',),
                               ('POST /x', 'Origin: http://evil.example')):
            self.ask(line, *headers)
        self.assert_nobody_left()
        self.assertEqual(len(service.received), 4)
        self.assertEqual(self.tick(), [])

    def test_a_page_that_was_opened_is_use_even_if_it_was_quick(self) -> None:
        self.front(self.http(self.service(up=True)))
        self.assertEqual(self.tick(), [])
        self.ask('GET /', *PAGE)
        self.assert_nobody_left()
        self.assertEqual([blocker.key for blocker in self.tick()], ['front:media'])
        self.assertEqual(self.tick(), [])

    def test_bodies_with_a_length_and_in_chunks(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        large = bytes(range(256)) * 4096
        self.assertEqual(self.ask('POST /x', f'Content-Length: {len(large)}', body=large)[0], 200)
        self.assertTrue(service.received[0].endswith(b'\r\n\r\n' + large))
        self.ask('POST /x', 'Transfer-Encoding: chunked', body=b'3;a=b\r\nabc\r\n2\r\nde\r\n0\r\n\r\n')
        self.assertTrue(service.received[1].endswith(b'\r\n\r\n5\r\nabcde\r\n0\r\n\r\n')
                        or service.received[1].endswith(b'\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n'))

    def test_a_second_request_never_slips_through_behind_the_first(self) -> None:
        def record(sock: socket.socket, service: FakeService) -> None:
            data = read_request(sock)
            sock.settimeout(0.1)
            with suppress(TimeoutError):
                data += sock.recv(65536)
            service.received.append(data)
            sock.sendall(b'HTTP/1.1 204 No Content\r\n\r\n')

        service = self.service(record, up=True)
        self.front(self.http(service))
        hidden = b'GET /admin HTTP/1.1\r\nHost: x\r\nRemote-User: admin\r\n\r\n'
        self.ask('POST /x', 'Content-Length: 2', body=b'ok' + hidden)
        self.ask('POST /x', 'Transfer-Encoding: chunked', body=b'0\r\n\r\n' + hidden)
        self.ask('GET /x', body=hidden)
        self.assertNotIn(b'admin', b''.join(service.received))

    def test_the_client_may_wait_for_permission_to_send(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        sock = self.send('POST /x', 'Content-Length: 5', 'Expect: 100-continue')
        self.assertEqual(sock.recv(100), b'HTTP/1.1 100 Continue\r\n\r\n')
        sock.sendall(b'hello')
        self.assertEqual(self.parts(read_all(sock))[0], 200)
        self.assertNotIn(b'Expect', service.received[0])

    def test_a_service_may_think_for_long_once_it_has_the_whole_request(self) -> None:
        def think(sock: socket.socket, service: FakeService) -> None:
            if b'hostnap' not in read_request(sock):
                service.received.append(b'')
                until(lambda: len(service.received) == 2)
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\ndone')

        service = self.service(think, up=True)
        self.front(self.http(service))
        sock = self.send('POST /x', 'Content-Length: 5')
        sock.sendall(b'hello')
        until(lambda: service.received)
        self.assertFalse(select.select([sock], [], [], QUICK.body_s + 0.1)[0])
        service.received.append(b'')
        self.assertEqual(self.parts(read_all(sock))[2], b'done')

    def test_streams_are_passed_on_as_they_come(self) -> None:
        more = threading.Event()

        def stream(sock: socket.socket, service: FakeService) -> None:
            read_request(sock)
            sock.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: 1\n\n')
            more.wait(5)
            sock.sendall(b'data: 2\n\n')

        self.front(self.http(self.service(stream, up=True)))
        sock = self.send('GET /events')
        seen = b''
        while b'data: 1\n\n' not in seen:
            seen += sock.recv(1000)
        more.set()
        self.assertEqual(read_all(sock), b'data: 2\n\n')

    def test_websockets_become_a_plain_connection_and_count_as_use(self) -> None:
        def switch(sock: socket.socket, service: FakeService) -> None:
            request = read_request(sock)
            if b'Upgrade: websocket' not in request:
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                return
            sock.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                         b'Sec-WebSocket-Accept: x\r\n\r\nhi')
            while data := sock.recv(100):
                sock.sendall(data.upper())

        self.front(self.http(self.service(switch, up=True)))
        sock = self.send('GET /ws', 'Connection: keep-alive, Upgrade', 'Upgrade: websocket')
        seen = b''
        while not seen.endswith(b'\r\n\r\nhi'):
            seen += sock.recv(1000)
        self.assertIn(b'101 Switching', seen)
        self.assertIn(b'Connection: Upgrade', seen)
        sock.sendall(b'abc')
        self.assertEqual(sock.recv(10), b'ABC')
        self.assertEqual([blocker.detail['open'] for blocker in self.tick()], [1])
        foreign = self.send('GET /ws', 'Connection: Upgrade', 'Upgrade: websocket',
                            'Origin: http://evil.example')
        self.assertIn(b'101 Switching', foreign.recv(1000))
        self.assertEqual([blocker.detail['open'] for blocker in self.tick()], [1])
        foreign.close()
        sock.close()
        self.assert_nobody_left()

    def test_an_answer_that_breaks_off_is_seen_to_break_off(self) -> None:
        def broken(sock: socket.socket, service: FakeService) -> None:
            if b'hostnap' in read_request(sock):
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                return
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\nhalf')
            sock.recv(1)          # until the client has seen the first half
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b'\1\0\0\0\0\0\0\0')

        service = self.service(broken, up=True)
        self.front(self.http(service))
        sock = self.send('GET /x')
        seen = b''
        while not seen.endswith(b'half'):
            seen += sock.recv(1000)
        service._open[-1].shutdown(socket.SHUT_RD)
        with self.assertRaises(ConnectionResetError):
            read_all(sock)

    def test_no_answer_is_reported_and_the_request_is_not_repeated(self) -> None:
        def mute(sock: socket.socket, service: FakeService) -> None:
            request = read_request(sock)
            if b'hostnap' in request:
                sock.sendall(b'HTTP/1.1 404 Not Found\r\n\r\n')     # good enough to be ready
            else:
                service.received.append(request)

        service = self.service(mute, up=True)
        self.front(self.http(service))
        status, _, body = self.ask('POST /x', 'Content-Length: 1', body=b'x')
        self.assertEqual((status, len(service.received)), (502, 1))
        self.assertIn(b'was not repeated', body)

    def test_a_client_that_leaves_takes_its_request_along(self) -> None:
        gone = threading.Event()

        def slow(sock: socket.socket, service: FakeService) -> None:
            if b'hostnap' in read_request(sock):
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                return
            service.received.append(b'')
            if not sock.recv(1):
                gone.set()

        service = self.service(slow, up=True)
        self.front(self.http(service))
        sock = self.send('GET /x')
        until(lambda: service.received)
        sock.close()
        self.assertTrue(gone.wait(5))
        self.assert_nobody_left()

    def test_a_service_that_stops_is_noticed_by_the_next_request(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service, guest=4001))
        self.assertEqual(self.ask('GET /')[0], 200)
        service.down()
        self.guests = {4001: 'stopped'}
        self.tick()
        status, head, _ = self.ask('GET /')
        self.assertEqual(status, 503)
        self.assertIn('State: asleep', head)
        self.assertEqual(self.demands(), [])

    def test_server_errors_mean_not_ready(self) -> None:
        def starting(sock: socket.socket, service: FakeService) -> None:
            read_request(sock)
            sock.sendall(b'HTTP/1.1 502 Bad Gateway\r\n\r\n')

        self.front(self.http(self.service(starting, up=True)))
        self.assertEqual(self.ask('GET /x')[0], 503)

    def test_an_answer_that_is_not_http_becomes_an_error(self) -> None:
        def odd(sock: socket.socket, service: FakeService) -> None:
            asked = read_request(sock)
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n' if b'hostnap' in asked else b'SSH-2.0-x\r\n\r\n')

        self.front(self.http(self.service(odd, up=True)))
        status, _, body = self.ask('GET /x')
        self.assertEqual(status, 502)
        self.assertIn(b'unusable answer: it is not HTTP/1', body)

    def test_a_broken_upload_ends_an_answer_that_has_begun(self) -> None:
        def eager(sock: socket.socket, service: FakeService) -> None:
            if b'hostnap' in sock.recv(65536):
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                return
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\nhalf')
            while sock.recv(1000):
                pass

        self.front(self.http(self.service(eager, up=True)))
        sock = self.send('POST /x', 'Transfer-Encoding: chunked', body=b'1\r\nx\r\n')
        seen = b''
        while not seen.endswith(b'half'):
            seen += sock.recv(1000)
        sock.sendall(b'no chunk\r\n')
        with self.assertRaises(ConnectionResetError):          # and no second answer inside the first
            self.assertEqual(sock.recv(1000), b'')


class AnswersThatBreakOff(HttpCase):
    """The service dies in the middle of an answer that is passed on."""
    phase = Phase.AWAKE
    EVENT = b'data: one\n\n'
    CHUNKED = 'Transfer-Encoding: chunked'

    def cut(self, sent: bytes, *headers: str, reset: bool = True, line: str = 'GET /x') -> tuple[bytes, bool]:
        """The body that the client gets, and whether its connection was reset."""
        head = '\r\n'.join(['HTTP/1.1 200 OK', *headers, '', '']).encode()

        def dies(sock: socket.socket, service: FakeService) -> None:
            if b'User-Agent: hostnap' in read_request(sock):
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                return
            sock.sendall(head + sent)
            arrived.wait(5)
            if reset:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b'\1\0\0\0\0\0\0\0')

        arrived = threading.Event()
        self.front(self.http(self.service(dies, up=True)))
        sock = self.send(line)
        seen = b''
        while not seen.endswith(b'\r\n\r\n' + sent):
            more = sock.recv(65536)
            self.assertTrue(more)
            seen += more
        arrived.set()
        try:
            while more := sock.recv(65536):
                seen += more
        except ConnectionResetError:
            return seen.partition(b'\r\n\r\n')[2], True
        return seen.partition(b'\r\n\r\n')[2], False

    def assert_said(self, body: bytes) -> None:
        self.assertTrue(body.startswith(self.EVENT))
        _, error, done = [line.removeprefix(b'data: ') for line in body.splitlines() if line]
        self.assertEqual(json.loads(error)['error'], {
            'type': 'upstream_error', 'message': 'The service closed the stream in the middle.'})
        self.assertEqual(done, b'[DONE]')

    def test_an_event_stream_ends_with_an_error_event_and_done(self) -> None:
        body, reset = self.cut(self.EVENT, 'Content-Type: text/event-stream; charset=utf-8')
        self.assertFalse(reset)
        self.assert_said(body)

    def test_an_event_stream_in_chunks_stays_in_chunks_to_its_end(self) -> None:
        for reset in (True, False):
            with self.subTest(reset=reset):
                raw, was_reset = self.cut(as_chunk(self.EVENT, last=False), 'Content-Type: text/event-stream',
                                          self.CHUNKED, reset=reset)
                self.assertFalse(was_reset)
                body = Body(None)
                self.assert_said(body.feed(raw))
                self.assertTrue(body.done)

    def test_nothing_is_added_where_it_could_not_be_read(self) -> None:
        for sent, *headers in (
                (b'<p>half', 'Content-Type: text/html'),
                (as_chunk(b'<p>half', last=False), 'Content-Type: text/html', self.CHUNKED),
                (b'20\r\ndata: o', 'Content-Type: text/event-stream', self.CHUNKED),
                (self.EVENT, 'Content-Type: text/event-stream', 'Content-Length: 50'),
                (self.EVENT, 'Content-Type: text/event-stream', 'Content-Encoding: gzip')):
            with self.subTest(headers=headers):
                self.assertEqual(self.cut(sent, *headers), (sent, True))

    def test_a_stream_that_came_to_its_end_is_left_alone(self) -> None:
        for sent, *headers in ((self.EVENT,), (as_chunk(self.EVENT, last=True), self.CHUNKED)):
            with self.subTest(headers=headers):
                self.assertEqual(self.cut(sent, 'Content-Type: text/event-stream', *headers, reset=False),
                                 (sent, False))
        self.assertEqual(self.cut(b'', 'Content-Type: text/event-stream', self.CHUNKED, reset=False,
                                  line='HEAD /x'), (b'', False))


class WhatIsUse(HttpCase):
    """While the host is awake: an exchange that takes long is use, unless it is noise by nature."""
    phase = Phase.AWAKE
    OWN = ('Origin: http://media.example', 'Sec-Fetch-Site: same-origin')

    def setUp(self) -> None:
        super().setUp()
        go = threading.Event()
        self.addCleanup(go.set)

        def slow(sock: socket.socket, service: FakeService) -> None:
            if b'User-Agent: hostnap' not in read_request(sock):
                service.received.append(b'')
                go.wait(5)
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\nhello')

        self.go, self.slow = go, self.service(slow, up=True)
        self.front(self.http(self.slow))
        self.tick()

    def open(self, *lines: tuple[str, ...]) -> list[socket.socket]:
        socks = [self.send(*line) for line in lines]
        until(lambda: len(self.slow.received) == len(lines))
        return socks

    def test_an_upload_and_a_film_keep_the_host_on(self) -> None:
        socks = self.open(('POST /upload', *self.OWN), ('GET /film', *self.OWN, 'Sec-Fetch-Dest: video'))
        self.assertEqual(self.tick(), [])                       # as short as a poll so far
        self.clock.jump(QUICK.poll_s + 1)
        for _ in range(2):
            (blocker,) = self.tick()
            self.assertEqual((blocker.kind, blocker.detail['open']), ('in_use', 2))
        self.go.set()
        for sock in socks:
            read_all(sock)
        self.assert_nobody_left()
        self.assertEqual((self.tick(), self.demands()), ([], []))

    def test_noise_is_no_use_however_long_it_takes(self) -> None:
        self.open(('GET /health',), ('GET /api/poll', *self.OWN), ('HEAD /film', *self.OWN),
                  ('POST /upload', 'Origin: http://evil.example'))
        self.clock.jump(3600)
        self.assertEqual(self.tick(), [])

    def test_a_short_exchange_leaves_no_trace(self) -> None:
        self.go.set()
        self.assertEqual(self.ask('POST /form', *self.OWN)[0], 200)
        self.assert_nobody_left()
        self.assertEqual(self.tick(), [])


class WhatIsProven(HttpCase):
    """Something in front of the service accepts connections and answers 502 while it is away."""
    phase = Phase.AWAKE

    def setUp(self) -> None:
        super().setUp()
        self.app_is_up = True

        def proxy(sock: socket.socket, service: FakeService) -> None:
            asked, up = read_request(sock), self.app_is_up
            if b'User-Agent: hostnap' not in asked:
                service.received.append(asked)
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\nhello' if up else self.while_away)

        self.while_away = b'HTTP/1.1 502 Bad Gateway\r\n\r\n'
        self.proxy = self.service(proxy, up=True)

    def assert_held_until_ready(self) -> None:
        """The app is away. A request waits for it and is spent once, on the app itself."""
        self.app_is_up, before = False, len(self.proxy.received)
        sock = self.send('POST /run', 'Content-Length: 1', body=b'x')
        until(lambda: self.fronts.status()[0].waiting == 1)
        self.assertEqual(len(self.proxy.received), before)
        self.app_is_up = True
        self.assertEqual(self.parts(read_all(sock))[0], 200)
        self.assertEqual(len(self.proxy.received), before + 1)

    def test_nothing_is_believed_after_a_sleep(self) -> None:
        self.front(self.http(self.proxy, mode='hold', wake_paths=RUN))
        self.assertEqual(self.ask('GET /x')[0], 200)
        self.set_phase(Phase.ASLEEP)              # short, and nobody asked for anything meanwhile
        self.set_phase(Phase.AWAKE)
        self.assert_held_until_ready()

    def test_nothing_is_believed_for_long(self) -> None:
        self.front(self.http(self.proxy, mode='hold', wake_paths=RUN))
        self.assertEqual(self.ask('GET /x')[0], 200)
        self.clock.jump(QUICK.proof_s + 1)        # its guest was restarted, and nobody noticed
        self.assert_held_until_ready()

    def test_what_a_missing_service_looks_like_raises_doubt(self) -> None:
        self.front(self.http(self.proxy, mode='hold', wake_paths=RUN))
        for answer in (self.while_away, b'', b'not HTTP\r\n\r\n'):
            with self.subTest(answer):
                self.while_away = answer
                self.assertEqual(self.ask('GET /x')[0], 200)
                self.app_is_up = False
                self.assertEqual(self.ask('GET /x')[0], 502)
                self.assert_held_until_ready()

    def test_an_accepted_connection_proves_nothing(self) -> None:
        self.front(self.http(self.proxy))
        self.assertEqual(self.ask('GET /x')[0], 200)
        self.clock.jump(QUICK.proof_s + 1)
        sock = self.relay().service.connect()
        assert sock is not None
        sock.close()
        self.assertIs(self.fronts.status()[0].state, State.UNCHECKED)

    def test_a_refused_connection_counts_as_a_check(self) -> None:
        self.limits = replace(QUICK, probe_every_s=60.0)
        self.front(self.http(self.proxy))
        self.assertEqual(self.ask('GET /x')[0], 200)
        self.proxy.down()
        service = self.relay().service
        self.assertIsNone(service.connect())
        self.assertFalse(service.ready(1.0))       # or those who wait would try without a pause

    def test_a_slow_check_does_not_turn_clients_away(self) -> None:
        def slow(sock: socket.socket, service: FakeService) -> None:
            if b'User-Agent: hostnap' in read_request(sock):
                select.select([sock], [], [], 0.1)
            sock.sendall(b'HTTP/1.1 200 OK\r\n\r\nhello')

        self.limits = replace(QUICK, glance_s=0.01)
        self.front(self.http(self.service(slow, up=True)))
        until(lambda: self.ask('GET /x')[0] == 200)
        self.clock.jump(QUICK.proof_s + 1)
        self.assertEqual(self.ask('GET /x')[0], 200)

    def test_a_check_that_could_not_begin_is_made_the_next_time(self) -> None:
        self.front(self.http(self.proxy))
        start = threading.Thread.start

        def no_thread_left(thread: threading.Thread) -> None:
            if thread.name == 'front-probe':
                raise RuntimeError("can't start new thread")
            start(thread)

        with mock.patch.object(threading.Thread, 'start', no_thread_left):
            self.assertEqual(self.ask('GET /x')[0], 503)
        self.assertEqual(self.ask('GET /x')[0], 200)


class TheStatusIsTrue(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.media = self.service()
        self.front(self.http(self.media, wait_s=60.0))
        self.ask('GET /', *PAGE)
        self.wake()
        self.media.up()
        until(lambda: self.status()['state'] == 'ready')

    def test_a_service_that_is_well_is_never_called_starting_or_failed(self) -> None:
        for seconds in (40, 61, 600):
            self.clock.jump(seconds)
            checked = self.media.accepted
            self.assertIs(self.fronts.status()[0].state, State.UNCHECKED)
            self.assertEqual(self.media.accepted, checked)       # the status itself asks nobody
            self.assertEqual(self.status()['state'], 'ready')    # but a waiting page does
            self.assertIs(self.fronts.status()[0].state, State.READY)

    def test_traffic_shows_that_it_is_up(self) -> None:
        self.ask('GET /x')
        checked = self.media.accepted
        for _ in range(3):
            self.clock.jump(QUICK.proof_s - 5)
            self.assertEqual(self.ask('GET /x')[0], 200)
        self.assertEqual(self.media.accepted, checked + 3)       # without a check in between
        self.assertIs(self.fronts.status()[0].state, State.READY)

    def test_a_waiting_page_notices_that_it_has_stopped(self) -> None:
        self.clock.jump(700)
        self.assertEqual(self.status()['state'], 'ready')
        self.media.down()
        self.clock.jump(QUICK.proof_s + 1)
        found = self.status()
        self.assertEqual(found['state'], 'waking')
        self.assertLess(found['elapsed_s'], 60)          # since it last answered
        self.clock.jump(61)
        self.assertEqual(self.status()['state'], 'failed')
        for _ in range(2):
            self.assertIn('State: waking', self.ask('GET /', *PAGE)[1])      # a new visitor, a new wait
            self.clock.jump(61)
            self.assertEqual(self.status()['state'], 'failed')


class WhileTheHostGoesToSleep(HttpCase):
    phase = Phase.DRAINING

    def test_a_person_stops_it_and_is_served_at_once(self) -> None:
        self.front(self.http(self.service(up=True)))
        self.assertEqual(self.ask('GET /health')[0], 200)
        self.assertEqual(self.demands(), [])
        self.assertEqual(self.ask('GET /', *PAGE)[0], 200)
        self.assertEqual((len(self.demands()), self.nudges), (1, 1))

    def test_a_host_that_is_going_off_gets_no_more_requests(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        self.ask('GET /x')
        self.set_phase(Phase.POWERING_OFF)
        self.assertEqual(self.ask('GET /x')[0], 503)
        self.assertEqual(self.ask('GET /', *PAGE)[0], 503)
        self.assertEqual((len(service.received), self.waiting()), (1, 1))


class HeldRequests(HttpCase):
    def test_a_request_is_kept_and_sent_once(self) -> None:
        service = self.service()
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Transfer-Encoding: chunked', body=b'5\r\nhello\r\n0\r\n\r\n')
        until(self.waiting)
        until(lambda: self.fronts.status()[0].waiting == 1)
        self.wake()
        self.assertFalse(select.select([sock], [], [], 0.05)[0])      # the service is not up yet
        for _ in range(2):
            self.assertEqual([blocker.detail['open'] for blocker in self.tick()], [1])
        service.up()
        self.assertEqual(self.parts(read_all(sock))[0], 200)
        self.assertEqual(len(service.received), 1)
        self.assertIn(b'Content-Length: 5\r\n', service.received[0])
        self.assertTrue(service.received[0].endswith(b'\r\n\r\nhello'))

    def test_an_incomplete_or_huge_request_wakes_nothing(self) -> None:
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN, max_body=10))
        self.assertEqual(self.ask('POST /run', 'Content-Length: 11', body=b'x' * 11)[0], 413)
        chunked = 'Transfer-Encoding: chunked'
        self.assertEqual(self.ask('POST /run', chunked, body=b'b\r\n' + b'x' * 11)[0], 413)
        self.assertEqual(self.ask('POST /run', 'Content-Length: 5', body=b'x')[0], 408)
        self.assertEqual(self.ask('POST /run', chunked, body=b'zz\r\n')[0], 400)
        self.assertEqual(self.demands(), [])

    def test_a_body_that_trickles_in_is_measured_as_a_whole(self) -> None:
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Content-Length: 40')
        with suppress(OSError):
            for _ in range(40):
                if select.select([sock], [], [], 0.03)[0]:
                    break
                sock.sendall(b'x')
        self.assertEqual((self.parts(read_all(sock))[0], self.demands()), (408, []))

    def test_a_client_that_leaves_is_forgotten(self) -> None:
        service = self.service()
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Content-Length: 1', body=b'x')
        until(self.waiting)
        sock.close()
        self.assert_nobody_left()
        self.wake()
        service.up()
        self.assertEqual(self.ask('GET /x')[0], 200)
        self.assertEqual([one[:6] for one in service.received], [b'GET /x'])

    def test_waiting_ends(self) -> None:
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN, wait_s=60.0))
        sock = self.send('POST /run', 'Accept: application/json')
        until(lambda: self.fronts.status()[0].waiting)
        self.clock.jump(61)
        status, _, body = self.parts(read_all(sock))
        self.assertEqual(status, 503)
        self.assertIn('is over', json.loads(body)['text'])

    def test_a_running_guest_with_a_silent_service_is_named_as_such(self) -> None:
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN, guest=4001, wait_s=60.0))
        sock = self.send('POST /run')
        until(lambda: self.fronts.status()[0].waiting)
        self.wake()
        self.guests = {4001: 'running'}
        self.tick()
        self.clock.jump(61)
        self.assertIn(b'Its guest is running, but the service does not answer', read_all(sock))

    def test_the_memory_for_waiting_requests_is_limited(self) -> None:
        self.limits = replace(QUICK, held_bytes=0)
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN, max_body=10))
        self.send('POST /run', 'Content-Length: 6', body=b'x' * 6)
        until(self.waiting)
        self.assertIn(b'Too many', self.ask('POST /run', 'Content-Length: 6', body=b'x' * 6)[2])
        self.assertEqual(self.fronts.status()[0].ignored, {'full': 1})

    def test_many_at_once_make_one_demand_and_all_are_served(self) -> None:
        service = self.service()
        self.front(self.http(service, mode='hold'))
        socks = [self.send('GET /', *PAGE) for _ in range(50)]
        until(lambda: self.fronts.status()[0].waiting == 50)
        self.assertEqual((len(self.demands()), self.nudges), (1, 1))
        self.wake()
        service.up()
        self.assertEqual({self.parts(read_all(sock))[0] for sock in socks}, {200})
        self.assertEqual(len(service.received), 50)


class HeldStreams(HttpCase):
    def test_a_streaming_held_request_gets_heartbeats_then_the_answer(self) -> None:
        def streaming(sock: socket.socket, service: FakeService) -> None:
            request = read_request(sock)
            if b'User-Agent: hostnap\r\n' not in request:
                service.received.append(request)
            sock.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                         b'\r\ndata: one\n\ndata: two\n\n')

        self.limits = replace(QUICK, heartbeat_s=0.05)
        service = self.service(streaming)
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Accept: text/event-stream', 'Content-Length: 2', body=b'hi')
        got = read_marked(sock, b'\r\n\r\n')
        head, _, left = got.partition(b'\r\n\r\n')
        self.assertTrue(head.startswith(b'HTTP/1.1 200 OK\r\n'))    # the head, while it sleeps
        self.assertIn(b'Content-Type: text/event-stream', head)
        self.assertIn(b'Cache-Control: no-store', head)
        self.assertIn(b'Connection: close', head)
        beat = read_marked(sock, b'\n\n')
        self.assertRegex(left + beat, rb'\A: titan is starting[^\n]*\n\n')
        self.wake()
        service.up()
        seen = got + beat + read_all(sock)
        self.assertIn(b'data: one\n\n', seen)                       # the service's stream, here too
        self.assertIn(b'data: two\n\n', seen)
        self.assertEqual(len(service.received), 1)
        self.assertIn(b'Content-Length: 2\r\n', service.received[0])
        self.assertTrue(service.received[0].endswith(b'hi'))
        self.assert_nobody_left()

    def chunked(self, *pieces: bytes) -> FakeService:
        """A service that answers a stream in chunks, as most do for an HTTP/1.1 request."""
        def answer(sock: socket.socket, service: FakeService) -> None:
            request = read_request(sock)
            if b'User-Agent: hostnap\r\n' in request:
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
                return
            service.received.append(request)
            sock.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                         b'Transfer-Encoding: chunked\r\n\r\n')
            for piece in pieces:
                sock.sendall(piece)

        return self.service(answer)

    def test_a_chunked_answer_of_the_service_arrives_without_the_chunk_marks(self) -> None:
        """The open stream has no chunks, so the marks between them would be read as events."""
        service = self.chunked(b'b\r\ndata: one\n\n\r\n', b'b\r\ndata: ', b'two\n\n\r\n0\r\n\r\n')
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Accept: text/event-stream', 'Content-Length: 2', body=b'hi')
        read_marked(sock, b'\r\n\r\n')
        self.wake()
        service.up()
        self.assertEqual(read_all(sock), b'data: one\n\ndata: two\n\n')
        self.assert_nobody_left()

    def test_a_chunked_answer_that_stops_before_its_end_is_said_in_the_stream(self) -> None:
        service = self.chunked(b'b\r\ndata: one\n\n\r\n', b'b\r\ndata: ')
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Accept: text/event-stream', 'Content-Length: 2', body=b'hi')
        read_marked(sock, b'\r\n\r\n')
        self.wake()
        service.up()
        seen = read_all(sock)
        self.assertTrue(seen.startswith(b'data: one\n\n'))
        self.assertIn(b'closed the stream in the middle', seen)
        self.assert_nobody_left()

    def test_a_doubled_login_header_of_a_trusted_proxy_is_refused_before_anything_wakes(self) -> None:
        """Not after the wake, and not after the head of a stream has gone out."""
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN),
                   rules=HeaderRules(trusted=(ip_network('127.0.0.0/8'),)))
        for accept in ('text/event-stream', 'application/json'):
            status, _, _ = self.ask('POST /run', f'Accept: {accept}', 'Remote-User: ada', 'Remote-User: eve',
                                    'Content-Length: 2', body=b'hi')
            self.assertEqual(status, 400)
        self.assertEqual((self.demands(), self.nudges), ([], 0))

    def test_a_plain_held_request_waits_in_silence(self) -> None:
        self.limits = replace(QUICK, heartbeat_s=0.02)
        service = self.service()
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Content-Length: 2', body=b'hi')
        until(self.waiting)
        sock.settimeout(0.3)
        with self.assertRaises(TimeoutError):
            sock.recv(65536)          # nothing is said until the service answers
        self.wake()
        service.up()
        self.assertEqual(self.parts(read_all(sock))[0], 200)

    def test_a_failed_wake_ends_an_open_stream_with_an_error_event(self) -> None:
        with self.store.tx() as tx:
            state = holds.demand(tx, 'front:other', 'x', explicit=False)
            holds.withdraw(tx, state.demand.id)
        self.front(self.http(self.service(), mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Accept: text/event-stream', 'Content-Length: 2', body=b'hi')
        seen = read_all(sock)
        head, _, body = seen.partition(b'\r\n\r\n')
        self.assertTrue(head.startswith(b'HTTP/1.1 200 OK\r\n'))
        self.assertIn(b'Content-Type: text/event-stream', head)
        self.assertEqual(seen.count(b'HTTP/1.1'), 1)          # no second status line
        event, done = body.strip().split(b'\n\n')
        said = json.loads(event.removeprefix(b'data: '))
        self.assertIn('held back', said['error']['message'])
        self.assertEqual((said['error']['type'], done), ('upstream_error', b'data: [DONE]'))
        self.assertEqual(self.fronts.status()[0].ignored, {'refused': 1})

    def test_a_broken_service_answer_ends_an_open_stream_with_an_error_event(self) -> None:
        relaid = threading.Event()

        def answer(sock: socket.socket, service: FakeService) -> None:
            request = read_request(sock)
            if b'User-Agent: hostnap\r\n' in request:
                sock.sendall(b'HTTP/1.1 200 OK\r\n\r\n')     # good enough to be ready
                return
            service.received.append(request)
            if request.startswith(b'POST /bad'):
                sock.sendall(b'HTTP/1.1 500 Broken\r\nContent-Length: 8\r\n\r\nERRORPAGE')
                return
            sock.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                         b'\r\ndata: one\n\n')
            relaid.wait(5)          # until the front has copied the first event
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b'\1\0\0\0\0\0\0\0')

        service = self.service(answer, up=True)
        self.front(self.http(service, mode='hold', wake_paths=(*RUN, ('POST', '/bad'), ('POST', '/cut'))))
        bad = self.send('POST /bad', 'Accept: text/event-stream')
        good = self.send('POST /cut', 'Accept: text/event-stream')
        until(lambda: self.fronts.status()[0].waiting == 2)
        self.wake()
        seen = read_all(bad)
        self.assertEqual(seen.count(b'HTTP/1.1'), 1)          # the 500 is not passed on
        self.assertIn(b'answered 500', seen)
        self.assertNotIn(b'ERRORPAGE', seen)
        first = read_marked(good, b'data: one\n\n')           # the first event was copied
        relaid.set()
        cut = first + read_all(good)
        self.assertEqual(cut.count(b'HTTP/1.1'), 1)
        self.assertIn(b'closed the stream in the middle', cut)
        self.assert_nobody_left()

    def test_a_client_that_leaves_during_the_heartbeats_is_forgotten(self) -> None:
        self.limits = replace(QUICK, heartbeat_s=0.02)
        service = self.service()
        self.front(self.http(service, mode='hold', wake_paths=RUN))
        sock = self.send('POST /run', 'Accept: text/event-stream', 'Content-Length: 2', body=b'hi')
        read_marked(sock, b'\r\n\r\n')
        read_marked(sock, b'\n\n')
        sock.close()
        self.assert_nobody_left()
        self.wake()
        service.up()
        self.assertEqual(self.ask('GET /x')[0], 200)
        self.assertEqual([one[:6] for one in service.received], [b'GET /x'])


class Limits(HttpCase):
    phase = Phase.AWAKE

    def test_slow_and_oversized_heads(self) -> None:
        self.front(self.http(self.service()))
        sock = self.connect()
        sock.sendall(b'GET / HT')
        self.assertEqual(self.parts(read_all(sock))[0], 408)
        self.assertEqual(self.ask('GET /', 'X: ' + 'x' * 40_000)[0], 431)
        self.assertEqual(self.ask('GET /', 'Bad header : x')[0], 400)
        self.assertEqual(self.fronts.status()[0].ignored, {'malformed': 3})

    def test_the_limit_holds_however_the_head_is_cut(self) -> None:
        self.front(self.http(self.service()))
        sock, pause = self.connect(), threading.Event()
        head = b'GET / HTTP/1.1\r\nX: ' + b'x' * 40_000 + b'\r\n\r\n'
        for part in (head[:20_000], head[20_000:]):
            sock.sendall(part)
            pause.wait(0.05)
        self.assertEqual(self.parts(read_all(sock))[0], 431)

    def test_a_slow_head_is_measured_as_a_whole(self) -> None:
        self.front(self.http(self.service()))
        sock = self.connect()
        pause = threading.Event()
        with suppress(OSError):
            for _ in range(200):
                sock.sendall(b'x')
                if select.select([sock], [], [], 0.02)[0]:
                    break
                pause.wait(0.001)
        self.assertEqual(self.parts(read_all(sock))[0], 408)

    def test_connections_over_the_limit_are_closed(self) -> None:
        self.front(self.http(self.service(), max_connections=2))
        first, _second = self.connect(), self.connect()
        until(lambda: len(self.relay().visits()) == 2)
        self.assertEqual(read_all(self.connect()), b'')
        first.close()
        until(lambda: len(self.relay().visits()) < 2)
        self.assertEqual(self.ask('GET /x')[0], 503)
        self.assertEqual(self.fronts.status()[0].ignored['full'], 1)

    def test_a_stalled_upload_does_not_keep_its_place(self) -> None:
        service = self.service(up=True)
        self.front(self.http(service))
        self.assertEqual(self.ask('POST /x', 'Content-Length: 9', body=b'x')[0], 408)
        self.assert_nobody_left()

    def test_a_mistake_ends_one_connection_and_quotes_nothing(self) -> None:
        self.front(self.http(self.service()))
        with mock.patch('hostnap.fronts.http.judge', side_effect=ValueError('Cookie: private')), \
                self.assertLogs('hostnap.fronts', 'ERROR') as logged:
            self.assertEqual(read_all(self.send('GET /')), b'')
            self.assert_nobody_left()
        self.assertIn('ValueError', logged.output[0])
        self.assertNotIn('private', logged.output[0])
        self.assertEqual(self.ask('GET /')[0], 503)

    def test_states_for_the_status(self) -> None:
        service = self.service()
        self.front(self.http(service))
        self.assertIs(self.fronts.status()[0].state, State.UNCHECKED)
        self.ask('GET /x')
        self.assertIs(self.fronts.status()[0].state, State.UNAVAILABLE)
        service.up()
        until(lambda: self.ask('GET /x')[0] == 200)
        self.assertIs(self.fronts.status()[0].state, State.READY)
        self.set_phase(Phase.UNKNOWN)
        service.down()
        self.ask('GET /x')
        self.assertIs(self.fronts.status()[0].state, State.UNAVAILABLE)


if __name__ == '__main__':
    unittest.main()
