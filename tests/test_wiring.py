"""The wiring: that every setting reaches the part it is meant for, that the parts meet only at their
public names, and that alerts get out."""
from __future__ import annotations

import ast
import json
import socket
import sqlite3
import tempfile
import time
import unittest
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from ipaddress import ip_network
from pathlib import Path
from typing import Any
from unittest import mock

from hostnap import wiring
from hostnap.config import Config, load, parse
from hostnap.fronts import LOGIN_HEADERS, HeaderRules
from hostnap.model import BadConfig, HostnapError, Phase, Refused, Unavailable
from hostnap.ports import Answer, Finished
from hostnap.pve import LOOK_S, WRITE_S
from hostnap.sim.controller import Simulation, simulate
from hostnap.sim.crash import Controller
from hostnap.sim.invariants import check_settled
from hostnap.sim.labs import small_lab
from hostnap.store import LOCK_WAIT_S, Store
from hostnap.wiring import (
    App,
    CommandNotifier,
    OwnersNotifier,
    Ports,
    Server,
    WakeLimits,
    WebhookNotifier,
    assemble,
    notifier_for,
    real_ports,
    simulated_ports,
    tick_limit_s,
)
from tests.test_engine_support import BASE, GUESTS, IPMI, MEMORY, WOL, config

EXAMPLES = Path(__file__).parent.parent / 'examples'
TOKEN = 'hostnap@pve!controller=00000000-0000-0000-0000-000000000000'
PIN = '0123456789abcdef' * 4
REDFISH = f'''driver = "redfish"
url = "https://192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/bmc"
fingerprints = ["{PIN}"]'''
METER = '''
[host.power.meter]
url = "http://192.0.2.22"
mac = "00:00:5E:00:53:22"
password_file = "/etc/hostnap/plug"'''
WEB = '''
[[front]]
kind = "http"
name = "media"
listen = "127.0.0.1:18096"
target = "192.0.2.41:8096"
allow = ["127.0.0.0/8"]
'''


class Untouched:
    """In the place of a port that must not be used while hostnap is put together."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f'{name} was used')


class Case(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def secret(self, path: Path) -> str:
        if 'webhook' in path.name:
            return 'https://chat.example.net/hooks/hunter2'
        return TOKEN if 'token' in path.name else 'hunter2'

    def assemble(self, settings: Config, **changes: Any) -> App:
        ports = replace(Ports(real_ports().clock, Untouched(), Untouched(), wiring.connect, self.secret),
                        **changes)
        app = assemble(settings, ports, state_dir=self.folder)
        self.addCleanup(app.close)
        return app


class Boundaries(unittest.TestCase):
    """A name with an underscore belongs to its module alone: whoever changes it looks nowhere else."""

    @staticmethod
    def foreign(text: str) -> set[str]:
        """Private names of other modules that this source uses."""
        tree = ast.parse(text)
        own = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
               and isinstance(node.value, ast.Name) and node.value.id in ('self', 'cls')}
        own |= {node.name for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef | ast.ClassDef | ast.AsyncFunctionDef)}
        own |= {node.id for node in ast.walk(tree)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        used = {name.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                for name in node.names}
        used |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                 and not (isinstance(node.value, ast.Name) and node.value.id == 'os')}      # os._exit
        return {name for name in used - own if name.startswith('_') and not name.startswith('__')}

    def test_no_module_uses_a_private_name_of_another(self) -> None:
        source = Path(wiring.__file__).parent
        found = {f'{path.relative_to(source).as_posix()}: {name}' for path in source.rglob('*.py')
                 for name in self.foreign(path.read_text('utf-8'))}
        self.assertEqual(set(), found)

    def test_it_would_be_found(self) -> None:
        text = ('from .pve import PveClient, _tags\nlambda pve: pve._get(1)\n'
                'class A:\n    def _b(self): self._c = other._b()\n')
        self.assertEqual(self.foreign(text), {'_tags', '_get'})


class Building(Case):
    def test_every_example_can_be_put_together_without_asking_anybody(self) -> None:
        for example in sorted(EXAMPLES.glob('*.toml')):
            with self.subTest(example=example.name), \
                    mock.patch('socket.socket.connect', side_effect=AssertionError('a connection')):
                app = self.assemble(load(example))
                self.assertIs(app.engine.snapshot.phase, Phase.UNKNOWN)
                self.assertNotIn('hunter2', repr(app))
                self.assertNotIn(TOKEN.partition('=')[2], repr(app))

    def test_each_server_is_trusted_as_the_configuration_says(self) -> None:
        settings = parse(BASE.format(idle='5m', check='60s', power=REDFISH, sleep='', wake='', role='service',
                                     more='').replace('[host.sleep]', METER + '\n[host.sleep]')
                         .replace('system_trust = true', f'fingerprints = ["{PIN[::-1]}"]'))
        servers: list[Server] = []

        def connect(server: Server) -> Any:
            servers.append(server)
            return wiring.connect(server)
        self.assemble(settings, connect=connect)
        self.assertEqual({server.role: server for server in servers}, {
            'proxmox': Server('proxmox', 'https://atlas.example.net:8006', (PIN[::-1],)),
            'bmc': Server('bmc', 'https://192.0.2.21:443', (PIN,)),
            # Only the plug may be asked without encryption.
            'meter': Server('meter', 'http://192.0.2.22:80', plain_http=True)})

    def test_the_settings_of_the_host_reach_the_power_panel_and_the_engine(self) -> None:
        power = WOL + '\noff_confirm = "20s"\npresumed_off_after = "4m"'
        text = BASE.format(idle='5m', check='60s', power=power, sleep='', wake='', role='service', more="""
[host.ssh]
user = "hostnap"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
""").replace('address = "192.0.2.20"', 'address = "192.0.2.20"\napi_port = 8007')
        with mock.patch.object(wiring, 'PowerPanel', side_effect=wiring.PowerPanel) as panel, \
                mock.patch.object(wiring, 'Engine', side_effect=wiring.Engine) as engine:
            self.assemble(parse(text))
        given = panel.call_args.kwargs
        self.assertEqual((given['address'], given['ports']), ('192.0.2.20', (8007,)))
        self.assertEqual((given['off_confirm_s'], given['presumed_off'], given['presumed_off_after_s']),
                         (20, True, 240))
        self.assertIsNotNone(engine.call_args.kwargs['ssh'])

    def given(self, name: str, settings: Config) -> mock._Call:
        """What the wiring passes to the part with this name."""
        with mock.patch.object(wiring, name, side_effect=getattr(wiring, name)) as part:
            self.assemble(settings)
        return part.call_args

    def host(self, power: str, *old_and_new: tuple[str, str]) -> Config:
        text = BASE.format(idle='5m', check='60s', power=power, sleep='', wake='', role='service', more='')
        for old, new in old_and_new:
            self.assertIn(old, text)
            text = text.replace(old, new)
        return parse(text)

    def test_every_setting_of_a_power_driver_reaches_it(self) -> None:
        """Each value here differs from the default, which the driver would use if it heard nothing."""
        cases: dict[str, dict[str, Any]] = {
            IPMI + '\ncipher_suite = 3\nprivilege = "ADMINISTRATOR"\nprogram = "/opt/ipmitool"\n'
            'timeout = "31s"': {
                'address': '192.0.2.21', 'user': 'hostnap', 'password': 'hunter2', 'cipher_suite': 3,
                'privilege': 'ADMINISTRATOR', 'program': '/opt/ipmitool', 'timeout_s': 31},
            REDFISH + '\nsystem = "Self"\ntimeout = "32s"': {
                'address': 'https://192.0.2.21:443', 'user': 'hostnap', 'password': 'hunter2',
                'system': 'Self', 'timeout_s': 32},
            'driver = "wol"\nmac = "00:00:5E:00:53:01"\nbroadcast = "192.0.2.255"\nports = [7, 40000]\n'
            'interface = "eth7"\npresumed_off = true': {
                'mac': '00:00:5e:00:53:01', 'broadcast': '192.0.2.255', 'ports': (7, 40000),
                'interface': 'eth7'},
            'driver = "command"\nturn_on = ["/bin/on"]\nread = ["/bin/ask", "it"]\ntimeout = "33s"': {
                'turn_on': ('/bin/on',), 'read': ('/bin/ask', 'it'), 'timeout_s': 33}}
        for power, expected in cases.items():
            with self.subTest(power=power.partition('\n')[0]):
                given = self.given('build_driver', self.host(power)).kwargs
                self.assertEqual({name: given[name] for name in expected}
                                 | {'mac': str(given.get('mac', '')).lower()},
                                 {'mac': ''} | expected)

    def test_every_setting_of_the_meter_reaches_it_and_it_is_used(self) -> None:
        meter = METER + '\nchannel = 2\noff_below_watts = 3\non_above_watts = 44\ntimeout = "6s"'
        settings = self.host(IPMI, ('[host.sleep]', meter + '\n[host.sleep]'))
        given = self.given('ShellyMeter', settings).kwargs
        expected = {'channel': 2, 'off_below_watts': 3, 'on_above_watts': 44, 'timeout_s': 6,
                    'password': 'hunter2'}
        self.assertEqual({name: given[name] for name in expected}, expected)
        self.assertIn('meter', self.assemble(settings).panel.names)

    def test_the_time_limit_and_the_login_to_the_host_are_those_of_the_owner(self) -> None:
        settings = self.host(IPMI, ('system_trust = true', 'system_trust = true\ntimeout = "11s"'),
                             ('[host.sleep]', """[host.ssh]
address = "192.0.2.99"
user = "look"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
port = 2222
timeout = "12s"
[host.sleep]"""))
        self.assertEqual(self.given('PveClient', settings).kwargs['timeout_s'], 11)
        self.assertEqual(self.given('SshTarget', settings).args, (
            'titan', '192.0.2.99', 'look', '/etc/hostnap/key', '/etc/hostnap/known_hosts', 2222, 12))

    def test_an_authority_of_the_owners_own_is_the_only_one_that_counts(self) -> None:
        servers: list[Server] = []

        def connect(server: Server) -> Any:
            servers.append(server)
            return wiring.connect(server)
        redfish = REDFISH.replace(f'fingerprints = ["{PIN}"]', 'ca_file = "/etc/hostnap/bmc-ca.pem"')
        self.assemble(self.host(redfish, ('system_trust = true', 'ca_file = "/etc/hostnap/pve-ca.pem"')),
                      connect=connect)
        self.assertEqual({server.role: server.ca_file for server in servers},
                         {'proxmox': '/etc/hostnap/pve-ca.pem', 'bmc': '/etc/hostnap/bmc-ca.pem'})
        with mock.patch.object(wiring, 'HttpsTransport') as transport:
            wiring.connect(servers[0])
        self.assertEqual(transport.call_args.kwargs['ca_file'], '/etc/hostnap/pve-ca.pem')

    def test_a_bad_token_is_found_before_a_database_is_made(self) -> None:
        with self.assertRaises(BadConfig):
            self.assemble(config(), secret=lambda path: 'hunter2')
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_failure_later_on_closes_the_database(self) -> None:
        opened: list[Store] = []

        def remember(*given: Any) -> Store:
            opened.append(Store(*given))
            return opened[-1]
        with mock.patch.object(wiring, 'Engine', side_effect=ValueError), \
                mock.patch.object(wiring, 'Store', side_effect=remember), self.assertRaises(ValueError):
            self.assemble(config())
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0]._db.execute('SELECT 1')

    def test_a_front_acts_after_the_claims(self) -> None:
        """Otherwise it could start a guest on a card that a claim takes in the same tick. Idle stops
        come after the fronts: a guest that a front started in this tick is not looked at again in
        this one. The answerer comes last: its verdicts only describe what the other parts have
        decided."""
        self.assertEqual([part.name for part in self.assemble(config()).engine._parts],
                         ['probes', 'claims', 'backup', 'fronts', 'cluster-watch', 'idle-stops', 'answer'])

    def test_the_parts_share_the_hook_runner_of_the_engine(self) -> None:
        """One hook program runs in one tick, in the whole of hostnap: the engine and the parts that
        start or stop guests get the one HookRunner, so that no two programs run in one tick."""
        with mock.patch.object(wiring, 'Claims', side_effect=wiring.Claims) as claims, \
                mock.patch.object(wiring, 'IdleStops', side_effect=wiring.IdleStops) as idle, \
                mock.patch.object(wiring, 'Fronts', side_effect=wiring.Fronts) as fronts, \
                mock.patch.object(wiring, 'Engine', side_effect=wiring.Engine) as engine:
            self.assemble(config())
        given = [calls.call_args.kwargs['hooks'] for calls in (claims, idle, fronts, engine)]
        self.assertTrue(all(one is given[0] for one in given))
        self.assertIsNotNone(given[0])

    def test_a_front_that_needs_the_host_wakes_the_engine_at_once(self) -> None:
        """Else the wake would wait for the next regular tick, which may be a minute away."""
        with mock.patch.object(wiring, 'Fronts', side_effect=wiring.Fronts) as fronts:
            app = self.assemble(config())
        nudge = fronts.call_args.args[5]
        with mock.patch.object(app.engine, 'nudge') as nudged:
            nudge()
        nudged.assert_called_once_with()

    def test_the_usual_login_headers_are_removed_whatever_the_owner_adds(self) -> None:
        for more, expected in (
                ('', HeaderRules()),
                ('strip_headers = ["X_My_User"]\ntrusted_proxies = ["127.0.0.2"]',
                 HeaderRules((*LOGIN_HEADERS, 'x-my-user'), (ip_network('127.0.0.2/32'),)))):
            with self.subTest(more=more), \
                    mock.patch.object(wiring, 'Fronts', side_effect=wiring.Fronts) as fronts:
                self.assemble(config(more=WEB + more))
                self.assertEqual(fronts.call_args.kwargs['rules'], {'media': expected})

    def test_claims_hear_of_open_connections_to_a_guest(self) -> None:
        with socket.create_server(('127.0.0.1', 0)) as free:
            port = free.getsockname()[1]
        front = f'''
[[front]]
kind = "tcp"
name = "desktop"
listen = "127.0.0.1:{port}"
target = "192.0.2.42:3389"
guest = 4002
allow = ["127.0.0.0/8"]
'''
        app = self.assemble(config(more=front))
        app.fronts.start()
        self.assertFalse(app.claims._visited(4002))
        with socket.create_connection(('127.0.0.1', port)):
            end = time.monotonic() + 5
            while not app.claims._visited(4002) and time.monotonic() < end:
                time.sleep(0.003)
            # Claims ask in the middle of their work on the database.
            with app.store.read():
                self.assertTrue(app.claims._visited(4002))
            self.assertFalse(app.claims._visited(4001))

    def test_a_demand_from_a_front_or_a_window_uses_the_owners_limits(self) -> None:
        app = self.assemble(config(wake='linger = "2m"\ncooldown = "7m"\nautomatic_per_day = 3'))
        self.assertEqual((app.limits.linger_s, app.limits.cooldown_s, app.limits.automatic_per_day),
                         (120, 420, 3))
        self.assertIn(WakeLimits(120, 420, 3), self.given('BackupWindow', app.config).args)
        self.assertIn(WakeLimits(120, 420, 3), self.given('ClusterWatch', app.config).args)

    def test_the_quiet_time_reaches_everybody_who_wakes_by_himself(self) -> None:
        app = self.assemble(config(wake='quiet = "10m"'))
        self.assertEqual((app.limits.quiet_s, app.claims._limits.quiet_s), (600, 600))


class Simulated(Case):
    def test_the_same_wiring_runs_in_the_simulator(self) -> None:
        """Redfish, a meter and a check of the owner: the whole of it, one tick after another."""
        settings = parse(BASE.format(
            idle='5m', check='60s', power=REDFISH, sleep='', wake='', role='service',
            more='[[host.check]]\nname = "queue"\ncommand = ["/usr/local/bin/queue"]',
        ).replace('[host.sleep]', METER.replace('00:00:5E:00:53:22', small_lab().plug.mac)
                  + '\n[host.sleep]'))
        world = small_lab(awake=True)
        simulation: Simulation = simulate(world)
        simulation.runner.programs['queue'] = lambda argv, stdin, env: Finished(0, '{"busy": false}', '')
        apps: list[App] = []

        def start(ports: Any, life: Any) -> App:
            use = simulated_ports(simulation, settings, ports)
            apps.append(assemble(settings, use, state_dir=self.folder))
            return apps[-1]

        def tick(app: App) -> float:
            app.panel.refresh()
            return app.engine.tick()
        controller: Controller[App] = Controller(simulation, start, tick)
        controller.run(60)
        app = apps[0]
        self.addCleanup(app.close)
        self.assertIs(app.engine.snapshot.phase, Phase.AWAKE)
        self.assertEqual({one.source: one.reason for one in app.engine.snapshot.power_sources
                          if one.power != 'on'}, {})
        app.engine.start_drill('test')
        self.assertTrue(controller.run(7200, until=lambda: app.engine.snapshot.drill.state != 'waiting'
                                       and app.engine.snapshot.drill.state != 'running'))
        self.assertEqual(app.engine.snapshot.drill.state, 'passed', app.engine.snapshot.drill)
        self.assertEqual(world.violations, [])
        check_settled(world, GUESTS)

    def test_alerts_arrive_at_the_simulated_notifier(self) -> None:
        simulation = simulate(small_lab())
        app = assemble(config(), simulated_ports(simulation, config()), state_dir=self.folder)
        self.addCleanup(app.close)
        app.alerts.send_test('ann')
        self.assertEqual(simulation.notifier.sent[0][0], 'titan: test message')


class TickLimit(unittest.TestCase):
    def test_the_slowest_legitimate_tick_fits(self) -> None:
        check = '[[host.check]]\nname = "queue"\ncommand = ["/bin/queue"]\ntimeout = "60s"'
        self.assertGreater(tick_limit_s(config(more=check)), LOOK_S + 60 + WRITE_S)
        self.assertLess(tick_limit_s(config()), 600)    # and one that hangs is noticed

    def test_the_daemon_gets_the_limit_of_this_configuration(self) -> None:
        settings = config(more='[[host.check]]\nname = "a"\ncommand = ["/bin/a"]\ntimeout = "60s"')
        with tempfile.TemporaryDirectory() as folder:
            app = assemble(settings, simulated_ports(simulate(small_lab()), settings), state_dir=Path(folder))
            app.close()
        self.assertEqual(app.tick_limit_s, tick_limit_s(settings))

    def test_each_wait_is_part_of_the_sum(self) -> None:
        """A limit below one slow but healthy tick would end the daemon at every such tick."""
        slowest = config(more='[[host.check]]\nname = "a"\ncommand = ["/bin/a"]\ntimeout = "50s"\n'
                              '[[host.check]]\nname = "b"\ncommand = ["/bin/b"]\ntimeout = "20s"')
        answer, bmc = slowest.host.proxmox.timeout_s, slowest.host.power.timeout_s
        self.assertEqual(tick_limit_s(slowest),
                         LOOK_S + 50 + 5 * (WRITE_S + 3 * answer) + bmc + LOCK_WAIT_S)

    def test_the_tick_limit_includes_the_hook_timeouts(self) -> None:
        """One hook runs in one tick, so the limit grows by the longest hook, not by all of them."""
        base = tick_limit_s(config())
        two = ('[[host.hook]]\nname = "a"\nmoment = "before-stop"\ncommand = ["/bin/a"]\ntimeout = "30s"\n'
               '[[host.hook]]\nname = "b"\nmoment = "before-start"\ncommand = ["/bin/b"]\ntimeout = "10s"')
        self.assertEqual(tick_limit_s(config(more=two)), base + 30)

    def test_everything_a_tick_may_wait_for_counts(self) -> None:
        plain = config()
        base, host = tick_limit_s(plain), plain.host
        proxmox = replace(host.proxmox, endpoints=('https://a', 'https://b'))
        self.assertGreaterEqual(tick_limit_s(replace(plain, host=replace(host, proxmox=proxmox))),
                                base + WRITE_S)
        slow_bmc = replace(host, power=replace(host.power, timeout_s=host.power.timeout_s + 40))
        self.assertEqual(tick_limit_s(replace(plain, host=slow_bmc)), base + 40)
        cluster = load(EXAMPLES / 'cluster-ipmi-backup.toml')
        without = tick_limit_s(replace(cluster, backup=plain.backup))
        self.assertGreater(tick_limit_s(cluster), without)
        no_ssh = replace(cluster, host=replace(cluster.host, ssh=None))
        self.assertEqual(tick_limit_s(cluster) - tick_limit_s(no_ssh), 2 * cluster.host.ssh.timeout_s)


class FakeRunner:
    def __init__(self, code: int | None = 0) -> None:
        self.code = code
        self.calls: list[tuple[Sequence[str], str, float]] = []

    def run(self, argv: Sequence[str], *, stdin: str = '', env: Mapping[str, str] | None = None,
            timeout_s: float = 20.0) -> Finished:
        self.calls.append((argv, stdin, timeout_s))
        return Finished(self.code, 'hunter2', 'hunter2')


class FakeTransport:
    def __init__(self, status: int = 204) -> None:
        self.status = status
        self.calls: list[tuple[str, str, Any, Any]] = []
        self.timeout_s = 0.0

    def request(self, method: str, path: str, params: Any = None, *, headers: Any = None,
                timeout_s: float = 10.0) -> Answer:
        self.calls.append((method, path, params, headers))
        self.timeout_s = timeout_s
        return Answer(self.status, 'hunter2', 'hunter2', {})


class FakeWay:
    def __init__(self, error: HostnapError | None = None) -> None:
        self.error = error
        self.sent = 0

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        self.sent += 1
        if self.error:
            raise self.error


class Notifying(Case):
    event: Mapping[str, Any] = {'kind': 'alert', 'cause': 'wake-failed'}

    def test_the_command_gets_json_on_its_input_and_nothing_in_its_arguments(self) -> None:
        runner = FakeRunner()
        CommandNotifier(runner, ['/bin/tell', '--loud'], 7).send('titan: a test', 'Look.', self.event)
        argv, stdin, timeout_s = runner.calls[0]
        self.assertEqual((argv, timeout_s), (('/bin/tell', '--loud'), 7))
        self.assertEqual(json.loads(stdin), {**self.event, 'subject': 'titan: a test', 'text': 'Look.'})

    def test_a_command_that_fails_is_named_and_its_output_is_not_shown(self) -> None:
        for code, words in ((3, 'ended with code 3'), (None, 'was stopped after 7 s')):
            with self.assertRaisesRegex(Unavailable, words) as failure:
                CommandNotifier(FakeRunner(code), ['/bin/tell'], 7).send('a', 'b', self.event)
            self.assertNotIn('hunter2', str(failure.exception) + failure.exception.hint)

    def test_the_webhook_gets_json_at_its_secret_path(self) -> None:
        settings = parse(BASE.format(idle='5m', check='60s', power=IPMI, sleep='', wake='', role='service',
                                     more='[notify]\nwebhook_url_file = "/etc/hostnap/webhook"\n'
                                          'timeout = "9s"'))
        transport, servers = FakeTransport(), []

        def connect(server: Server) -> FakeTransport:
            servers.append(server)
            return transport
        ports = Ports(Untouched(), Untouched(), Untouched(), connect,
                      lambda path: 'https://chat.example.net:8443/hooks/hunter2?room=lab')
        notifier_for(settings.notify, ports).send('a', 'b', self.event)
        self.assertEqual(servers, [Server('webhook', 'https://chat.example.net:8443')])
        method, path, params, headers = transport.calls[0]
        self.assertEqual((method, path), ('POST', '/hooks/hunter2?room=lab'))
        self.assertEqual(params, {**self.event, 'subject': 'a', 'text': 'b'})
        self.assertEqual(headers, {'Content-Type': 'application/json'})
        self.assertEqual(transport.timeout_s, 9)

    def test_the_command_of_the_owner_gets_its_time(self) -> None:
        settings, runner = config(more='[notify]\ncommand = ["/bin/tell"]\ntimeout = "9s"'), FakeRunner()
        ports = Ports(Untouched(), runner, Untouched(), wiring.connect)
        notifier_for(settings.notify, ports).send('a', 'b', self.event)
        self.assertEqual((runner.calls[0][0], runner.calls[0][2]), (('/bin/tell',), 9))

    def test_a_webhook_address_that_could_never_work_is_refused_at_once(self) -> None:
        """Else the check says that all is fine, and the first real alert is lost."""
        settings = config(more='[notify]\nwebhook_url_file = "/etc/hostnap/webhook"')

        def notifier(address: str) -> Any:
            return notifier_for(settings.notify, Ports(Untouched(), Untouched(), Untouched(), wiring.connect,
                                                       lambda path: address))
        for address in ('https://chat.example.net/hooks/hun ter2', 'https://chat.example.net/hooks/hunter2\u00f6',
                        'https://chat.example.net/?a=hunter2\u00fc', 'https://chat.example.net/hunter2\tx',
                        'https://chat .example.net/hunter2', 'https://chat..example.net/hunter2',
                        'https://ch\u00e4t.example.net/hunter2', 'https://chat.example.net:99999/hunter2',
                        'https://chat.example.net:0/hunter2', 'https://chat.example.net:hunter2',
                        'https://[192.0.2.1:hunter2]/'):
            with self.subTest(address=address):
                with self.assertRaises(BadConfig) as refusal:
                    notifier(address)
                self.assertEqual(str(refusal.exception),
                                 '/etc/hostnap/webhook does not hold a usable webhook address.')
                self.assertNotIn('hunter2', refusal.exception.hint)
        for address in ('https://chat.example.net', 'https://chat.example.net:8443/a%20b/c?d=e&f=%C3%B6',
                        'HTTPS://Chat.example.net/x', 'https://192.0.2.30/x', 'https://[2001:db8::1]:8443/x',
                        'https://my_chat/x'):
            with self.subTest(address=address):
                notifier(address)

    def test_no_message_shows_the_address_of_the_webhook(self) -> None:
        with self.assertRaisesRegex(Unavailable, 'status 500') as failure:
            WebhookNotifier(FakeTransport(500), '/hooks/hunter2', 5).send('a', 'b', self.event)
        self.assertNotIn('hunter2', str(failure.exception) + failure.exception.hint)
        settings = config(more='[notify]\nwebhook_url_file = "/etc/hostnap/webhook"')
        for address in ('http://chat.example.net/hunter2', 'hunter2', 'https://', 'https://a:hunter2@b/',
                        'https://[hunter2/'):
            with self.subTest(address=address), self.assertRaises(BadConfig) as refusal:
                notifier_for(settings.notify, Ports(Untouched(), Untouched(), Untouched(), wiring.connect,
                                                    lambda path, address=address: address))
            self.assertIn('/etc/hostnap/webhook does not hold', str(refusal.exception))
            self.assertNotIn('hunter2', str(refusal.exception) + refusal.exception.hint)

    def test_one_way_that_works_is_enough_for_an_alert(self) -> None:
        broken, working = FakeWay(Unavailable('It is broken.')), FakeWay()
        with self.assertLogs('hostnap', 'WARNING') as log:
            OwnersNotifier([('One', broken), ('Two', working)]).send('a', 'b', self.event)
        self.assertEqual((broken.sent, working.sent), (1, 1))
        self.assertIn('One failed: It is broken.', log.output[0])

    def test_an_alert_that_nobody_got_and_a_test_that_failed_in_part_are_failures(self) -> None:
        cases: tuple[tuple[Mapping[str, Any], list[Callable[[], FakeWay]]], ...] = (
            (self.event, [lambda: FakeWay(Unavailable('Broken.'))] * 2),
            ({'kind': 'test'}, [FakeWay, lambda: FakeWay(Unavailable('Broken.'))]))
        for event, ways in cases:
            made = [way() for way in ways]
            with self.assertLogs('hostnap'), self.assertRaisesRegex(Unavailable, 'Broken'):
                OwnersNotifier([('Way', way) for way in made]).send('a', 'b', event)
            self.assertEqual([way.sent for way in made], [1, 1])

    def test_without_any_way_alerts_stay_in_the_log_and_a_test_says_so(self) -> None:
        OwnersNotifier([]).send('a', 'b', self.event)
        with self.assertRaisesRegex(Refused, 'No way to send alerts'):
            OwnersNotifier([]).send('a', 'b', {'kind': 'test'})


if __name__ == '__main__':
    unittest.main()
