"""What the tests of the fronts share: a clock that can jump, a service on loopback that can be
switched on and off, and a stand-in for the engine. No tests of its own."""
from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from ipaddress import ip_network
from pathlib import Path
from typing import Any

from hostnap import config, holds
from hostnap.config import FrontConfig, HostPort, HttpFront, TcpFront
from hostnap.fronts import Fronts, HeaderRules, Limits
from hostnap.fronts.listener import Listener, RelayListener
from hostnap.hooks import HookRunner
from hostnap.model import Blocker, GuestState, HostView, Mode, Phase, Power
from hostnap.parts import Look
from hostnap.store import Event, Store

NOON = 1_800_000_000.0
IN_MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None   # every commit syncs the disk
LOOPBACK = (ip_network('127.0.0.0/8'),)

QUICK = Limits(head_s=0.3, first_message_s=0.2, body_s=0.4, connect_s=1.0, probe_s=1.0, probe_every_s=0.01,
               settle_s=0.03, state_s=0.0, look_s=0.01, half_close_s=0.2, unproven_s=0.3, parting_s=0.3,
               rebind_s=0.05)

HOST = '''
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.20:8006"]
token_file = "/etc/hostnap/token"
fingerprints = ["00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"]
[host.power]
driver = "wol"
mac = "00:00:5E:00:53:20"
broadcast = "192.0.2.255"
presumed_off = true
[[host.guest]]
vmid = 4001
name = "media"
[[host.guest]]
vmid = 4002
name = "desktop"
role = "on_demand"
[[host.guest]]
vmid = 4003
name = "render"
role = "on_demand"
[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
guests = [4002, 4003]
'''


class JumpClock:
    """Real time that can be moved ahead. The wall clock and the monotonic clock go together."""

    def __init__(self) -> None:
        self._began = time.monotonic()
        self._ahead = 0.0

    def now(self) -> float:
        return NOON + self.monotonic()

    def monotonic(self) -> float:
        return 1000.0 + time.monotonic() - self._began + self._ahead

    def boot_id(self) -> str:
        return 'boot-1'

    def synchronised(self) -> bool:
        return True

    def jump(self, seconds: float) -> None:
        self._ahead += seconds


class FakeService:
    """Listens on a port of its own once it is up. Every connection is served by ``answer`` and
    what came in is kept in ``received``."""

    def __init__(self, answer: Callable[[socket.socket, FakeService], None]) -> None:
        self.answer = answer
        self.received: list[bytes] = []
        self.accepted = 0
        self._open: list[socket.socket] = []
        # Bound but not listening: it refuses, and nobody else can get the port meanwhile.
        self._listener = socket.socket()
        self._listener.bind(('127.0.0.1', 0))
        self.address = HostPort('127.0.0.1', self._listener.getsockname()[1])

    def up(self) -> None:
        self._listener.listen(128)
        threading.Thread(target=self._accept, args=(self._listener,), daemon=True).start()

    def down(self) -> None:
        with suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        for sock in self._open:
            sock.close()

    def _accept(self, listener: socket.socket) -> None:
        with suppress(OSError):
            while True:
                sock, _ = listener.accept()
                sock.settimeout(5)
                self.accepted += 1
                self._open.append(sock)
                threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        with sock, suppress(OSError):
            self.answer(sock, self)


def read_request(sock: socket.socket) -> bytes:
    """One request with its body, as a simple server reads it."""
    data = b''
    while b'\r\n\r\n' not in data:
        more = sock.recv(65536)
        if not more:
            return data
        data += more
    head, _, body = data.partition(b'\r\n\r\n')
    lower = head.lower()
    if b'transfer-encoding: chunked' in lower:
        while not body.endswith(b'0\r\n\r\n'):
            body += sock.recv(65536)
    for line in lower.split(b'\r\n'):
        if line.startswith(b'content-length:'):
            while len(body) < int(line.split(b':')[1]):
                body += sock.recv(65536)
    return head + b'\r\n\r\n' + body


def web(sock: socket.socket, service: FakeService) -> None:
    """A web service. The readiness checks of the front are not recorded."""
    request = read_request(sock)
    if b'User-Agent: hostnap\r\n' not in request:
        service.received.append(request)
    sock.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\nX-From: service\r\n\r\nhello')


def read_all(sock: socket.socket, timeout_s: float = 5.0) -> bytes:
    sock.settimeout(timeout_s)
    data = b''
    while more := sock.recv(65536):
        data += more
    return data


def until(true: Callable[[], Any], what: str = 'what was expected') -> None:
    """For things that another thread does. Fails after a few seconds."""
    pause, end = threading.Event(), time.monotonic() + 5
    while not true():
        if time.monotonic() > end:
            raise AssertionError(f'{what} did not happen')
        pause.wait(0.003)


class Starter:
    """Notes which guests were started. ``fail`` is raised instead."""

    def __init__(self) -> None:
        self.started: list[int] = []
        self.fail: Exception | None = None

    def start_guest(self, vmid: int, type: str) -> str | None:
        self.started.append(vmid)
        if self.fail is not None:
            raise self.fail
        return 'UPID:titan:start'


class FrontCase(unittest.TestCase):
    phase = Phase.ASLEEP
    limits = QUICK

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(folder.cleanup)
        self.clock = JumpClock()
        self.path = Path(folder.name) / 'hostnap.sqlite3'
        self.store = Store(self.path, self.clock)
        self.addCleanup(self.store.close)
        self.host = config.parse(HOST).host
        self.starter = Starter()
        self.nudges = 0
        self.guests: dict[int, str] = {}
        self.set_phase(self.phase)

    # -- fronts --

    def front(self, *fronts: FrontConfig, rules: HeaderRules | None = None,
              hooks: HookRunner | None = None) -> Fronts:
        made = Fronts(fronts, self.host, self.store, self.clock, self.starter, self._nudge,
                      rules={fronts[0].name: rules} if rules else None, limits=self.limits, hooks=hooks)
        made.start()
        self.addCleanup(made.stop)
        self.fronts = made
        return made

    def _nudge(self) -> None:
        self.nudges += 1

    def service(self, answer: Callable[[socket.socket, FakeService], None] = web, *,
                up: bool = False) -> FakeService:
        made = FakeService(answer)
        self.addCleanup(made.down)
        if up:
            made.up()
        return made

    def http(self, service: FakeService, **settings: Any) -> HttpFront:
        return HttpFront(**{'name': 'media', 'listen': HostPort('127.0.0.1', 0), 'target': service.address,
                            'allow': LOOPBACK, **settings})

    def tcp(self, service: FakeService, **settings: Any) -> TcpFront:
        return TcpFront(**{'name': 'desktop', 'listen': HostPort('127.0.0.1', 0), 'target': service.address,
                           'allow': LOOPBACK, **settings})

    def listener(self, number: int = 0) -> Listener:
        return self.fronts.listeners[number]

    def relay(self) -> RelayListener:
        listener = self.listener()
        assert isinstance(listener, RelayListener)
        return listener

    def connect(self, source: str = '127.0.0.1') -> socket.socket:
        address = self.listener().addresses[0]
        sock = socket.create_connection((address.host, address.port), 5, (source, 0))
        self.addCleanup(sock.close)
        return sock

    def assert_nobody_left(self) -> None:
        until(lambda: not self.relay().visits(), 'freeing the connection')

    # -- the engine --

    def set_phase(self, phase: Phase) -> None:
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=phase, started=tx.now))

    def wake(self) -> None:
        """The host is ready, as the engine would record it."""
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=Phase.AWAKE, started=tx.now))
            holds.met(tx)

    def look(self, guests: Sequence[GuestState] | None = None) -> Look:
        with self.store.read() as tx:
            phase = tx.operation().phase
        if guests is None:
            guests = [GuestState(vmid, 'qemu', f'guest-{vmid}', status)
                      for vmid, status in self.guests.items()]
        view = HostView(self.clock.now(), Power.ON, True, guests=tuple(guests))
        return Look(view, phase, self.clock.now(), self.clock.monotonic(), Mode.ARMED)

    def tick(self, guests: Sequence[GuestState] | None = None) -> list[Blocker]:
        look = self.look(guests)
        found = self.fronts.blockers(look)
        if look.phase is Phase.AWAKE:
            self.fronts.step(look)
        return found

    def demands(self) -> list[str]:
        """The reasons of all demands ever made."""
        with self.store.read() as tx:
            return [row['reason'] for row in tx.query('SELECT reason FROM demands ORDER BY created')]

    def waiting(self) -> int:
        with self.store.read() as tx:
            return len(holds.waiting(tx))

    def events(self, cause: str) -> list[Event]:
        with self.store.read() as tx:
            return tx.latest_events(50, cause)
