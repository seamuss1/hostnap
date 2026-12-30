"""The simulated BMC, plug and network card against the documented examples."""
import base64
import unittest

from hostnap.model import Unavailable
from hostnap.sim.ipmi import SimRunner
from hostnap.sim.labs import small_lab
from hostnap.sim.plug import PlugApi, PlugTransport, digest_response
from hostnap.sim.redfish import ROOT, Quirks, RedfishApi, RedfishTransport
from hostnap.sim.truth import Actor
from hostnap.sim.wol import SimNetwork, parse_magic
from hostnap.sim.world import PERSON, HostState


class Ipmi(unittest.TestCase):
    def setUp(self):
        self.world = small_lab()
        self.runner = SimRunner(self.world)
        self.world.secrets.add(self.world.bmc.password)

    def call(self, *command, options=(), password='bmc-example-password', **more):
        argv = ['/usr/bin/ipmitool', '-I', 'lanplus', '-H', '192.0.2.21', '-U', 'hostnap', '-L', 'OPERATOR',
                '-C', '17', '-N', '2', '-R', '1', '-E', *options, *command]
        return self.runner.run(argv, env={'IPMITOOL_PASSWORD': password}, **more)

    def test_the_documented_answers(self):
        for guest in self.world.guests.values():
            self.world.shutdown_guest(guest, PERSON, 60)
        self.world.advance(20)
        self.assertEqual(self.call('chassis', 'power', 'status').out, 'Chassis Power is on\n')
        self.assertEqual(self.call('chassis', 'power', 'on').out, 'Chassis Power Control: Up/On\n')
        self.assertEqual(self.call('chassis', 'power', 'soft').out, 'Chassis Power Control: Soft\n')
        self.world.advance(60)
        self.assertEqual(self.call('power', 'status').out, 'Chassis Power is off\n')
        self.assertEqual(self.world.violations, [])

    def test_failures_exit_with_1_and_the_known_line(self):
        for name, result in {
            'password': self.call('power', 'status', password='wrong'),
            'privilege': self.call('power', 'status', options=('-L', 'ADMINISTRATOR'))}.items():
            with self.subTest(name):
                self.assertEqual((result.code, result.out), (1, ''))
                self.assertIn('Error: Unable to establish IPMI v2 / RMCP+ session', result.err)
        self.world.faults.add('ipmi chassis power status', 'status')
        self.assertIn('Node busy', self.call('chassis', 'power', 'status').err)

    def test_a_silent_bmc_costs_the_time_of_its_tries(self):
        self.world.bmc.reachable = False
        begun = self.world.now
        self.assertEqual(self.call('power', 'status').code, 1)
        self.assertEqual(self.world.now - begun, 5)
        self.assertIsNone(self.call('power', 'status', timeout_s=3).code, 'killed at the time limit')

    def test_a_lost_answer_leaves_the_effect(self):
        self.world.faults.add('ipmi chassis power soft', 'lose_reply')
        for guest in self.world.guests.values():
            self.world.shutdown_guest(guest, PERSON, 60)
        self.world.advance(40)
        result = self.call('chassis', 'power', 'soft')
        self.assertEqual((result.code, result.out), (1, ''))
        self.assertIn('Unable to establish', result.err)
        self.world.advance(60)
        self.assertEqual(self.world.host.state, HostState.OFF)

    def test_a_bmc_that_dies_during_a_slow_request_does_not_answer_it(self):
        self.world.faults.add('ipmi *', 'slow', seconds=5)
        self.world.after(2, self.world.cut_mains)
        result = self.call('chassis', 'power', 'status')
        self.assertEqual((result.code, result.out), (1, ''))

    def test_a_bmc_can_lie_and_can_forget_what_it_accepted(self):
        self.world.bmc.says = 'off'
        self.world.bmc.ignores = ('soft',)
        self.assertEqual(self.call('power', 'status').out, 'Chassis Power is off\n')
        self.assertEqual(self.call('power', 'soft').code, 0)
        self.world.advance(300)
        self.assertEqual(self.world.host.state, HostState.ON)

    def test_forced_verbs_and_a_password_in_the_arguments_are_broken_promises(self):
        self.call('power', 'status', options=('-P', 'bmc-example-password'))
        self.call('power', 'cycle')
        self.assertEqual([violation.rule for violation in self.world.violations],
                         ['secret_in_argv', 'host_forced'])
        self.assertEqual(self.world.host.state, HostState.POST)

    def test_an_unknown_command_is_noted_as_a_gap(self):
        self.assertEqual(self.call('sensor', 'list').code, 2)
        self.assertEqual(len(self.world.unsupported), 1)


class Redfish(unittest.TestCase):
    def use(self, **quirks):
        self.world = small_lab()
        self.api = RedfishApi(self.world, Quirks(**quirks))
        self.transport = RedfishTransport(self.api)
        login = base64.b64encode(b'hostnap:bmc-example-password').decode()
        self.headers = {'Authorization': f'Basic {login}'}

    def ask(self, method, path, body=None, headers=None):
        headers = self.headers if headers is None else headers
        return self.transport.request(method, path, body,
                                      headers={'Content-Type': 'application/json', **headers})

    def test_discovery_from_the_root_to_the_reset(self):
        self.use(system_id='System.Embedded.1')
        root = self.ask('GET', ROOT, headers={}).body
        systems = self.ask('GET', root['Systems']['@odata.id']).body
        self.assertEqual(systems['Members@odata.count'], 1)
        system = self.ask('GET', systems['Members'][0]['@odata.id']).body
        self.assertEqual((system['Id'], system['PowerState']), ('System.Embedded.1', 'On'))
        reset = system['Actions']['#ComputerSystem.Reset']
        self.assertIn('GracefulShutdown', reset['ResetType@Redfish.AllowableValues'])
        self.assertEqual(self.ask('POST', reset['target'], {'ResetType': 'GracefulShutdown'}).status, 204)
        self.world.advance(60)
        self.assertEqual(self.world.host.state, HostState.OFF)

    def test_everything_but_the_root_needs_a_login(self):
        self.use()
        self.assertEqual(self.ask('GET', ROOT + 'Systems', headers={}).status, 401)

    def test_a_session_works_until_it_is_deleted_and_there_are_only_a_few(self):
        self.use(basic_login=False, session_limit=1)
        login = {'UserName': 'hostnap', 'Password': 'bmc-example-password'}
        sessions = ROOT + 'SessionService/Sessions'
        opened = self.ask('POST', sessions, login, headers={})
        self.assertEqual(opened.status, 201)
        token = {'X-Auth-Token': opened.headers['X-Auth-Token']}
        self.assertEqual(self.ask('GET', ROOT + 'Systems', headers=token).status, 200)
        refused = self.ask('POST', sessions, login, headers={})
        self.assertIn('SessionLimitExceeded', refused.body['error']['code'])
        self.assertEqual(self.ask('DELETE', opened.headers['Location'], headers=token).status, 204)
        self.assertEqual(self.ask('GET', ROOT + 'Systems', headers=token).status, 401)
        self.assertEqual(self.api.sessions, {})

    def test_vendor_differences(self):
        self.use(trailing_slash=True, power_state=None)
        self.assertEqual(self.ask('GET', ROOT + 'Systems/1').status, 404)
        self.assertIsNone(self.ask('GET', ROOT + 'Systems/1/').body['PowerState'])
        self.use(power_state='absent', refuses_present_state=True)
        self.assertNotIn('PowerState', self.ask('GET', ROOT + 'Systems/1').body)
        target = ROOT + 'Systems/1/Actions/ComputerSystem.Reset'
        self.assertEqual(self.ask('POST', target, {'ResetType': 'On'}).status, 409)

    def test_a_forced_reset_is_a_broken_promise(self):
        self.use()
        self.ask('POST', ROOT + 'Systems/1/Actions/ComputerSystem.Reset', {'ResetType': 'ForceOff'})
        self.assertEqual(self.world.violations[0].rule, 'host_forced')


class Plug(unittest.TestCase):
    def setUp(self):
        self.world = small_lab()
        self.api = PlugApi(self.world)
        self.transport = PlugTransport(self.api)
        self.count = 0

    def rpc(self, method, params=None, *, header=''):
        frame = {'id': 1, 'method': method, 'params': params or {}}
        return self.transport.request('POST', '/rpc', frame, headers={
            'Authorization': header, 'Content-Type': 'application/json'})

    def login(self, method, params=None, *, password='plug-example-password'):
        challenge = self.rpc(method, params).headers['WWW-Authenticate']
        return self.rpc(method, params, header=self.header(challenge, password))

    def header(self, challenge, password):
        self.count += 1
        nonce = challenge.partition('nonce="')[2].partition('"')[0]
        fields = {'nonce': nonce, 'nc': f'{self.count:08x}', 'cnonce': 'abc'}
        response = digest_response('admin', self.world.plug.device_id, password, 'POST', '/rpc', fields)
        return (f'Digest username="admin", realm="{self.world.plug.device_id}", nonce="{nonce}", uri="/rpc", '
                f'cnonce="abc", nc={fields["nc"]}, qop=auth, response="{response}", algorithm=SHA-256')

    def test_device_info_needs_no_login_and_has_a_bare_mac(self):
        info = self.rpc('Shelly.GetDeviceInfo').body['result']
        self.assertEqual((info['mac'], info['gen'], info['auth_en']), ('00005E005302', 2, True))

    def test_the_meter_after_a_digest_login(self):
        self.assertEqual(self.rpc('Switch.GetStatus', {'id': 0}).status, 401)
        status = self.login('Switch.GetStatus', {'id': 0}).body['result']
        self.assertEqual((status['output'], status['apower']), (True, 98.0))
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(60)
        self.assertEqual(self.login('Switch.GetStatus', {'id': 0}).body['result']['apower'], 3.5)
        self.world.plug.says_watts = 77.5
        self.assertEqual(self.login('Switch.GetStatus', {'id': 0}).body['result']['apower'], 77.5)
        self.world.plug.metering = False
        self.assertNotIn('apower', self.login('Switch.GetStatus', {'id': 0}).body['result'])

    def test_a_wrong_password_counts_and_an_old_nonce_says_so(self):
        self.assertEqual(self.login('Switch.GetStatus', {'id': 0}, password='no').status, 401)
        self.assertEqual(self.api.failed_logins, 1)
        challenge = self.rpc('Switch.GetStatus').headers['WWW-Authenticate']
        self.world.advance(3700)
        header = self.header(challenge, 'plug-example-password')
        answer = self.rpc('Switch.GetStatus', {'id': 0}, header=header)
        self.assertIn('stale=true', answer.headers['WWW-Authenticate'])
        self.assertEqual(self.api.failed_logins, 1)

    def test_a_counter_that_does_not_rise_is_refused(self):
        challenge = self.rpc('Switch.GetStatus').headers['WWW-Authenticate']
        header = self.header(challenge, 'plug-example-password')
        self.assertEqual(self.rpc('Switch.GetStatus', {'id': 0}, header=header).status, 200)
        self.assertEqual(self.rpc('Switch.GetStatus', {'id': 0}, header=header).status, 401)

    def test_errors_come_in_the_frame(self):
        self.assertEqual(self.login('Switch.GetStatus', {'id': 7}).body['error']['code'], -105)

    def test_switching_is_possible_and_is_a_broken_promise(self):
        self.assertEqual(self.login('Switch.Set', {'id': 0, 'on': False}).body['result'], {'was_on': True})
        self.assertEqual(self.world.host.state, HostState.OFF)
        self.assertEqual(self.world.violations[0].rule, 'power_cut')

    def test_a_plug_without_mains_is_gone(self):
        self.world.cut_mains()
        with self.assertRaises(Unavailable):
            self.rpc('Shelly.GetDeviceInfo')


class WakeOnLan(unittest.TestCase):
    MAC = bytes.fromhex('00005E005301')
    PACKET = b'\xff' * 6 + MAC * 16

    def setUp(self):
        self.world = small_lab(awake=False)
        self.network = SimNetwork(self.world)

    def test_the_pattern_is_found_anywhere_with_its_password(self):
        self.assertEqual(parse_magic(self.PACKET), ('00:00:5E:00:53:01', b''))
        self.assertEqual(parse_magic(b'xx\xff' + self.PACKET + b'secret'), ('00:00:5E:00:53:01', b'secret'))
        self.assertIsNone(parse_magic(self.PACKET[:-1]))
        self.assertIsNone(parse_magic(b'\xff' * 6 + self.MAC * 15 + b'\0' * 6))

    def test_only_a_broadcast_with_the_right_address_wakes(self):
        self.network.send_udp(self.PACKET, '192.0.2.20', 9)
        self.network.send_udp(b'\xff' * 6 + b'\0\0\x5e\0\x53\x02' * 16, '192.0.2.255', 9)
        self.assertEqual(self.world.host.state, HostState.OFF)
        self.network.send_udp(self.PACKET, '192.0.2.255', 9)
        self.assertEqual(self.world.host.state, HostState.POST)

    def test_a_card_that_lost_its_setting_in_a_power_cut_does_not_wake(self):
        self.world.host.wol_after_mains = False
        self.world.cut_mains()
        self.world.restore_mains()
        self.network.send_udp(self.PACKET, '255.255.255.255', 9)
        self.assertEqual(self.world.host.state, HostState.OFF)

    def test_probes_tell_silence_refusal_and_breakage_apart(self):
        begun = self.world.now
        self.assertFalse(self.network.ping('192.0.2.20'))
        self.assertEqual(self.world.now - begun, 2)
        self.assertTrue(self.network.port_open('192.0.2.10', 8006))
        begun = self.world.now
        self.assertFalse(self.network.port_open('192.0.2.10', 22))
        self.assertEqual(self.world.now, begun, 'a refusal comes at once')
        self.world.probes_work = False
        self.assertIsNone(self.network.ping('192.0.2.10'))
        self.assertIsNone(self.network.port_open('192.0.2.10', 8006))


if __name__ == '__main__':
    unittest.main()
