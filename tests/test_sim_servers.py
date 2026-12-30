"""The simulator behind real sockets on loopback, driven by hand so that nothing sleeps."""
import hashlib
import http.client
import json
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.servers import SimulatedLab, main
from hostnap.sim.tools import install_tools
from hostnap.sim.world import PERSON

MAC = bytes.fromhex('00005E005301')


class Case(unittest.TestCase):
    build = staticmethod(small_lab)
    prefix = '127.0.51'

    def setUp(self):
        self.world = self.build()
        self.lab = SimulatedLab(self.world, prefix=self.prefix, port_shift=20000, manual=True)
        self.lab.start()
        self.addCleanup(self.lab.stop)
        self.endpoints = self.control('GET', '/endpoints')
        self.token = 'PVEAPIToken={id}={secret}'.format(**self.endpoints['token'])

    def control(self, method, path, body=None):
        request = urllib.request.Request(f'http://{self.lab.control_address}{path}', method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)

    def advance(self, seconds):
        return self.control('POST', '/advance', {'seconds': seconds})

    def https(self, name):
        address, _, port = self.endpoints['listeners'][name].partition(':')
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        connection = http.client.HTTPSConnection(address, int(port), timeout=5, context=context)
        self.addCleanup(connection.close)
        return connection

    def pve(self, method, path, body=None, *, connection=None, kind='application/x-www-form-urlencoded'):
        connection = connection or self.https('pve')
        headers = {'Authorization': self.token} | ({'Content-Type': kind} if body else {})
        connection.request(method, '/api2/json' + path, body, headers)
        response = connection.getresponse()
        return response, response.read()


class Cluster(Case):
    def test_the_api_over_tls_with_the_printed_fingerprint(self):
        connection = self.https('pve')
        connection.connect()
        digest = hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest().upper()
        self.assertEqual(digest, self.endpoints['fingerprint'].replace(':', ''))
        self.assertEqual(self.lab.requests[-1].service, 'control', 'a handshake alone is no request')
        response, body = self.pve('GET', '/nodes/titan/qemu/4001/status/current', connection=connection)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body)['data']['name'], 'media')
        self.assertIn('Authorization', self.lab.requests[-1].headers)

    def test_form_and_json_bodies(self):
        response, _ = self.pve('POST', '/nodes/titan/qemu/4001/status/shutdown', 'timeout=180&forceStop=0')
        self.assertEqual(response.status, 200)
        response, _ = self.pve('POST', '/nodes/titan/lxc/4101/status/shutdown', '{"forceStop": true}',
                               kind='application/json')
        self.assertEqual(response.status, 400)

    def test_a_595_has_no_body_and_ends_the_connection(self):
        self.control('POST', '/do', {'verb': 'cut_mains'})
        response, body = self.pve('GET', '/nodes/titan/status')
        self.assertEqual((response.status, response.reason, body), (595, 'No route to host', b''))
        self.assertIsNone(response.getheader('Content-Length'))
        self.assertEqual(response.getheader('Connection'), 'close')

    def test_an_injected_fault_ends_the_connection_after_the_effect(self):
        self.control('POST', '/do', {'verb': 'add_fault', 'match': 'pve POST *', 'effect': 'lose_reply'})
        with self.assertRaises(http.client.RemoteDisconnected):
            self.pve('POST', '/nodes/titan/qemu/4001/status/shutdown')
        self.advance(20)
        self.assertEqual(self.control('GET', '/state')['guests']['4001']['status'], 'stopped')

    def test_the_host_has_the_whole_api_as_well_with_the_same_token(self):
        for name, local in (('pve', 'atlas'), ('host', 'titan')):
            response, body = self.pve('GET', '/cluster/status', connection=self.https(name))
            self.assertEqual(response.status, 200)
            self.assertEqual([row['name'] for row in json.loads(body)['data'] if row.get('local')], [local])
        self.control('POST', '/do', {'verb': 'add_fault', 'match': 'pve GET /version', 'effect': 'status',
                                     'status': 500})
        self.assertEqual(self.pve('GET', '/version', connection=self.https('host'))[0].status, 500)
        self.control('POST', '/do', {'verb': 'shut_down'})
        self.advance(60)
        with self.assertRaises(ConnectionRefusedError):
            self.pve('GET', '/version', connection=self.https('host'))

    def test_the_record_of_requests_leaves_out_those_of_the_test(self):
        self.pve('GET', '/version')
        self.pve('POST', '/nodes/titan/qemu/4001/status/shutdown')
        record = [(one['service'], one['method'], one['path']) for one in self.control('GET', '/requests')]
        self.assertEqual(record, [('pve', 'GET', '/api2/json/version'),
                                  ('pve', 'POST', '/api2/json/nodes/titan/qemu/4001/status/shutdown')])

    def test_a_token_that_is_taken_back_and_a_certificate_that_is_replaced(self):
        self.control('POST', '/set', {'object': 'token', 'values': {'secret': 'another'}})
        self.assertEqual(self.lab.simulation.pve.tokens[0].secret, 'another')
        with tempfile.TemporaryDirectory() as folder:
            other = Path(folder) / 'other.pem'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=other',
                            '-keyout', str(other), '-out', f'{other}.crt'], check=True, capture_output=True)
            other.write_text(other.read_text() + Path(f'{other}.crt').read_text())
            self.control('POST', '/do', {'verb': 'show_certificate', 'server': 'pve', 'file': str(other)})
        shown = {}
        for name in ('pve', 'host'):
            connection = self.https(name)
            connection.connect()
            shown[name] = hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest().upper()
        usual = self.endpoints['fingerprint'].replace(':', '')
        self.assertEqual({name: mark == usual for name, mark in shown.items()}, {'pve': False, 'host': True})

    def test_a_guest_service_listens_only_while_its_guest_runs(self):
        address, _, port = self.endpoints['listeners']['guest 4001'].partition(':')
        with socket.create_connection((address, int(port)), timeout=5) as connection:
            connection.sendall(b'hello')
            self.assertEqual(connection.recv(100), b'hello')
        with urllib.request.urlopen(f'http://{address}:{port}/', timeout=5) as page:
            self.assertEqual(page.read(), b'media answers\n')
        self.control('POST', '/do', {'verb': 'stop_guest', 'vmid': 4001})
        self.advance(20)
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection((address, int(port)), timeout=5)

    def test_magic_packets_and_the_presence_ping_arrive_over_udp(self):
        bmc = (self.endpoints['bmc']['address'], 20623)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(5)
            udp.sendto(bytes.fromhex('0600ff06000011be80000000'), bmc)
            pong = udp.recv(100)
            self.assertEqual((len(pong), pong[:9].hex(), pong[20] & 0x80), (28, '0600ff06000011be40', 0x80))
            self.control('POST', '/do', {'verb': 'shut_down'})
            self.advance(60)
            self.assertEqual(self.control('GET', '/state')['host'], 'off')
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            udp.sendto(b'\xff' * 6 + MAC * 16, ('127.255.255.255', self.endpoints['wol']['port']))
        give_up = time.monotonic() + 5
        while self.control('GET', '/state')['host'] == 'off' and time.monotonic() < give_up:
            pass
        self.assertEqual(self.control('GET', '/state')['host'], 'post')

    def test_the_other_devices(self):
        plug = self.endpoints['listeners']['plug']
        with urllib.request.urlopen(f'http://{plug}/rpc/Shelly.GetDeviceInfo', timeout=5) as answer:
            self.assertEqual(json.load(answer)['mac'], self.endpoints['plug']['mac'])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f'http://{plug}/rpc/Switch.GetStatus?id=0', timeout=5)
        self.assertIn('algorithm=SHA-256', caught.exception.headers['WWW-Authenticate'])
        caught.exception.close()
        redfish = self.https('redfish')
        redfish.request('GET', '/redfish/v1/')
        self.assertEqual(json.load(redfish.getresponse())['Id'], 'RootService')

    def test_the_control_address_refuses_typing_mistakes(self):
        self.control('POST', '/set', {'object': 'guest:4001', 'values': {'ignores_shutdown': True}})
        self.assertTrue(self.world.guests[4001].ignores_shutdown)
        for path, body in (('/set', {'object': 'guest:4001', 'values': {'ignore_shutdown': True}}),
                           ('/set', {'object': 'guest:1', 'values': {}}), ('/do', {'verb': 'nothing'}),
                           ('/nothing', {})):
            with self.subTest(path, body=body), self.assertRaises(urllib.error.HTTPError) as caught:
                self.control('POST', path, body)
            self.assertEqual(caught.exception.code, 400)
            caught.exception.close()


    def test_numbers_without_an_end_are_refused_and_the_simulator_goes_on(self):
        begun = self.world.now
        for path, body in (
                ('/advance', {'seconds': float('inf')}), ('/advance', {'seconds': float('nan')}),
                ('/advance', {'seconds': 1e15}), ('/advance', {'seconds': -5}),
                ('/set', {'object': 'guest:4001', 'values': {'traffic': float('inf')}}),
                ('/do', {'verb': 'set_traffic', 'vmid': 4001, 'bytes_per_s': float('nan')})):
            with self.subTest(path, body=body), self.assertRaises(urllib.error.HTTPError) as caught:
                self.control('POST', path, body)
            self.assertEqual(caught.exception.code, 400)
            self.assertIn('number', json.load(caught.exception)['error'])
            caught.exception.close()
        self.assertEqual(self.control('GET', '/state')['now'], begun)

    def test_the_state_says_whether_a_run_really_worked(self):
        self.world.guests[4001].backup_fault = 'no_volume'
        self.world.start_backup((4001,), 'backup1', PERSON)
        self.assertIsNone(self.control('GET', '/state')['runs'][0]['ok'])
        self.advance(400)
        self.assertIs(self.control('GET', '/state')['runs'][0]['ok'], False)


class CommandLine(unittest.TestCase):
    def run_simulator(self, *words):
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
            try:
                code = main(['--port-shift', '20000', '--prefix', '127.0.56', '--control', '127.0.0.1:0',
                             *words])
            except SystemExit as end:
                code = end.code
        return code, err.getvalue()

    def test_values_that_make_no_sense_are_explained(self):
        for option, value, word in (
                ('--speed', 'nan', 'speed'), ('--speed', 'inf', 'speed'), ('--speed', '0', 'speed'),
                ('--control', '127.0.0.1:70000', '65535'), ('--control', 'nonsense', '--control'),
                ('--port-shift', '70000', '64512'), ('--port-shift', '-1', '64512'),
                ('--prefix', 'abc', '--prefix'), ('--prefix', '127.0.300', '--prefix'),
                ('--prefix', '192.0.2', 'loopback')):
            with self.subTest(option, value=value):
                code, err = self.run_simulator(option, value)
                self.assertEqual(code, 2, err)
                self.assertIn(word, err.splitlines()[-1])
                self.assertNotIn('root', err)

    def test_a_folder_that_cannot_be_written_and_an_address_in_use(self):
        code, err = self.run_simulator('--tools', '/proc/nothing')
        self.assertEqual(code, 1)
        self.assertIn('/proc/nothing', err)
        with socket.create_server(('127.0.0.1', 0)) as taken:
            code, err = self.run_simulator('--control', f'127.0.0.1:{taken.getsockname()[1]}')
        self.assertEqual(code, 1)
        self.assertIn('in use', err)
        self.assertNotIn('root', err)


class Tools(Case):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tools = Path(folder.name)
        install_tools(self.tools, self.lab.control_address)

    def run_tool(self, name, *words, env=None):
        return subprocess.run([str(self.tools / name), *words], env=env or {}, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=15)

    def test_an_ipmitool_that_needs_nothing_from_its_environment_but_the_password(self):
        bmc = self.endpoints['bmc']
        words = ('-I', 'lanplus', '-H', bmc['address'], '-U', bmc['user'], '-L', 'OPERATOR', '-E', 'chassis',
                 'power', 'status')
        result = self.run_tool('ipmitool', *words, env={'IPMITOOL_PASSWORD': bmc['password']})
        self.assertEqual((result.returncode, result.stdout), (0, 'Chassis Power is on\n'), result.stderr)
        self.assertEqual(self.run_tool('ipmitool', *words).returncode, 1)
        self.assertEqual(self.world.violations, [])

    def test_ssh_and_ping(self):
        result = self.run_tool('ssh', f'hostnap@{self.prefix}.51', '--', 'systemctl', 'is-system-running')
        self.assertEqual((result.returncode, result.stdout), (0, 'running\n'), result.stderr)
        self.assertEqual(self.run_tool('ping', '-c', '1', '-W', '1', f'{self.prefix}.20').returncode, 0)
        self.assertEqual(self.run_tool('ping', '-c', '1', '-W', '1', f'{self.prefix}.99').returncode, 1)


class Standalone(Case):
    build = staticmethod(standalone_lab)
    prefix = '127.0.52'

    def test_a_sleeping_host_refuses_and_an_old_connection_is_not_answered(self):
        connection = self.https('pve')
        response, _ = self.pve('GET', '/version', connection=connection)
        self.assertEqual(response.status, 200)
        self.control('POST', '/do', {'verb': 'shut_down'})
        self.advance(60)
        with self.assertRaises(ConnectionRefusedError):
            self.pve('GET', '/version')
        with self.assertRaises(http.client.RemoteDisconnected):
            self.pve('GET', '/version', connection=connection)
        self.control('POST', '/do', {'verb': 'power_on'})
        self.advance(100)
        response, _ = self.pve('GET', '/version')
        self.assertEqual(response.status, 200)


class Places(unittest.TestCase):
    """Addresses that come and go, for networks in which a machine that is off must not answer."""

    def setUp(self):
        self.moves = []
        self.world = small_lab()
        self.lab = SimulatedLab(self.world, prefix='127.0.57', port_shift=20000, manual=True,
                                place=self.place)
        self.lab.start()
        self.addCleanup(self.lab.stop)

    def place(self, address, here):
        """At this moment nothing may listen there."""
        with socket.create_server((address, 8006 if address.endswith(('.10', '.20')) else 8096)):
            self.moves.append((address.rpartition('.')[2], here))

    def test_an_address_is_there_exactly_as_long_as_its_machine(self):
        self.assertEqual(sorted(self.moves), [(end, True) for end in ('10', '20', '21', '22', '41', '51')])
        self.moves.clear()
        with self.lab._lock:
            self.world.request_shutdown(PERSON.actor, 'button')
            self.world.advance(60)
            self.lab._follow_the_machines()
        self.assertEqual(sorted(self.moves), [('20', False), ('41', False), ('51', False)])
        self.moves.clear()
        with self.lab._lock:
            self.world.cut_mains()
            self.lab._follow_the_machines()
        self.assertEqual(sorted(self.moves), [('21', False), ('22', False)])


class RealTime(unittest.TestCase):
    def test_the_world_follows_the_real_clock_and_speed_shortens_the_boot(self):
        world = small_lab(start=time.time(), speed=500, awake=False)
        lab = SimulatedLab(world, prefix='127.0.53', port_shift=20000)
        lab.start()
        self.addCleanup(lab.stop)
        body = json.dumps({'verb': 'power_on'}).encode()
        control = f'http://{lab.control_address}'
        request = urllib.request.Request(control + '/do', body, {'Content-Type': 'application/json'})
        urllib.request.urlopen(request, timeout=5).close()
        give_up = time.monotonic() + 10
        state = {'ready': False}
        while not state['ready'] and time.monotonic() < give_up:
            with urllib.request.urlopen(control + '/state', timeout=5) as response:
                state = json.load(response)
        self.assertTrue(state['ready'])
        self.assertLess(abs(state['now'] - time.time()), 1)

    def test_a_world_from_another_time_is_refused(self):
        lab = SimulatedLab(small_lab(), prefix='127.0.54', port_shift=20000)
        self.addCleanup(lab.stop)
        with self.assertRaisesRegex(ValueError, 'has to start now'):
            lab.start()

    def test_it_can_be_stopped_after_a_start_that_failed_and_leaves_nothing_open(self):
        lab = SimulatedLab(small_lab(), prefix='127.0.58', port_shift=20000, manual=True)
        with socket.create_server(('127.0.58.20', 8006)), self.assertRaises(OSError):
            lab.start()
        stopped = threading.Thread(target=lab.stop, daemon=True)
        stopped.start()
        stopped.join(10)
        self.assertFalse(stopped.is_alive(), 'stop() waits for ever')
        with socket.create_server(('127.0.58.10', 8006)):       # the server that had been opened
            pass


if __name__ == '__main__':
    unittest.main()
