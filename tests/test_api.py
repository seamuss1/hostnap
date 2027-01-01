"""The API over real sockets, with the real store, holds, claims and backup window behind it. Only the
engine is a stand-in, because a test has to say what the last look at the host gave."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import stat
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest import mock

from hostnap import claims, holds
from hostnap.alerts import Alerts
from hostnap.answer.manager import ClaimStatus
from hostnap.api import ApiLimits, ApiServer, NetworkDoor, Place, Route, Shares, build_status, hide_ids
from hostnap.backup import BackupWindow
from hostnap.claims import ClaimRequest
from hostnap.client import IdleGuest
from hostnap.config import ApiConfig, ApiToken, Config, HostPort, parse
from hostnap.doctor import Finding, Level
from hostnap.engine import Drill, GuestLine, NextWake, Reason, Report, SleepRequest, Snapshot, report
from hostnap.fronts import FrontStatus, State
from hostnap.holds import WakeLimits
from hostnap.model import BadConfig, Kind, Mode, Phase, Power, Refused, Role, Unavailable
from hostnap.ports import Reading
from hostnap.probes import GuestTraffic
from hostnap.store import Store, Tx

CONFIG = """
[controller]
time_zone = "UTC"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://atlas.example.net:8006"]
token_file = "/etc/hostnap/token"
system_trust = true
[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/bmc"
[[host.guest]]
vmid = 4001
name = "media"
role = "service"
[[host.guest]]
vmid = 4002
name = "desktop"
role = "on_demand"
[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
guests = [4002]
[[host.gpu]]
name = "card1"
pci = "0000:04:00.0"
[[backup.window]]
name = "nightly"
at = "03:00"
[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [4001, 4002]
storage = "vault"
max_runtime = "2h"
"""
CONTROLLER = parse(CONFIG)
MEMORY = Path('/dev/shm')  # a disk that needs no time to sync
QUICK = ApiLimits(request_s=0.4, answer_s=2.0, parting_s=0.2, look_every_s=0.05, status_s=0.0)
RIGHTS = ('read', 'wake', 'lease', 'claim', 'operate')
DOUBT = Finding(
    'Controller', 'same-machine', Level.WARN, 'It could not be checked.', 'Check again while titan is on.'
)


class ShiftedClock:
    """The real clock, whose wall time a test can move."""

    def __init__(self) -> None:
        self.shift = 0.0

    def now(self) -> float:
        return time.time() + self.shift

    def monotonic(self) -> float:
        return time.monotonic()

    def boot_id(self) -> str:
        return 'boot-1'

    def synchronised(self) -> bool:
        return True


def snapshot(at: float, **changes: Any) -> Snapshot:
    usual = Snapshot(
        at=at,
        looked_at=at,
        host='titan',
        mode=Mode.ARMED,
        phase=Phase.AWAKE,
        step='titan is on.',
        cause='cli:ada',
        since=at - 7200,
        deadline=None,
        busy=False,
        ready=True,
        power=Power.ON,
        power_text='titan is on: its Proxmox API answers.',
        power_reason='api',
        power_sources=(Reading('ipmi', Power.ON, at - 5, watts=212.0),),
        power_proven=('ipmi',),
        watts=212.0,
        guests=(
            GuestLine(4001, 'media', Role.SERVICE, 'running'),
            GuestLine(4002, 'desktop', Role.ON_DEMAND, 'stopped'),
        ),
        idle_needed_s=1800,
        next_wake=NextWake(at + 36000, 'schedule:morning'),
        sleeps_today=1,
        last_asleep=at - 40000,
        last_awake=at - 7200,
    )
    return replace(usual, **changes)


@dataclass
class StandIn:
    """The engine, seen from the API: what it says, and what it was asked."""

    snapshot: Snapshot
    asked: list[tuple[str, str]] = field(default_factory=list)
    nudges: int = 0
    turned_down: Exception | None = None

    def nudge(self) -> None:
        self.nudges += 1

    def _ask(self, what: str, who: str) -> None:
        if self.turned_down is not None:
            raise self.turned_down
        self.asked.append((what, who))

    def refusal(self, what: str) -> Refused | None:
        return self.turned_down if isinstance(self.turned_down, Refused) else None

    def sleep_now(self, who: str) -> SleepRequest:
        self._ask('sleep', who)
        return SleepRequest('waiting', self.snapshot.at, who)

    def start_drill(self, who: str) -> Drill:
        self._ask('drill', who)
        return Drill('waiting', self.snapshot.at, who, 'secret-looking-fingerprint')

    def arm(self, who: str) -> None:
        self._ask('arm', who)

    def disarm(self, who: str) -> None:
        self._ask('disarm', who)


class Fronts:
    def status(self) -> tuple[FrontStatus, ...]:
        return (
            FrontStatus(
                'desktop',
                'tcp',
                ('192.0.2.10:3389',),
                True,
                '',
                State.ASLEEP,
                'titan is asleep.',
                ignored={'passive': 3},
            ),
        )


class Answering:
    """The answerer, as the API sees it: one address of a sleeping machine, answered for."""

    def status(self) -> tuple[ClaimStatus, ...]:
        return (ClaimStatus('192.0.2.41', 'guest', 'held', 4.0, '', 4001),)


class IdleStops:
    idle = (IdleGuest(4002, 'desktop', 900.0, 720.0, 900.0, 'idle', ''),)


class Panel:
    fingerprint = 'secret-looking-fingerprint'


class Probes:
    traffic = (GuestTraffic(4001, 'media', 65536, 900.0, 70000.0, 114688),)


class Notifier:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.problem: Exception | None = None
        self.hold: threading.Event | None = None

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        if self.hold is not None:
            self.hold.wait(5)
        if self.problem is not None:
            raise self.problem
        self.sent.append(text)


class Lab:
    """What ``wiring.App`` is to the API."""

    def __init__(self, folder: Path, config: Config = CONTROLLER) -> None:
        self.config = config
        self.clock = ShiftedClock()
        self.store = Store(folder / 'hostnap.sqlite3', self.clock)
        self.engine = StandIn(snapshot(self.clock.now()))
        self.panel = Panel()
        self.probes = Probes()
        self.backup = BackupWindow(config.backup, self.store, self.clock, None, None)  # type: ignore[arg-type]
        self.fronts = Fronts()
        self.answer = Answering()
        self.idle_stops = IdleStops()
        self.notifier = Notifier()
        self.alerts = Alerts(self.store, self.notifier, 'titan')
        self.ports: Any = None  # only the check for the own machine would use them, and it is replaced
        self.limits = WakeLimits()
        self.tick_limit_s = 100.0

    def phase(self, phase: Phase) -> None:
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=phase, started=tx.now))


@dataclass
class Heard:
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def code(self) -> str:
        return self.json['error']['code']


def hear(sock: socket.socket) -> Heard:
    data = b''
    with contextlib.suppress(ConnectionResetError):
        while part := sock.recv(65536):
            data += part
    head, _, body = data.partition(b'\r\n\r\n')
    first, *lines = head.decode('latin-1').split('\r\n')
    headers = {name.lower(): value for name, _, value in (line.partition(': ') for line in lines)}
    return Heard(int(first.split()[1]), headers, body)


class ServerCase(unittest.TestCase):
    """A running server on both addresses, with one token for each right and one for all."""

    limits = QUICK
    host = '127.0.0.1'

    def setUp(self) -> None:
        logging.getLogger('hostnap').setLevel(logging.CRITICAL)
        self.addCleanup(logging.getLogger('hostnap').setLevel, logging.NOTSET)
        folder = tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.lab = Lab(self.folder)
        self.addCleanup(self.lab.store.close)
        self.place = Finding('Controller', 'same-machine', Level.PASS, 'This machine does not run on titan.')
        looked = mock.patch('hostnap.api.same_machine', lambda config, ports: self.place)
        looked.start()
        self.addCleanup(looked.stop)
        self.lab.phase(Phase.AWAKE)
        with self.lab.store.tx() as tx:
            tx.set_mode(Mode.ARMED)
            tx.sample('awake')
        self.path = self.folder / 'api.sock'
        grants = {**{right: (right,) for right in RIGHTS}, 'all': RIGHTS}
        tokens = tuple(
            ApiToken(name=name, sha256=hashlib.sha256(f'token-{name}'.encode()).hexdigest(), rights=rights)
            for name, rights in grants.items()
        )
        self.api = ApiConfig(socket=self.path, listen=HostPort(self.host, 0), tokens=tokens)
        self.server = self.start()

    def start(self) -> ApiServer:
        server = ApiServer(self.lab, self.api, '1.2.3', self.limits)
        server.start()
        self.addCleanup(server.stop)
        return server

    @property
    def port(self) -> int:
        address = self.server.address
        assert address is not None
        return address.port

    @property
    def network(self) -> NetworkDoor:
        assert self.server._network is not None
        return self.server._network

    def until(self, done: Callable[[], object]) -> None:
        end = time.monotonic() + 5
        while not done():
            self.assertLess(time.monotonic(), end, 'this never happened')
            time.sleep(0.005)

    def tcp(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=5)
        self.addCleanup(sock.close)
        return sock

    def unix(self) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.settimeout(5)
        sock.connect(str(self.path))
        return sock

    def ask(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        token: str | None = 'all',
        headers: Mapping[str, str] | None = None,
        sock: socket.socket | None = None,
    ) -> Heard:
        """Over TCP with this token, or over ``sock``."""
        data = b'' if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        given = {'Host': 'localhost', 'Content-Length': str(len(data))}
        if token:
            given['Authorization'] = f'Bearer token-{token}'
        given |= headers or {}
        head = '\r\n'.join(
            [f'{method} {path} HTTP/1.1', *(f'{name}: {value}' for name, value in given.items())]
        )
        with sock or self.tcp() as sock:
            sock.sendall(head.encode() + b'\r\n\r\n' + data)
            return hear(sock)

    def local(self, method: str, path: str, body: Any = None) -> Heard:
        return self.ask(method, path, body, token=None, sock=self.unix(), headers={'Host': 'hostnap'})

    def lease(self, owner: str = 'ada') -> str:
        with self.lab.store.tx() as tx:
            return holds.acquire(tx, owner, 'render', 3600).id

    def claim(self, owner: str = 'ada', gpus: tuple[str, ...] = ('card0',)) -> str:
        with self.lab.store.tx() as tx:
            return claims.acquire(
                tx, ClaimRequest(gpus, owner, 'training', 3600), self.lab.config.host
            ).claim.id

    def latest(self, cause: str) -> Any:
        with self.lab.store.read() as tx:
            return tx.latest_events(1, cause)[0]

    def count(self, table: str) -> int:
        with self.lab.store.read() as tx:
            return int(tx.query(f'SELECT count(*) FROM {table}')[0][0])


# Every request with its right, a body that is well-formed, and the way it changes something.
REQUESTS = {
    ('GET', '/'): 'read',
    ('GET', '/metrics'): 'read',
    ('GET', '/v1/status'): 'read',
    ('GET', '/v1/events'): 'read',
    ('GET', '/v1/report'): 'read',
    ('GET', '/v1/config'): 'read',
    ('GET', '/v1/leases'): 'read',
    ('GET', '/v1/claims'): 'read',
    ('GET', '/v1/backup/windows'): 'read',
    ('POST', '/v1/wake'): 'wake',
    ('GET', '/v1/demands/x'): 'wake',
    ('POST', '/v1/sleep'): 'operate',
    ('POST', '/v1/pause'): 'operate',
    ('POST', '/v1/resume'): 'operate',
    ('POST', '/v1/drill'): 'operate',
    ('POST', '/v1/arm'): 'operate',
    ('POST', '/v1/disarm'): 'operate',
    ('POST', '/v1/notify/test'): 'operate',
    ('POST', '/v1/backup/run'): 'operate',
    ('POST', '/v1/leases'): 'lease',
    ('POST', '/v1/leases/x/renew'): 'lease',
    ('DELETE', '/v1/leases/x'): 'lease',
    ('POST', '/v1/claims'): 'claim',
    ('GET', '/v1/claims/x'): 'claim',
    ('POST', '/v1/claims/x/renew'): 'claim',
    ('DELETE', '/v1/claims/x'): 'claim',
}


class RightsTest(ServerCase):
    def test_the_table_above_is_complete(self) -> None:
        routes = {
            (route.method, route.path.replace('<id>', 'x')): route.right for route in self.server._api.routes
        }
        self.assertEqual(routes.pop(('GET', '/healthz')), '')
        self.assertEqual(routes, REQUESTS)

    def test_a_token_opens_only_what_its_rights_say(self) -> None:
        for (method, path), right in REQUESTS.items():
            for held in RIGHTS:
                if held != right:
                    with self.subTest(f'{method} {path} with {held}'):
                        heard = self.ask(method, path, token=held)
                        self.assertEqual((heard.status, heard.code), (403, 'forbidden'))
        self.assertEqual(self.lab.engine.asked, [])
        self.assertEqual(self.lab.engine.nudges, 0)

    def test_the_right_token_is_let_through(self) -> None:
        for (method, path), right in REQUESTS.items():
            with self.subTest(f'{method} {path}'):
                self.assertNotIn(self.ask(method, path, token=right).status, (401, 403, 500))

    def test_whoever_has_made_a_token_needs_it_and_a_neighbour_may_read_only_without_any(self) -> None:
        for method, path in REQUESTS:
            with self.subTest(f'{method} {path}'):
                self.assertEqual(self.ask(method, path, token=None).status, 401)
        self.server.stop()
        self.api = replace(self.api, tokens=())
        self.server = self.start()
        for method, path in REQUESTS:
            with self.subTest(f'{method} {path} while there is no token at all'):
                heard = self.ask(method, path, token=None)
                self.assertEqual(heard.status, 200 if path in ('/', '/metrics') else 401)

    def test_a_wrong_token_is_worse_than_none(self) -> None:
        for path in ('/', '/metrics', '/v1/status'):
            for value in (
                'Bearer token-none',
                'Bearer',
                'Bearer ',
                'Digest token-all',
                'token-all',
                'Basic ' + base64.b64encode(b'x:token-none').decode(),
            ):
                with self.subTest(f'{path} {value}'):
                    heard = self.ask('GET', path, token=None, headers={'Authorization': value})
                    self.assertEqual((heard.status, heard.code), (401, 'unauthorised'))
                    self.assertIn('www-authenticate', heard.headers)

    def test_the_hash_of_a_token_is_not_the_token(self) -> None:
        digest = self.api.tokens[0].sha256
        self.assertEqual(
            self.ask('GET', '/v1/status', token=None, headers={'Authorization': f'Bearer {digest}'}).status,
            401,
        )

    def test_a_proxy_on_this_machine_does_not_make_its_clients_neighbours(self) -> None:
        self.server.stop()
        self.api = replace(self.api, tokens=())
        self.server = self.start()
        self.assertEqual(self.ask('GET', '/', token=None).status, 200)
        for name in ('X-Forwarded-For', 'Forwarded', 'X-Real-IP', 'Via'):
            with self.subTest(name):
                self.assertEqual(self.ask('GET', '/', token=None, headers={name: '198.51.100.7'}).status, 401)

    def test_a_browser_can_log_in_to_the_page_and_to_nothing_else(self) -> None:
        login = {'Authorization': 'Basic ' + base64.b64encode(b'anybody:token-read').decode()}
        self.assertEqual(self.ask('GET', '/', token=None, headers=login).status, 200)
        self.assertEqual(self.ask('GET', '/v1/status', token=None, headers=login).status, 401)
        operate = {'Authorization': 'Basic ' + base64.b64encode(b'x:token-all').decode()}
        self.assertEqual(self.ask('POST', '/v1/disarm', token=None, headers=operate).status, 401)

    def test_the_socket_needs_no_token(self) -> None:
        self.assertEqual(self.local('GET', '/v1/status').status, 200)
        self.assertEqual(self.local('POST', '/v1/disarm').status, 200)

    def test_health_is_for_everybody_and_tells_nothing_else(self) -> None:
        heard = self.ask('GET', '/healthz', token=None)
        self.assertEqual((heard.status, heard.json), (200, {'ok': True}))
        self.lab.engine.snapshot = snapshot(self.lab.clock.now() - 161)  # 60 s and the longest tick
        heard = self.ask('GET', '/healthz', token=None)
        self.assertEqual((heard.status, heard.json), (503, {'ok': False}))


class IdsTest(ServerCase):
    """An id entitles to renew and release, so only those who may do that see one."""

    def setUp(self) -> None:
        super().setUp()
        self.ids = {'lease': self.lease(), 'claim': self.claim()}
        with self.lab.store.tx() as tx:
            for one in (*holds.blockers(tx), *claims.blockers(tx)):
                tx.sample('awake', one.key)
            reasons = tuple(
                Reason(one.kind, one.key, one.reason, tx.now, True, one.until, one.detail)
                for one in (*holds.blockers(tx), *claims.blockers(tx))
            )
            tx.event('hold-long', 'titan has been kept on.', {'reasons': [one.key for one in reasons]})
        self.lab.engine.snapshot = snapshot(self.lab.clock.now(), reasons=reasons)
        self.reads = [path for (method, path), right in REQUESTS.items() if right == 'read']

    def test_a_reader_never_sees_an_id(self) -> None:
        for path in self.reads:
            heard = self.ask('GET', path, token='read')
            self.assertEqual(heard.status, 200)
            for kind, one in self.ids.items():
                with self.subTest(f'{kind} in {path}'):
                    self.assertNotIn(one.encode(), heard.body)

    def test_the_ids_are_where_this_test_believes_them_to_be(self) -> None:
        for path in ('/v1/status', '/v1/events'):
            body = self.ask('GET', path).body
            for one in self.ids.values():
                self.assertIn(one.encode(), body)

    def test_each_right_shows_its_own_kind(self) -> None:
        for right, other in (('lease', 'claim'), ('claim', 'lease')):
            shown = json.dumps(hide_ids({'a': [self.ids['lease'], {self.ids['claim']: 1}]}, (right,)))
            self.assertIn(self.ids[right], shown)
            self.assertNotIn(self.ids[other], shown)

    def test_the_stand_in_tells_two_apart_and_opens_nothing(self) -> None:
        self.lease('bob')
        shown = [one['id'] for one in self.ask('GET', '/v1/leases', token='read').json['leases']]
        self.assertEqual(len(set(shown)), 2)
        self.assertTrue(all(one.startswith('hidden-') for one in shown))
        self.assertEqual(self.ask('DELETE', f'/v1/leases/{shown[0]}').status, 409)
        self.assertEqual(self.count('leases'), 2)

    def test_the_page_shows_none_even_to_those_who_may_do_all(self) -> None:
        for heard in (self.ask('GET', '/'), self.local('GET', '/')):
            for one in self.ids.values():
                self.assertNotIn(one.encode(), heard.body)

    def test_the_log_shows_none(self) -> None:
        with self.assertLogs('hostnap.api', 'INFO') as log:
            self.ask('POST', f'/v1/leases/{self.ids["lease"]}/renew', {'for_s': 7200})
            self.ask('DELETE', f'/v1/claims/{self.ids["claim"]}')
            self.wait_for(lambda: len(log.output) == 2)
        self.assertIn('api:all: POST /v1/leases/<id>/renew', log.output[0])
        self.assertNotRegex('\n'.join(log.output), r'[0-9a-f]{12}')

    def wait_for(self, done: Any) -> None:
        end = time.monotonic() + 5
        while not done() and time.monotonic() < end:
            time.sleep(0.01)


class ForeignTest(ServerCase):
    """Pages of other sites that run in the owner's browser."""

    def test_a_page_may_not_change_anything(self) -> None:
        for origin in ('https://evil.example', 'null', f'http://localhost:{self.port}', ''):
            for sock in (self.tcp(), self.unix()):
                with self.subTest(origin):
                    heard = self.ask(
                        'POST', '/v1/wake', {'reason': 'x'}, headers={'Origin': origin}, sock=sock
                    )
                    self.assertEqual((heard.status, heard.code), (403, 'foreign'))
        self.assertEqual(
            self.ask('DELETE', f'/v1/leases/{self.lease()}', headers={'Origin': 'null'}).status, 403
        )
        self.assertEqual((self.count('demands'), self.count('leases')), (0, 1))

    def test_a_page_may_read_but_no_other_site_can(self) -> None:
        heard = self.ask('GET', '/v1/status', headers={'Origin': 'https://evil.example'})
        self.assertEqual(heard.status, 200)
        self.assertFalse([name for name in heard.headers if name.startswith('access-control')])
        self.assertEqual(self.ask('OPTIONS', '/v1/status').status, 405)

    def test_another_name_for_this_machine_is_refused(self) -> None:
        for host in (
            'evil.example',
            f'evil.example:{self.port}',
            'localhost.evil.example',
            '192.0.2.1',
            '127.0.0.1.evil.example:80',
            '',
        ):
            for path in ('/', '/metrics', '/healthz', '/v1/status'):
                with self.subTest(f'{host} {path}'):
                    heard = self.ask('GET', path, headers={'Host': host})
                    self.assertEqual((heard.status, heard.code), (421, 'wrong_host'))

    def test_its_own_names_are_accepted_with_any_port(self) -> None:
        for host in ('localhost', 'LOCALHOST:8080', '127.0.0.1', '127.0.0.1:1', '[::1]:9'):
            with self.subTest(host):
                self.assertEqual(self.ask('GET', '/', headers={'Host': host}).status, 200)


class ActionsTest(ServerCase):
    def test_a_wake_is_an_explicit_demand_of_whoever_asks(self) -> None:
        self.lab.phase(Phase.ASLEEP)
        heard = self.ask('POST', '/v1/wake', {'reason': 'render tonight', 'for_s': 600})
        demand = heard.json['demand']
        self.assertEqual(
            (demand['source'], demand['reason'], heard.json['state']),
            ('api:all', 'render tonight', 'waiting'),
        )
        self.assertAlmostEqual(demand['expires'] - demand['created'], 600, delta=1)
        self.assertEqual(self.lab.engine.nudges, 1)
        with self.lab.store.read() as tx:
            row = tx.query('SELECT automatic, asked_at FROM demands')[0]
        self.assertEqual(tuple(row), (0, None))
        self.assertEqual(self.ask('GET', f'/v1/demands/{demand["id"]}').json['demand'], demand)

    def test_only_a_person_skips_the_pause_after_a_failure(self) -> None:
        self.lab.phase(Phase.ASLEEP)
        self.ask('POST', '/v1/wake', {'reason': 'now', 'person': True})
        with self.lab.store.read() as tx:
            self.assertIsNotNone(tx.query('SELECT asked_at FROM demands')[0][0])

    def test_the_users_name_is_recorded_on_the_socket(self) -> None:
        self.assertEqual(self.local('POST', '/v1/wake', {'reason': 'x'}).json['demand']['source'], 'cli:root')
        self.local('POST', '/v1/disarm')
        self.assertEqual(self.lab.engine.asked, [('disarm', 'root')])

    def test_every_change_says_who_asked_and_wakes_the_engine(self) -> None:
        lease = self.ask('POST', '/v1/leases', {'owner': 'ada', 'reason': 'copy', 'for_s': 600}).json['id']
        claim = self.ask(
            'POST',
            '/v1/claims',
            {'gpus': ['card1'], 'owner': 'ada', 'reason': 'train', 'ttl_s': 600, 'op_id': 'one'},
        ).json['claim']['id']
        steps = [
            ('lease-acquired', None),
            ('claim-preparing', None),
            ('lease-renewed', ('POST', f'/v1/leases/{lease}/renew', {'for_s': 900})),
            ('lease-released', ('DELETE', f'/v1/leases/{lease}', None)),
            ('claim-released', ('DELETE', f'/v1/claims/{claim}', None)),
            ('paused', ('POST', '/v1/pause', {'reason': 'work on the rack'})),
            ('resumed', ('POST', '/v1/resume', None)),
            ('window-opened', ('POST', '/v1/backup/run', {'window': 'nightly'})),
        ]
        for cause, request in steps:
            with self.subTest(cause):
                before = self.lab.engine.nudges
                if request is not None:
                    self.assertEqual(self.ask(*request).status, 200)
                    self.assertEqual(self.lab.engine.nudges, before + 1)
                self.assertEqual(self.latest(cause).detail['by'], 'api:all')

    def test_events_of_others_are_not_signed(self) -> None:
        self.lease()
        self.ask('POST', '/v1/pause', {'reason': 'x'})
        self.assertNotIn('by', self.latest('lease-acquired').detail)

    def test_a_refused_change_leaves_nothing(self) -> None:
        self.lab.phase(Phase.ASLEEP)
        heard = self.ask('POST', '/v1/leases', {'owner': 'ada', 'reason': 'x', 'for_s': 600})
        self.assertEqual((heard.status, heard.code), (409, 'refused'))
        self.assertIn('asleep', heard.json['error']['message'])
        self.assertIn('hostnap wake', heard.json['error']['hint'])
        self.assertEqual((self.count('leases'), self.lab.engine.nudges), (0, 0))

    def test_a_pause_has_an_end_unless_asked_otherwise(self) -> None:
        lease = self.ask('POST', '/v1/pause', {'reason': 'x'}).json['lease']
        self.assertAlmostEqual(lease['expires'] - lease['created'], 7200, delta=1)
        self.assertEqual((lease['owner'], lease['kind']), ('api:all', 'pause'))
        lease = self.ask('POST', '/v1/pause', {'reason': 'x', 'until_resumed': True}).json['lease']
        self.assertIsNone(lease['expires'])
        self.assertEqual(
            self.ask('POST', '/v1/pause', {'reason': 'x', 'until_resumed': True, 'for_s': 60}).status, 400
        )
        self.assertEqual(self.ask('POST', '/v1/resume').json, {'resumed': True})
        self.assertEqual(self.ask('POST', '/v1/resume').json, {'resumed': False})

    def test_a_drill_and_arming_need_the_hosts_name(self) -> None:
        for path in ('/v1/drill', '/v1/arm'):
            for body, status in (
                (None, 400),
                ({'confirm': ''}, 409),
                ({'confirm': 'Titan'}, 409),
                ({'confirm': 'atlas'}, 409),
                ({'confirm': True}, 400),
            ):
                with self.subTest(f'{path} {body}'):
                    self.assertEqual(self.ask('POST', path, body).status, status)
        self.assertEqual(self.lab.engine.asked, [])
        self.assertEqual(self.ask('POST', '/v1/arm', {'confirm': 'titan'}).json, {'mode': 'armed'})
        drill = self.ask('POST', '/v1/drill', {'confirm': 'titan'}).json
        self.assertEqual(drill['state'], 'waiting')
        self.assertNotIn('fingerprint', drill)
        self.assertEqual(self.lab.engine.asked, [('arm', 'api:all'), ('drill', 'api:all')])

    def test_neither_is_possible_from_the_host_itself(self) -> None:
        for level, other, status in (
            (Level.FAIL, False, 409),
            (Level.FAIL, True, 409),
            (Level.WARN, False, 409),
            (Level.WARN, True, 200),
            (Level.PASS, False, 200),
        ):
            self.place = Finding('Controller', 'same-machine', level, 'It shares the kernel.', 'Move it.')
            for path in ('/v1/drill', '/v1/arm'):
                with self.subTest(f'{path} {level} {other}'):
                    self.lab.engine.asked.clear()
                    heard = self.ask('POST', path, {'confirm': 'titan', 'other_machine': other})
                    self.assertEqual((heard.status, len(self.lab.engine.asked)), (status, status == 200))
                    if status == 409:
                        error = heard.json['error']
                        self.assertIn('It shares the kernel. Nothing was done.', error['message'])
                        self.assertIn('Move it.', error['hint'])
        odd = {'confirm': 'titan', 'other_machine': 'yes'}
        self.assertEqual(self.ask('POST', '/v1/arm', odd).status, 400)

    def test_a_host_that_is_off_is_another_machine(self) -> None:
        self.place = DOUBT
        self.lab.phase(Phase.ASLEEP)
        for reason, status in (('proven_off', 200), ('presumed_off', 409)):
            with self.subTest(reason):
                now = self.lab.clock.now()
                self.lab.engine.snapshot = snapshot(
                    now, phase=Phase.ASLEEP, power=Power.OFF, power_reason=reason
                )
                heard = self.ask('POST', '/v1/arm', {'confirm': 'titan'})
                self.assertEqual(heard.status, status)
        # The doubt goes away with the next wake, so nobody is led to overrule the check.
        self.assertEqual(heard.json['error']['hint'], 'Check again while titan is on.')
        self.assertEqual(self.lab.engine.asked, [('arm', 'api:all')])

    def test_the_reason_of_the_engine_comes_before_a_doubt(self) -> None:
        self.place = DOUBT
        self.lab.engine.turned_down = Refused('titan is not awake.', '"hostnap status" shows more.')
        for path in ('/v1/drill', '/v1/arm'):
            heard = self.ask('POST', path, {'confirm': 'titan'})
            self.assertEqual((heard.status, heard.code), (409, 'refused'))
            self.assertEqual(heard.json['error']['message'], 'titan is not awake.')
        self.assertEqual(self.lab.engine.asked, [])

    def test_a_drill_that_failed_early_leaves_the_proof_of_the_one_before(self) -> None:
        proof = Panel.fingerprint
        for drill, counts in (
            (Drill('passed', 1.0, 'ada', proof), True),
            (Drill('passed', 1.0, 'ada', 'other settings'), False),
            (Drill('failed', 1.0, 'ada', proof), False),
            (Drill('failed', 1.0, 'ada', proof, earlier=proof), True),
        ):
            with self.subTest(drill):
                self.lab.engine.snapshot = snapshot(self.lab.clock.now(), drill=drill)
                self.assertIs(build_status(self.lab, '1.2.3').drill.counts, counts)  # type: ignore[union-attr]

    def test_whoever_gives_up_during_the_look_at_this_machine_starts_nothing(self) -> None:
        looking, go_on, done = threading.Event(), threading.Event(), threading.Event()

        def slow(config: Config, ports: Any) -> Finding:
            looking.set()
            go_on.wait(5)
            return self.place

        for path in ('/v1/drill', '/v1/arm'):
            for leaves in (True, False):
                with self.subTest(path, leaves=leaves), mock.patch('hostnap.api.same_machine', slow):
                    for event in (looking, go_on, done):
                        event.clear()
                    self.lab.engine.asked.clear()
                    client = socket.create_connection((self.host, self.port), timeout=5)
                    body = b'{"confirm": "titan"}'
                    client.sendall(
                        f'POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer token-all\r\n'
                        f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n'.encode()
                        + body
                    )
                    self.assertTrue(looking.wait(5))
                    if leaves:
                        client.close()
                    go_on.set()
                    if not leaves:
                        self.assertEqual(hear(client).status, 200)
                        client.close()
                    self.until(lambda: not self.server._network._clients)  # type: ignore[union-attr]
                    self.assertEqual(len(self.lab.engine.asked), 0 if leaves else 1)

    def test_sleep_and_disarm(self) -> None:
        self.assertEqual(self.ask('POST', '/v1/sleep').json['who'], 'api:all')
        self.assertEqual(self.ask('POST', '/v1/disarm').json, {'mode': 'observe'})
        self.lab.engine.turned_down = Refused('hostnap only observes.', 'Run "hostnap arm".')
        heard = self.ask('POST', '/v1/sleep')
        self.assertEqual(
            (heard.status, heard.json['error']),
            (409, {'code': 'refused', 'message': 'hostnap only observes.', 'hint': 'Run "hostnap arm".'}),
        )

    def test_a_test_message(self) -> None:
        self.assertEqual(self.ask('POST', '/v1/notify/test').json, {'sent': True})
        self.assertIn('api:all', self.lab.notifier.sent[0])
        for problem, status, code in (
            (Unavailable('No answer.'), 503, 'unavailable'),
            (BadConfig('No address.'), 503, 'bad_config'),
            (Refused('Nothing is set up.'), 409, 'refused'),
        ):
            self.lab.notifier.problem = problem
            heard = self.ask('POST', '/v1/notify/test')
            self.assertEqual((heard.status, heard.code), (status, code))

    def test_only_one_test_message_at_a_time(self) -> None:
        self.lab.notifier.hold = threading.Event()
        first = threading.Thread(target=self.ask, args=('POST', '/v1/notify/test'))
        first.start()
        end = time.monotonic() + 5
        while not self.server._api._testing.locked() and time.monotonic() < end:
            time.sleep(0.01)
        second = self.ask('POST', '/v1/notify/test')
        self.lab.notifier.hold.set()
        first.join()
        self.assertEqual((second.status, len(self.lab.notifier.sent)), (409, 1))

    def test_a_backup_by_hand(self) -> None:
        heard = self.ask('POST', '/v1/backup/run', {'window': 'nightly', 'jobs': ['guests']})
        window = self.ask('GET', '/v1/backup/windows').json['windows'][0]
        self.assertEqual(heard.json, {'window_id': window['id']})
        self.assertEqual([run['guest'] for run in window['runs']], [4001, 4002])
        self.assertEqual(self.ask('POST', '/v1/backup/run', {'window': 'nightly'}).status, 409)
        self.assertEqual(self.ask('POST', '/v1/backup/run', {'window': 'weekly'}).status, 409)

    def test_a_mistake_inside_does_not_end_the_server_or_tell_details(self) -> None:
        self.lab.engine.turned_down = RuntimeError('the password is hunter2')
        with self.assertLogs('hostnap.api', 'ERROR') as log:
            heard = self.ask('POST', '/v1/sleep')
        self.assertEqual((heard.status, heard.code), (500, 'mistake'))
        self.assertNotIn('hunter2', heard.body.decode() + ''.join(log.output))
        self.assertEqual(self.ask('GET', '/v1/status').status, 200)


class ClaimsTest(ServerCase):
    BODY: Mapping[str, Any] = {
        'gpus': ['card0'],
        'owner': 'ada',
        'reason': 'training',
        'ttl_s': 3600,
        'op_id': 'job-1',
    }

    def set_state(self, claim_id: str, state: str) -> None:
        with self.lab.store.tx() as tx:
            tx.execute('UPDATE claims SET state = ? WHERE id = ?', state, claim_id)

    def wait_in_background(self, claim_id: str, wait_s: float = 30) -> tuple[threading.Thread, list[Heard]]:
        heard: list[Heard] = []
        thread = threading.Thread(
            target=lambda: heard.append(self.ask('GET', f'/v1/claims/{claim_id}?wait_s={wait_s}'))
        )
        thread.start()
        self.addCleanup(thread.join)
        end = time.monotonic() + 5
        while not self.network.room.waiting._taken and time.monotonic() < end:
            time.sleep(0.005)
        return thread, heard

    def test_repeating_a_request_makes_one_claim(self) -> None:
        first, second = (self.ask('POST', '/v1/claims', self.BODY).json for _ in range(2))
        self.assertEqual(first['claim'], second['claim'])
        self.assertEqual(self.count('claims'), 1)

    def test_a_claim_needs_a_request_id(self) -> None:
        for body in ({**self.BODY, 'op_id': ''}, {k: v for k, v in self.BODY.items() if k != 'op_id'}):
            self.assertEqual(self.ask('POST', '/v1/claims', body).status, 400)

    def test_all_values_arrive(self) -> None:
        heard = self.ask(
            'POST', '/v1/claims', {**self.BODY, 'guest': 4002, 'priority': 5, 'wait_s': 120, 'wake': False}
        )
        claim = heard.json['claim']
        self.assertEqual((claim['guest'], claim['priority']), (4002, 5))
        self.assertAlmostEqual(heard.json['left_s'], 120, delta=1)
        with self.lab.store.read() as tx:
            self.assertEqual(tuple(tx.query('SELECT wake, ttl FROM claims')[0]), (0, 3600.0))

    def test_a_claim_that_cannot_be_served_inside_its_wait_is_refused_before_the_wake(self) -> None:
        """The host is off and another owner's granted claim runs past this claim's wait: the
        answer is 409, and no demand was made that would spend power on a wake."""
        alice = self.claim(owner='alice')
        self.set_state(alice, 'granted')
        self.lab.phase(Phase.ASLEEP)
        heard = self.ask('POST', '/v1/claims',
                         {**self.BODY, 'owner': 'bob', 'wait_s': 600, 'op_id': 'job-2'})
        self.assertEqual(heard.status, 409)
        self.assertIn('alice has card0', heard.json['error']['message'])
        self.assertEqual(self.count('claims'), 1)
        self.assertEqual(self.count('demands'), 1)

    def test_an_answer_comes_as_soon_as_the_state_changes(self) -> None:
        claim_id = self.claim()
        thread, heard = self.wait_in_background(claim_id)
        self.assertEqual(heard, [])
        self.set_state(claim_id, 'granted')
        thread.join(5)
        self.assertEqual(heard[0].json['claim']['state'], 'granted')

    def test_an_answer_comes_at_the_end_of_the_wait(self) -> None:
        heard = self.ask('GET', f'/v1/claims/{self.claim()}?wait_s=0.2')
        self.assertEqual(heard.json['claim']['state'], 'preparing')

    def test_nobody_waits_longer_than_the_limit(self) -> None:
        self.server._api._limits = replace(self.limits, wait_s=0.2)
        self.assertEqual(self.ask('GET', f'/v1/claims/{self.claim()}?wait_s=86400').status, 200)

    def test_a_claim_that_waits_for_nothing_is_answered_at_once(self) -> None:
        claim_id = self.claim()
        for state in ('granted', 'released', 'failed'):
            self.set_state(claim_id, state)
            began = time.monotonic()
            self.ask('GET', f'/v1/claims/{claim_id}?wait_s=30')
            self.assertLess(time.monotonic() - began, 2)

    def test_a_client_that_leaves_frees_its_place(self) -> None:
        sock = self.tcp()
        sock.sendall(
            (
                f'GET /v1/claims/{self.claim()}?wait_s=30 HTTP/1.1\r\nHost: localhost\r\n'
                'Authorization: Bearer token-claim\r\n\r\n'
            ).encode()
        )
        waiting = self.network.room.waiting
        for wanted in (1, 0):
            end = time.monotonic() + 5
            while waiting._taken.total() != wanted and time.monotonic() < end:
                time.sleep(0.005)
            self.assertEqual(waiting._taken.total(), wanted)
            sock.close()

    def test_stopping_does_not_wait_for_those_who_wait(self) -> None:
        sock = self.tcp()
        sock.sendall(
            (
                f'GET /v1/claims/{self.claim()}?wait_s=30 HTTP/1.1\r\nHost: localhost\r\n'
                'Authorization: Bearer token-claim\r\n\r\n'
            ).encode()
        )
        while not self.network.room.waiting._taken:
            time.sleep(0.005)
        began = time.monotonic()
        self.server.stop()
        self.assertLess(time.monotonic() - began, 2)
        self.assertFalse([one for one in threading.enumerate() if one.name.startswith('api')])

    def test_what_is_not_there(self) -> None:
        for method, path, status in (
            ('GET', '/v1/claims/c-0', 404),
            ('DELETE', '/v1/claims/c-0', 404),
            ('GET', '/v1/demands/d-0', 404),
            ('DELETE', '/v1/leases/l-0', 409),
        ):
            with self.subTest(path):
                self.assertEqual(self.ask(method, path).status, status)

    def test_releasing_twice_is_harmless(self) -> None:
        claim_id = self.claim()
        for _ in range(2):
            self.assertEqual(self.ask('DELETE', f'/v1/claims/{claim_id}').json['claim']['state'], 'released')


class WaitingLimitTest(ServerCase):
    limits = replace(QUICK, waiting=3, waiting_each=2, connections_each=5)

    def test_waiting_requests_have_a_limit_and_others_still_get_through(self) -> None:
        claim_id = self.claim()
        for _ in range(2):
            self.tcp().sendall(
                (
                    f'GET /v1/claims/{claim_id}?wait_s=30 HTTP/1.1\r\nHost: localhost\r\n'
                    'Authorization: Bearer token-claim\r\n\r\n'
                ).encode()
            )
        end = time.monotonic() + 5
        while self.network.room.waiting._taken.total() < 2 and time.monotonic() < end:
            time.sleep(0.005)
        heard = self.ask('GET', f'/v1/claims/{claim_id}?wait_s=30')
        self.assertEqual((heard.status, heard.code), (503, 'busy'))
        self.assertEqual(self.ask('GET', f'/v1/claims/{claim_id}').status, 200)
        # The network can take every place it has, and the command line still finds one.
        self.assertTrue(self.network.room.waiting.take(Place('192.0.2.77')))
        self.assertFalse(self.network.room.waiting.take(Place('192.0.2.78')))
        self.assertEqual(self.local('GET', f'/v1/claims/{claim_id}?wait_s=0.1').status, 200)


class SharesTest(unittest.TestCase):
    ONE, OTHER, ELSEWHERE = (Place(f'2001:db8::{who}', net) for who, net in ((1, 'a'), (2, 'a'), (3, 'b')))

    def test_one_machine_cannot_lock_out_its_ipv6_network(self) -> None:
        shares = Shares(8, 2)
        self.assertEqual([shares.take(self.ONE) for _ in range(3)], [True, True, False])
        self.assertTrue(shares.take(self.OTHER))

    def test_a_whole_ipv6_network_cannot_take_everything(self) -> None:
        shares = Shares(8, 2)
        taken = [shares.take(Place(f'2001:db8::{number}', 'a')) for number in range(8)]
        self.assertEqual(taken.count(True), 6)
        self.assertEqual([shares.take(self.ELSEWHERE) for _ in range(3)], [True, True, False])

    def test_a_place_given_back_is_free_again(self) -> None:
        shares = Shares(1, 1)
        for _ in range(2):
            self.assertTrue(shares.take(self.ONE))
            self.assertFalse(shares.take(self.OTHER))
            shares.give_back(self.ONE)


class PeersTest(ServerCase):
    """Clients of one IPv6 network, played by this machine."""

    limits = replace(QUICK, request_s=5.0, connections=12, connections_each=4)

    def test_a_silent_machine_costs_its_neighbours_nothing(self) -> None:
        peer = '2001:db8:1:1::bad'
        with mock.patch.object(socket.socket, 'getpeername', lambda _: (peer, 1, 0, 0), create=True):
            silent = [self.tcp() for _ in range(4)]
            self.until(lambda: self.network.room.connections._taken.total() == 4)
            self.assertEqual(hear(self.tcp()).code, 'busy')
            peer = '2001:db8:1:1::900d'
            self.assertEqual(self.ask('GET', '/v1/status').status, 200)
        for sock in silent:
            sock.close()

    def test_whose_share_a_client_takes(self) -> None:
        client = mock.Mock()
        for peer, who, network in (
            ('fe80::1%eth0', 'fe80::1', 'fe80:0000:0000:0000'),
            ('2001:db8:1:1::900d', '2001:db8:1:1::900d', '2001:0db8:0001:0001'),
            ('::1', '::1', ''),
            ('192.0.2.7', '192.0.2.7', ''),
        ):
            client.getpeername.return_value = (peer, 1)
            self.assertEqual(self.network._place_of(client), Place(who, network))


class ReportsTest(ServerCase):
    """A report keeps the database busy for as long as it takes, so it must not be free to ask for many."""

    limits = replace(QUICK, request_s=5.0)

    def report(self, sock: socket.socket) -> threading.Thread:
        thread = threading.Thread(target=self.ask, args=('GET', '/v1/report'), kwargs={'sock': sock})
        thread.start()
        self.addCleanup(thread.join)
        return thread

    def test_the_engine_gets_the_database_between_two_reports(self) -> None:
        made: list[tuple[float, float]] = []

        def slow(tx: Tx, since: float) -> Report:
            began = time.monotonic()
            time.sleep(0.2)
            made.append((began, time.monotonic()))
            return report(tx, since)

        with mock.patch('hostnap.api.report', slow):
            for sock in (self.tcp(), self.unix(), self.tcp(), self.unix()):
                self.report(sock)
            self.until(lambda: made)
            waited = []
            while len(made) < 2:
                began = time.monotonic()
                with self.lab.store.tx() as tx:
                    tx.put('x', 1)
                waited.append(time.monotonic() - began)
                time.sleep(0.01)
        self.assertLess(max(waited), 0.35)  # no longer than the report under way
        (_, first), (second, _) = made[:2]
        self.assertGreater(second - first, 0.18)

    def test_each_has_one_report_at_a_time(self) -> None:
        going, seen = threading.Event(), threading.Event()
        self.addCleanup(going.set)

        def stuck(tx: Tx, since: float) -> Report:
            seen.set()
            going.wait(5)
            return report(tx, since)

        with mock.patch('hostnap.api.report', stuck):
            first = self.report(self.tcp())
            self.assertTrue(seen.wait(5))
            heard = self.ask('GET', '/v1/report')
            self.assertEqual((heard.status, heard.code), (503, 'busy'))
            other = self.report(self.unix())  # the command line may wait for its turn
            self.until(lambda: self.server._socket.room.reports._taken)
            going.set()
            first.join(5)
            other.join(5)
            self.assertEqual(self.ask('GET', '/v1/report').status, 200)


class WrongUseTest(ServerCase):
    def test_bodies_that_are_not_understood_change_nothing(self) -> None:
        good = {'owner': 'ada', 'reason': 'x', 'for_s': 600}
        bodies = [
            b'{',
            b'[]',
            b'"x"',
            b'null',
            b'\xff',
            b'[' * 50000,
            b'{"owner": NaN}',
            b'{"owner": "a", "owner": "b", "reason": "x", "for_s": 600}',
            {**good, 'for_s': '600'},
            {**good, 'for_s': True},
            {**good, 'for_s': None},
            {**good, 'owner': 5},
            {**good, 'reason': None},
            {**good, 'for': 600},
            {**good, 'ttl_s': 600},
        ]
        for body in bodies:
            with self.subTest(str(body)[:60]):
                heard = self.ask('POST', '/v1/leases', body)
                self.assertEqual((heard.status, heard.code), (400, 'bad_request'))
        for body in (
            {**good, 'for_s': 5},
            {**good, 'for_s': 1e300},
            {**good, 'for_s': 10**400},
            {**good, 'owner': 'a b'},
            {**good, 'owner': '\ud800'},
            {**good, 'reason': ' \n'},
        ):
            with self.subTest(str(body)[:60]):
                self.assertEqual(self.ask('POST', '/v1/leases', body).status, 409)
        self.assertEqual(
            self.ask('POST', '/v1/leases', b'{"owner":"a","reason":"x","for_s":1e999}').status, 409
        )
        self.assertEqual((self.count('leases'), self.lab.engine.nudges), (0, 0))

    def test_a_misspelt_wish_is_named(self) -> None:
        heard = self.ask('POST', '/v1/wake', {'reason': 'x', 'for': 60})
        self.assertIn('"for"', heard.json['error']['message'])

    def test_types_in_claims(self) -> None:
        good = {**ClaimsTest.BODY}
        for wrong in (
            {'gpus': 'card0'},
            {'gpus': [1]},
            {'gpus': None},
            {'priority': 1.5},
            {'priority': '1'},
            {'guest': '4002'},
            {'wake': 1},
            {'wait_s': 'long'},
        ):
            with self.subTest(str(wrong)):
                self.assertIn(self.ask('POST', '/v1/claims', {**good, **wrong}).status, (400, 409))
        self.assertEqual(self.count('claims'), 0)

    def test_addresses(self) -> None:
        for path, status in (
            ('/v1/nothing', 404),
            ('/v1/leases/a/b', 404),
            ('/v1/', 404),
            ('//v1/status', 404),
            ('/v1/status?x=1', 400),
            ('/v1/events?limit=0', 400),
            ('/v1/events?limit=501', 400),
            ('/v1/events?limit=ten', 400),
            ('/v1/events?limit=1&limit=2', 400),
            ('/v1/events?after=-1', 400),
            ('/v1/events?after=99999999999999999999', 400),
            ('/v1/report?days=0', 400),
            ('/v1/report?days=1e3', 400),
            ('/v1/report?days=nan', 400),
            ('/v1/backup/windows?limit=9999', 400),
            ('/v1/events?' + '&'.join(f'a{n}=1' for n in range(20)), 400),
        ):
            with self.subTest(path):
                self.assertEqual(self.ask('GET', path).status, status)

    def test_wrong_methods_are_told_the_right_ones(self) -> None:
        heard = self.ask('PUT', '/v1/leases')
        self.assertEqual((heard.status, heard.headers['allow']), (405, 'GET, POST'))

    def test_an_id_in_the_path_may_be_encoded(self) -> None:
        lease = self.lease()
        self.assertEqual(self.ask('DELETE', '/v1/leases/' + lease.replace('-', '%2D')).status, 200)
        self.assertEqual(
            Route('GET', '/v1/x/<id>', '', lambda _: None).match(  # type: ignore[arg-type, return-value]
                ['v1', 'x', 'a/b']
            ),
            ('a/b',),
        )

    def test_head_gives_only_the_head(self) -> None:
        heard = self.ask('HEAD', '/healthz', token=None)
        self.assertEqual((heard.status, heard.body), (200, b''))
        self.assertGreater(int(heard.headers['content-length']), 0)


class SizesTest(ServerCase):
    limits = replace(QUICK, connections=6, connections_each=4)

    def test_long_heads_and_bodies(self) -> None:
        for headers, status in (
            ({'X': 'a' * 20000}, 431),
            ({f'X{n}': 'a' for n in range(60)}, 431),
            ({'Content-Length': '99999999999'}, 413),
            ({'Content-Length': 'x'}, 400),
            ({'Transfer-Encoding': 'chunked', 'Content-Length': '0'}, 400),
        ):
            with self.subTest(str(headers)[:40]):
                self.assertEqual(self.ask('POST', '/v1/wake', headers=headers).status, status)
        self.assertEqual(self.ask('POST', '/v1/wake', b'x' * (64 * 1024 + 1)).status, 413)
        sock = self.tcp()
        sock.sendall(b'POST /v1/wake HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n')
        self.assertEqual(hear(sock).status, 411)
        self.assertEqual(self.count('demands'), 0)

    def test_nonsense_is_answered(self) -> None:
        for data in (
            b'\x16\x03\x01\x02\x00\r\n\r\n',
            b'GET\r\n\r\n',
            b'GET / HTTP/2.0\r\n\r\n',
            b'GET http://x/ HTTP/1.1\r\n\r\n',
            b'GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n',
        ):
            with self.subTest(str(data)):
                sock = self.tcp()
                sock.sendall(data)
                self.assertEqual(hear(sock).status, 400)
                sock.close()

    def test_curl_waits_for_permission_to_send(self) -> None:
        sock, body = self.tcp(), b'{"reason": "x"}'
        sock.sendall(
            b'POST /v1/wake HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer token-wake\r\n'
            b'Expect: 100-continue\r\nContent-Length: %d\r\n\r\n' % len(body)
        )
        self.assertTrue(sock.recv(100).startswith(b'HTTP/1.1 100'))
        sock.sendall(body)
        self.assertEqual(hear(sock).status, 200)

    def test_one_byte_at_a_time_does_not_buy_more_time(self) -> None:
        for start in (
            b'GET /healthz HTTP/1.1\r\nX: ',
            b'POST /v1/wake HTTP/1.1\r\nHost: localhost\r\nContent-Length: 5000\r\n\r\n',
        ):
            sock, began = self.tcp(), time.monotonic()
            sock.sendall(start)
            with contextlib.suppress(OSError):
                while time.monotonic() - began < 3:
                    sock.sendall(b'a')
                    time.sleep(0.05)
                    if sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT):
                        break
            self.assertLess(time.monotonic() - began, 2)
            self.assertEqual(hear(sock).status, 408)

    def test_one_address_cannot_take_all_places(self) -> None:
        silent = [self.tcp() for _ in range(4)]
        end = time.monotonic() + 5
        door = self.network
        while door.room.connections._taken.total() < 4 and time.monotonic() < end:
            time.sleep(0.005)
        heard = hear(self.tcp())
        self.assertEqual((heard.status, heard.code), (503, 'busy'))
        self.assertTrue(door.room.connections.take(Place('192.0.2.77')))  # another address still finds room
        door.room.connections.give_back(Place('192.0.2.77'))
        self.assertEqual(self.local('GET', '/v1/status').status, 200)  # and the command line does
        for sock in silent:
            sock.close()
        while door.room.connections._taken.total() and time.monotonic() < end:
            time.sleep(0.005)
        self.assertEqual(self.ask('GET', '/v1/status').status, 200)

    def test_bodies_that_never_come_hold_up_nobody_else(self) -> None:
        stalled = [self.tcp(), self.tcp()]
        began = time.monotonic()
        for sock, token in zip(stalled, (b'token-wake', b'x' * 32), strict=True):
            sock.sendall(b'POST /v1/wake HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer ' + token
                         + b'\r\nContent-Length: 50\r\n\r\n{')
        self.until(lambda: self.network.room.connections._taken.total() == 2)
        self.assertEqual(self.ask('GET', '/v1/status').status, 200)
        self.assertLess(time.monotonic() - began, self.limits.request_s)     # while both still stall
        for sock in stalled:
            self.assertEqual(hear(sock).status, 408)
        self.assertLess(time.monotonic() - began, 2)

    def test_connections_that_find_no_place_are_counted(self) -> None:
        for _ in range(4):
            self.tcp()
        self.until(lambda: self.network.room.connections._taken.total() == 4)
        for _ in range(3):
            self.assertEqual(hear(self.tcp()).code, 'busy')
        self.assertEqual(self.local('GET', '/v1/status').json['refused_connections'], 3)
        self.assertIn('hostnap_api_refused_connections 3', self.local('GET', '/metrics').body.decode())

    def test_a_client_that_does_not_read_is_left_behind(self) -> None:
        self.server._limits = replace(self.limits, answer_s=0.2)
        with self.lab.store.tx() as tx:
            for number in range(500):
                tx.event('demand', 'x' * 400, {'number': number, 'more': 'y' * 20000})
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect((self.host, self.port))
        sock.sendall(
            b'GET /v1/events?limit=500 HTTP/1.1\r\nHost: localhost\r\n'
            b'Authorization: Bearer token-read\r\n\r\n'
        )
        door = self.network
        end = time.monotonic() + 5
        while not door.room.connections._taken and time.monotonic() < end:
            time.sleep(0.005)
        while door.room.connections._taken and time.monotonic() < end:
            time.sleep(0.01)
        self.assertFalse(door.room.connections._taken)


class LookingTest(ServerCase):
    def test_the_status_keeps_its_shape(self) -> None:
        """Programs of the owner rely on it: keys may be added here, but none renamed or removed."""
        self.claim()
        self.lab.engine.snapshot = snapshot(
            self.lab.clock.now(),
            reasons=(Reason(Kind.IN_USE, 'traffic:4001', 'media is in use.', 1.0, True, None),),
            sleep_request=SleepRequest('done', 1.0, 'ada'),
            drill=Drill('passed', 1.0, 'ada', 'x'),
        )
        self.ask('POST', '/v1/backup/run', {'window': 'nightly'})
        status = self.ask('GET', '/v1/status').json
        self.assertEqual(
            set(status),
            {
                'api',
                'version',
                'now',
                'at',
                'looked_at',
                'ticking',
                'host',
                'headline',
                'mode',
                'phase',
                'step',
                'cause',
                'since',
                'deadline',
                'busy',
                'ready',
                'power',
                'idle',
                'reasons',
                'next_wake',
                'guests',
                'idle_guests',
                'demands',
                'leases',
                'claims',
                'backup',
                'fronts',
                'answer',
                'alerts',
                'virtual_sleep',
                'last_failure',
                'last_asleep',
                'last_awake',
                'sleeps_today',
                'sleep_request',
                'drill',
                'problem',
                'failing',
                'refused_connections',
            },
        )
        self.assertEqual(
            (status['api'], status['version'], status['phase'], status['mode']),
            (1, '1.2.3', 'awake', 'armed'),
        )
        shapes = {
            'power': {'state', 'text', 'reason', 'watts', 'proven', 'sources'},
            'idle': {'for_s', 'needed_s', 'sleeps_at'},
            'next_wake': {'at', 'source'},
            'backup': {'open', 'next_opening', 'last_good'},
            'sleep_request': {'state', 'at', 'who', 'note'},
            'drill': {'state', 'at', 'who', 'round', 'rounds', 'note', 'off_s', 'ready_s', 'counts'},
        }
        for name, keys in shapes.items():
            self.assertEqual(set(status[name]), keys, name)
        rows = {
            'reasons': {'kind', 'key', 'text', 'since', 'until', 'counts', 'settling', 'detail'},
            'guests': {'vmid', 'name', 'role', 'status'},
            'idle_guests': {'vmid', 'name', 'rate', 'idle_s', 'window_s', 'state', 'why'},
            'demands': {'id', 'source', 'reason', 'created', 'expires'},
            'claims': {'claim', 'note', 'left_s', 'granted_at', 'given'},
            'fronts': {
                'name',
                'kind',
                'listen',
                'ok',
                'problem',
                'state',
                'text',
                'open',
                'waiting',
                'ignored',
                'last_ignored',
            },
            'answer': {'address', 'scope', 'state', 'lease_left_s', 'problem', 'guest'},
        }
        for name, keys in rows.items():
            self.assertEqual(set(status[name][0]), keys, name)
        self.assertEqual(status['idle_guests'][0]['vmid'], 4002)
        self.assertEqual(
            set(status['claims'][0]['claim']),
            {'id', 'gpus', 'owner', 'reason', 'priority', 'created', 'expires', 'guest', 'state'},
        )
        window = status['backup']['open'][0]
        self.assertEqual(
            set(window),
            {'id', 'name', 'date', 'opened', 'lease_until', 'hard_stop', 'state', 'result', 'runs'},
        )
        self.assertEqual(
            set(window['runs'][0]),
            {
                'id',
                'job',
                'kind',
                'guest',
                'target',
                'state',
                'started_at',
                'ended_at',
                'seen',
                'seen_at',
                'outcome',
                'proof',
                'note',
                'log',
            },
        )
        self.assertEqual(status['power']['sources'][0]['source'], 'ipmi')

    def test_holds_are_as_new_as_the_answer(self) -> None:
        """The engine looks once a minute; a lease taken a second ago is there already."""
        self.lease()
        self.assertEqual(len(self.ask('GET', '/v1/status').json['leases']), 1)

    def test_a_status_without_a_database_still_tells_the_last_look(self) -> None:
        self.lab.store.close()
        broken = type('Broken', (), {'read': self.no_database, 'problem': ''})()
        self.lab.store, kept = broken, self.lab.store  # type: ignore[assignment]
        try:
            status = build_status(self.lab, '1.2.3')
        finally:
            self.lab.store = kept
        self.assertEqual(status.phase, Phase.AWAKE)
        self.assertIn('The disk is gone.', status.problem)

    @staticmethod
    def no_database(*_: object) -> Any:
        from hostnap.store import StoreError

        raise StoreError('The disk is gone.')

    def test_an_engine_that_hangs_is_shown(self) -> None:
        self.lab.engine.snapshot = snapshot(self.lab.clock.now() - 600)
        status = self.ask('GET', '/v1/status').json
        self.assertFalse(status['ticking'])
        self.assertIn('hostnap has not looked at titan', status['headline'])

    def test_a_look_that_failed_is_not_sold_as_news(self) -> None:
        """The engine keeps trying and says so with a fresh time, but what it knows is old."""
        now = self.lab.clock.now()
        self.lab.engine.snapshot = snapshot(now, looked_at=now - 900, problem='hostnap made a mistake.')
        status = self.ask('GET', '/v1/status').json
        self.assertEqual((status['ticking'], status['failing'], status['looked_at']), (True, True, now - 900))
        self.assertRegex(
            status['headline'], r'hostnap cannot check titan at the moment\. All that it says is from \d\d:'
        )
        self.assertIn('hostnap_look_failed 1', self.ask('GET', '/metrics').body.decode())

    def test_a_full_disk_does_not_make_the_last_look_a_failure(self) -> None:
        self.lab.store.problem = 'hostnap cannot write.'
        self.lab.engine.snapshot = snapshot(self.lab.clock.now(), problem=self.lab.store.problem)
        status = self.ask('GET', '/v1/status').json
        self.assertEqual((status['failing'], status['problem']), (False, 'hostnap cannot write.'))
        self.assertIn('titan is on', status['headline'])

    def test_one_status_serves_a_crowd_but_never_hides_a_change(self) -> None:
        self.server._api._limits = replace(self.limits, status_s=60)
        self.assertEqual(self.ask('GET', '/v1/status').json['leases'], [])
        self.lease()
        self.assertEqual(self.ask('GET', '/v1/status').json['leases'], [])
        self.ask('POST', '/v1/leases', {'owner': 'ada', 'reason': 'x', 'for_s': 600})
        self.assertEqual(len(self.ask('GET', '/v1/status').json['leases']), 2)

    def test_metrics_uses_the_same_snapshot_as_status(self) -> None:
        self.server._api._limits = replace(self.limits, status_s=60)
        now = self.lab.clock.now()
        asleep = snapshot(now, phase=Phase.ASLEEP, power=Power.OFF, cause='idle', power_reason='ipmi',
                          since=now - 60, last_asleep=now - 60, looked_at=now)
        self.lab.engine.snapshot = asleep
        self.ask('GET', '/v1/status')
        self.lab.clock.shift += 5
        self.lab.engine.snapshot = replace(asleep, at=now + 5, looked_at=now + 5)
        body = self.ask('GET', '/metrics').body.decode()
        self.assertIn('hostnap_asleep_on_purpose 1\n', body)

    def test_last_good_backup_needs_every_guest(self) -> None:
        def good() -> Any:
            return self.ask('GET', '/v1/status').json['backup']['last_good']

        self.assertEqual(good(), [{'window': 'nightly', 'job': 'guests', 'at': None}])
        self.ask('POST', '/v1/backup/run', {'window': 'nightly'})
        with self.lab.store.tx() as tx:
            tx.execute("UPDATE attempts SET state = 'ok', ended_at = 1000.0 WHERE id LIKE '%4001%'")
            tx.execute("UPDATE attempts SET state = 'failed', ended_at = 2000.0 WHERE id LIKE '%4002%'")
        self.assertIsNone(good()[0]['at'])
        with self.lab.store.tx() as tx:
            tx.execute("UPDATE attempts SET state = 'ok'")
        self.assertEqual(good()[0]['at'], 2000.0)

    def test_last_good_backup_counts_a_retry_and_not_the_failure_before_it(self) -> None:
        self.ask('POST', '/v1/backup/run', {'window': 'nightly'})
        with self.lab.store.tx() as tx:
            tx.execute("UPDATE attempts SET state = 'ok', ended_at = 1000.0 WHERE id LIKE '%4001%'")
            tx.execute("UPDATE attempts SET state = 'failed', outcome = 'exit_code', ended_at = 2000.0 "
                       "WHERE id LIKE '%4002%'")
            tx.execute("INSERT INTO attempts (id, window_id, job, handle, state, ended_at) "
                       "SELECT id || '-again', window_id, job, handle, 'ok', 3000.0 FROM attempts "
                       "WHERE id LIKE '%4002%'")
        good = self.ask('GET', '/v1/status').json['backup']['last_good']
        self.assertEqual(good[0]['at'], 3000.0)

    def test_events_page_by_page(self) -> None:
        with self.lab.store.tx() as tx:
            start = tx.last_seq()
            for number in range(12):
                tx.event('demand' if number % 3 else 'asleep', f'event {number}')
        seen, after, more = [], start, True
        while more:
            page = self.ask('GET', f'/v1/events?after={after}&limit=5').json
            seen += [event['text'] for event in page['events']]
            after, more = page['next'], page['more']
        self.assertEqual(seen, [f'event {number}' for number in range(12)])
        self.assertEqual(
            self.ask('GET', f'/v1/events?after={after}').json, {'events': [], 'next': after, 'more': False}
        )
        page = self.ask('GET', f'/v1/events?after={start}&limit=2&cause=asleep').json
        self.assertEqual(
            ([event['text'] for event in page['events']], page['more']), (['event 0', 'event 3'], True)
        )
        page = self.ask('GET', f'/v1/events?after={page["next"]}&cause=asleep').json
        self.assertEqual(
            ([event['text'] for event in page['events']], page['more']), (['event 6', 'event 9'], False)
        )
        latest = self.ask('GET', '/v1/events?limit=2').json
        self.assertEqual([event['text'] for event in latest['events']], ['event 10', 'event 11'])
        self.assertEqual((latest['next'], latest['events'][0]['severity']), (after, 'info'))

    def test_a_position_from_a_lost_database_begins_anew(self) -> None:
        with self.lab.store.read() as tx:
            beyond = tx.last_seq() + 1000
        self.assertTrue(self.ask('GET', f'/v1/events?after={beyond}').json['events'])

    def test_the_report_adds_up_holds_without_their_ids(self) -> None:
        with self.lab.store.tx() as tx:
            tx.execute('INSERT INTO runs (began, last) VALUES (?, ?)', tx.now - 1000, tx.now)
            for at, key in ((0, 'lease:l-1'), (100, 'traffic:4001'), (300, 'lease:l-2')):
                tx.execute(
                    'INSERT INTO samples (at, state, reason_key) VALUES (?, ?, ?)',
                    tx.now - 1000 + at,
                    'awake',
                    key,
                )
        report = self.ask('GET', '/v1/report?days=0.5').json
        self.assertAlmostEqual(report['awake_for_s']['lease'], 800, delta=2)
        self.assertAlmostEqual(report['awake_for_s']['traffic:4001'], 200, delta=2)
        self.assertEqual(report['traffic'][0]['suggested'], 114688)

    def test_the_configuration_hides_secrets(self) -> None:
        folder = self.folder
        text = (
            CONFIG
            + '[api]\nlisten = "127.0.0.1:8787"\n[[api.token]]\nname = "ci"\nsha256 = "'
            + 'ab' * 32
            + '"\nrights = ["read"]\n'
        )
        self.lab.config = parse(text, str(folder / 'hostnap.toml'))
        heard = self.ask('GET', '/v1/config', token='read')
        settings = {one['path']: one for one in heard.json['settings']}
        self.assertEqual(settings['host.name']['value'], 'titan')
        self.assertEqual(settings['host.name']['origin'], 'file')
        self.assertNotIn(b'abab', heard.body)


class SocketTest(ServerCase):
    def test_only_the_group_and_the_owner_may_connect(self) -> None:
        found = os.stat(self.path)
        self.assertEqual((stat.S_IMODE(found.st_mode), found.st_gid), (0o660, os.getegid()))

    def test_it_is_gone_after_a_stop_and_nothing_else_is_left(self) -> None:
        self.server.stop()
        self.assertEqual([one.name for one in self.folder.iterdir() if 'sock' in one.name], [])

    def test_a_socket_left_behind_is_replaced(self) -> None:
        self.server.stop()
        with socket.socket(socket.AF_UNIX) as old:
            old.bind(str(self.path))
        self.server = self.start()
        self.assertEqual(self.local('GET', '/healthz').status, 200)

    def test_a_second_daemon_is_refused_and_does_no_harm(self) -> None:
        second = ApiServer(self.lab, replace(self.api, listen=None), '1.2.3', self.limits)
        with self.assertRaisesRegex(Refused, 'Another hostnapd is running'):
            second.start()
        second.stop()
        self.assertEqual(self.local('GET', '/healthz').status, 200)

    def test_a_file_in_its_place_is_left_alone(self) -> None:
        self.server.stop()
        self.path.write_text('mine')
        with self.assertRaisesRegex(BadConfig, 'not a socket'):
            ApiServer(self.lab, replace(self.api, listen=None), '1.2.3', self.limits).start()
        self.assertEqual(self.path.read_text(), 'mine')

    def test_a_missing_directory_is_explained(self) -> None:
        lost = replace(self.api, socket=self.folder / 'none' / 'api.sock', listen=None)
        with self.assertRaisesRegex(BadConfig, 'cannot be created') as caught:
            ApiServer(self.lab, lost, '1.2.3', self.limits).start()
        self.assertIn('directory', caught.exception.hint)

    def test_the_socket_of_a_successor_survives(self) -> None:
        self.path.unlink()
        successor = self.start()
        self.server.stop()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.local_status(), 200)
        successor.stop()

    def local_status(self) -> int:
        sock = self.unix()
        sock.sendall(b'GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n')
        return hear(sock).status

    def test_an_address_in_use_stops_nothing_and_is_told(self) -> None:
        with socket.create_server(('127.0.0.1', 0)) as other:
            taken = HostPort('127.0.0.1', other.getsockname()[1])
            self.server.stop()
            self.api = replace(self.api, listen=taken)
            self.server = self.start()
            self.assertIn('cannot listen on', self.server.problem)
            self.assertIn('cannot listen on', self.local('GET', '/v1/status').json['problem'])


class NetworkTest(ServerCase):
    """On an address that others can reach, even this machine needs a token."""

    host = socket.gethostbyname(socket.gethostname())

    def setUp(self) -> None:
        if self.host.startswith('127.'):
            self.skipTest('this machine has no other address')
        super().setUp()

    def test_a_token_is_needed_for_everything_but_health(self) -> None:
        for path, status in (('/', 401), ('/metrics', 401), ('/v1/status', 401), ('/healthz', 200)):
            self.assertEqual(self.ask('GET', path, token=None).status, status)
        self.assertRegex(self.ask('GET', '/', token=None).headers['www-authenticate'], '^Basic ')
        self.assertRegex(self.ask('GET', '/v1/status', token=None).headers['www-authenticate'], '^Bearer ')
        self.assertEqual(self.ask('GET', '/', headers={'Host': 'hostnap.example.net'}).status, 200)


class WiringTest(unittest.TestCase):
    def test_the_real_daemon_fits(self) -> None:
        """``AppLike`` is only a promise until the real parts have answered through it."""
        from hostnap.sim.controller import simulate
        from hostnap.sim.labs import small_lab
        from hostnap.wiring import assemble, simulated_ports

        with tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None) as name:
            folder = Path(name)
            simulation = simulate(small_lab())
            app = assemble(CONTROLLER, simulated_ports(simulation, CONTROLLER), state_dir=folder)
            try:
                app.engine.tick()
                app.engine.tick()
                simulation.world.advance(5)
                status = build_status(app, '1.2.3')
                self.assertEqual((status.host, status.ticking), ('titan', True))
                self.assertTrue(re.match('titan is on', status.headline), status.headline)
                self.assertFalse(status.failing)
                with (
                    mock.patch.object(app.engine, '_one_tick', side_effect=RuntimeError),
                    self.assertLogs('hostnap', 'ERROR'),
                ):
                    app.engine.tick()
                self.assertIn('hostnap cannot check titan', build_status(app, '1.2.3').headline)
                app.engine.tick()
                self.assertFalse(build_status(app, '1.2.3').failing)
            finally:
                app.store.close()


if __name__ == '__main__':
    unittest.main()
