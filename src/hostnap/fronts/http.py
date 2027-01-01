"""The HTTP front: passes requests on while the service is up; otherwise says what is going on,
and wakes the host for a person who opens a page.

Every connection carries one request. That costs a local client next to nothing, and the service
and the front can never disagree about where a request ends.
"""
from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace

from ..config import HttpFront
from ..model import HostnapError, Phase, Refused
from ..ports import Clock
from ..store import Store
from . import page
from .classify import Verdict, is_own_site, is_work, judge, wants_page
from .limits import Deadline, Limits
from .listener import NotServed, RelayListener, Visit
from .message import (
    CONTINUE,
    END,
    AnswerHead,
    BadAnswer,
    BadRequest,
    Body,
    EventStream,
    HeaderRules,
    Reply,
    Request,
    as_chunk,
    check_login,
    error_event,
    parse_request,
    request_for_service,
)
from .relay import Exchange, Outcome, abort, end_softly, say
from .service import Service, State, View

_NOT_UP = (502, 503, 504)     # what something in front of the service says while it is away
_TOO_LARGE = 'The request is too large to be kept until the service is up.'


class HttpListener(RelayListener):
    kind = 'http'

    def __init__(self, front: HttpFront, service: Service, store: Store, clock: Clock,
                 limits: Limits, rules: HeaderRules) -> None:
        super().__init__(front, service, store, clock, limits)
        self._http = front
        self._rules = rules
        self._held = _Room(max(limits.held_bytes, front.max_body))

    @property
    def _capacity(self) -> int:
        return self._http.max_connections

    def serve(self, visit: Visit) -> None:
        method = 'GET'
        try:
            head, more = self._read_head(visit.client)
            if not head:
                return
            request = parse_request(head)
            method = request.method
            reply = self._handle(visit, request, more)
        except BadRequest as error:
            self._ignore('malformed', visit.peer)
            reply = Reply(error.status, f'{error}\n'.encode())
        if reply is not None:
            say(visit.client, reply.encode(method), self._clock, self._limits.parting_s)

    def _read_head(self, client: socket.socket) -> tuple[bytes, bytes]:
        """The head of the request and what came with it. Empty if the client sent nothing."""
        deadline = Deadline(self._clock, self._limits.head_s)
        data = b''
        while END not in data:
            if len(data) >= self._limits.head_bytes:
                raise BadRequest(431, 'The head of the request is too long.')
            client.settimeout(max(deadline.left(), 0.001))
            try:
                more = client.recv(self._limits.head_bytes - len(data))
            except TimeoutError:
                raise BadRequest(408, 'The request took too long to arrive.') from None
            if not more:
                if data:
                    raise BadRequest(400, 'The request is not complete.')
                return b'', b''
            data += more
        head, _, rest = data.partition(END)
        return head + END, rest

    def _handle(self, visit: Visit, request: Request, more: bytes) -> Reply | None:
        """None if the service has answered, or if there is nobody left to answer."""
        if request.path.startswith(page.PREFIX):
            return self._own_address(visit, request)
        verdict = judge(request, self._http.wake_paths)
        wake = verdict is Verdict.WAKE
        up = self.service.ready(self._limits.glance_s)
        if up and (not wake or self.service.view().phase is Phase.AWAKE):
            if self._pass_on(visit, request, more, in_use=wake):
                return None
            up = False
        if not wake:
            self._ignore('foreign' if verdict is Verdict.FOREIGN else 'passive', visit.peer)
            return self._not_there(request, verdict)
        if up:
            # The service answers, but the host may be on its way to sleep. The demand stops that;
            # the request itself need not wait.
            with suppress(HostnapError):
                self._ask(visit, request)
            if self._pass_on(visit, request, more, in_use=True):
                return None
        if self._http.mode == 'hold':
            return self._wake_and_hold(visit, request, more)
        try:
            self._ask(visit, request)
        except HostnapError as error:
            return self._sorry(request, error)
        return self._explain(request, self.service.view())

    def _wake_and_hold(self, visit: Visit, request: Request, more: bytes) -> Reply | None:
        """The whole request is read before anything is woken, and sent once when the service is
        up. Nothing tells the client that it was received until the service says so itself. One
        exception: a request that asked for an event stream is answered at once, and told while
        it waits."""
        size = request.length if request.length is not None else self._http.max_body
        if size > self._http.max_body:
            raise BadRequest(413, _TOO_LARGE)
        check_login(request, visit.peer, self._rules)    # before the wake, and before any answer
        with self._held.reserve(size) as reserved:
            if not reserved:
                self._ignore('full', visit.peer)
                return Reply(503, b'Too many requests are waiting for the service already.\n',
                             headers=[('Retry-After', '60')])
            body = self._read_body(visit.client, request, more)
            if _wants_stream(request, body):
                self._hold_stream(visit, request, body)
                return None
            try:
                self._ask(visit, request)
            except HostnapError as error:
                return self._sorry(request, error)
            visit.in_use = True
            deadline = Deadline(self._clock, self.relay.wait_s)
            try:
                while True:
                    self._wait(visit, deadline)
                    if self._pass_on(visit, request, b'', in_use=True, held=body):
                        return None
            except NotServed as error:
                if not str(error):
                    return None
                return self._explain(request, replace(self.service.view(), text=str(error)))

    def _hold_stream(self, visit: Visit, request: Request, body: bytes) -> None:
        """A held request that asked for an event stream: the answer head goes out at once, a
        comment keeps the connection alive while the host wakes, and the service's stream is
        relayed into the same connection. A failure is said in the stream itself, never as a
        second status line."""
        stream = EventStream(visit.client, self._limits.parting_s)
        stream.start()
        try:
            self._ask(visit, request)
        except HostnapError as error:
            self._say_end(visit, stream, _sentence(error))
            return
        visit.in_use = True
        deadline = Deadline(self._clock, self.relay.wait_s)
        beat = self._clock.monotonic()

        def tick() -> None:
            nonlocal beat
            now = self._clock.monotonic()
            if now - beat >= self._limits.heartbeat_s:
                beat = now
                stream.comment(self.service.view().text)

        try:
            while True:
                self._wait(visit, deadline, tick=tick)
                if self._stream_on(visit, request, stream, body):
                    return
        except NotServed as error:
            if str(error):
                self._say_end(visit, stream, str(error))

    def _say_end(self, visit: Visit, stream: EventStream, reason: str) -> None:
        """One sentence that ends the stream: the error event, then a quiet close."""
        stream.failure(reason)
        end_softly(visit.client, self._clock, self._limits.parting_s)

    def _stream_on(self, visit: Visit, request: Request, stream: EventStream, body: bytes) -> bool:
        """Sends the held request once and copies the service's stream into the open one. Its
        answer head is dropped: the stream has its own. False if the service did not take the
        connection; then nothing was sent to it."""
        with self._connected(visit) as service:
            if service is None:
                return False
            self._note_use(visit)
            visit.is_work = is_work(request)
            exchange = Exchange(visit.client, service, self._clock, raw=False,
                                patience=lambda: self._limits.answer_s)
            head = request_for_service(request, visit.peer, self._rules, held=len(body))
            exchange.up.put(head + body)
            exchange.up.over = True
            answer = _StreamAnswer()
            exchange.down.convert = answer.take
            try:
                outcome = exchange.run()
            except _StopRelay as stop:
                self.service.doubt()
                self._say_end(visit, stream, f'The service answered {stop.status} instead of a stream.')
                return True
            except BadAnswer as error:
                self.service.doubt()
                self._say_end(visit, stream, f'The service sent an unusable answer: {error}.')
                return True
            if outcome is Outcome.DONE and answer.ended:
                end_softly(visit.client, self._clock, self._limits.parting_s)
            elif outcome is not Outcome.CLIENT_GONE:
                self.service.doubt()
                self._say_end(visit, stream, _why_cut(outcome))
            return True

    def _ask(self, visit: Visit, request: Request) -> bool:
        # Never the address that was asked for: it may contain somebody's key.
        what = 'a page was opened' if request.method == 'GET' else f'a {request.method} request came'
        try:
            return self.service.ask(f'{what} from {visit.peer}')
        except HostnapError as error:
            self._ignore('refused' if isinstance(error, Refused) else 'store', visit.peer)
            raise

    def _read_body(self, client: socket.socket, request: Request, more: bytes) -> bytes:
        body, deadline = Body(request.length), Deadline(self._clock, self._limits.body_s)
        kept = bytearray(body.feed(more))
        if request.expects_continue and not body.done:
            client.sendall(CONTINUE)
        while not body.done and len(kept) <= self._http.max_body:
            client.settimeout(max(deadline.left(), 0.001))
            try:
                data = client.recv(64 * 1024)
            except TimeoutError:
                raise BadRequest(408, 'The request took too long to arrive.') from None
            if not data:
                raise BadRequest(400, 'The request is not complete.')
            kept += body.feed(data)
        if len(kept) > self._http.max_body:
            raise BadRequest(413, _TOO_LARGE)
        return bytes(kept)

    # -- passing on --

    def _pass_on(self, visit: Visit, request: Request, more: bytes, *, in_use: bool,
                 held: bytes | None = None) -> bool:
        """False if the service did not take the connection; then nothing was sent to it. From
        the first byte on the request counts as sent and is never repeated."""
        with self._connected(visit) as service:
            if service is None:
                return False
            if in_use:
                self._note_use(visit)
            visit.is_work = is_work(request)
            exchange = Exchange(visit.client, service, self._clock, raw=False,
                                patience=lambda: self._patience(exchange))
            answer = _PassedAnswer(may_switch=request.websocket)
            head = request_for_service(request, visit.peer, self._rules,
                                       held=None if held is None else len(held))
            if held is not None:
                exchange.up.put(head + held)
                exchange.up.over = True
            else:
                self._stream_body(exchange, request, head, more)

            def from_service(data: bytes) -> bytes:
                began = answer.complete
                cleaned = answer.feed(data)
                if answer.complete and answer.status < 500:
                    self.service.answered()
                elif answer.complete and not began and answer.status in _NOT_UP:
                    self.service.doubt()
                if answer.switched and not exchange.raw:
                    if is_own_site(request):
                        self._note_use(visit)
                    exchange.raw = True
                    exchange.up.convert, exchange.up.over = bytes, False
                    exchange.up.put(more)
                return cleaned

            exchange.down.convert = from_service
            try:
                outcome = exchange.run()
            except BadRequest:
                if not answer.complete:
                    raise
                abort(visit.client)      # a second answer would end up inside the first
                return True
            except BadAnswer as error:
                self.service.doubt()
                self._finish(visit, request, Reply(502, f'The service sent an unusable answer: {error}.\n'
                                                   .encode()))
                return True
            self._end(visit, request, exchange, answer, outcome)
            return True

    def _stream_body(self, exchange: Exchange, request: Request, head: bytes, more: bytes) -> None:
        body = Body(request.length)

        def from_client(data: bytes) -> bytes:
            payload = body.feed(data)
            exchange.up.over = body.done
            return payload if request.length is not None else as_chunk(payload, last=body.done)

        exchange.up.over = body.done
        exchange.up.put(head if body.done else head + from_client(more))
        exchange.up.convert = from_client
        if request.expects_continue and not body.done:
            exchange.down.put(CONTINUE)

    def _patience(self, exchange: Exchange) -> float:
        if exchange.raw:
            return self._raw_patience(exchange)
        return self._limits.answer_s if exchange.up.over else self._limits.body_s

    def _end(self, visit: Visit, request: Request, exchange: Exchange, answer: _PassedAnswer,
             outcome: Outcome) -> None:
        if answer.complete:
            if (outcome is not Outcome.CLIENT_GONE and request.method != 'HEAD'
                    and not exchange.down.pending and (last := answer.last_words(outcome))):
                visit.client.settimeout(self._limits.parting_s)
                visit.client.sendall(last)
                end_softly(visit.client, self._clock, self._limits.parting_s)
            elif outcome is Outcome.DONE:
                end_softly(visit.client, self._clock, self._limits.parting_s)
            else:
                abort(visit.client)      # never let a cut-off answer look like a whole one
        elif outcome is Outcome.SILENT:
            text = b'The service did not answer in time.\n' if exchange.up.over else \
                b'The request took too long to arrive.\n'
            self._finish(visit, request, Reply(504 if exchange.up.over else 408, text))
        elif outcome is not Outcome.CLIENT_GONE:
            self.service.doubt()
            self._finish(visit, request, Reply(
                502, b'The service closed the connection without an answer. The request may have '
                     b'reached it and was not repeated.\n'))

    def _finish(self, visit: Visit, request: Request, reply: Reply) -> None:
        say(visit.client, reply.encode(request.method), self._clock, self._limits.parting_s)

    # -- answers of the front itself --

    def _own_address(self, visit: Visit, request: Request) -> Reply:
        if request.path == page.STATUS_PATH:
            if request.method not in ('GET', 'HEAD'):
                return Reply(405, b'Use GET.\n', headers=[('Allow', 'GET, HEAD')])
            return page.as_json(self._present(), self.name)
        if request.path != page.WAKE_PATH:
            return Reply(404, b'There is nothing at this address.\n')
        if request.method != 'POST':
            return Reply(405, b'Use POST.\n', headers=[('Allow', 'POST')])
        if not is_own_site(request) or not request.get(page.MARK):
            self._ignore('foreign', visit.peer)
            return Reply(403, b'Only the page of this front, or a program that sends the header '
                              b'"X-Hostnap: wake", may do this.\n')
        try:
            started = self.service.ask(f'somebody at {visit.peer} pressed the wake button', person=True)
        except HostnapError as error:
            return page.as_json(View(State.FAILED, _sentence(error)), self.name, 503)
        return page.as_json(self._present(), self.name, 202, joined=not started)

    def _present(self) -> View:
        """The state for somebody who waits: this asks the service, but never wakes anything."""
        self.service.ready(self._limits.glance_s)
        return self.service.view()

    def _not_there(self, request: Request, verdict: Verdict) -> Reply:
        view = self.service.view()
        if verdict is Verdict.FOREIGN and not wants_page(request):
            return page.as_text(replace(view, text=f'{view.text} The page of another site cannot wake it.'),
                                403)
        return self._explain(request, view)

    def _sorry(self, request: Request, error: HostnapError) -> Reply:
        return self._explain(request, replace(self.service.view(), text=_sentence(error)))

    def _explain(self, request: Request, view: View) -> Reply:
        if wants_page(request):
            return page.as_page(view, self.name)
        if 'json' in request.get('accept').lower():
            return page.as_json(view, self.name, 503)
        return page.as_text(view)


def _sentence(error: HostnapError) -> str:
    return str(error) if isinstance(error, Refused) else 'hostnap could not record the request. Try again.'


def _wants_stream(request: Request, body: bytes) -> bool:
    """The client asked for an event stream: by its Accept header, or by the body of a JSON
    request that says "stream": true. A WebSocket upgrade is never one."""
    if request.websocket:
        return False
    if 'text/event-stream' in request.get('accept').lower():
        return True
    try:
        found = json.loads(body)
    except ValueError:
        return False
    return isinstance(found, dict) and found.get('stream') is True


def _why_cut(outcome: Outcome) -> str:
    return 'The service ' + ('did not answer in time.' if outcome is Outcome.SILENT
                             else 'closed the stream in the middle.')


def _fields(head: bytes) -> dict[bytes, bytes]:
    return {name.strip().lower(): value.strip().lower() for name, _, value in
            (line.partition(b':') for line in head.split(b'\r\n')[1:])}


class _PassedAnswer(AnswerHead):
    """An answer that is passed on as it comes. If it is an event stream, this follows how it is
    framed, so that a stream the service breaks off can still end with a sentence."""

    def __init__(self, *, may_switch: bool) -> None:
        super().__init__(may_switch=may_switch)
        self._head = b''
        self._is_stream = False
        self._chunks: Body | None = None        # None: the stream ends when the service closes

    def feed(self, data: bytes) -> bytes:
        was = self.complete
        out = super().feed(data)
        if self._chunks is not None and self.complete:
            try:
                self._chunks.feed(out if was else out[len(self._head):])
            except BadRequest:
                self._is_stream = False         # passed on all the same, but nothing is put behind it
        return out

    def last_words(self, outcome: Outcome) -> bytes:
        """What to put behind a stream that was cut, or nothing: if it is no stream, if it came to its
        end, or if the cut is inside a chunk, where no more words fit."""
        if not self._is_stream:
            return b''
        said = error_event(_why_cut(outcome))
        if self._chunks is not None:
            return as_chunk(said, last=True) if self._chunks.between_chunks else b''
        return b'' if outcome is Outcome.DONE else said

    def _clean(self, head: bytes) -> bytes:
        self._head = super()._clean(head)
        fields = _fields(self._head)
        self._is_stream = (self.status == 200 and not fields.keys() & {b'content-length', b'content-encoding'}
                           and fields.get(b'content-type', b'').startswith(b'text/event-stream'))
        if self._is_stream and b'transfer-encoding' in fields:
            self._chunks = Body(None)
        return self._head


class _StopRelay(Exception):
    """The service's answer is not the stream the client asked for: the relay stops here, and the
    error event says why."""

    def __init__(self, status: int) -> None:
        super().__init__(f'the service answered {status}')
        self.status = status


class _StreamAnswer(AnswerHead):
    """The answer of the service to a held stream. The stream has its own head already, so the
    head of the service is dropped and only read: for its status, and for how its body is framed.
    The body is passed on without the marks between chunks, because the open stream has none."""

    def __init__(self) -> None:
        super().__init__(may_switch=False)
        self._head = b''
        self._body: Body | None = None      # None: the body ends when the service closes

    @property
    def ended(self) -> bool:
        """The service sent all of its answer, as far as its framing can tell."""
        return self.complete and (self._body is None or self._body.done)

    def take(self, data: bytes) -> bytes:
        """The part of the stream in ``data``."""
        was = self.complete
        out = self.feed(data)
        if not self.complete:
            return b''
        if not was:
            out = out[len(self._head):]
        if self.status != 200:
            raise _StopRelay(self.status)
        if self._body is None:
            return out
        try:
            return self._body.feed(out)
        except BadRequest:
            raise BadAnswer('its body cannot be understood') from None

    def _clean(self, head: bytes) -> bytes:
        self._head = super()._clean(head)
        fields = _fields(self._head)
        if b'chunked' in fields.get(b'transfer-encoding', b''):
            self._body = Body(None)
        elif fields.get(b'content-length', b'').isdigit():
            self._body = Body(int(fields[b'content-length']))
        return self._head


class _Room:
    """Memory for requests that wait. The controller may be a very small machine."""

    def __init__(self, size: int) -> None:
        self._left = size
        self._lock = threading.Lock()

    @contextmanager
    def reserve(self, size: int) -> Iterator[bool]:
        with self._lock:
            fits = size <= self._left
            if fits:
                self._left -= size
        try:
            yield fits
        finally:
            if fits:
                with self._lock:
                    self._left += size
