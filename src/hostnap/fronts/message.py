"""HTTP/1 as the fronts need it: strict about what a client sends, and careful about what the
service gets to see.

The client and the service must agree on where a request ends and who sent it. Whatever two
programs could read in two ways is therefore refused here, instead of being passed on.
"""
from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Network, IPv6Network, ip_address
from typing import Protocol

Header = tuple[str, str]

END = b'\r\n\r\n'
CONTINUE = b'HTTP/1.1 100 Continue\r\n\r\n'
MAX_ANSWER_HEAD = 64 * 1024

# How applications are told who is logged in by a proxy in front of them. A client that sends one
# of these itself would be believed. A star stands for any ending.
LOGIN_HEADERS = (
    'Remote-User', 'Remote-Name', 'Remote-Email', 'Remote-Groups', 'X-Remote-*', 'X-Auth-Request-*',
    'X-WebAuth-*', 'X-Authentik-*', 'X-Token-*', 'X-Ssl-*', 'Ssl-Client-*', 'Cf-Access-*',
    'Tailscale-User-*',
)
_FORWARDED = ('Forwarded', 'X-Forwarded-*', 'X-Real-Ip', 'X-Client-Ip')

_REQUEST_LINE = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]{1,32}) (/[\x21-\x7e\x80-\xff]*) HTTP/1\.([01])")
_STATUS_LINE = re.compile(rb'HTTP/1\.[01] ([1-5][0-9]{2})(?: [\t\x20-\x7e\x80-\xff]*)?')
_HEADER_LINE = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*([\t\x20-\x7e\x80-\xff]*)")
_ONLY_ONCE = ('host', 'content-length', 'transfer-encoding', 'origin', 'expect', 'upgrade',
              'sec-fetch-site', 'sec-fetch-mode', 'sec-fetch-dest', 'sec-fetch-user')
# They belong to one connection, so none of them is passed on.
_ONE_HOP = ('connection', 'keep-alive', 'proxy-connection', 'proxy-authorization', 'te', 'trailer',
            'upgrade', 'http2-settings', 'expect')
# Without them the other side would look for the end of the message in the wrong place.
_FRAMING = frozenset({'host', 'content-length', 'transfer-encoding'})


class BadRequest(Exception):
    """The client's request is refused. ``status`` is the HTTP status that says so."""

    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status


class BadAnswer(Exception):
    """The service's answer cannot be passed on."""


@dataclass(frozen=True)
class Request:
    method: str
    target: str                    # path and query exactly as sent; also what the service gets
    minor: int                     # 0 or 1, of HTTP/1.x
    headers: tuple[Header, ...]
    length: int | None             # of the body; None when it comes in chunks

    def get(self, name: str) -> str:
        return next((value for key, value in self.headers if key.lower() == name), '')

    @property
    def path(self) -> str:
        return self.target.partition('?')[0]

    @property
    def websocket(self) -> bool:
        """The only change of protocol that is passed on. Others, such as h2c, would carry
        further requests past every check made here."""
        return (self.method == 'GET' and self.get('upgrade').lower() == 'websocket'
                and 'upgrade' in _tokens(self.headers))

    @property
    def expects_continue(self) -> bool:
        return self.minor == 1 and self.length != 0 and self.get('expect').lower() == '100-continue'


def parse_request(head: bytes) -> Request:
    """``head`` is everything up to and including the empty line."""
    first, *lines = head[:-len(END)].split(b'\r\n')
    found = _REQUEST_LINE.fullmatch(first)
    if found is None:
        raise BadRequest(400, 'The first line of the request cannot be understood.')
    headers = tuple(_headers(lines))
    names = [name.lower() for name, _ in headers]
    if any(names.count(name) > 1 for name in _ONLY_ONCE):
        raise BadRequest(400, 'A header that may appear once appears several times.')
    if not _FRAMING.isdisjoint(_tokens(headers)):
        raise BadRequest(400, 'The Connection header names a header that the service needs.')
    minor = int(found[3])
    if minor == 1 and 'host' not in names:
        raise BadRequest(400, 'The Host header is missing.')
    request = Request(found[1].decode('ascii'), found[2].decode('latin-1'), minor, headers, 0)
    return Request(request.method, request.target, minor, headers, _body_length(request, names))


def _headers(lines: Iterable[bytes]) -> Iterable[Header]:
    for line in lines:
        # A folded line begins with a space, so it does not match either.
        found = _HEADER_LINE.fullmatch(line)
        if found is None:
            raise BadRequest(400, 'A header of the request cannot be understood.')
        yield found[1].decode('ascii'), found[2].decode('latin-1').strip(' \t')


def _body_length(request: Request, names: Collection[str]) -> int | None:
    length = request.get('content-length')
    if 'transfer-encoding' in names:
        if 'content-length' in names or request.minor == 0:
            raise BadRequest(400, 'The length of the request is given in two ways.')
        if request.get('transfer-encoding').lower() != 'chunked':
            raise BadRequest(501, 'This way of sending a request body is not supported.')
        return None
    if 'content-length' not in names:
        return 0
    if not re.fullmatch(r'[0-9]{1,15}', length):
        raise BadRequest(400, 'The length of the request is not a number.')
    return int(length)


class Body:
    """Takes the body out of what a client sends, and nothing that comes behind it: a second
    request must never reach the service unseen."""

    def __init__(self, length: int | None) -> None:
        self.done = length == 0
        self._left = length or 0       # of the body, or of the present chunk
        self._chunked = length is None
        self._line = b''
        self._step = self._size_line
        self._trailers = 0

    def feed(self, data: bytes) -> bytes:
        """The part of the body in ``data``, without the marks between chunks."""
        if not self._chunked:
            taken = data[:self._left]
            self._left -= len(taken)
            self.done = self._left == 0
            return taken
        found = bytearray()
        while data and not self.done:
            data = self._step(data, found)
        return bytes(found)

    @property
    def between_chunks(self) -> bool:
        """The last chunk came whole and another one is due, so a chunk of our own fits in here."""
        return self._chunked and not self.done and self._step == self._size_line and not self._line

    def _size_line(self, data: bytes, found: bytearray) -> bytes:
        line, data = self._take_line(data)
        if line is not None:
            size = re.fullmatch(rb'([0-9A-Fa-f]{1,12})[ \t]*(?:;[\t\x20-\x7e\x80-\xff]*)?', line)
            if size is None:
                raise BadRequest(400, 'The request body cannot be understood.')
            self._left = int(size[1], 16)
            self._step = self._content if self._left else self._trailer
        return data

    def _content(self, data: bytes, found: bytearray) -> bytes:
        taken = data[:self._left]
        found += taken
        self._left -= len(taken)
        if not self._left:
            self._step = self._content_end
        return data[len(taken):]

    def _content_end(self, data: bytes, found: bytearray) -> bytes:
        line, data = self._take_line(data)
        if line:
            raise BadRequest(400, 'The request body cannot be understood.')
        if line is not None:
            self._step = self._size_line
        return data

    def _trailer(self, data: bytes, found: bytearray) -> bytes:
        line, data = self._take_line(data)
        if line is not None:
            self._trailers += 1
            self.done = not line
            if self._trailers > 100:
                raise BadRequest(400, 'The request body has too many trailers.')
        return data

    def _take_line(self, data: bytes) -> tuple[bytes | None, bytes]:
        """The next whole line without its end, or None if more must be read first."""
        start, end, rest = data.partition(b'\n')
        self._line += start + end
        if len(self._line) > 1024:
            raise BadRequest(400, 'The request body cannot be understood.')
        if not end:
            return None, b''
        line, self._line = self._line, b''
        if not line.endswith(b'\r\n'):
            raise BadRequest(400, 'The request body cannot be understood.')
        return line[:-2], rest


def as_chunk(data: bytes, *, last: bool) -> bytes:
    chunk = b'%x\r\n%b\r\n' % (len(data), data) if data else b''
    return chunk + (b'0\r\n\r\n' if last else b'')


@dataclass(frozen=True)
class HeaderRules:
    """What the service behind a front is told about its client.

    ``stripped`` never reaches it from anybody but a ``trusted`` proxy. Only such a proxy may also
    say where a request really came from; for everybody else that is the address that connected.
    """
    stripped: Sequence[str] = LOGIN_HEADERS
    trusted: Sequence[IPv4Network | IPv6Network] = ()

    def trusts(self, peer: str) -> bool:
        address = ip_address(peer)
        return any(address in network for network in self.trusted)


def request_for_service(request: Request, peer: str, rules: HeaderRules, *,
                        held: int | None = None) -> bytes:
    """The head to send. The service answers this one request and closes. ``held`` is the length of
    a body that was read completely beforehand."""
    trusted = rules.trusts(peer)
    if trusted:
        _login_once(request, rules)
    unwanted = [*_ONE_HOP, *_tokens(request.headers)]
    if held is not None:
        unwanted += ['content-length', 'transfer-encoding']
    if not trusted:
        unwanted += [*rules.stripped, *_FORWARDED]
    matches = _NameMatcher(unwanted)
    headers = [(name, value) for name, value in request.headers if not matches(name)]
    headers += _forwarded(request, peer, trusted=trusted)
    if held or (held is not None and request.method != 'GET'):
        headers.append(('Content-Length', str(held)))
    if request.websocket:
        headers += [('Connection', 'Upgrade'), ('Upgrade', 'websocket')]
    else:
        headers.append(('Connection', 'close'))
    return _head(f'{request.method} {request.target} HTTP/1.{request.minor}', headers)


def check_login(request: Request, peer: str, rules: HeaderRules) -> None:
    """Raises BadRequest for a request of a trusted proxy whose login headers cannot be relied on.
    A front that holds a request asks this before it wakes anything or answers anything."""
    if rules.trusts(peer):
        _login_once(request, rules)


def _login_once(request: Request, rules: HeaderRules) -> None:
    """A trusted proxy sends each login header exactly once, and with a value. Two identities are
    refused rather than ranked, because header order must not decide a login; a blank one means
    the chain was bypassed, and the service must never see it."""
    login = _NameMatcher(rules.stripped)
    if any(not value.strip() for name, value in request.headers if login(name)):
        raise BadRequest(400, 'A login header of the proxy has no value.')
    folded = [name.lower().replace('_', '-') for name, _ in request.headers if login(name)]
    if len(folded) != len(set(folded)):
        raise BadRequest(400, 'The proxy sent the same login header twice.')


def _forwarded(request: Request, peer: str, *, trusted: bool) -> list[Header]:
    if not trusted:
        return [('X-Forwarded-For', peer), ('X-Forwarded-Host', request.get('host')),
                ('X-Forwarded-Proto', 'http')]
    # Another line of the same name continues the list that the proxy began.
    return [('X-Forwarded-For', peer)]


class AnswerHead:
    """Passes on what the service sends, once the head of its answer has been cleaned."""

    def __init__(self, *, may_switch: bool) -> None:
        self.complete = False
        self.status = 0           # once complete
        self.switched = False     # the connection is a WebSocket from here on
        self._may_switch = may_switch
        self._read = b''

    def feed(self, data: bytes) -> bytes:
        if self.complete:
            return data
        self._read += data
        while not self.complete and END in self._read:
            head, _, self._read = self._read.partition(END)
            cleaned = self._clean(head)
            if cleaned:
                self.complete = True
                rest, self._read = self._read, b''
                return cleaned + rest
        if len(self._read) > MAX_ANSWER_HEAD:
            raise BadAnswer('its head is too long')
        return b''

    def _clean(self, head: bytes) -> bytes:
        """Empty for an interim answer such as "100 Continue", which is not passed on."""
        first, *lines = head.split(b'\r\n')
        found = _STATUS_LINE.fullmatch(first)
        if found is None:
            raise BadAnswer('it is not HTTP/1')
        status = self.status = int(found[1])
        self.switched = status == 101
        if self.switched and not self._may_switch:
            raise BadAnswer('it changes the protocol without being asked')
        if status < 200 and not self.switched:
            return b''
        try:
            headers = list(_headers(lines))
        except BadRequest:
            raise BadAnswer('one of its headers cannot be understood') from None
        matches = _NameMatcher([*_ONE_HOP, *(set(_tokens(headers)) - _FRAMING)])
        kept = [(name, value) for name, value in headers if not matches(name)]
        if self.switched:
            kept += [('Connection', 'Upgrade'), ('Upgrade', 'websocket')]
        else:
            kept.append(('Connection', 'close'))
        return _head(first.decode('latin-1'), kept)


def error_event(text: str) -> bytes:
    """The end of an event stream that failed: one error event, and then the ``[DONE]`` that many
    programs wait for. The empty line in front ends an event that was cut."""
    error = json.dumps({'error': {'message': text, 'type': 'upstream_error'}})
    return f'\n\ndata: {error}\n\ndata: [DONE]\n\n'.encode()


class _Writes(Protocol):
    """What an EventStream writes to: a connection that carries a stream."""

    def settimeout(self, seconds: float) -> None: ...

    def sendall(self, data: bytes) -> None: ...


class EventStream:
    """An event stream that the front itself opens, for a request that asked for one. Its head
    goes out at once; after that the stream carries comments that keep the connection alive while
    the host wakes, and one error event that ends it. Writes are like ``relay.say``'s, but an
    OSError is not hushed: it ends the stream, because the client is gone."""

    def __init__(self, client: _Writes, timeout_s: float) -> None:
        self._client = client
        self._timeout = timeout_s

    @property
    def head(self) -> bytes:
        return _head('HTTP/1.1 200 OK', [('Content-Type', 'text/event-stream'),
                                         ('Cache-Control', 'no-store'), ('Connection', 'close')])

    def start(self) -> None:
        self._write(self.head)

    def comment(self, text: str) -> None:
        self._write(f': {" ".join(text.split())}\n\n'.encode())    # one line, whatever the text is

    def failure(self, text: str) -> None:
        self._write(error_event(text))

    def _write(self, data: bytes) -> None:
        self._client.settimeout(self._timeout)
        self._client.sendall(data)


@dataclass(frozen=True)
class Reply:
    """An answer of the front itself."""
    status: int
    body: bytes = b''
    content_type: str = 'text/plain; charset=utf-8'
    headers: Sequence[Header] = field(default_factory=tuple)

    def encode(self, method: str = 'GET') -> bytes:
        head = _head(f'HTTP/1.1 {self.status} {_REASONS[self.status]}', [
            ('Content-Type', self.content_type), ('Content-Length', str(len(self.body))),
            ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'), *self.headers,
            ('Connection', 'close')])
        return head if method == 'HEAD' else head + self.body


_REASONS = {200: 'OK', 202: 'Accepted', 400: 'Bad Request', 403: 'Forbidden', 404: 'Not Found',
            405: 'Method Not Allowed', 408: 'Request Timeout', 413: 'Content Too Large',
            431: 'Request Header Fields Too Large', 501: 'Not Implemented', 502: 'Bad Gateway',
            503: 'Service Unavailable', 504: 'Gateway Timeout'}


def _head(first: str, headers: Iterable[Header]) -> bytes:
    lines = [first, *(f'{name}: {value}' for name, value in headers)]
    return '\r\n'.join(lines).encode('latin-1') + END


def _tokens(headers: Iterable[Header]) -> list[str]:
    """The names listed in Connection headers: options, and headers meant for one hop only."""
    return [token.strip().lower() for name, value in headers if name.lower() == 'connection'
            for token in value.split(',') if token.strip()]


class _NameMatcher:
    """Does a header have one of these names? "Remote_User" counts as "Remote-User", because many
    applications cannot tell the two apart."""

    def __init__(self, patterns: Iterable[str]) -> None:
        plain = [pattern.lower().replace('_', '-') for pattern in patterns]
        self._names = frozenset(name for name in plain if not name.endswith('*'))
        self._starts = tuple(name[:-1] for name in plain if name.endswith('*'))

    def __call__(self, name: str) -> bool:
        name = name.lower().replace('_', '-')
        return name in self._names or name.startswith(self._starts)
