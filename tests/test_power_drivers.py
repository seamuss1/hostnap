"""Each power driver against a pretend device that knows the truth and records what it was told."""
from __future__ import annotations

import base64
import hashlib
import re
import unittest
from pathlib import Path
from unittest import mock

import hostnap.power
from hostnap.model import BadConfig, Power, Refused, Unavailable
from hostnap.ports import Answer, Finished
from hostnap.power import ShellyMeter, build_driver, magic_packet
from hostnap.power.command import CommandDriver
from hostnap.power.common import REASONS, explain, parse_mac
from hostnap.power.ipmi import IpmiDriver
from hostnap.power.meter import Challenge, digest_header, parse_challenge
from hostnap.power.redfish import RedfishDriver
from hostnap.power.wol import WakeOnLan

SECRET = 'corvid-lamp-77'
MAC = '00:00:5E:00:53:01'
PLUG_MAC = '00:00:5E:00:53:99'


class FakeClock:
    def __init__(self) -> None:
        self.time = 1_700_000_000.0

    def spend(self, takes_s: float, timeout_s: float) -> bool:
        """Something takes a while; False if it is cut off at its time limit."""
        self.time += min(takes_s, timeout_s)
        return takes_s < timeout_s

    def now(self) -> float:
        return self.time

    def monotonic(self) -> float:
        return self.time - 1_600_000_000.0

    def boot_id(self) -> str:
        return 'b' * 32

    def synchronised(self) -> bool:
        return True


class FakeNetwork:
    def __init__(self, ping: bool | None = True) -> None:
        self.answer = ping
        self.pinged: list[str] = []
        self.sent: list[tuple[bytes, str, int, str]] = []

    def ping(self, address: str, timeout_s: float = 2.0) -> bool | None:
        self.pinged.append(address)
        return self.answer

    def port_open(self, address: str, port: int, timeout_s: float = 2.0) -> bool | None:
        return False

    def send_udp(self, payload: bytes, address: str, port: int, *, interface: str = '') -> None:
        self.sent.append((payload, address, port, interface))


class FakeIpmitool:
    """Prints what ipmitool prints. ``answer`` replaces the next replies, by verb."""

    def __init__(self, on: bool = True) -> None:
        self.on = on
        self.runs: list[tuple[tuple[str, ...], dict[str, str]]] = []
        self.answer: dict[str, Finished | Exception] = {}
        self.clock: FakeClock | None = None
        self.takes_s: dict[str, float] = {}

    def run(self, argv, *, stdin='', env=None, timeout_s=20.0) -> Finished:
        self.runs.append((tuple(argv), dict(env or {})))
        verb = argv[-1]
        if self.clock and not self.clock.spend(self.takes_s.get(verb, 0.0), timeout_s):
            return Finished(None, '', '')
        if verb in self.answer:
            if isinstance(self.answer[verb], Exception):
                raise self.answer[verb]
            return self.answer[verb]
        if verb == 'status':
            return Finished(0, f'Chassis Power is {"on" if self.on else "off"}\n', '')
        if verb == 'on':
            self.on = True
            return Finished(0, 'Chassis Power Control: Up/On\n', '')
        if verb == 'soft':
            return Finished(0, 'Chassis Power Control: Soft\n', '')
        raise AssertionError(f'ipmitool was asked for "{verb}"')

    def verbs(self) -> list[str]:
        return [argv[-1] for argv, _ in self.runs]


def failed(stderr: str) -> Finished:
    return Finished(1, '', stderr)


class IpmiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = FakeIpmitool()
        self.network = FakeNetwork()
        self.driver = self.build()

    def build(self, **changes) -> IpmiDriver:
        settings = {'address': '192.0.2.20', 'user': 'napper', 'password': SECRET, 'clock': FakeClock(),
                    **changes}
        return IpmiDriver(runner=self.tool, network=self.network, **settings)

    def reads(self, power: Power, reason: str = '') -> None:
        reading = self.driver.read()
        self.assertEqual((reading.power, reading.reason), (power, reason))

    def test_reads_both_states(self) -> None:
        self.reads(Power.ON)
        self.tool.on = False
        self.reads(Power.OFF)
        self.assertEqual(self.tool.verbs(), ['status', 'status'])

    def test_a_warning_on_stderr_does_not_spoil_a_good_answer(self) -> None:
        self.tool.answer['status'] = Finished(0, 'Chassis Power is on\n', 'some harmless warning')
        self.reads(Power.ON)

    def test_only_the_exact_line_counts(self) -> None:
        for out in ('', 'Commands: status, power', 'Chassis Power is off\nChassis Power is on',
                    'The Chassis Power is off', 'Chassis Power is offline'):
            with self.subTest(out=out):
                self.tool.answer['status'] = Finished(0, out, '')
                self.reads(Power.UNKNOWN, 'unexpected_answer')

    def test_a_failure_is_never_off_even_if_the_text_says_so(self) -> None:
        self.tool.answer['status'] = Finished(1, 'Chassis Power is off', 'odd')
        self.reads(Power.UNKNOWN, 'tool_failed')

    def test_unrecognized_status_refuses_soft_shutdown(self) -> None:
        self.tool.answer['status'] = Finished(0, 'Unexpected status', '')
        with self.assertRaises(Unavailable):
            self.driver.soft_off()
        self.assertEqual(self.tool.verbs(), ['status'])

    def test_a_failed_shutdown_command_is_tried_once_and_its_output_stays_private(self) -> None:
        self.tool.answer['soft'] = Finished(1, f'stdout {SECRET}', f'stderr {SECRET}')
        with self.assertRaises(Unavailable) as caught:
            self.driver.soft_off()
        self.assertEqual(self.tool.verbs(), ['status', 'soft'])
        self.assertNotIn(SECRET, f'{caught.exception!r} {caught.exception.hint}')

    def test_timed_out_power_commands_have_no_fallback(self) -> None:
        for verb, operation, expected in (('on', self.driver.turn_on, ['on']),
                                          ('soft', self.driver.soft_off, ['status', 'soft'])):
            with self.subTest(verb=verb):
                self.tool.runs.clear()
                self.tool.answer[verb] = Finished(None, SECRET, SECRET)
                with self.assertRaises(Unavailable) as caught:
                    operation()
                self.assertEqual(caught.exception.code, 'timeout')
                self.assertNotIn(SECRET, f'{caught.exception!r} {caught.exception.hint}')
                self.assertEqual(self.tool.verbs(), expected)
                for argv, _ in self.tool.runs:
                    self.assertEqual(argv[argv.index('-I') + 1], 'lanplus')
                    self.assertEqual(argv[argv.index('-C') + 1], '17')
                    self.assertNotIn(SECRET, ' '.join(argv))

    def test_failures_have_a_cause(self) -> None:
        cases = {
            'Error: Unable to establish IPMI v2 / RMCP+ session': 'session_refused',
            'Set Session Privilege Level to ADMINISTRATOR failed: x\n'
            'Error: Unable to establish IPMI v2 / RMCP+ session': 'privilege_too_low',
            'Error in open session response message : no matching cipher suite\n'
            'Error: Unable to establish IPMI v2 / RMCP+ session': 'cipher_refused',
            'Get Chassis Power Status failed: Node busy': 'bmc_busy',
            'Get Chassis Power Status failed: Insufficient privilege level': 'privilege_too_low',
            'Get Chassis Power Status failed: Unspecified error': 'device_error',
        }
        for stderr, reason in cases.items():
            with self.subTest(reason=reason):
                self.tool.answer['status'] = failed(stderr)
                self.reads(Power.UNKNOWN, reason)

    def test_silence_does_not_prove_that_the_bmc_is_dead(self) -> None:
        self.tool.answer['status'] = failed('Error: Unable to establish IPMI v2 / RMCP+ session')
        for ping in (False, None):
            self.network.answer = ping
            self.reads(Power.UNKNOWN, 'no_session')
        self.assertEqual(self.network.pinged, ['192.0.2.20'] * 2)
        _, hint = explain('the BMC', 'no_session')
        self.assertIn('address', hint)
        self.assertIn('password', hint)

    def test_hanging_and_missing_tool(self) -> None:
        self.tool.answer['status'] = Finished(None, 'Chassis Power is off', '')
        self.reads(Power.UNKNOWN, 'timeout')
        self.tool.answer['status'] = Unavailable('no such program', sent=False)
        self.reads(Power.UNKNOWN, 'tool_missing')
        self.tool.answer['status'] = Unavailable('printed too much')
        self.reads(Power.UNKNOWN, 'tool_failed')

    def test_the_command_line_is_the_strong_one_and_holds_no_password(self) -> None:
        self.driver.read()
        self.driver.turn_on()
        self.driver.soft_off()
        for argv, env in self.tool.runs:
            text = ' '.join(argv)
            self.assertNotIn(SECRET, text)
            self.assertIn('-I lanplus', text)
            self.assertIn('-C 17', text)
            self.assertIn('-L OPERATOR', text)
            self.assertIn(' -E ', text)
            self.assertEqual(env['IPMITOOL_PASSWORD'], SECRET)

    def test_the_password_is_in_no_message(self) -> None:
        for verb in ('status', 'on', 'soft'):
            self.tool.answer[verb] = failed(f'password {SECRET} rejected')
        self.assertNotIn(SECRET, repr(self.driver.read()))
        self.assertNotIn(SECRET, repr(self.driver))
        for act in (self.driver.turn_on, self.driver.soft_off):
            with self.assertRaises(Unavailable) as caught:
                act()
            self.assertNotIn(SECRET, f'{caught.exception!r} {caught.exception.hint}')

    def test_an_unusable_password_is_refused_before_anything_starts(self) -> None:
        for password in ('', 'x' * 21, 'é' * 11, 'two\nlines', 'a\ttab'):
            with self.subTest(password=password), self.assertRaises(BadConfig) as caught:
                self.build(password=password)
            if password:
                self.assertNotIn(password, str(caught.exception))
        self.build(password='x' * 20)
        self.assertEqual(self.tool.runs, [])

    def test_turning_on_is_accepted_only_by_its_own_line(self) -> None:
        self.tool.on = False
        self.driver.turn_on()
        self.assertEqual(self.tool.verbs(), ['on'])
        self.tool.on = False
        self.tool.answer['on'] = Finished(0, 'Chassis Power Control: Down/Off', '')
        with self.assertRaises(Unavailable):
            self.driver.turn_on()

    def test_an_error_for_a_host_that_is_already_on_is_fine(self) -> None:
        self.tool.answer['on'] = failed(
            'Set Chassis Power Control to Up/On failed: Command not supported in present state')
        self.driver.turn_on()

    def test_a_request_that_never_left_says_so(self) -> None:
        self.tool.on = False
        self.tool.answer['on'] = Unavailable('no such program', sent=False)
        with self.assertRaises(Unavailable) as caught:
            self.driver.turn_on()
        self.assertFalse(caught.exception.sent)
        self.tool.answer['on'] = Finished(None, '', '')
        with self.assertRaises(Unavailable) as caught:
            self.driver.turn_on()
        self.assertTrue(caught.exception.sent)

    def test_a_soft_off_is_the_soft_command_and_nothing_else(self) -> None:
        self.driver.soft_off()
        self.assertEqual(self.tool.verbs(), ['status', 'soft'])

    def test_an_action_takes_one_time_limit_at_most(self) -> None:
        for act, takes in (('turn_on', {'on': 19}), ('turn_on', {'on': 19, 'status': 19}),
                           ('soft_off', {'status': 19, 'soft': 19}), ('soft_off', {'status': 99})):
            with self.subTest(act=act, takes=takes):
                clock = FakeClock()
                self.tool.clock, self.tool.takes_s = clock, takes
                self.tool.answer['on'] = failed('Set Chassis Power Control to Up/On failed: odd')
                driver, begun = self.build(clock=clock), clock.time
                self.tool.on = act == 'soft_off'
                with self.assertRaises(Unavailable):
                    getattr(driver, act)()
                self.assertLessEqual(clock.time - begun, 20)

    def test_only_a_command_that_may_have_left_counts_as_sent(self) -> None:
        clock = FakeClock()
        driver = self.build(clock=clock)
        self.tool.clock = clock
        for takes, sent in (({'status': 99}, False), ({'soft': 99}, True)):
            self.tool.takes_s = takes
            with self.subTest(takes=takes), self.assertRaises(Unavailable) as caught:
                driver.soft_off()
            self.assertEqual((caught.exception.sent, caught.exception.code), (sent, 'timeout'))

    def test_a_command_the_bmc_answered_oddly_counts_as_sent(self) -> None:
        for answer in (Finished(0, 'odd', ''), failed('Set Chassis Power Control to Soft failed: odd')):
            self.tool.answer['soft'] = answer
            with self.subTest(answer=answer), self.assertRaises(Unavailable) as caught:
                self.driver.soft_off()
            self.assertTrue(caught.exception.sent)

    def test_a_refused_login_is_not_followed_by_another_one(self) -> None:
        self.tool.answer['on'] = failed('Error: Unable to establish IPMI v2 / RMCP+ session')
        with self.assertRaises(Unavailable):
            self.driver.turn_on()
        self.assertEqual(self.tool.verbs(), ['on'])

    def test_a_soft_off_goes_only_to_a_host_that_is_on(self) -> None:
        self.tool.on = False
        with self.assertRaises(Refused):
            self.driver.soft_off()
        self.tool.answer['status'] = Finished(None, '', '')
        with self.assertRaises(Unavailable) as caught:
            self.driver.soft_off()
        self.assertFalse(caught.exception.sent)
        self.assertNotIn('soft', self.tool.verbs())


class FakeBmc:
    """A Redfish service. ``status`` and ``fail`` change its answers by path."""

    def __init__(self) -> None:
        self.state: object = 'On'
        self.systems = ['/redfish/v1/Systems/Self/']
        self.requests: list[tuple[str, str, object, dict[str, str]]] = []
        self.reset = Answer(204, 'No Content', None, {})
        self.status: dict[str, int] = {}
        self.fail: Unavailable | None = None
        self.clock = FakeClock()
        self.takes_s = 0.0
        self.takes_to_reset_s = 0.0
        self.actions: dict[str, object] = {'#ComputerSystem.Reset': {
            'target': '/redfish/v1/Systems/Self/Actions/ComputerSystem.Reset',
            'ResetType@Redfish.AllowableValues': ['On', 'GracefulShutdown', 'ForceOff']}}

    def request(self, method, path, params=None, *, headers=None, timeout_s=10.0) -> Answer:
        if self.fail:
            raise self.fail
        self.requests.append((method, path, params, dict(headers or {})))
        if not self.clock.spend(self.takes_to_reset_s if method == 'POST' else self.takes_s, timeout_s):
            raise Unavailable('x', code='timeout')
        if path in self.status:
            return Answer(self.status[path], '', None, {})
        if method == 'POST':
            return self.reset
        if path == '/redfish/v1/':
            body = {'Systems': {'@odata.id': '/redfish/v1/Systems'}}
        elif path == '/redfish/v1/Systems':
            body = {'Members': [{'@odata.id': link} for link in self.systems]}
        elif path in self.systems:
            body = {'Id': 'Self', 'PowerState': self.state, 'Actions': self.actions}
        else:
            return Answer(404, 'Not Found', None, {})
        return Answer(200, 'OK', body, {})

    def posted(self) -> list[object]:
        return [body for method, _, body, _ in self.requests if method == 'POST']


class RedfishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bmc = FakeBmc()
        self.driver = self.build()

    def build(self, **changes) -> RedfishDriver:
        settings = {'address': 'https://192.0.2.20', 'user': 'napper', 'password': SECRET, **changes}
        return RedfishDriver(transport=self.bmc, clock=self.bmc.clock, **settings)

    def reads(self, power: Power, reason: str = '', driver: RedfishDriver | None = None) -> None:
        reading = (driver or self.driver).read()
        self.assertEqual((reading.power, reading.reason), (power, reason))

    def test_every_power_state(self) -> None:
        cases = {'On': (Power.ON, ''), 'Off': (Power.OFF, ''), 'PoweringOn': (Power.UNKNOWN, 'changing'),
                 'PoweringOff': (Power.UNKNOWN, 'changing'), 'Paused': (Power.UNKNOWN, 'state_unclear'),
                 'off': (Power.UNKNOWN, 'state_unclear')}
        for state, expected in cases.items():
            with self.subTest(state=state):
                self.bmc.state = state
                self.reads(*expected)
                self.assertEqual(self.driver.read().changing, expected[1] == 'changing')
        for state in (None, ['Off'], {}, 0):
            with self.subTest(state=state):
                self.bmc.state = state
                self.reads(Power.UNKNOWN, 'state_unclear')

    def test_links_are_used_as_written_and_found_once(self) -> None:
        self.reads(Power.ON)
        self.bmc.state = 'Off'
        self.reads(Power.OFF)
        self.assertEqual([(method, path) for method, path, _, _ in self.bmc.requests],
                         [('GET', '/redfish/v1/'), ('GET', '/redfish/v1/Systems'),
                          ('GET', '/redfish/v1/Systems/Self/'), ('GET', '/redfish/v1/Systems/Self/')])

    def test_a_renamed_system_is_found_again(self) -> None:
        self.reads(Power.ON)
        self.bmc.systems = ['/redfish/v1/Systems/1']
        self.reads(Power.UNKNOWN, 'not_found')
        self.reads(Power.ON)

    def test_the_owner_chooses_among_several_systems(self) -> None:
        self.bmc.systems = ['/redfish/v1/Systems/blade1', '/redfish/v1/Systems/blade2/']
        self.reads(Power.UNKNOWN, 'several_systems')
        self.reads(Power.ON, driver=self.build(system='blade2'))
        self.assertEqual(self.bmc.requests[-1][1], '/redfish/v1/Systems/blade2/')
        self.reads(Power.UNKNOWN, 'system_not_found', driver=self.build(system='blade3'))

    def test_a_link_to_another_server_is_not_followed(self) -> None:
        for link in ('https://198.51.100.9/x', '//198.51.100.9/x', '/a b', '/a\r\nHost: x', '', None):
            with self.subTest(link=link):
                self.bmc.requests.clear()
                self.bmc.systems = [link]
                self.reads(Power.UNKNOWN, 'unexpected_answer', driver=self.build())
                self.assertEqual(len(self.bmc.requests), 2)
        self.bmc.systems = ['/redfish/v1/Systems/Self/']
        self.bmc.actions['#ComputerSystem.Reset'] = {'target': 'https://198.51.100.9/x'}
        self.bmc.state = 'Off'
        with self.assertRaises(Unavailable):
            self.build().turn_on()
        self.assertEqual(self.bmc.posted(), [])

    def test_http_errors_have_a_cause(self) -> None:
        for status, reason in {401: 'login_refused', 403: 'privilege_too_low', 404: 'not_found',
                               500: 'device_error', 503: 'bmc_busy', 302: 'unexpected_answer'}.items():
            with self.subTest(status=status):
                self.bmc.status['/redfish/v1/Systems'] = status
                self.reads(Power.UNKNOWN, reason)

    def test_transport_failures_have_a_cause(self) -> None:
        for code, reason in {'pin_mismatch': 'pin_mismatch', 'timeout': 'timeout', '': 'unreachable',
                             'certificate': 'certificate_refused', 'something new': 'unreachable'}.items():
            with self.subTest(code=code):
                self.bmc.fail = Unavailable('x', sent=False, code=code)
                self.reads(Power.UNKNOWN, reason)

    def test_an_empty_body_is_not_a_state(self) -> None:
        with mock.patch.object(self.bmc, 'request', return_value=Answer(200, 'OK', None, {})):
            self.reads(Power.UNKNOWN, 'unexpected_answer')
        self.reads(Power.ON)
        with mock.patch.object(self.bmc, 'request', return_value=Answer(200, 'OK', None, {})):
            self.reads(Power.UNKNOWN, 'unexpected_answer')   # also once the path is known

    def test_an_action_takes_one_time_limit_at_most(self) -> None:
        for act, state in (('turn_on', 'Off'), ('soft_off', 'On')):
            for get_s, post_s in ((9.9, 0.0), (3.0, 99.0), (1.0, 99.0)):
                with self.subTest(act=act, get_s=get_s):
                    self.bmc.state, self.bmc.takes_s, self.bmc.takes_to_reset_s = state, get_s, post_s
                    self.bmc.requests.clear()
                    driver, begun = self.build(), self.bmc.clock.time
                    with self.assertRaises(Unavailable) as caught:
                        getattr(driver, act)()
                    self.assertLessEqual(self.bmc.clock.time - begun, 10.001)
                    self.assertEqual(caught.exception.sent, bool(self.bmc.posted()))

    def test_a_slow_bmc_can_still_be_read(self) -> None:
        self.bmc.takes_s = 9.0      # each answer in time, all three together longer than one limit
        self.reads(Power.ON)

    def test_a_soft_off_decides_and_acts_on_the_same_answer(self) -> None:
        self.reads(Power.ON)
        self.bmc.requests.clear()
        self.driver.soft_off()
        self.assertEqual([method for method, *_ in self.bmc.requests], ['GET', 'POST'])

    def test_a_refused_login_is_not_followed_by_another_one(self) -> None:
        self.bmc.status['/redfish/v1/Systems'] = 401
        with self.assertRaises(Unavailable) as caught:
            self.driver.turn_on()
        self.assertEqual((caught.exception.code, caught.exception.sent), ('login_refused', False))
        self.assertEqual(len(self.bmc.requests), 2)

    def test_what_is_sent_to_switch_on(self) -> None:
        self.driver.turn_on()
        method, path, body, headers = self.bmc.requests[-1]
        self.assertEqual((method, path), ('POST', '/redfish/v1/Systems/Self/Actions/ComputerSystem.Reset'))
        self.assertEqual(body, {'ResetType': 'On'})
        self.assertEqual(headers['Content-Type'], 'application/json')
        login = base64.b64decode(headers['Authorization'].removeprefix('Basic ')).decode()
        self.assertEqual(login, f'napper:{SECRET}')

    def test_every_way_of_accepting(self) -> None:
        no_operation = {'error': {'code': 'Base.1.19.NoOperation', 'message': 'x'}}
        self.bmc.state = 'Off'
        for answer in (Answer(200, 'OK', no_operation, {}), Answer(202, 'Accepted', None, {}),
                       Answer(204, 'No Content', None, {})):
            with self.subTest(status=answer.status):
                self.bmc.reset = answer
                self.driver.turn_on()

    def test_a_conflict_is_settled_by_reading_again(self) -> None:
        self.bmc.reset = Answer(409, 'Conflict', None, {})
        self.driver.turn_on()
        self.bmc.state = 'Off'
        with self.assertRaises(Unavailable) as caught:
            self.driver.turn_on()
        self.assertTrue(caught.exception.sent)

    def test_a_soft_off_needs_a_running_host_and_a_bmc_that_offers_it(self) -> None:
        self.driver.soft_off()
        self.assertEqual(self.bmc.posted(), [{'ResetType': 'GracefulShutdown'}])
        self.bmc.requests.clear()
        self.bmc.actions['#ComputerSystem.Reset']['ResetType@Redfish.AllowableValues'] = ['On', 'ForceOff']
        with self.assertRaises(Refused) as caught:
            self.driver.soft_off()
        self.assertIn('Proxmox', caught.exception.hint)
        for state, error in (('Off', Refused), ('PoweringOff', Unavailable), (None, Unavailable)):
            self.bmc.state = state
            with self.assertRaises(error):
                self.driver.soft_off()
        self.assertEqual(self.bmc.posted(), [])

    def test_the_password_is_in_no_message(self) -> None:
        self.bmc.fail = Unavailable(f'{SECRET} leaked by the transport')
        self.assertNotIn(SECRET, repr(self.driver.read()) + repr(self.driver))
        with self.assertRaises(Unavailable) as caught:
            self.driver.turn_on()
        self.assertNotIn(SECRET, f'{caught.exception!r} {caught.exception.hint}')

    def test_missing_settings_are_refused(self) -> None:
        for changes in ({'password': ''}, {'user': ''}, {'address': ''}, {'user': 'a:b'}):
            with self.subTest(changes=changes), self.assertRaises(BadConfig):
                self.build(**changes)


class WakeOnLanTest(unittest.TestCase):
    def test_the_packet(self) -> None:
        packet = magic_packet(MAC)
        self.assertEqual(packet, b'\xff' * 6 + bytes.fromhex('00005e005301') * 16)
        self.assertEqual(len(packet), 102)

    def test_one_packet_to_each_port_and_nothing_else(self) -> None:
        network = FakeNetwork()
        driver = WakeOnLan(network=network, clock=FakeClock(), mac=MAC, broadcast='192.0.2.255',
                           ports=(9, 7), interface='eth0')
        driver.turn_on()
        self.assertEqual(network.sent, [(magic_packet(MAC), '192.0.2.255', 9, 'eth0'),
                                        (magic_packet(MAC), '192.0.2.255', 7, 'eth0')])
        self.assertEqual((driver.can_read, driver.can_turn_on, driver.can_soft_off), (False, True, False))
        self.assertEqual(driver.read().power, Power.UNKNOWN)
        with self.assertRaises(Refused):
            driver.soft_off()

    def test_addresses(self) -> None:
        for text in ('00-00-5E-00-53-01', '00005e005301', '0000.5e00.5301'):
            self.assertEqual(parse_mac(text), parse_mac(MAC))
        for text in ('', '00:00:5E:00:53', '00:00:5E:00:53:0G', 'FF:FF:FF:FF:FF:FF', '00:00:00:00:00:00'):
            with self.subTest(text=text), self.assertRaises(BadConfig):
                parse_mac(text)
        for changes in ({'broadcast': 'atlas'}, {'ports': ()}):
            with self.subTest(changes=changes), self.assertRaises(BadConfig):
                WakeOnLan(network=FakeNetwork(), clock=FakeClock(), mac=MAC, **changes)


class FakeCommands:
    def __init__(self) -> None:
        self.reply: Finished | Unavailable = Finished(0, 'on\n', '')
        self.runs: list[tuple[str, ...]] = []

    def run(self, argv, *, stdin='', env=None, timeout_s=20.0) -> Finished:
        self.runs.append(tuple(argv))
        if isinstance(self.reply, Unavailable):
            raise self.reply
        return self.reply


class CommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.commands = FakeCommands()
        self.driver = CommandDriver(runner=self.commands, clock=FakeClock(),
                                    turn_on=('/usr/local/bin/rig', 'start'),
                                    read=('/usr/local/bin/rig', 'state'))

    def test_one_word_and_a_clean_exit(self) -> None:
        cases = ((0, 'on\n', Power.ON, ''), (0, ' OFF ', Power.OFF, ''),
                 (0, '', Power.UNKNOWN, 'unexpected_answer'),
                 (0, 'off since noon', Power.UNKNOWN, 'unexpected_answer'),
                 (1, 'off', Power.UNKNOWN, 'tool_failed'), (None, 'off', Power.UNKNOWN, 'timeout'))
        for code, out, power, reason in cases:
            with self.subTest(code=code, out=out):
                self.commands.reply = Finished(code, out, '')
                reading = self.driver.read()
                self.assertEqual((reading.power, reading.reason), (power, reason))

    def test_switching_on(self) -> None:
        self.driver.turn_on()
        self.assertEqual(self.commands.runs, [('/usr/local/bin/rig', 'start')])
        for code in (1, None):
            self.commands.reply = Finished(code, '', SECRET)
            with self.assertRaises(Unavailable) as caught:
                self.driver.turn_on()
            self.assertNotIn(SECRET, repr(caught.exception))
            self.assertTrue(caught.exception.sent)
        with self.assertRaises(Refused):
            self.driver.soft_off()

    def test_a_command_that_does_not_start(self) -> None:
        self.commands.reply = Unavailable(f'cannot start it with {SECRET}', sent=False)
        reading = self.driver.read()
        self.assertEqual((reading.power, reading.reason), (Power.UNKNOWN, 'tool_missing'))
        with self.assertRaises(Unavailable) as caught:
            self.driver.turn_on()
        self.assertEqual((caught.exception.sent, caught.exception.code), (False, 'tool_missing'))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_without_a_read_command_it_cannot_read(self) -> None:
        driver = CommandDriver(runner=self.commands, clock=FakeClock(), turn_on=('/usr/local/bin/rig',))
        self.assertFalse(driver.can_read)
        self.assertEqual(driver.read().reason, 'cannot_read')
        self.assertEqual(self.commands.runs, [])


class FakePlug:
    """A Shelly plug with digest login, written from the specification, not from the client."""

    def __init__(self, password: str = '') -> None:
        self.password = password
        self.mac = '00005E005399'
        self.status: dict[str, object] = {'id': 0, 'output': True, 'apower': 98.4}
        self.nonce = 'n1'
        self.last_count = 0
        self.algorithm = 'SHA-256'
        self.requests: list[str] = []
        self.logins: list[str] = []
        self.override: Answer | None = None
        self.fail: Unavailable | None = None

    def request(self, method, path, params=None, *, headers=None, timeout_s=10.0) -> Answer:
        if method != 'GET' or params:
            raise AssertionError('the plug is only ever read')
        if self.fail:
            raise self.fail
        self.requests.append(path)
        if path == '/rpc/Shelly.GetDeviceInfo':
            if headers:
                raise AssertionError('a login went to a device that is not identified yet')
            return Answer(200, 'OK', {'id': 'shellyplug-00005e005399', 'mac': self.mac, 'gen': 2}, {})
        if self.override:
            return self.override
        if self.password and not self.accepts((headers or {}).get('Authorization', ''), path):
            challenge = f'Digest qop="auth", realm="shellyplug-00005e005399", nonce="{self.nonce}", ' \
                        f'algorithm={self.algorithm}'
            return Answer(401, 'Unauthorized', None, {'WWW-Authenticate': challenge})
        if path != '/rpc/Switch.GetStatus?id=0':
            raise AssertionError(path)
        return Answer(200, 'OK', self.status, {})

    def accepts(self, header: str, uri: str) -> bool:
        if not header:
            return False
        self.logins.append(header)
        fields = {name: value.strip('"') for name, value in re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', header)}

        def sha(text: str) -> str:
            return hashlib.sha256(text.encode()).hexdigest()
        expected = sha(f'{sha(f"admin:shellyplug-00005e005399:{self.password}")}:{self.nonce}:'
                       f'{fields["nc"]}:{fields["cnonce"]}:auth:{sha(f"GET:{uri}")}')
        fresh = int(fields['nc'], 16) > self.last_count
        if fields['nonce'] != self.nonce or fields['response'] != expected or not fresh:
            return False
        self.last_count = int(fields['nc'], 16)
        return True


class MeterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plug = FakePlug()

    def build(self, **changes) -> ShellyMeter:
        return ShellyMeter(transport=self.plug, clock=FakeClock(), **{'mac': PLUG_MAC, **changes})

    def reads(self, power: Power, reason: str = '', meter: ShellyMeter | None = None) -> None:
        reading = (meter or self.build()).read()
        self.assertEqual((reading.power, reading.reason), (power, reason))

    def test_two_thresholds(self) -> None:
        for watts, power, reason in ((0, Power.OFF, ''), (3.4, Power.OFF, ''), (14.9, Power.OFF, ''),
                                     (15.0, Power.UNKNOWN, 'between_thresholds'),
                                     (20.0, Power.UNKNOWN, 'between_thresholds'),
                                     (30.0, Power.UNKNOWN, 'between_thresholds'),
                                     (30.1, Power.ON, ''), (98.4, Power.ON, ''), (-98.4, Power.ON, '')):
            with self.subTest(watts=watts):
                self.plug.status['apower'] = watts
                self.reads(power, reason)
                self.assertEqual(self.build().read().watts, watts)

    def test_a_missing_or_silly_value_is_not_zero(self) -> None:
        for value in (None, '3.4', True, float('nan'), float('inf'), 10 ** 400):
            with self.subTest(value=value):
                self.plug.status['apower'] = value
                self.reads(Power.UNKNOWN, 'unexpected_answer')
        del self.plug.status['apower']
        self.reads(Power.UNKNOWN, 'unexpected_answer')

    def test_a_plug_that_is_off(self) -> None:
        self.plug.status = {'id': 0, 'output': False, 'apower': 0.0}
        self.reads(Power.OFF, 'plug_off')
        self.plug.status['apower'] = 90.0
        self.reads(Power.ON)

    def test_another_device_at_the_address_is_not_read(self) -> None:
        self.plug.mac = '00005E005342'
        self.plug.status['apower'] = 2.0
        self.reads(Power.UNKNOWN, 'wrong_device')
        self.assertEqual(self.plug.requests, ['/rpc/Shelly.GetDeviceInfo'])
        self.plug.mac = ''
        self.reads(Power.UNKNOWN, 'unexpected_answer')

    def test_login_once_then_count_up(self) -> None:
        self.plug.password = SECRET
        meter = self.build(password=SECRET)
        for _ in range(3):
            self.reads(Power.ON, meter=meter)
        self.assertEqual(self.plug.requests.count('/rpc/Switch.GetStatus?id=0'), 4)
        self.assertEqual([re.search(r'nc=(\w+)', login)[1] for login in self.plug.logins],
                         ['00000001', '00000002', '00000003'])

    def test_an_expired_nonce_costs_one_new_login(self) -> None:
        self.plug.password = SECRET
        meter = self.build(password=SECRET)
        self.reads(Power.ON, meter=meter)
        self.plug.nonce, self.plug.last_count = 'n2', 0
        self.reads(Power.ON, meter=meter)

    def test_a_wrong_password_is_tried_once(self) -> None:
        self.plug.password = 'something else'
        self.reads(Power.UNKNOWN, 'login_refused', self.build(password=SECRET))
        self.assertEqual(len(self.plug.logins), 1)
        self.assertNotIn(SECRET, ''.join(self.plug.logins))

    def test_no_password_and_weak_login(self) -> None:
        self.plug.password = SECRET
        self.reads(Power.UNKNOWN, 'login_needed')
        self.plug.algorithm = 'MD5'
        self.reads(Power.UNKNOWN, 'login_unsupported', self.build(password=SECRET))
        self.assertEqual(self.plug.logins, [])
        for header in ('Basic realm="x"', '', 'Digest realm="x", nonce="y", qop="auth"',
                       'Digest realm="x", nonce="y", algorithm=SHA-256, qop="auth-int"',
                       'Digest realm="x", nonce="\t", algorithm=SHA-256, qop="auth"',
                       'Digest realm="caf\xe9", nonce="y", algorithm=SHA-256, qop="auth"'):
            self.assertIsNone(parse_challenge(header), header)

    def test_the_digest_matches_the_example_in_rfc_7616(self) -> None:
        challenge = Challenge('http-auth@example.org', '7ypf/xlj9XXwfDPEoM4URrv/xwf94BcCAzFZH4GiTo0v')
        with mock.patch('hostnap.power.meter.USER', 'Mufasa'):
            header = digest_header(challenge, 'Circle of Life', 'GET', '/dir/index.html', 1,
                                   'f2/wE4q74E6zIJEtWaHKaf5wv/H5QzzpXusqGemxURZJ')
        self.assertIn('response="753927fa0e85d155564e2e272a28d1802ca10daf4496794697cf8db5856cb6c1"', header)

    def test_a_plug_that_cannot_be_reached(self) -> None:
        for code, reason in (('timeout', 'timeout'), ('unreachable', 'unreachable')):
            self.plug.fail = Unavailable('x', sent=False, code=code)
            self.reads(Power.UNKNOWN, reason)

    def test_device_errors(self) -> None:
        for status, reason in {429: 'rate_limited', 404: 'not_found', 500: 'device_error'}.items():
            self.plug.override = Answer(status, '', {'code': -105, 'message': 'x'}, {})
            self.reads(Power.UNKNOWN, reason)

    def test_nothing_but_reading_is_possible(self) -> None:
        meter = self.build()
        for method in ('Switch.Set', 'Switch.Toggle', 'Shelly.Reboot', 'Shelly.Update'):
            with self.subTest(method=method), self.assertRaises(Refused):
                meter.call(method)
        for act in (meter.turn_on, meter.soft_off):
            with self.assertRaises(Refused):
                act()
        self.assertEqual(self.plug.requests, [])

    def test_thresholds_must_leave_a_gap(self) -> None:
        for off, on in ((30, 15), (15, 15), (0, 30), (15, float('inf')), (float('nan'), 30)):
            with self.subTest(off=off, on=on), self.assertRaises(BadConfig):
                self.build(off_below_watts=off, on_above_watts=on)


class ContractTest(unittest.TestCase):
    def test_the_factory_builds_each_kind(self) -> None:
        ports = {'clock': FakeClock(), 'runner': FakeIpmitool(), 'network': FakeNetwork()}
        login = {'address': '192.0.2.20', 'user': 'napper', 'password': SECRET}
        self.assertIsInstance(build_driver('ipmi', **ports, **login), IpmiDriver)
        self.assertIsInstance(build_driver('redfish', **ports, **login, transport=FakeBmc()), RedfishDriver)
        self.assertIsInstance(build_driver('wol', **ports, mac=MAC), WakeOnLan)
        self.assertIsInstance(build_driver('command', **ports, turn_on=['/bin/start']), CommandDriver)
        for kind, settings in (('redfish', login), ('command', {}), ('ipmi', {}), ('wol', {}), ('plug', {})):
            with self.subTest(kind=kind), self.assertRaises(BadConfig):
                build_driver(kind, **ports, **settings)

    def test_no_way_to_cut_the_power_exists_in_the_code(self) -> None:
        source = '\n'.join(path.read_text('utf-8') for path in Path(hostnap.power.__path__[0]).glob('*.py'))
        for word in ('ForceOff', 'ForceRestart', 'PowerCycle', 'PushPowerButton', 'Nmi', 'GracefulRestart',
                     "'cycle'", "'reset'", "'off'\\s*:\\s*'Chassis Power Control", 'Down/Off', 'Switch\\.Set',
                     'Switch\\.Toggle', "'raw'"):
            self.assertIsNone(re.search(word, source), word)

    def test_every_reason_the_code_uses_is_explained(self) -> None:
        source = '\n'.join(path.read_text('utf-8') for path in Path(hostnap.power.__path__[0]).glob('*.py'))
        used = set(re.findall(r"DriverError\(\s*'(\w+)'", source))
        used |= set(re.findall(r"Power\.\w+, '(\w+)'(?:, watts=|, changing=|\))", source))
        self.assertGreater(len(used), 12)
        judged = {'api', 'disagree', 'source_on', 'network_answers', 'network_unread', 'confirming',
                  'unproven', 'proven_off', 'drill_off', 'presumed_off'}
        self.assertLessEqual(used - judged, set(REASONS))
        for code in REASONS:
            sentence, _ = explain('the BMC', code)
            self.assertTrue(sentence[0].isupper() and '{' not in sentence, sentence)


if __name__ == '__main__':
    unittest.main()
