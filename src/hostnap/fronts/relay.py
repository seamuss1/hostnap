"""Sockets: connecting to a service, asking whether it is ready, and passing bytes both ways."""
from __future__ import annotations

import select
import socket
import ssl
import struct
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum

from ..config import HostPort
from ..ports import Clock
from .limits import Deadline, Limits

_READ = 64 * 1024
_LOST = select.POLLHUP | select.POLLERR


def connect(target: HostPort, timeout_s: float) -> socket.socket | None:
    """None if nothing accepts a connection there."""
    try:
        sock = socket.create_connection((target.host, target.port), timeout=max(timeout_s, 0.01))
    except OSError:
        return None
    tune(sock)
    return sock


def tune(sock: socket.socket) -> None:
    """Notice within two minutes that the other side has vanished, however quiet it was."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 4)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def left_within(client: socket.socket, seconds: float) -> bool:
    """Wait, but no longer than the client does. Reads nothing: what it has sent stays in line."""
    poll = select.poll()
    poll.register(client, select.POLLRDHUP)
    return bool(poll.poll(seconds * 1000))


def say(client: socket.socket, data: bytes, clock: Clock, timeout_s: float) -> None:
    """A last answer. Closing at once could destroy it while the client still sends: so finish our
    side, and give the client a moment to read and close."""
    with suppress(OSError):
        client.settimeout(timeout_s)
        client.sendall(data)
        end_softly(client, clock, timeout_s)


def end_softly(client: socket.socket, clock: Clock, timeout_s: float) -> None:
    with suppress(OSError):
        client.shutdown(socket.SHUT_WR)
        client.settimeout(timeout_s)
        deadline = Deadline(clock, timeout_s)
        while deadline.left() and client.recv(_READ):
            pass


def abort(client: socket.socket) -> None:
    """Close so that the client sees a failure. An ordinary close would look like the regular end
    of an answer that was cut off in the middle."""
    with suppress(OSError):
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    client.close()


# -- readiness, asked in the service's own language --

def http_is_ready(target: HostPort, path: str, clock: Clock, limits: Limits) -> bool:
    """Any answer below 500 will do: a login page or "not found" also comes from a live service."""
    question = (f'GET {path} HTTP/1.1\r\nHost: {target}\r\nUser-Agent: hostnap\r\nAccept: */*\r\n'
                'Connection: close\r\n\r\n')
    answer = _ask(target, question.encode('ascii'), len('HTTP/1.1 200'), clock, limits)
    return (len(answer) == 12 and answer.startswith((b'HTTP/1.1 ', b'HTTP/1.0 '))
            and answer[9:12].isdigit() and answer[9:10] in b'1234')


def tcp_is_ready(target: HostPort, wake_on: str, clock: Clock, limits: Limits) -> bool:
    """That a port accepts connections is not enough: something in front of a service that is not
    there yet may accept and close at once."""
    if wake_on == 'rdp':
        return _ask(target, _RDP_REQUEST, 6, clock, limits)[5:] == b'\xd0'
    if wake_on == 'tls':
        return _ask(target, _client_hello(), 1, clock, limits) in (b'\x16', b'\x15')
    sock = connect(target, limits.connect_s)
    if sock is None:
        return False
    with sock:
        # Ready if it speaks first, as SSH does, or waits for the client to speak.
        sock.settimeout(limits.settle_s)
        try:
            return sock.recv(1) != b''
        except TimeoutError:
            return True
        except OSError:
            return False


# A connection request for remote desktop, with TLS and network level authentication on offer.
_RDP_REQUEST = bytes.fromhex('030000130ee000000000000100080003000000')


def _client_hello() -> bytes:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE     # nothing is sent but the greeting
    received, sent = ssl.MemoryBIO(), ssl.MemoryBIO()
    with suppress(ssl.SSLWantReadError):
        context.wrap_bio(received, sent).do_handshake()
    return sent.read()


def _ask(target: HostPort, question: bytes, enough: int, clock: Clock, limits: Limits) -> bytes:
    """The first bytes of the answer, fewer if there are no more."""
    deadline = Deadline(clock, limits.probe_s)
    sock = connect(target, min(limits.connect_s, limits.probe_s))
    answer = b''
    if sock is not None:
        with sock, suppress(OSError):
            sock.settimeout(max(deadline.left(), 0.01))
            sock.sendall(question)
            while len(answer) < enough:
                sock.settimeout(max(deadline.left(), 0.01))
                data = sock.recv(enough - len(answer))
                if not data:
                    break
                answer += data
    return answer


# -- passing on --

class Outcome(StrEnum):
    DONE = 'done'
    CLIENT_GONE = 'client_gone'
    SERVICE_GONE = 'service_gone'
    SILENT = 'silent'


@dataclass
class Flow:
    """One direction. ``convert`` sees what was read and returns what is to be sent."""
    source: socket.socket
    sink: socket.socket
    convert: Callable[[bytes], bytes] = bytes
    pending: memoryview = field(default_factory=lambda: memoryview(b''))
    over: bool = False           # nothing more is read
    told: bool = False           # the sink knows that nothing more comes

    def put(self, data: bytes) -> None:
        self.pending = memoryview(data)


class Exchange:
    """Passes bytes both ways in one thread, so that there is nothing to join and no way to leave
    half of it behind.

    With ``raw`` False this is one HTTP exchange: it is over when the service has answered, and
    given up when the client leaves. With ``raw`` True it is a plain connection: each side may
    finish by itself, and the other is told.
    """

    def __init__(self, client: socket.socket, service: socket.socket, clock: Clock, *, raw: bool,
                 patience: Callable[[], float]) -> None:
        self.up = Flow(client, service)
        self.down = Flow(service, client)
        self.raw = raw
        self._client = client
        self._service = service
        self._clock = clock
        self._patience = patience      # the silence allowed at present
        self._moved_at = clock.monotonic()

    def run(self) -> Outcome:
        self._client.setblocking(False)
        self._service.setblocking(False)
        self._pass_ends()
        while not self._finished():
            left = self._moved_at + self._patience() - self._clock.monotonic()
            if left <= 0:
                return Outcome.SILENT
            for sock, events in self._wait(left):
                outcome = self._advance(sock, events)
                if outcome is not None:
                    return outcome
            self._pass_ends()
        return Outcome.DONE

    def _finished(self) -> bool:
        if not self.raw:
            return self.down.over and not self.down.pending
        return self.up.told and self.down.told

    def _wait(self, seconds: float) -> list[tuple[socket.socket, int]]:
        """Only sockets that something is wanted from are asked: a dead one would otherwise
        report itself for ever."""
        wanted = {self._client: 0, self._service: 0}
        for flow in (self.up, self.down):
            if flow.pending:
                wanted[flow.sink] |= select.POLLOUT
            elif not flow.over:
                wanted[flow.source] |= select.POLLIN
        if not self.raw:
            wanted[self._client] |= select.POLLRDHUP
        poll = select.poll()
        for sock, events in wanted.items():
            if events:
                poll.register(sock, events)
        by_number = {sock.fileno(): sock for sock in wanted}
        return [(by_number[number], events) for number, events in poll.poll(max(seconds * 1000, 1))]

    def _advance(self, sock: socket.socket, events: int) -> Outcome | None:
        if not self.raw and sock is self._client and events & (select.POLLRDHUP | _LOST):
            return Outcome.CLIENT_GONE
        for flow in (self.up, self.down):
            try:
                if flow.sink is sock and flow.pending and events & (select.POLLOUT | _LOST):
                    self._send(flow)
                elif flow.source is sock and not flow.over and not flow.pending \
                        and events & (select.POLLIN | _LOST):
                    self._read(flow)
            except BlockingIOError:
                continue
            except OSError:
                if not self.raw and flow is self.up:
                    # The service takes no more of the request. It may have answered already.
                    flow.put(b'')
                    flow.over = True
                    continue
                return Outcome.CLIENT_GONE if sock is self._client else Outcome.SERVICE_GONE
        return None

    def _send(self, flow: Flow) -> None:
        sent = flow.sink.send(flow.pending)
        flow.pending = flow.pending[sent:]
        self._moved_at = self._clock.monotonic()

    def _read(self, flow: Flow) -> None:
        data = flow.source.recv(_READ)
        self._moved_at = self._clock.monotonic()
        if data:
            flow.put(flow.convert(data))
        else:
            flow.over = True

    def _pass_ends(self) -> None:
        if not self.raw:
            return     # some services take a half-closed connection for one that was given up
        for flow in (self.up, self.down):
            if flow.over and not flow.pending and not flow.told:
                flow.told = True
                with suppress(OSError):
                    flow.sink.shutdown(socket.SHUT_WR)
