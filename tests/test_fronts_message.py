"""Reading requests without two meanings, and telling a wish from noise."""
from __future__ import annotations

import random
import unittest
from collections.abc import Callable
from functools import partial
from ipaddress import ip_network

from hostnap.fronts.classify import Verdict, first_message, is_work, judge, magic_mac
from hostnap.fronts.message import (
    AnswerHead,
    BadAnswer,
    BadRequest,
    Body,
    HeaderRules,
    Request,
    as_chunk,
    parse_request,
    request_for_service,
)

BROWSER = ('User-Agent: Mozilla/5.0 (X11; Linux x86_64)', 'Accept: text/html,application/xhtml+xml,*/*;q=0.8')
CLICK = ('Sec-Fetch-Mode: navigate', 'Sec-Fetch-Dest: document', 'Sec-Fetch-User: ?1')


def request(line: str, *headers: str, host: str = '192.0.2.5:8096') -> Request:
    return parse_request('\r\n'.join([f'{line} HTTP/1.1', f'Host: {host}', *headers, '', '']).encode())


class Parsing(unittest.TestCase):
    def test_a_request_is_kept_as_it_was_sent(self) -> None:
        found = request('POST /a//b/%2e%2e?x=1', 'X-Two: 1', 'x-two:  2 ', 'Content-Length: 12')
        self.assertEqual((found.method, found.target, found.length), ('POST', '/a//b/%2e%2e?x=1', 12))
        self.assertEqual(found.headers[1:3], (('X-Two', '1'), ('x-two', '2')))

    def test_what_can_be_read_in_two_ways_is_refused(self) -> None:
        for name, raw in {
            'folded line': b'GET / HTTP/1.1\r\nHost: a\r\nRemote-User: x\r\n y\r\n\r\n',
            'space before colon': b'GET / HTTP/1.1\r\nHost: a\r\nRemote-User : x\r\n\r\n',
            'bare line feed': b'GET / HTTP/1.1\r\nHost: a\nX: b\r\n\r\n',
            'bare carriage return': b'GET / HTTP/1.1\r\nHost: a\rX: b\r\n\r\n',
            'zero byte': b'GET / HTTP/1.1\r\nHost: a\x00b\r\n\r\n',
            'two lengths': b'POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\n',
            'length and chunks': b'POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 1\r\n'
                                 b'Transfer-Encoding: chunked\r\n\r\n',
            'signed length': b'POST / HTTP/1.1\r\nHost: a\r\nContent-Length: +1\r\n\r\n',
            'empty length': b'POST / HTTP/1.1\r\nHost: a\r\nContent-Length:\r\n\r\n',
            'other encoding': b'POST / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: gzip, chunked\r\n\r\n',
            'chunks in 1.0': b'POST / HTTP/1.0\r\nTransfer-Encoding: chunked\r\n\r\n',
            'length called a hop header': b'POST / HTTP/1.1\r\nHost: a\r\nConnection: Content-Length\r\n'
                                          b'Content-Length: 1\r\n\r\n',
            'two hosts': b'GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n',
            'two answers about the sender': b'GET / HTTP/1.1\r\nHost: a\r\nSec-Fetch-Site: same-origin\r\n'
                                            b'Sec-Fetch-Site: cross-site\r\n\r\n',
            'two kinds of use': b'GET / HTTP/1.1\r\nHost: a\r\nSec-Fetch-Mode: navigate\r\n'
                                b'Sec-Fetch-Mode: cors\r\n\r\n',
            'two purposes': b'GET / HTTP/1.1\r\nHost: a\r\nSec-Fetch-Dest: document\r\n'
                            b'Sec-Fetch-Dest: iframe\r\n\r\n',
            'two clicks': b'GET / HTTP/1.1\r\nHost: a\r\nSec-Fetch-User: ?1\r\nSec-Fetch-User: ?0\r\n\r\n',
            'no host': b'GET / HTTP/1.1\r\n\r\n',
            'other server': b'GET http://192.0.2.9/ HTTP/1.1\r\nHost: a\r\n\r\n',
            'tunnel': b'CONNECT a:1 HTTP/1.1\r\nHost: a\r\n\r\n',
            'not HTTP': b'\x16\x03\x01\r\n\r\n',
        }.items():
            with self.subTest(name), self.assertRaises(BadRequest):
                parse_request(raw)

    def test_a_request_without_a_version_is_refused(self) -> None:
        for raw in (b'GET /\r\n\r\n', b'GET / \r\n\r\n', b'GET / HTTP/0.9\r\n\r\n', b'HELLO\r\n\r\n'):
            with self.subTest(raw), self.assertRaises(BadRequest):
                parse_request(raw.replace(b'\r\n', b'\r\nHost: a\r\n', 1))


class Bodies(unittest.TestCase):
    def test_nothing_behind_the_body_is_taken(self) -> None:
        body = Body(5)
        self.assertEqual(body.feed(b'hel') + body.feed(b'loGET /second'), b'hello')
        self.assertTrue(body.done)

    def test_chunks_arrive_whole_however_they_are_cut(self) -> None:
        raw = b'5;name=x\r\nhello\r\n1\r\n!\r\n0\r\nTrailer: 1\r\n\r\nGET /second'
        for size in (1, 2, 3, 7, len(raw)):
            body, found = Body(None), b''
            for at in range(0, len(raw), size):
                found += body.feed(raw[at:at + size])
            self.assertEqual((found, body.done), (b'hello!', True), size)

    def test_broken_chunks_are_refused(self) -> None:
        for raw in (b'-5\r\n', b'0x5\r\n', b'\r\n', b'5\nhello', b'5\r\nhelloXX\r\n', b'5' * 2000,
                    b'0\r\n' + b'A: b\r\n' * 200):
            with self.subTest(raw[:20]), self.assertRaises(BadRequest):
                Body(None).feed(raw)

    def test_chunks_are_written_so_that_they_can_be_read(self) -> None:
        self.assertEqual(Body(None).feed(as_chunk(b'hello', last=False) + as_chunk(b'', last=True)), b'hello')
        self.assertEqual(as_chunk(b'', last=False), b'')     # an empty chunk would mean the end


class Hygiene(unittest.TestCase):
    def sent(self, *headers: str, rules: HeaderRules | None = None, held: int | None = None,
             line: str = 'GET /') -> str:
        return request_for_service(request(line, *headers), '192.0.2.7', rules or HeaderRules(),
                                   held=held).decode()

    def test_a_client_cannot_say_who_is_logged_in_or_where_it_comes_from(self) -> None:
        sent = self.sent('Remote-User: admin', 'REMOTE_USER: admin', 'X-Forwarded-User: admin',
                         'x-webauth-user: admin', 'Cf-Access-Jwt-Assertion: admin', 'X-Real-IP: 192.0.2.1',
                         'Forwarded: for=192.0.2.1', 'X-Forwarded-For: 192.0.2.1', 'Cookie: kept=1')
        self.assertNotIn('admin', sent)
        self.assertNotIn('192.0.2.1\r\n', sent)
        self.assertIn('\r\nX-Forwarded-For: 192.0.2.7\r\n', sent)
        self.assertIn('\r\nCookie: kept=1\r\n', sent)
        self.assertIn('\r\nHost: 192.0.2.5:8096\r\n', sent)

    def test_the_owner_decides_which_headers_are_stripped(self) -> None:
        sent = self.sent('X-Staff: 1', 'Remote-User: x', rules=HeaderRules(stripped=('X-Staff',)))
        self.assertNotIn('X-Staff', sent)
        self.assertIn('Remote-User', sent)

    def test_only_a_trusted_proxy_may_speak_for_others(self) -> None:
        rules = HeaderRules(trusted=(ip_network('192.0.2.7/32'),))
        sent = self.sent('Remote-User: ada', 'X-Forwarded-For: 198.51.100.4', 'X-Forwarded-Proto: https',
                         rules=rules)
        self.assertIn('Remote-User: ada', sent)
        self.assertLess(sent.index('X-Forwarded-For: 198.51.100.4'), sent.index('X-Forwarded-For: 192.0.2.7'))
        self.assertIn('X-Forwarded-Proto: https', sent)
        self.assertNotIn('Proto: http\r\n', sent)

    def test_a_trusted_proxy_may_not_name_the_same_login_twice(self) -> None:
        rules = HeaderRules(trusted=(ip_network('192.0.2.7/32'),))
        twice = request('GET /', 'Remote-User: ada', 'Remote-User: ada')
        with self.assertRaises(BadRequest) as refusal:
            request_for_service(twice, '192.0.2.7', rules)
        self.assertEqual(refusal.exception.status, 400)
        passed = request_for_service(twice, '192.0.2.8', HeaderRules()).decode()
        self.assertNotIn('ada', passed)
        self.assertIn('GET / HTTP/1.1', passed)

    def test_a_blank_login_header_from_a_trusted_proxy_is_refused(self) -> None:
        rules = HeaderRules(trusted=(ip_network('192.0.2.7/32'),))
        blank = request('GET /', 'Remote-User:', 'Remote-Email: ada@example')
        with self.assertRaises(BadRequest) as refusal:
            request_for_service(blank, '192.0.2.7', rules)
        self.assertEqual(refusal.exception.status, 400)
        self.assertNotIn('ada@example', request_for_service(blank, '192.0.2.8', HeaderRules()).decode())

    def test_headers_for_one_hop_stay_here(self) -> None:
        sent = self.sent('Connection: keep-alive, X-Private', 'X-Private: 1', 'Keep-Alive: 5', 'TE: trailers',
                         'Upgrade: h2c', 'HTTP2-Settings: AAA', 'Proxy-Authorization: Basic eA==')
        for name in ('X-Private', 'Keep-Alive', 'TE:', 'h2c', 'HTTP2', 'Proxy-'):
            self.assertNotIn(name, sent)
        self.assertTrue(sent.endswith('\r\nConnection: close\r\n\r\n'))

    def test_a_held_body_has_one_length(self) -> None:
        sent = self.sent('Transfer-Encoding: chunked', line='POST /', held=7)
        self.assertNotIn('Transfer-Encoding', sent)
        self.assertEqual(sent.count('Content-Length: 7'), 1)

    def test_an_answer_is_cleaned_and_its_body_is_not_touched(self) -> None:
        head = AnswerHead(may_switch=False)
        raw = (b'HTTP/1.1 103 Early Hints\r\nLink: x\r\n\r\nHTTP/1.1 200 OK\r\n'
               b'Connection: keep-alive, X-Hop\r\nX-Hop: 1\r\n'
               b'Set-Cookie: a\r\nSet-Cookie: b\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nx\r\n')
        found = b''.join(head.feed(raw[at:at + 9]) for at in range(0, len(raw), 9))
        self.assertEqual(found, b'HTTP/1.1 200 OK\r\nSet-Cookie: a\r\nSet-Cookie: b\r\n'
                                b'Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n1\r\nx\r\n')

    def test_an_unusable_answer_is_not_passed_on(self) -> None:
        for raw in (b'SSH-2.0-x\r\n\r\n', b'HTTP/1.1 101 Switching\r\nUpgrade: x\r\n\r\n',
                    b'HTTP/1.1 200 OK\r\nX : y\r\n\r\n', b'x' * 70_000):
            with self.subTest(raw[:20]), self.assertRaises(BadAnswer):
                AnswerHead(may_switch=False).feed(raw)


class Judging(unittest.TestCase):
    def assert_judged(self, verdict: Verdict, line: str, *headers: str) -> None:
        self.assertIs(judge(request(line, *headers)), verdict, (line, headers))

    def test_a_person_who_opens_a_page_wakes(self) -> None:
        self.assert_judged(Verdict.WAKE, 'GET /', *BROWSER)      # plain http: no Sec-Fetch headers
        self.assert_judged(Verdict.WAKE, 'GET /library?id=3', *BROWSER, *CLICK, 'Sec-Fetch-Site: none')

    def test_everything_unknown_is_passive(self) -> None:
        for line, *headers in (
            ('GET /',), ('GET /', 'Accept: */*'), ('HEAD /', *BROWSER), ('POST /', *BROWSER),
            ('OPTIONS /', *BROWSER), ('BREW /', *BROWSER),
            ('GET /health', *BROWSER), ('GET /app/healthz', *BROWSER), ('GET /api/items', *BROWSER),
            ('GET /favicon.ico', *BROWSER), ('GET /assets/app.js', *BROWSER), ('GET /version.json', *BROWSER),
            ('GET /', *BROWSER, 'Sec-Purpose: prefetch;prerender'), ('GET /', *BROWSER, 'Purpose: prefetch'),
            ('GET /', *BROWSER, 'Sec-Fetch-Mode: cors', 'Sec-Fetch-Dest: empty',
             'Sec-Fetch-Site: same-origin'),
            ('GET /', *BROWSER, 'Sec-Fetch-Mode: navigate', 'Sec-Fetch-Dest: iframe',
             'Sec-Fetch-Site: same-origin'),
            ('GET /', *BROWSER, 'Connection: Upgrade', 'Upgrade: websocket'),
            ('GET /', 'User-Agent: Uptime-Kuma/1.23', 'Accept: text/html,*/*'),
            ('GET /', 'User-Agent: Mozilla/5.0+(compatible; UptimeRobot/2.0)', 'Accept: text/html'),
        ):
            with self.subTest(line=line, headers=headers):
                self.assert_judged(Verdict.PASSIVE, line, *headers)

    def test_the_owner_can_add_requests_exactly(self) -> None:
        paths = (('POST', '/api/run'),)
        self.assertIs(judge(request('POST /api/run?now=1'), paths), Verdict.WAKE)
        for line in ('GET /api/run', 'POST /api/run/', 'POST //api/run', 'POST /api/runs'):
            self.assertIs(judge(request(line), paths), Verdict.PASSIVE, line)

    def test_the_page_of_another_site_never_wakes(self) -> None:
        paths = (('POST', '/api/run'), ('GET', '/'))
        for headers in (['Origin: http://evil.example'], ['Origin: null'], ['Sec-Fetch-Site: cross-site'],
                        ['Origin: http://192.0.2.5:9999'], ['Origin: http://['],
                        [*BROWSER, 'Sec-Fetch-Site: cross-site', 'Sec-Fetch-Mode: navigate',
                         'Sec-Fetch-Dest: document'],
                        [*BROWSER, *CLICK[:1], 'Sec-Fetch-Dest: iframe', 'Sec-Fetch-User: ?1',
                         'Sec-Fetch-Site: cross-site']):
            for line in ('POST /api/run', 'GET /'):
                self.assertIs(judge(request(line, *headers), paths), Verdict.FOREIGN, (line, headers))

    def test_its_own_page_and_a_clicked_link_are_fine(self) -> None:
        paths = (('POST', '/api/run'),)
        for headers in (['Origin: http://192.0.2.5:8096'], ['Origin: https://x.example', 'Sec-Fetch-Site: '
                                                            'same-origin']):
            self.assertIs(judge(request('POST /api/run', *headers), paths), Verdict.WAKE, headers)
        self.assert_judged(Verdict.WAKE, 'GET /', *BROWSER, *CLICK, 'Sec-Fetch-Site: cross-site')

    def test_what_is_use_if_it_takes_long(self) -> None:
        own = 'Sec-Fetch-Site: same-origin'
        for line, *headers in (('POST /upload', own), ('PUT /api/files/1',), ('GET /film', own),
                               ('GET /events', own, 'Accept: text/event-stream')):
            self.assertTrue(is_work(request(line, *headers)), line)
        for line, *headers in (('GET /api/poll', own), ('GET /health',), ('HEAD /film',),
                               ('OPTIONS /upload',), ('GET /assets/app.js', own),
                               ('GET /film', 'Purpose: prefetch'),
                               ('POST /upload', 'Origin: http://evil.example')):
            self.assertFalse(is_work(request(line, *headers)), line)


def rdp_request(cookie: bytes = b'', negotiation: bytes = b'\x01\x00\x08\x00\x03\x00\x00\x00') -> bytes:
    rest = b'\xe0\x00\x00\x00\x00\x00' + cookie + negotiation
    return b'\x03\x00' + (len(rest) + 5).to_bytes(2, 'big') + bytes([len(rest)]) + rest


class FirstMessages(unittest.TestCase):
    def assert_message(self, rule: str, whole: bytes) -> None:
        for end in range(len(whole)):
            self.assertIsNone(first_message(rule, whole[:end]), end)
        self.assertTrue(first_message(rule, whole))

    def test_remote_desktop(self) -> None:
        self.assert_message('rdp', rdp_request())
        self.assert_message('rdp', rdp_request(b'Cookie: mstshash=ada\r\n'))
        with_correlation = b'\x01\x08\x08\x00\x03\x00\x00\x00' + b'\x06' * 36
        self.assert_message('rdp', rdp_request(negotiation=with_correlation))

    def test_what_scanners_send_is_not_remote_desktop(self) -> None:
        for data in (b'GET / HTTP/1.1\r\n\r\n', b'\x03\x01', b'\x03\x00\x00\x05\x00', b'\x03\x00\xff\xff',
                     rdp_request(negotiation=b'\x00' * 8), rdp_request(b'Cookie: x\r\n', b''),
                     rdp_request().replace(b'\xe0', b'\xd0', 1)):
            self.assertIs(first_message('rdp', data), False, data)

    def test_tls(self) -> None:
        self.assert_message('tls', b'\x16\x03\x01\x00\x06\x01\x00\x00\x02\x03\x03')
        for data in (b'GET /', b'\x16\x04', b'\x15\x03\x01\x00\x02\x01\x00', b'\x16\x03\x01\x00\x06\x02',
                     b'\x16\x03\x01\xff\xff'):
            self.assertIs(first_message('tls', data), False, data)

    def test_any_bytes_or_none(self) -> None:
        self.assertIsNone(first_message('first_bytes', b''))
        self.assertTrue(first_message('first_bytes', b'x'))
        self.assertTrue(first_message('connect', b''))


class MagicPackets(unittest.TestCase):
    MAC = bytes.fromhex('00005e005343')

    def test_all_sixteen_repetitions_count(self) -> None:
        whole = b'\xff' * 6 + self.MAC * 16
        self.assertEqual(magic_mac(whole), '00:00:5e:00:53:43')
        self.assertEqual(magic_mac(whole + b'secret'), '00:00:5e:00:53:43')
        self.assertEqual(magic_mac(whole + b'1234'), '00:00:5e:00:53:43')
        for packet in (b'', whole[:-6], whole + b'x', whole[:-1] + b'x',
                       b'\xff' * 5 + b'\xfe' + self.MAC * 16):
            self.assertIsNone(magic_mac(packet))


class AnyBytes(unittest.TestCase):
    """What comes from the network may be anything. Nothing but the two refusals may come out."""

    RDP = bytes.fromhex('030000130ee000000000000100080003000000')
    HELLO = b'\x16\x03\x01\x00\x06\x01\x00\x00\x02\x03\x03'
    WHOLE = (
        b'GET /a?b=c HTTP/1.1\r\nHost: a\r\nOrigin: http://[::1]:80\r\nAccept: text/html\r\n\r\n',
        b'POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 12\r\nSec-Fetch-Site: none\r\n\r\n',
        b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: x\r\n\r\nhello',
        b'5;x=1\r\nhello\r\n0\r\nA: b\r\n\r\n', RDP, HELLO, b'\xff' * 6 + b'\x00\x00\x5e\x00\x53\x43' * 16)

    @staticmethod
    def request(data: bytes) -> None:
        found = parse_request(data)
        judge(found)
        is_work(found)
        request_for_service(found, '192.0.2.7', HeaderRules())

    def test_they_are_read_or_refused(self) -> None:
        readers: dict[str, Callable[[bytes], object]] = {
            'a request': self.request,
            'an answer': lambda data: AnswerHead(may_switch=False).feed(data),
            'a body in chunks': lambda data: Body(None).feed(data),
            'a body with a length': lambda data: Body(9).feed(data),
            'a magic packet': magic_mac,
            **{f'a first message ({rule})': partial(first_message, rule)
               for rule in ('connect', 'first_bytes', 'rdp', 'tls')},
        }
        self.assertTrue(first_message('rdp', self.RDP))
        self.assertTrue(first_message('tls', self.HELLO))
        chance = random.Random(207)
        for _ in range(3000):
            data = bytearray(chance.choice(self.WHOLE))
            for _ in range(chance.randint(0, 8)):
                data[chance.randrange(len(data))] = chance.randrange(256)
            for one in (bytes(data), bytes(data[:chance.randint(0, len(data))])):
                for name, read in readers.items():
                    try:
                        read(one)
                    except (BadRequest, BadAnswer):
                        pass
                    except Exception as error:
                        self.fail(f'{name} raised {error!r} for {one!r}')


if __name__ == '__main__':
    unittest.main()
