import errno
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from hostnap import system
from hostnap.model import BadConfig, HostnapError, Refused, Unavailable
from hostnap.ports import Finished
from hostnap.system import (
    HttpsTransport,
    ProcessRunner,
    SystemClock,
    SystemNetwork,
    normal_fingerprint,
    server_fingerprint,
)

TLS = Path(__file__).parent / 'tls'
SECRET = 'PVEAPIToken=hostnap@pve!controller=11111111-2222-3333-4444-555555555555'
OK = b'HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n{"data":1}'


class FakeRunner:
    def __init__(self, *answers: Finished | Unavailable) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def run(self, argv, *, stdin='', env=None, timeout_s=20.0):
        self.calls.append(list(argv))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Server:
    """A real server on loopback that notes every byte it receives after the handshake."""

    def __init__(self, respond: Callable[[int], bytes], certificate: str = 'server.pem') -> None:
        self.respond = respond          # gets the number of the request; b'' closes without an answer
        self.connections = 0
        self._clients: list[HttpsTransport] = []
        self.requests: list[bytes] = []
        self._context = None
        if certificate:
            self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._context.load_cert_chain(TLS / certificate)
        self._listener = socket.create_server(('127.0.0.1', 0))
        self.port = self._listener.getsockname()[1]
        self.url = f'{"https" if certificate else "http"}://127.0.0.1:{self.port}'
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def __enter__(self) -> 'Server':
        return self

    def transport(self, **options) -> HttpsTransport:
        """A client that is closed together with the server."""
        self._clients.append(HttpsTransport(self.url, **options))
        return self._clients[-1]

    def __exit__(self, *_: object) -> None:
        for client in self._clients:
            client.close()
        self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(5)

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._talk, args=[connection], daemon=True).start()

    def _talk(self, connection: socket.socket) -> None:
        connection.settimeout(5)
        try:
            if self._context:
                connection = self._context.wrap_socket(connection, server_side=True)
            while self._answer(connection):
                pass
        except OSError:
            pass
        finally:
            connection.close()

    def _answer(self, connection: socket.socket) -> bool:
        data = connection.recv(65536)
        if not data:
            return False
        length = re.search(rb'content-length: (\d+)', data.lower())
        while len(data.partition(b'\r\n\r\n')[2]) < int(length[1] if length else 0):
            data += connection.recv(65536)
        self.requests.append(data)
        answer = self.respond(len(self.requests))
        connection.sendall(answer)
        return bool(answer) and b'connection: close' not in answer.lower()


def pin(name: str = 'server.pem') -> str:
    der = ssl.PEM_cert_to_DER_cert('-----BEGIN CERTIFICATE' + (TLS / name).read_text().split(
        '-----BEGIN CERTIFICATE')[1])
    return system.hashlib.sha256(der).hexdigest()


class Pinning(unittest.TestCase):
    def test_a_wrong_pin_stops_before_a_single_byte_is_sent(self) -> None:
        with Server(lambda n: OK) as server:
            transport = server.transport(pins=['00' * 32], name='titan')
            with self.assertRaises(Unavailable) as caught:
                transport.request('GET', '/x', headers={'Authorization': SECRET})
        self.assertEqual(('pin_mismatch', False), (caught.exception.code, caught.exception.sent))
        self.assertEqual([], server.requests)
        self.assertIn(system.shown_fingerprint(pin()), caught.exception.hint)

    def test_any_of_several_pins_is_accepted_in_any_spelling(self) -> None:
        spelled = 'SHA256:' + system.shown_fingerprint(pin())
        with Server(lambda n: OK) as server:
            transport = server.transport(pins=['00' * 32, spelled])
            self.assertEqual({'data': 1}, transport.request('GET', '/x').body)
        self.assertEqual(pin(), transport.fingerprint)

    def test_a_pin_that_is_not_sha256_is_refused(self) -> None:
        for text in ('', 'ab' * 20, 'zz' * 32):
            with self.subTest(text), self.assertRaises(BadConfig):
                normal_fingerprint(text)

    def test_the_fingerprint_can_be_read_for_confirmation(self) -> None:
        with Server(lambda n: OK) as server:
            self.assertEqual(pin(), normal_fingerprint(server_fingerprint(server.url)))
        self.assertEqual([], server.requests)


class Authority(unittest.TestCase):
    def ask(self, certificate: str, **trust: str) -> object:
        with Server(lambda n: OK, certificate) as server:
            try:
                return server.transport(**trust).request(
                    'GET', '/x', headers={'Authorization': SECRET}).body
            finally:
                self.seen = server.requests

    def refused(self, certificate: str, **trust: str) -> Unavailable:
        with self.assertRaises(Unavailable) as caught:
            self.ask(certificate, **trust)
        self.assertFalse(caught.exception.sent)
        self.assertEqual([], self.seen)
        return caught.exception

    def test_an_old_proxmox_ca_without_key_usage_works(self) -> None:
        self.assertEqual({'data': 1}, self.ask('server.pem', ca_file=str(TLS / 'ca.pem')))

    @unittest.skipIf(sys.version_info < (3, 13), 'the strict default came with Python 3.13')
    def test_that_ca_would_fail_with_the_defaults_of_python(self) -> None:
        with Server(lambda n: OK) as server, self.assertRaises(ssl.SSLCertVerificationError):
            strict = ssl.create_default_context(cafile=str(TLS / 'ca.pem'))
            with socket.create_connection(('127.0.0.1', server.port)) as sock:
                strict.wrap_socket(sock, server_hostname='127.0.0.1')

    def test_a_certificate_for_another_name_is_refused(self) -> None:
        self.assertEqual('certificate', self.refused('renamed.pem', ca_file=str(TLS / 'ca.pem')).code)

    def test_system_trust_refuses_an_unknown_authority(self) -> None:
        self.assertEqual('certificate', self.refused('server.pem').code)

    def test_a_vanished_ca_file_is_one_failed_read(self) -> None:
        with tempfile.TemporaryDirectory() as folder, Server(lambda n: OK) as server:
            path = Path(folder) / 'ca.pem'
            transport = server.transport(ca_file=str(path))
            with self.assertRaises(Unavailable) as caught:
                transport.request('GET', '/x')
            self.assertEqual(('ca_file', False), (caught.exception.code, caught.exception.sent))
            path.write_bytes((TLS / 'ca.pem').read_bytes())
            self.assertEqual(200, transport.request('GET', '/x').status)

    def test_addresses_that_would_leak_or_confuse_are_refused(self) -> None:
        for url in ('http://192.0.2.20:8006', 'https://user:word@192.0.2.20', 'https://192.0.2.20/api2',
                    '192.0.2.20:8006', 'https://192.0.2.20:99999', 'ftp://127.0.0.1'):
            with self.subTest(url), self.assertRaises(BadConfig) as caught:
                HttpsTransport(url)
            self.assertNotIn('word@', str(caught.exception))
        with self.assertRaises(BadConfig):
            HttpsTransport('https://192.0.2.20', pins=[pin()], ca_file='/ca.pem')


class Requests(unittest.TestCase):
    """Plain HTTP on loopback; the code after the handshake is the same."""

    def failure(self, respond: Callable[[int], bytes], method: str = 'GET', timeout_s: float = 5.0,
                **options: int) -> tuple[Unavailable, Server]:
        with Server(respond, '') as server, self.assertRaises(Unavailable) as caught:
            server.transport(**options).request(
                method, '/x', headers={'Authorization': SECRET}, timeout_s=timeout_s)
        self.assertNotIn('1111', str(caught.exception) + caught.exception.hint)
        return caught.exception, server

    def test_without_encryption_a_digest_may_be_sent_but_no_password(self) -> None:
        with (Server(lambda n: OK, '') as server,
              mock.patch.object(system, '_is_loopback', return_value=False)):
            with self.assertRaises(BadConfig):
                HttpsTransport(server.url)
            transport = server.transport(plain_http=True)
            for headers in ({'authorization': SECRET}, {'Authorization': 'Basic eDp5'},
                            {'Cookie': 'a=b'}, {'X-Auth-Token': 'x'}):
                with self.subTest(headers), self.assertRaises(Refused) as caught:
                    transport.request('GET', '/x', headers=headers)
                self.assertNotIn('1111', str(caught.exception))
            self.assertEqual(0, server.connections)
            digest = {'Authorization': 'Digest username="admin", response="00"'}
            self.assertEqual(200, transport.request('GET', '/x', headers=digest).status)
            self.assertEqual(200, transport.request('GET', '/x').status)

    def test_query_form_and_json(self) -> None:
        with Server(lambda n: OK, '') as server:
            transport = server.transport()
            transport.request('GET', '/x', {'a': True, 'b': 'c d', 'none': None})
            transport.request('POST', '/x', {'a': False, 'n': 3})
            transport.request('PATCH', '/x', {'a': False}, headers={'Content-Type': 'application/json'})
            transport.request('POST', '/x')
        get, form, json_body, empty = server.requests
        self.assertTrue(get.startswith(b'GET /x?a=1&b=c+d HTTP/1.1\r\n'))
        self.assertTrue(form.endswith(b'\r\n\r\na=0&n=3'))
        self.assertIn(b'application/x-www-form-urlencoded', form)
        self.assertTrue(json_body.endswith(b'\r\n\r\n{"a": false}'))
        self.assertIn(b'Content-Length: 0\r\n', empty)

    def test_gets_share_a_connection_and_a_closed_one_is_replaced_once(self) -> None:
        # The third request finds the connection closed, as pveproxy does with an idle one.
        with Server(lambda n: b'' if n == 3 else OK, '') as server:
            transport = server.transport()
            for _ in range(2):
                transport.request('GET', '/x')
            self.assertEqual(1, server.connections)
            self.assertEqual(200, transport.request('GET', '/x').status)
        self.assertEqual((2, 4), (server.connections, len(server.requests)))

    def test_a_get_on_a_new_connection_is_not_repeated(self) -> None:
        error, server = self.failure(lambda n: b'')
        self.assertEqual(('closed', True, 1), (error.code, error.sent, len(server.requests)))

    def test_a_post_never_uses_a_kept_connection_and_is_never_repeated(self) -> None:
        with Server(lambda n: b'' if n == 2 else OK, '') as server:
            transport = server.transport()
            transport.request('GET', '/x')
            with self.assertRaises(Unavailable) as caught:
                transport.request('POST', '/x')
        self.assertTrue(caught.exception.sent)
        self.assertEqual((2, 2), (server.connections, len(server.requests)))

    def test_a_595_without_length_is_an_answer(self) -> None:
        with Server(lambda n: b'HTTP/1.1 595 No route to host\r\nConnection: close\r\n\r\n', '') as server:
            answer = server.transport().request('GET', '/x')
        self.assertEqual((595, 'No route to host', None), (answer.status, answer.reason, answer.body))

    def test_a_redirect_is_returned_and_not_followed(self) -> None:
        with Server(lambda n: b'HTTP/1.1 302 Found\r\nLocation: /y\r\nContent-Length: 0\r\n\r\n',
                    '') as server:
            answer = server.transport().request('GET', '/x', headers={'Authorization': SECRET})
        self.assertEqual((302, '/y'), (answer.status, answer.headers['location']))
        self.assertEqual(1, len(server.requests))

    def test_an_answer_above_the_limit_is_refused(self) -> None:
        body = b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n' + b'1' * 2000
        error, _ = self.failure(lambda n: body, max_answer_bytes=1000)
        self.assertEqual(('too_large', True), (error.code, error.sent))

    def test_a_truncated_answer_is_no_answer(self) -> None:
        error, _ = self.failure(
            lambda n: b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 99\r\n\r\n[1]')
        self.assertEqual(('closed', True), (error.code, error.sent))

    def test_the_limit_covers_a_server_that_drips(self) -> None:
        stop = threading.Event()

        def drip() -> None:
            sock, _ = listener.accept()
            with sock:
                sock.sendall(b'HTTP/1.1 200 OK\r\n')
                while not stop.wait(0.05):
                    try:
                        sock.sendall(b'X-Pad: 1\r\n')
                    except OSError:
                        return

        with socket.create_server(('127.0.0.1', 0)) as listener:
            thread = threading.Thread(target=drip, daemon=True)
            thread.start()
            began = time.monotonic()
            with self.assertRaises(Unavailable) as caught:
                HttpsTransport(f'http://127.0.0.1:{listener.getsockname()[1]}').request(
                    'GET', '/x', timeout_s=0.5)
            stop.set()
            thread.join(5)
        self.assertEqual(('timeout', True), (caught.exception.code, caught.exception.sent))
        self.assertLess(time.monotonic() - began, 3)

    def test_no_connection_means_not_sent(self) -> None:
        with socket.create_server(('127.0.0.1', 0)) as listener:
            port = listener.getsockname()[1]
        with self.assertRaises(Unavailable) as caught:
            HttpsTransport(f'https://127.0.0.1:{port}').request('POST', '/x')
        self.assertEqual(('unreachable', False), (caught.exception.code, caught.exception.sent))

    def test_not_json_and_not_finite_have_no_body(self) -> None:
        for body in (b'<html>', b'{"uptime":NaN}', b'', b'[' * 100_000):
            answer = b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s' % (len(body), body)
            with self.subTest(body[:20]), Server(lambda n, answer=answer: answer, '') as server:
                self.assertIsNone(server.transport().request('GET', '/x').body)

    def test_a_secret_with_a_line_break_is_refused_without_repeating_it(self) -> None:
        with self.assertRaises(BadConfig) as caught:
            HttpsTransport('https://127.0.0.1').request('GET', '/x', headers={'Authorization': SECRET + '\n'})
        self.assertNotIn('1111', str(caught.exception))
        with self.assertRaises(BadConfig):
            HttpsTransport('https://127.0.0.1').request('GET', '/x y')


class Processes(unittest.TestCase):
    def setUp(self) -> None:
        self.run_ = ProcessRunner().run

    def test_output_status_input_and_environment(self) -> None:
        with mock.patch.dict(os.environ, {'LEAK': 'x'}):
            done = self.run_(['sh', '-c', 'cat; echo "$ADDED,$LEAK,$PWD" >&2; exit 3'],
                             stdin='héllo', env={'ADDED': 'yes'})
        self.assertEqual(Finished(3, 'héllo', 'yes,,/\n'), done)

    def test_large_input_and_output_do_not_block_each_other(self) -> None:
        self.assertEqual(300_000, len(self.run_(['cat'], stdin='x' * 300_000).out))

    def test_there_is_no_shell(self) -> None:
        self.assertEqual('$HOME; true\n', self.run_(['echo', '$HOME; true']).out)

    def test_the_limit_ends_the_whole_group_and_keeps_the_output(self) -> None:
        began = time.monotonic()
        done = self.run_(['sh', '-c', 'sleep 60 & echo $!; wait'], timeout_s=0.5)
        self.assertIsNone(done.code)
        self.assertLess(time.monotonic() - began, 5)
        self.assert_gone(int(done.out))

    def test_a_child_left_behind_neither_delays_nor_survives(self) -> None:
        began = time.monotonic()
        done = self.run_(['sh', '-c', 'sleep 60 & echo $!'], timeout_s=20)
        self.assertEqual(0, done.code)
        self.assertLess(time.monotonic() - began, 5)
        self.assert_gone(int(done.out))

    def test_a_process_that_left_the_group_does_not_block(self) -> None:
        began = time.monotonic()
        self.assertEqual('done\n', self.run_(['sh', '-c', 'setsid sleep 3 & echo done'], timeout_s=20).out)
        self.assertLess(time.monotonic() - began, 2.5)

    def assert_gone(self, pid: int) -> None:
        for _ in range(500):
            try:
                state = Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[0]
            except (FileNotFoundError, ProcessLookupError):     # the latter: gone while reading
                return
            if state == 'Z':    # dead; nobody in this container collects orphans
                return
            time.sleep(0.01)
        self.fail(f'process {pid} still runs')

    def test_a_missing_program_is_named_without_its_arguments(self) -> None:
        with self.assertRaises(Unavailable) as caught:
            self.run_(['/no/such/program', 'secret-argument'], env={'PASSWORD': 'secret-value'})
        self.assertFalse(caught.exception.sent)
        self.assertIn('/no/such/program', str(caught.exception))
        self.assertNotIn('secret', str(caught.exception) + caught.exception.hint)

    def test_endless_output_is_stopped_and_not_passed_on(self) -> None:
        with self.assertRaises(Unavailable) as caught:
            self.run_(['yes', 'secret'])
        self.assertNotIn('secret', str(caught.exception))


class Names(unittest.TestCase):
    """Host names: the lookup and each address count towards the one limit of the call."""

    def setUp(self) -> None:
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.lookups = 0

    def resolver(self, *addresses: tuple[str, int], hangs: bool = False):
        """``socket.getaddrinfo`` for the name titan.example; numeric addresses stay real."""
        real = socket.getaddrinfo

        def lookup(host, port, *args, **options):
            if options.get('flags') == socket.AI_NUMERICHOST:
                return real(host, port, *args, **options)
            self.lookups += 1
            if hangs:
                self.release.wait(30)
            if not addresses:
                raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', address) for address in addresses]
        return mock.patch.object(socket, 'getaddrinfo', lookup)

    def silent(self) -> tuple[str, int]:
        """A loopback address that never answers: the queue of the listener is full."""
        listener = socket.create_server(('127.0.0.1', 0), backlog=0)
        self.addCleanup(listener.close)
        for _ in range(3):
            filler = socket.socket()
            self.addCleanup(filler.close)
            filler.setblocking(False)
            filler.connect_ex(listener.getsockname())
        return listener.getsockname()

    def limited(self, seconds: float, act: Callable[[], object]) -> object:
        began = time.monotonic()
        try:
            return act()
        except Unavailable as error:
            return error
        finally:
            self.assertLess(time.monotonic() - began, seconds + 0.5)

    def calls(self, limit_s: float) -> list[object]:
        """The outcome of every call that takes a host name."""
        url = 'https://titan.example:8006'
        return [self.limited(limit_s, act) for act in (
            lambda: SystemNetwork(FakeRunner()).port_open('titan.example', 8006, timeout_s=limit_s),
            lambda: HttpsTransport(url).request('POST', '/x', timeout_s=limit_s),
            lambda: server_fingerprint(url, timeout_s=limit_s))]

    def test_a_name_server_that_is_silent_costs_the_limit_and_proves_nothing(self) -> None:
        with self.resolver(hangs=True):
            answer, request, fingerprint = self.calls(0.3)
            self.assertIsNone(answer, 'silence of the name server is not silence of the host')
            self.assertEqual(('unreachable', False), (request.code, request.sent))
            self.assertIn('name', str(request))
            self.assertFalse(fingerprint.sent)
            self.assertEqual(1, self.lookups, 'one thread for each call would pile up')
            self.release.set()

    def test_an_unknown_name_proves_nothing(self) -> None:
        with self.resolver():
            self.assertIsNone(SystemNetwork(FakeRunner()).port_open('titan.example', 8006))
        with mock.patch.object(threading, 'excepthook') as crashed:
            self.assertIsNone(SystemNetwork(FakeRunner()).port_open('x' * 70 + '.example', 8006))
        crashed.assert_not_called()

    def test_several_silent_addresses_share_the_limit(self) -> None:
        silent = self.silent()
        with self.resolver(silent, silent, silent):
            answer, request, _ = self.calls(0.6)
        self.assertIs(False, answer)
        self.assertEqual(('timeout', False), (request.code, request.sent))

    def test_a_silent_address_does_not_hide_the_next(self) -> None:
        with Server(lambda n: OK) as server, self.resolver(self.silent(), ('127.0.0.1', server.port)):
            self.assertIs(True, SystemNetwork(FakeRunner()).port_open('titan.example', 1, timeout_s=1.0))
            self.assertEqual(pin(), normal_fingerprint(server_fingerprint('https://titan.example', 2.0)))

    def test_the_handshake_may_use_all_the_time_that_is_left(self) -> None:
        class Slow(Server):
            def _talk(self, connection: socket.socket) -> None:
                threading.Event().wait(0.6)
                super()._talk(connection)

        with Slow(lambda n: OK) as server, \
                self.resolver(('127.0.0.1', server.port), self.silent(), self.silent()):
            self.assertEqual(pin(), normal_fingerprint(server_fingerprint('https://titan.example', 1.5)))

    def test_a_name_that_changed_is_looked_up_again(self) -> None:
        network = SystemNetwork(FakeRunner())
        with Server(lambda n: OK, '') as server:
            with self.resolver():
                self.assertIsNone(network.port_open('titan.example', 8006))
            with self.resolver(('127.0.0.1', server.port)):
                self.assertIs(True, network.port_open('titan.example', 8006))


class ClockTest(unittest.TestCase):
    def test_boot_id_is_plain_hex_and_stable(self) -> None:
        clock = SystemClock(FakeRunner())
        self.assertRegex(clock.boot_id(), r'^[0-9a-f]{32}$')
        self.assertEqual(clock.boot_id(), clock.boot_id())

    def test_a_malformed_boot_id_is_an_error(self) -> None:
        for text in ('', 'x' * 32, 'ab' * 15):
            with self.subTest(text), mock.patch('builtins.open', mock.mock_open(read_data=text)), \
                    self.assertRaises(HostnapError):
                SystemClock(FakeRunner()).boot_id()

    def setUp(self) -> None:
        mark = mock.patch.object(system, 'TIMESYNCD_MARK', '/nonexistent/synchronized')
        mark.start()
        self.addCleanup(mark.stop)

    def test_synchronised_follows_the_error_estimate_of_the_kernel(self) -> None:
        for error_us, expected in ((900, True), (15_999_999, True), (16_000_000, False)):
            with self.subTest(error_us), mock.patch.object(system, '_clock_error_us', lambda e=error_us: e):
                self.assertIs(expected, SystemClock(FakeRunner()).synchronised())

    def test_a_clock_that_was_set_once_stays_trusted_without_its_source(self) -> None:
        """The estimate of the kernel grows to its limit in about nine hours without a time source."""
        errors = [900, 16_000_000, 16_000_000]
        clock = SystemClock(FakeRunner())
        with mock.patch.object(system, '_clock_error_us', lambda: errors.pop(0)):
            self.assertEqual([clock.synchronised() for _ in range(3)], [True, True, True])
        self.assertEqual(errors, [16_000_000, 16_000_000], 'not asked again')

    def test_the_mark_of_timesyncd_says_that_the_clock_was_set_since_the_start(self) -> None:
        """A hostnapd that is restarted while the source is away finds it."""
        with mock.patch.object(system, '_clock_error_us', lambda: 16_000_000):
            self.assertIs(SystemClock(FakeRunner()).synchronised(), False)
            with mock.patch.object(system, 'TIMESYNCD_MARK', os.devnull):
                self.assertIs(SystemClock(FakeRunner()).synchronised(), True)

    def test_timedatectl_answers_where_the_kernel_may_not_be_asked(self) -> None:
        with mock.patch.object(system, '_clock_error_us', lambda: None):
            for answer, expected in ((Finished(0, 'yes\n', ''), True), (Finished(0, 'no\n', ''), False),
                                     (Finished(1, 'yes\n', ''), False), (Unavailable('none'), False)):
                with self.subTest(answer):
                    self.assertIs(expected, SystemClock(FakeRunner(answer)).synchronised())

    def test_the_kernel_can_be_asked(self) -> None:
        self.assertIn(type(system._clock_error_us()), (int, type(None)))


class NetworkTest(unittest.TestCase):
    def ping(self, answer: Finished | Unavailable) -> bool | None:
        return SystemNetwork(FakeRunner(answer)).ping('192.0.2.20')

    def test_only_real_silence_is_false(self) -> None:
        self.assertIs(True, self.ping(Finished(0, 'reply', '')))
        self.assertIs(False, self.ping(Finished(1, '', '')))
        self.assertIs(False, self.ping(Finished(1, 'Destination Host Unreachable', '')))
        broken = [Finished(2, '', 'ping: connect: Network is unreachable'), Finished(None, '', ''),
                  Finished(1, '', 'ping: sendmsg: Operation not permitted'), Unavailable('no ping')]
        for answer in broken:
            with self.subTest(answer):
                self.assertIsNone(self.ping(answer))

    def test_an_address_cannot_become_an_option(self) -> None:
        runner = FakeRunner(Finished(2, '', ''))
        SystemNetwork(runner).ping('-f')
        self.assertEqual(['--', '-f'], runner.calls[0][-2:])

    def test_port_open(self) -> None:
        network = SystemNetwork(FakeRunner())
        with socket.create_server(('127.0.0.1', 0)) as listener:
            port = listener.getsockname()[1]
            self.assertIs(True, network.port_open('127.0.0.1', port))
        self.assertIs(False, network.port_open('127.0.0.1', port))
        for number, expected in ((errno.EHOSTUNREACH, False), (errno.ENETUNREACH, None), (errno.EPERM, None)):
            with self.subTest(number), mock.patch.object(socket.socket, 'connect',
                                                         side_effect=OSError(number, 'x')):
                self.assertIs(expected, network.port_open('192.0.2.20', 8006))
        with mock.patch.object(socket.socket, 'connect', side_effect=TimeoutError):
            self.assertIs(False, network.port_open('192.0.2.20', 8006))

    def test_send_udp(self) -> None:
        network = SystemNetwork(FakeRunner())
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(('127.0.0.1', 0))
            receiver.settimeout(3)
            network.send_udp(b'wake', '127.0.0.1', receiver.getsockname()[1])
            self.assertEqual(b'wake', receiver.recv(100))
        with self.assertRaises(Unavailable) as caught:
            network.send_udp(b'wake', '127.0.0.1', 9, interface='nosuch0')
        self.assertFalse(caught.exception.sent)


if __name__ == '__main__':
    unittest.main()
