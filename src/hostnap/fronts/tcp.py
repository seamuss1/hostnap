"""The TCP front: holds a connection, wakes, and passes it on when the service is up.

The client keeps its one connection. What it sent first is passed on first and unchanged, so the
service cannot tell that anybody was in between, and nothing is decrypted.
"""
from __future__ import annotations

import socket

from ..config import TcpFront
from ..model import HostnapError, Phase, Refused
from ..ports import Clock
from ..store import Store
from .classify import MAX_FIRST_MESSAGE, first_message
from .limits import Deadline, Limits
from .listener import NotServed, RelayListener, Visit
from .relay import Exchange, Outcome, abort
from .service import Service


class TcpListener(RelayListener):
    kind = 'tcp'

    def __init__(self, front: TcpFront, service: Service, store: Store, clock: Clock,
                 limits: Limits) -> None:
        super().__init__(front, service, store, clock, limits)
        self._rule = front.wake_on
        self._most = front.max_connections

    @property
    def _capacity(self) -> int:
        return self._most

    def serve(self, visit: Visit) -> None:
        """On a host that is awake the connection is passed on at once. In every other phase, also
        while the host is about to shut down, the client must first show that it means it."""
        if self.service.view().phase is Phase.AWAKE and self.service.ready(self._limits.glance_s) \
                and self._pass_on(visit, b''):
            return
        first = self._first_message(visit.client)
        if first is None:
            self._ignore('silent', visit.peer)
            return
        try:
            self.service.ask(f'a connection from {visit.peer}')
        except HostnapError as error:
            # A host that is on may still serve the client; one that is off will not be woken.
            if not self.service.ready(self._limits.glance_s):
                self._ignore('refused' if isinstance(error, Refused) else 'store', visit.peer)
                return
        self._note_use(visit)
        deadline = Deadline(self._clock, self.relay.wait_s)
        try:
            while True:
                self._wait(visit, deadline)
                if self._pass_on(visit, first):
                    return
        except NotServed:
            abort(visit.client)      # there is no way to tell the reason; it is in the status

    def _first_message(self, client: socket.socket) -> bytes | None:
        """What the client sent, once it is enough to tell that it wants the service."""
        deadline = Deadline(self._clock, self._limits.first_message_s)
        data = b''
        while (wanted := first_message(self._rule, data)) is None and len(data) < MAX_FIRST_MESSAGE:
            client.settimeout(max(deadline.left(), 0.001))
            try:
                more = client.recv(MAX_FIRST_MESSAGE - len(data))
            except TimeoutError:
                return None
            if not more:
                return None
            data += more
        return data if wanted else None

    def _pass_on(self, visit: Visit, first: bytes) -> bool:
        """False if the service did not take the connection; then nothing was sent to it."""
        with self._connected(visit) as service:
            if service is None:
                return False

            seen, heard = b'', False

            def from_client(data: bytes) -> bytes:
                # What would not wake the host is no use either, though it is passed on.
                nonlocal seen
                if not visit.in_use:
                    seen = (seen + data)[:MAX_FIRST_MESSAGE]
                    if not first_message(self._rule, seen):
                        return data
                self._note_use(visit)
                return data

            def from_service(data: bytes) -> bytes:
                nonlocal heard
                heard = True
                self.service.answered()
                return data

            def patience() -> float:
                if not visit.in_use:
                    return self._limits.unproven_s
                return self._raw_patience(exchange)

            exchange = Exchange(visit.client, service, self._clock, raw=True, patience=patience)
            exchange.up.convert = from_client
            exchange.down.convert = from_service
            exchange.up.put(first)
            if self._rule == 'connect':
                self._note_use(visit)
            outcome = exchange.run()
            if visit.in_use and not heard:
                self.service.doubt()
            if outcome is Outcome.SERVICE_GONE:
                abort(visit.client)
            return True
