"""What every kind of listener shares: opening its address, letting only allowed clients in,
counting, and stopping.

A listener that cannot open its address is out of service by itself. It says so, tries again
every minute, and the other listeners never notice.
"""
from __future__ import annotations

import errno
import logging
import select
import socket
import threading
import traceback
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from ipaddress import ip_address

from ..config import FrontConfig, HostPort, RelayFront
from ..model import HostnapError
from ..ports import Clock
from ..store import Store
from .limits import Deadline, Limits
from .relay import Exchange, left_within, tune
from .service import Service, State

log = logging.getLogger('hostnap.fronts')

# Why something was not acted on. The first four are worth an event; the others are everyday.
REASONS = {
    'source': 'from an address that is not allowed',
    'refused': 'held back by the limits for automatic wakes',
    'full': 'over the limit of open connections',
    'malformed': 'not understood',
    'foreign': "sent by another site's page",
    'silent': 'without a usable first message',
    'other_address': 'for the address of another machine',
    'own': "hostnap's own magic packets",
    'passive': 'not a sign that somebody wants the service',
    'store': 'not recorded, because the store could not be written',
}
_WORTH_AN_EVENT = ('source', 'refused', 'full', 'malformed', 'store')


@dataclass(frozen=True)
class FrontStatus:
    """What ``hostnap status`` and the API show of one front."""
    name: str
    kind: str
    listen: tuple[str, ...]
    ok: bool                        # it is listening
    problem: str                    # why it is not
    state: State | None = None      # of the service; None for magic packets
    text: str = ''
    open: int = 0
    waiting: int = 0
    ignored: Mapping[str, int] = field(default_factory=dict)     # by reason, since the start
    last_ignored: str = ''


class Listener:
    """One thread that owns the sockets of one front."""
    kind = ''

    def __init__(self, front: FrontConfig, store: Store, clock: Clock, limits: Limits) -> None:
        self.front = front
        self.problem = 'It has not been started yet.'
        self._store = store
        self._clock = clock
        self._limits = limits
        self._sockets: list[socket.socket] = []
        self._told = ''
        self._ignored: Counter[str] = Counter()
        self._reported: Counter[str] = Counter()
        self._last_ignored = ''
        self._count_lock = threading.Lock()
        self._stopping = threading.Event()
        # Closing a socket does not wake a thread that waits for it; a byte in this one does.
        self._bell, self._ear = socket.socketpair()
        self._thread = threading.Thread(target=self._run, name=f'front-{front.name}', daemon=True)

    @property
    def name(self) -> str:
        return self.front.name

    @property
    def addresses(self) -> tuple[HostPort, ...]:
        """What it really listens on."""
        return tuple(HostPort(*sock.getsockname()[:2]) for sock in tuple(self._sockets))

    def start(self) -> None:
        """Opens the address before it returns, if that is possible."""
        self._open()
        self._thread.start()

    def stop(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        self._bell.send(b'x')
        if self._thread.is_alive():
            self._thread.join()
        self._bell.close()
        self._ear.close()

    def status(self) -> FrontStatus:
        with self._count_lock:
            ignored, last = dict(self._ignored), self._last_ignored
        return FrontStatus(self.name, self.kind, self._wanted_addresses(), not self.problem, self.problem,
                           ignored=ignored, last_ignored=last)

    # -- for the kinds of listener --

    def _bind(self) -> list[socket.socket]:
        raise NotImplementedError

    def _wanted_addresses(self) -> tuple[str, ...]:
        raise NotImplementedError

    def _take(self, sock: socket.socket) -> None:
        """Something has arrived at ``sock``."""
        raise NotImplementedError

    def _allows(self, address: str) -> bool:
        found = ip_address(address.partition('%')[0])
        return any(found in network for network in self.front.allow)

    def _ignore(self, reason: str, address: str, about: str = '') -> None:
        """``about`` is what the ignored thing named beside its sender: a magic packet names the
        machine it is for, and a packet for the wrong one is found by that."""
        with self._count_lock:
            self._ignored[reason] += 1
            if reason != 'passive':
                sender = f'{address} (for {about})' if about else address
                self._last_ignored = f'{sender}: {REASONS[reason]}'

    # -- the thread --

    def _run(self) -> None:
        report = Deadline(self._clock, self._limits.report_s)
        while not self._stopping.is_set():
            if not self._sockets:
                self._stopping.wait(self._limits.rebind_s)
                if not self._stopping.is_set():
                    self._open()
            else:
                self._serve(report)
            if not report.left():
                self._report()
                report = Deadline(self._clock, self._limits.report_s)
        self._close()

    def _serve(self, report: Deadline) -> None:
        poll = select.poll()
        for sock in (self._ear, *self._sockets):
            poll.register(sock, select.POLLIN)
        by_number = {sock.fileno(): sock for sock in self._sockets}
        while not self._stopping.is_set() and report.left():
            for number, _ in poll.poll(report.left() * 1000 + 1):
                if number not in by_number:
                    return
                try:
                    self._take(by_number[number])
                except OSError as error:
                    if error.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                        self._stopping.wait(self._limits.look_s)     # until others have let go
                    elif error.errno not in _CLIENTS_FAULT:
                        self._close()
                        self._fail(f'It stopped listening: {error.strerror or error}.')
                        return

    def _open(self) -> None:
        try:
            self._sockets = self._bind()
        except (OSError, HostnapError) as error:
            why = getattr(error, 'strerror', None) or str(error)
            self._fail(f'It cannot listen on {" and ".join(self._wanted_addresses())}: {why}.')
            return
        self.problem = self._told = ''

    def _close(self) -> None:
        for sock in self._sockets:
            sock.close()
        self._sockets = []

    def _fail(self, problem: str) -> None:
        self.problem = problem
        if problem != self._told:
            log.warning('Front "%s" is out of service. %s', self.name, problem)
            if self._event('front-disabled', f'The front "{self.name}" is out of service. {problem} The '
                           'others go on, and it is tried again every minute.', {'front': self.name}):
                self._told = problem

    def _report(self) -> None:
        """One event an hour at most, however many were ignored: a single workstation can try to
        connect 70 times a second."""
        with self._count_lock:
            new = {reason: self._ignored[reason] - self._reported[reason] for reason in _WORTH_AN_EVENT}
            new = {reason: count for reason, count in new.items() if count}
            reported, last = Counter(self._ignored), self._last_ignored
        if new:
            what = ', '.join(f'{count} {REASONS[reason]}' for reason, count in new.items())
            if self._event('front-ignored', f'The front "{self.name}" ignored requests: {what}.',
                           {'front': self.name, 'counts': new, 'last': last}):
                self._reported = reported

    def _event(self, cause: str, text: str, detail: Mapping[str, object]) -> bool:
        try:
            with self._store.tx() as tx:
                tx.event(cause, text, detail)
        except HostnapError as error:
            log.warning('An event could not be saved: %s', error)
            return False
        return True


# What accept() may report about a client that is already gone, or about the network it is in.
_CLIENTS_FAULT = {errno.EAGAIN, errno.ECONNABORTED, errno.EINTR, errno.EPROTO, errno.EPERM, errno.ENETDOWN,
                  errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ENONET, errno.ENOPROTOOPT,
                  errno.EOPNOTSUPP}


@dataclass(eq=False)
class Visit:
    """One client's connection."""
    client: socket.socket
    peer: str
    began: float               # monotonic
    in_use: bool = False       # it shows that a person or program uses the service
    is_work: bool = False      # it will show that if it takes longer than a poll
    waiting: bool = False      # for a service that is not up yet

    def shows_use(self, now: float, poll_s: float) -> bool:
        return self.in_use or (self.is_work and now - self.began > poll_s)


class NotServed(Exception):
    """A waiting client will not get through. Empty text: it has left."""


class RelayListener(Listener):
    """A listener for connections, each with a thread, up to a limit."""

    def __init__(self, front: RelayFront, service: Service, store: Store, clock: Clock,
                 limits: Limits) -> None:
        super().__init__(front, store, clock, limits)
        self.relay = front
        self.service = service
        self._visits: dict[Visit, threading.Thread] = {}
        self._visits_lock = threading.Lock()
        self._used_at: float | None = None

    def serve(self, visit: Visit) -> None:
        """Runs in the connection's own thread. The caller closes the socket."""
        raise NotImplementedError

    @property
    def _capacity(self) -> int:
        raise NotImplementedError

    def stop(self) -> None:
        super().stop()
        with self._visits_lock:
            visits = dict(self._visits)
            for visit in visits:
                with suppress(OSError):
                    visit.client.shutdown(socket.SHUT_RDWR)      # ends whatever its thread waits for
        for thread in visits.values():
            thread.join(self._limits.connect_s + self._limits.probe_s)

    def status(self) -> FrontStatus:
        base, view, visits = super().status(), self.service.view(), self.visits()
        waiting = sum(visit.waiting for visit in visits)
        return FrontStatus(base.name, base.kind, base.listen, base.ok, base.problem, view.state, view.text,
                           len(visits) - waiting, waiting, base.ignored, base.last_ignored)

    def visits(self) -> tuple[Visit, ...]:
        with self._visits_lock:
            return tuple(self._visits)

    def used_since(self, moment: float) -> bool:
        """Was anything asked for after this moment of the monotonic clock? A page is served in
        milliseconds, so looking only for open connections would miss a person who reads."""
        return self._used_at is not None and self._used_at >= moment

    def _note_use(self, visit: Visit) -> None:
        visit.in_use = True
        self._used_at = self._clock.monotonic()

    # -- accepting --

    def _bind(self) -> list[socket.socket]:
        listen = self.relay.listen
        family = socket.AF_INET6 if ':' in listen.host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((listen.host, listen.port))
            sock.listen(128)         # fewer would turn away some of a browser's connections
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        return [sock]

    def _wanted_addresses(self) -> tuple[str, ...]:
        return (str(self.relay.listen),)

    def _take(self, sock: socket.socket) -> None:
        client, address = sock.accept()
        peer = str(address[0]).partition('%')[0]
        reason = 'source' if not self._allows(peer) else 'full' if not self._admit(client, peer) else ''
        if reason:
            self._ignore(reason, peer)
            client.close()

    def _admit(self, client: socket.socket, peer: str) -> bool:
        client.setblocking(True)
        visit = Visit(client, peer, self._clock.monotonic())
        thread = threading.Thread(target=self._attend, args=(visit,), name=f'front-{self.name}-visit',
                                  daemon=True)
        with self._visits_lock:
            if len(self._visits) >= self._capacity:
                return False
            self._visits[visit] = thread
        try:
            thread.start()
        except RuntimeError:         # the system has no thread left
            self._forget(visit)
            return False
        return True

    def _attend(self, visit: Visit) -> None:
        try:
            tune(visit.client)
            self.serve(visit)
        except OSError:
            pass                     # the client is gone
        except Exception as error:
            # Its text may quote what a client sent, so only its kind and place are recorded.
            place = traceback.extract_tb(error.__traceback__)[-1]
            log.error('A connection through the front "%s" failed: %s at %s:%s.', self.name,
                      type(error).__name__, place.name, place.lineno)
        finally:
            if visit.in_use:
                self._note_use(visit)
            self._forget(visit)
            visit.client.close()

    def _forget(self, visit: Visit) -> None:
        with self._visits_lock:
            self._visits.pop(visit, None)

    # -- waiting for the service --

    @contextmanager
    def _connected(self, visit: Visit) -> Iterator[socket.socket | None]:
        sock = self.service.connect()
        try:
            yield sock
        finally:
            if sock is not None:
                sock.close()

    def _raw_patience(self, exchange: Exchange) -> float:
        """The silence allowed on a connection that is passed on as it is."""
        if self._stopping.is_set():
            return 0.0
        over = exchange.up.over or exchange.down.over
        return self._limits.half_close_s if over else self._limits.quiet_s

    def _wait(self, visit: Visit, deadline: Deadline,
              tick: Callable[[], None] | None = None) -> None:
        """Returns when the service answers; raises NotServed if it never will, or if the client
        has left. ``tick``, when given, runs at every look: a waiting stream says something then."""
        visit.waiting = True
        try:
            while not self.service.ready(0.0):
                self.service.keep_asking()
                view = self.service.view()
                if view.over:
                    raise NotServed(view.text)
                if not deadline.left():
                    raise NotServed(f'{view.text} The time to wait for it is over.')
                if left_within(visit.client, min(self._limits.look_s, deadline.left())):
                    raise NotServed('')
                if tick is not None:
                    tick()
        finally:
            visit.waiting = False
