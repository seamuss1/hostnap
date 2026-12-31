"""The checks behind "hostnap check", against the simulated lab. One healthy lab passes everything;
each test breaks one thing and expects the finding that names it."""
import gzip
import io
import json
import os
import re
import tarfile
import tempfile
import unittest
from dataclasses import is_dataclass, replace
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

from hostnap import config as config_module
from hostnap import doctor
from hostnap.config import load
from hostnap.doctor import (
    Checkup,
    Controller,
    Dark,
    Dumps,
    Finding,
    GuestSheet,
    Level,
    Listener,
    check,
    check_file,
    grants,
    identity,
    look_at_controller,
    power_checkup,
    proxmox_commands,
    render,
    same_machine,
    support_bundle,
    write_support_bundle,
)
from hostnap.model import GuestState, Unavailable
from hostnap.ports import Finished
from hostnap.pve import LOOK_S, Endpoint, PveClient
from hostnap.sim.controller import simulate
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.pve import PveApi, PveTransport, Token
from hostnap.sim.redfish import RedfishTransport
from hostnap.sim.systemd import Program, Service
from hostnap.sim.world import Guest, Peer
from hostnap.wiring import BMC, PROXMOX, Ports

PASS, WARN, FAIL = Level.PASS, Level.WARN, Level.FAIL
HOST_CARD, NAS_CARD = '00:00:5e:00:53:01', '00:00:5e:00:53:51'
TITAN, ATLAS = '192.0.2.20', '192.0.2.10'

CONFIG = """
[controller]
time_zone = "Europe/Berlin"

[host]
name = "titan"
address = "192.0.2.20"

[host.proxmox]
endpoints = ["https://192.0.2.10:8006", "https://192.0.2.20:8006"]
token_file = "FOLDER/token"
fingerprints = ["ATLAS_MARK", "TITAN_MARK"]

[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "FOLDER/bmc"

[[host.guest]]
vmid = 4001
name = "media"

[[host.guest]]
vmid = 4002
role = "on_demand"

[[host.guest]]
vmid = 4101

[[backup.target]]
name = "nas"
guest = 4101
address = "192.0.2.51"
user = "jobs"
key_file = "FOLDER/key"
known_hosts_file = "FOLDER/known_hosts"

[[backup.window]]
name = "nightly"
at = "02:30"

[[backup.window.job]]
kind = "command"
name = "photos"
target = "nas"
command = ["/usr/local/bin/save-photos"]
max_runtime = "1h"

[[backup.window.job]]
kind = "unit"
name = "database"
target = "nas"
unit = "save-database.service"
max_runtime = "1h"

[[backup.window.job]]
kind = "vzdump"
name = "guests"
guests = [4001]
storage = "backup1"
max_runtime = "1h"

[[front]]
kind = "http"
name = "media"
listen = "192.0.2.5:8096"
target = "192.0.2.41:8096"
guest = 4001
allow = ["192.0.2.0/24"]

[notify]
command = ["/usr/local/bin/notify"]
"""

WAKE_ON_LAN = """
[host.power]
driver = "wol"
mac = "00:00:5E:00:53:01"
broadcast = "192.0.2.255"
presumed_off = true
"""


def link(*addresses, card='00:00:5E:00:53:05', kind='ether'):
    return {'ifname': 'eth0', 'link_type': kind, 'address': card,
            'addr_info': [{'local': address.partition('/')[0], 'prefixlen': int(address.partition('/')[2])}
                          for address in addresses]}


def iface(name, card, *, up=True):
    """One row of what "ip -j link show" says about one interface."""
    return {'ifname': name, 'address': card,
            'flags': ['BROADCAST', 'LOWER_UP', 'UP'] if up else ['BROADCAST', 'MULTICAST']}


class Lab:
    """The simulated lab with a controller around it: what its own programs print, and the few
    answers of Proxmox that the simulator does not know. Tests change the attributes."""

    def __init__(self, world=None, *, release='9.1', tokens=None):
        self.world = world or small_lab()
        self.simulation = simulate(self.world, release=release, tokens=tokens)
        self.token = self.simulation.pve.tokens[0]
        if tokens is None:      # exactly what setup tells the owner to give, so it has to be enough
            self.token.acl = {grant.path: dict.fromkeys(grant.privileges, 1)
                              for grant in grants('titan', Dumps((4001,), ('backup1',)))}
        self.links = [link('127.0.0.1/8', '::1/128', card='00:00:00:00:00:00', kind='loopback'),
                      link('192.0.2.5/24')]
        self.ifaces = []          # the rows that "ip -j link show" gives
        self.rules = ''           # the rules that "ip rule show" gives; empty means none
        self.neighbours = {TITAN: HOST_CARD.upper(), '192.0.2.51': NAS_CARD}
        self.gateways = ['192.0.2.1']
        self.files = {'/etc/resolv.conf': 'search example.net\nnameserver 192.0.2.1\n',
                      '/etc/hosts': '127.0.0.1 localhost\n192.0.2.10 atlas.example.net atlas  # small\n',
                      '/usr/local/bin/notify': '#!/bin/sh\n', '/usr/bin/ipmitool': '(a program)'}
        self.names = {'atlas.example.net': ATLAS, 'titan.example.net': TITAN}
        self.sockets = ['tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:*', 'udp UNCONN 0 0 127.0.0.53%lo:53 0.0.0.0:*']
        self.service = {'ActiveState': 'inactive', 'User': 'hostnap', 'AmbientCapabilities': ''}
        self.user, self.machine_name = 'hostnap', 'pi'
        self.missing_programs = set()
        self.settings = {4101: {'net0': f'name=eth0,bridge=vmbr0,hwaddr={NAS_CARD.upper()},ip=dhcp'},
                         4001: {'ostype': 'l26'}, 4002: {'ostype': 'win11'}}
        self.answers = {
            '/cluster/backup': [], '/cluster/replication': [],
            '/storage': [{'storage': 'backup1', 'type': 'nfs', 'server': '192.0.2.60', 'shared': 1}],
            '/nodes/titan/hardware/pci': [{'id': '0000:03:00.0', 'class': '0x030000'},
                                          {'id': '0000:03:00.1', 'class': '0x040300'},
                                          {'id': '0000:05:00.0', 'class': '0x010700'}]}
        self.changed = {}           # path -> a function that alters the simulator's answer
        self.asked = []
        programs = {'ip': self._ip, 'ss': lambda _: '\n'.join(self.sockets), 'cat': self._cat,
                    'uname': lambda _: self.machine_name, 'id': lambda _: self.user, 'getent': self._getent,
                    'systemctl': lambda _: ''.join(f'{key}={value}\n' for key, value in self.service.items()),
                    'test': lambda argv: '' if argv[2] in self.files else None,
                    'timedatectl': lambda _: 'Europe/Berlin\n'}
        for name, answer in programs.items():
            self.simulation.runner.programs[name] = self._program(name, answer)

    def _program(self, name, answer):
        def run(argv, stdin, env):
            if name in self.missing_programs:
                raise Unavailable(f'{name} could not be started.', sent=False)
            out = answer(argv)
            return Finished(0, out, '') if out is not None else Finished(1, '', 'no\n')
        return run

    def _ip(self, argv):
        if argv[2] == 'address':
            return json.dumps(self.links)
        if argv[2] == 'link':
            return json.dumps(self.ifaces)
        if argv[1] == 'rule':
            return self.rules
        if argv[2] == 'neigh':
            return json.dumps([{'dst': address, 'lladdr': card} for address, card in self.neighbours.items()]
                              + [{'dst': '192.0.2.77', 'state': ['FAILED']}])
        return json.dumps([{'dst': 'default', 'gateway': gateway} for gateway in self.gateways])

    def _cat(self, argv):
        return self.files.get(argv[1])

    def _getent(self, argv):
        return f'{self.names[argv[2]]}  STREAM {argv[2]}\n' if argv[2] in self.names else None

    def ports(self, secret=None):
        ports = self.simulation.ports()
        extra = {} if secret is None else {'secret': secret}
        return Ports(ports.clock, ports.runner, ports.network, self.connect, **extra)

    def connect(self, server):
        if server.role != PROXMOX:
            return RedfishTransport(self.simulation.redfish) if server.role == BMC \
                else self.simulation.ports().plug
        host = urlsplit(server.url).hostname
        member = {ATLAS: 'atlas', TITAN: 'titan'}.get(self.names.get(host, host))
        return Member(self, member, server.pins)

    def mark(self, member):
        return self.world.certificate_of(member)


class Member:
    """The API of one machine, with the additions of the lab. It checks pins as the real one does."""

    def __init__(self, lab, member, pins):
        self.lab, self.member, self.pins = lab, member, pins
        self.inner = PveTransport(PveApi(lab.world, member, tokens=lab.simulation.pve.tokens,
                                         release=lab.simulation.pve.release)) if member else None

    def request(self, method, path, params=None, *, headers=None, timeout_s=10.0):
        self.lab.asked.append((method, path))
        if self.inner is None:
            raise Unavailable('Nobody is there.', sent=False, code='unreachable')
        if self.pins and self.lab.mark(self.member).replace(':', '').lower() not in self.pins:
            raise Unavailable(f'{self.member} showed another certificate.', 'Compare it.', sent=False,
                              code='pin_mismatch')
        inner = path.removeprefix('/api2/json')
        if inner in self.lab.answers:
            answer = self.inner.request('GET', '/api2/json/version', headers=headers, timeout_s=timeout_s)
            return replace(answer, body={'data': self.lab.answers[inner]})
        answer = self.inner.request(method, path, params, headers=headers, timeout_s=timeout_s)
        guest = re.fullmatch(r'/nodes/titan/\w+/(\d+)/config', inner)
        if guest and answer.status == 200:
            added = self.lab.settings.get(int(guest[1]), {})
            answer = replace(answer, body={'data': answer.body['data'] | added})
        if inner in self.lab.changed:
            answer = replace(answer, body={'data': self.lab.changed[inner](answer.body['data'])})
        return answer


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.lab = Lab()
        self.world = self.lab.world

    def write(self, name, content, mode=0o600):
        path = self.folder / name
        path.write_text(content, 'utf-8')
        path.chmod(mode)
        return path

    def config(self, text=CONFIG, **changes):
        """The configuration of the lab, with parts of its text replaced."""
        for old, new in {**changes.pop('swap', {}), 'FOLDER': str(self.folder),
                         'ATLAS_MARK': self.lab.mark('atlas'), 'TITAN_MARK': self.lab.mark('titan')}.items():
            self.assertIn(old, text)
            text = text.replace(old, new)
        token = self.lab.token
        self.write('token', f'{token.user}!{token.tokenid}={token.secret}\n')
        self.write('bmc', self.world.bmc.password + '\n')
        self.write('key', 'key')
        self.write('known_hosts', 'hosts', 0o644)
        return load(self.write('hostnap.toml', text, 0o644))

    def power_table(self, table):
        """The configuration with another [host.power]."""
        begin, end = CONFIG.index('[host.power]'), CONFIG.index('[[host.guest]]')
        return CONFIG[:begin] + table.strip() + '\n\n' + CONFIG[end:]

    def check(self, text=CONFIG, *, proven=('bmc',), **changes):
        return check(self.config(text, **changes), self.lab.ports(), proven=proven)

    def found(self, checkup, key):
        """The finding with this key; the keys that are there if it is missing."""
        return next((one for one in checkup.findings if one.key == key),
                    [f'{one.level} {one.key}: {one.text}' for one in checkup.findings])

    def expect(self, checkup, key, level, *words):
        finding = self.found(checkup, key)
        self.assertIsInstance(finding, Finding, finding)
        self.assertEqual(finding.level, level, finding.text)
        for word in words:
            self.assertIn(word, f'{finding.text} {finding.remedy}')
        if level is not PASS:
            self.assertTrue(finding.remedy, f'{key} says no remedy')
        return finding


class Healthy(Case):
    def test_a_healthy_lab_passes_everything(self):
        checkup = self.check()
        self.assertEqual([one for one in checkup.findings if one.level is not PASS], [])
        self.assertEqual((checkup.level, checkup.complete, checkup.host), (PASS, True, 'titan'))
        self.assertGreater(len(checkup.findings), 20)

    def test_a_host_without_a_cluster_passes_as_well(self):
        self.lab = Lab(standalone_lab())
        self.world = self.lab.world
        checkup = self.check(swap={'"https://192.0.2.10:8006", ': ''})
        self.assertEqual([one for one in checkup.findings if one.level is not PASS], [])
        self.expect(checkup, 'quorum', PASS, 'stands alone')

    def test_looking_changes_nothing(self):
        before = len(self.world.ledger)
        self.check()
        self.assertEqual({method for method, _ in self.lab.asked}, {'GET'})
        self.assertEqual(len(self.world.ledger), before)
        started = self.lab.simulation.runner.started
        self.assertEqual({run.argv[-1] for run in started if run.argv[0].endswith('ipmitool')}, {'status'})
        self.assertEqual(self.world.violations, [])

    def test_the_results_are_plain_data_and_readable_text(self):
        self.world.guests[4001].ha = True
        checkup = self.check()
        data = json.loads(json.dumps(checkup.as_dict()))
        self.assertEqual((data['level'], data['complete']), ('fail', True))
        text = render(checkup)
        self.assertIn('  FAIL  High availability manages guests on titan: media (4001).', text)
        self.assertIn('        What to do: Remove them', text)
        self.assertIn('What goes dark while titan sleeps', text)
        self.assertTrue(text.endswith('no warnings, 1 problem.\n'), text[-80:])

    def test_no_secret_is_repeated(self):
        self.world.bmc.password = 'another-password'
        checkup = self.check()
        self.write('bmc', 'wrong-bmc-secret\n')
        text = render(checkup) + render(check(load(self.folder / 'hostnap.toml'), self.lab.ports()))
        for secret in (self.lab.token.secret, 'another-password', 'wrong-bmc-secret'):
            self.assertNotIn(secret, text)


class ConfigurationAndController(Case):
    def test_every_mistake_in_the_file_is_a_finding(self):
        self.config()
        path = self.write('bad.toml', '[host]\nname = "titan"\naddress = "not an address"\n')
        checkup = check_file(str(path), self.lab.ports())
        self.expect(checkup, 'config:host.address', FAIL, 'neither an IP address nor a host name')
        self.expect(checkup, 'config:host.power', FAIL, 'is missing')
        self.assertFalse(checkup.complete)
        self.assertIn('Everything else can only be checked with a usable configuration.', render(checkup))
        self.assertNotIn('did not answer', render(checkup))

    def test_a_missing_file_and_a_good_one(self):
        self.expect(check_file(str(self.folder / 'none'), self.lab.ports()), 'config', FAIL, 'hostnap setup')
        self.config()
        good = check_file(str(self.folder / 'hostnap.toml'), self.lab.ports(), proven=['bmc'])
        self.assertEqual(good.level, PASS)

    def test_a_password_that_others_can_read(self):
        config = self.config()
        os.chmod(self.folder / 'bmc', 0o644)
        checkup = check(config, self.lab.ports())
        self.expect(checkup, 'file:host.power.password_file', FAIL, 'can be used by other users', 'chmod 600')

    def test_a_place_where_no_records_can_be_kept(self):
        self.write('records', 'a file where a folder belongs')
        checkup = self.check(swap={'[controller]': '[controller]\nstate_dir = "FOLDER/records"'})
        self.expect(checkup, 'file:controller.state_dir', FAIL, 'is not a folder', 'install -d -o hostnap')

    def test_advice_becomes_a_warning(self):
        checkup = self.check(swap={'[notify]\ncommand = ["/usr/local/bin/notify"]': ''})
        self.expect(checkup, 'config:notify', WARN, 'No way to send alerts', 'webhook_url_file')

    def test_an_address_for_alerts_that_hostnapd_would_refuse(self):
        webhook = {'command = ["/usr/local/bin/notify"]': 'webhook_url_file = "FOLDER/webhook"'}
        for address, level in (('http://alerts.example.net/x', FAIL), ('my phone', FAIL),
                               ('https://alerts.example.net/x', PASS)):
            self.write('webhook', address + '\n')
            checkup = self.check(swap=webhook)
            self.expect(checkup, 'alerts' if level is PASS else 'unusable:alerts', level)
            self.assertNotIn(address, render(checkup))

    def test_an_unreadable_token_costs_only_what_needs_it(self):
        config = self.config()
        (self.folder / 'token').unlink()
        checkup = check(config, self.lab.ports())
        self.expect(checkup, 'file:host.proxmox.token_file', FAIL, 'token')
        self.expect(checkup, 'power:bmc', PASS)
        self.expect(checkup, 'front:media', PASS)
        self.assertFalse(checkup.complete)

    def test_a_clock_that_is_not_synchronised(self):
        self.lab.simulation.clock.in_sync = False
        checkup = self.check()
        self.expect(checkup, 'clock', WARN, 'timedatectl')
        self.expect(checkup, 'time-zone', PASS, 'Europe/Berlin', '08:00')

    def test_another_user_than_the_service(self):
        self.lab.user = 'root'
        self.expect(self.check(), 'user', WARN, 'sudo -u hostnap hostnap check')


class SameMachine(Case):
    def test_hostnap_on_the_host_itself(self):
        self.lab.links = [link('192.0.2.20/24')]
        self.expect(self.check(), 'same-machine', FAIL, '192.0.2.20', 'never wake it', 'always on')

    def test_hostnap_in_a_guest_of_the_host(self):
        self.lab.links = [link('192.0.2.51/24', card=NAS_CARD)]
        self.expect(self.check(), 'same-machine', FAIL, 'nas (4101)')

    def test_hostnap_in_a_container_that_shows_only_its_kernel(self):
        ssh = ('[host.ssh]\nuser = "root"\nkey_file = "FOLDER/key"\n'
               'known_hosts_file = "FOLDER/known_hosts"\n\n[host.power]')
        self.expect(self.check(swap={'[host.power]': ssh}), 'same-machine', PASS)
        kernel = self.world.machines['titan'].boot_id.replace('-', '')
        self.lab.simulation.clock.boot_id = lambda: kernel
        self.expect(self.check(swap={'[host.power]': ssh}), 'same-machine', FAIL, 'shares the kernel')

    def test_one_coincidence_is_a_warning_and_two_are_proof(self):
        self.lab.machine_name = 'titan'
        self.expect(self.check(), 'same-machine', WARN, 'called titan')
        self.lab.simulation.clock._booted = self.world.host.booted_at
        self.expect(self.check(), 'same-machine', FAIL, 'started in the same moment')
        self.lab.machine_name = 'nas'
        self.expect(self.check(), 'same-machine', FAIL, 'has the name of nas (4101)')

    def test_what_cannot_be_told_is_not_called_fine(self):
        self.lab.missing_programs = {'ip'}
        self.expect(self.check(), 'same-machine', WARN, 'iproute2')

    def test_a_simulated_lab_on_loopback_is_not_the_same_machine(self):
        self.lab.links = [link('127.0.0.1/8', kind='loopback')]
        controller = look_at_controller(self.lab.simulation.runner)
        found = identity(controller, self.lab.simulation.clock, 'titan', '127.0.2.20', booted_at=0.0,
                         sheets=())
        self.assertIs(found.level, PASS)

    def test_what_proxmox_did_not_tell_is_not_called_fine(self):
        """hostnap runs inside of "nas" here. Only the settings of that guest show it."""
        def blind(token):
            token.acl['/vms/4001'] = {'VM.PowerMgmt': 1}
        for name, fault, word in (('settings', 'pve GET /nodes/titan/lxc/4101/config', 'nas (4101)'),
                                  ('list', 'pve GET /nodes/titan/lxc', 'the guests of titan'),
                                  ('rights', None, 'the guests of titan')):
            with self.subTest(name):
                self.lab = Lab()
                self.world = self.lab.world
                self.lab.links, self.lab.neighbours = [link('192.0.2.51/24', card=NAS_CARD)], {}
                if fault:
                    self.world.faults.add(fault, 'status', times=None)
                else:
                    blind(self.lab.token)
                self.expect(self.check(), 'same-machine', WARN, 'not be checked fully', word, 'Check again')

    def test_somebody_who_waits_is_not_kept_waiting_by_slow_guests(self):
        """Each guest may be slow, but all of them share one limit. What was not read counts as unknown."""
        self.world.faults.add('pve GET /nodes/titan/*/config', 'slow', times=None, seconds=9)
        self.world.faults.add('pve GET /nodes/titan/status', 'slow', times=None, seconds=9)
        began = self.world.now
        found = same_machine(self.config(CONFIG), self.lab.ports())
        self.assertLessEqual(self.world.now - began, LOOK_S + 1.0)
        self.assertIs(found.level, WARN)
        self.assertIn('the settings of', found.text)

    def test_an_address_that_cannot_be_looked_up(self):
        controller = look_at_controller(self.lab.simulation.runner)
        found = identity(controller, self.lab.simulation.clock, 'titan', '', booted_at=0.0, sheets=())
        self.assertIs(found.level, WARN)
        self.assertIn('the address of titan', found.text)

    def test_a_start_time_that_is_not_known(self):
        controller = look_at_controller(self.lab.simulation.runner)
        found = identity(controller, self.lab.simulation.clock, 'titan', TITAN, booted_at=None, sheets=())
        self.assertIs(found.level, WARN)
        self.assertIn('start time of titan', found.text)


class Names(Case):
    def named(self, member):
        """The check with this member written as a name."""
        address = {'titan': TITAN, 'atlas': ATLAS}[member]
        return self.check(swap={f'"https://{address}:8006"': f'"https://{member}.example.net:8006"'})

    def test_a_name_server_that_sleeps_with_the_host(self):
        self.lab.files['/etc/resolv.conf'] = 'nameserver 192.0.2.51\n'
        checkup = self.named('titan')
        self.expect(checkup, 'names', FAIL, 'titan.example.net', 'nas (4101)', 'sleeps with it', '/etc/hosts')
        self.assertIn(Dark('service', 'name server 192.0.2.51', 'is nas (4101)'), checkup.dark)
        self.lab.files['/etc/resolv.conf'] += 'nameserver 192.0.2.1\n'
        self.expect(self.named('titan'), 'names', WARN, 'takes long')

    def test_the_server_behind_the_local_resolver_counts(self):
        self.lab.files |= {'/etc/resolv.conf': 'nameserver 127.0.0.53\n',
                           '/run/systemd/resolve/resolv.conf': 'nameserver 192.0.2.51\n'}
        self.expect(self.named('titan'), 'names', FAIL, 'nas (4101)')

    def test_names_that_do_not_depend_on_the_host(self):
        self.expect(self.named('atlas'), 'names', PASS, 'needs no name server')     # /etc/hosts
        self.expect(self.named('titan'), 'names', PASS, '192.0.2.1')

    def test_every_place_that_is_asked_while_the_host_sleeps(self):
        self.lab.files['/etc/resolv.conf'] = 'nameserver 192.0.2.51\n'
        redfish = ('[host.power]\ndriver = "redfish"\nurl = "https://bmc.example.net"\nuser = "hostnap"\n'
                   'password_file = "FOLDER/bmc"\nsystem_trust = true')
        meter = ('[host.power.meter]\nurl = "http://plug.example.net"\nmac = "00:00:5E:00:53:02"\n\n'
                 '[[host.guest]]\nvmid = 4001')
        for name, text, swap in (
                ('bmc', CONFIG, {'address = "192.0.2.21"': 'address = "bmc.example.net"'}),
                ('bmc', self.power_table(redfish), {}),
                ('plug', CONFIG, {'[[host.guest]]\nvmid = 4001': meter}),
                ('media', CONFIG, {'target = "192.0.2.41:8096"': 'target = "media.example.net:8096"'}),
                ('titan', CONFIG, {'address = "192.0.2.20"': 'address = "titan.example.net"'})):
            with self.subTest(name):
                self.lab.names.setdefault(f'{name}.example.net', '192.0.2.21')
                self.expect(self.check(text, swap=swap), 'names', FAIL, f'{name}.example.net', 'nas (4101)')

    def test_an_unknown_name_and_an_unknown_server(self):
        del self.lab.names['titan.example.net'], self.lab.files['/etc/resolv.conf']
        checkup = self.named('titan')
        self.expect(checkup, 'name:titan.example.net', FAIL, 'cannot be looked up')
        self.expect(checkup, 'names', WARN, 'not known which name server')


class Proxmox(Case):
    def test_each_address_is_asked_for_itself(self):
        """The client would go on to the second address and nobody would notice the first."""
        checkup = self.check(swap={'https://192.0.2.10:8006': 'https://192.0.2.99:8006'})
        self.expect(checkup, 'endpoint:192.0.2.99:8006', FAIL, 'whether that machine is on')
        self.expect(checkup, 'endpoint:192.0.2.20:8006', PASS)

    def test_a_certificate_that_nobody_confirmed(self):
        config = self.config()
        proxmox = replace(config.host.proxmox, fingerprints=config.host.proxmox.fingerprints[:1])
        checkup = check(replace(config, host=replace(config.host, proxmox=proxmox)), self.lab.ports())
        self.expect(checkup, 'endpoint:192.0.2.20:8006', FAIL, 'another certificate')

    def test_a_sleeping_host_is_normal(self):
        self.world.request_shutdown('outsider', 'person')
        self.world.advance(300)
        self.assertFalse(self.world.chassis_on)
        checkup = self.check()
        self.assertIs(self.found(checkup, 'endpoint:192.0.2.20:8006').level, WARN)
        self.assertEqual([one.key for one in checkup.findings if one.level is FAIL], [])
        self.assertFalse(checkup.complete)
        self.assertIn('Run this again while it is on', render(checkup))
        self.expect(checkup, 'power:bmc', PASS, 'off')

    def test_only_the_host_itself_is_asked_in_a_cluster(self):
        checkup = self.check(swap={'"https://192.0.2.10:8006", ': ''})
        self.expect(checkup, 'always-on-member', WARN, 'stays on')

    def test_every_missing_right_is_named_with_the_commands_that_give_it(self):
        needed = {grant.path: grant for grant in grants('titan', Dumps((4001,), ('backup1',)))}
        for path, right in (('/', 'Sys.Audit'), ('/nodes/titan', 'Sys.PowerMgmt'), ('/vms', 'VM.PowerMgmt'),
                            ('/vms/4001', 'VM.Backup'), ('/vms', 'VM.Audit'),
                            ('/storage/backup1', 'Datastore.AllocateSpace')):
            with self.subTest(right=right, path=path):
                self.lab = Lab()
                self.world = self.lab.world
                del self.lab.token.acl[path][right]
                finding = self.expect(self.check(), f'right:{right}:{path}', FAIL, right, path)
                role = needed[path].role
                self.assertIn(f'pveum role add {role} --privs', finding.remedy)
                self.assertRegex(finding.remedy, rf"acl modify {path} --roles {role} --users hostnap@pve "
                                                 r"--tokens 'hostnap@pve!controller'")

    def test_the_right_to_back_up_is_asked_for_guest_by_guest(self):
        """Whoever has it for a guest can delete its backups. nas is in no job of Proxmox, so nobody needs it
        for nas, and the check does not ask for it on /vms."""
        self.assertNotIn('VM.Backup', self.lab.token.privileges('/vms/4101'))
        self.expect(self.check(), 'rights', PASS)
        more = {'guests = [4001]\nstorage': 'guests = [4001, 4101]\nstorage'}
        checkup = self.check(swap=more)
        self.expect(checkup, 'right:VM.Backup:/vms/4101', FAIL, 'back this guest up',
                    'pveum role add HostnapBackup --privs "VM.Audit VM.PowerMgmt VM.Backup"',
                    'pveum acl modify /vms/4101 --roles HostnapBackup')
        self.assertEqual([one.key for one in checkup.findings if one.key.startswith('right:')],
                         ['right:VM.Backup:/vms/4101'])
        self.lab.token.acl['/vms']['VM.Backup'] = 1         # more than it needs works as well
        self.expect(self.check(swap=more), 'rights', PASS)

    def test_storages_that_the_token_cannot_see_are_not_left_out_silently(self):
        del self.lab.token.acl['/']['Datastore.Audit']
        checkup = self.check()
        self.expect(checkup, 'right:Datastore.Audit:/', WARN, 'goes dark', '--roles HostnapRead')
        self.expect(checkup, 'storages', WARN, 'more of them may go dark')
        self.assertIsInstance(self.found(checkup, 'rights'), list)
        self.lab.token.acl['/']['Datastore.Audit'] = 1
        self.lab.token.acl['/storage/tank'] = {'Sys.Audit': 1}
        self.expect(self.check(), 'right:Datastore.Audit:/storage/tank', WARN,
                    'acl modify /storage/tank --roles HostnapRead')
        self.lab.token.acl['/storage'] = {'Sys.Audit': 1}       # replaces what "/" says
        self.expect(self.check(), 'right:Datastore.Audit:/storage', WARN)

    def test_a_hole_for_one_guest(self):
        for vmid, role in ((4001, 'HostnapBackup'), (4101, 'HostnapGuest')):
            self.lab.token.acl[f'/vms/{vmid}'] = {'VM.Audit': 1}
            self.expect(self.check(), f'right:VM.PowerMgmt:/vms/{vmid}', FAIL,
                        f'acl modify /vms/{vmid} --roles {role}')

    def test_a_certificate_that_is_about_to_be_replaced(self):
        def soon(rows):
            return [row | {'notafter': int(self.world.now) + 10 * 86400} for row in rows]
        self.lab.changed['/nodes/atlas/certificates/info'] = soon
        checkup = self.check()
        self.expect(checkup, 'certificate:atlas', WARN, 'will refuse the new one', 'ca_file')
        self.expect(checkup, 'certificate:titan', PASS)

    def test_how_early_the_certificate_is_named(self):
        for days, level in ((29, WARN), (31, PASS)):
            self.lab.changed['/nodes/atlas/certificates/info'] = lambda rows, days=days: [
                row | {'notafter': int(self.world.now) + days * 86400} for row in rows]
            self.assertIs(self.found(self.check(), 'certificate:atlas').level, level)

    def test_a_member_that_is_away_or_silent_costs_no_other_certificate(self):
        self.world.add_peer(Peer('vega', '192.0.2.11', 3, up=False))
        self.world.faults.add('pve GET /nodes/atlas/certificates/info', 'status', times=None)
        checkup = self.check()
        self.assertEqual([one.key for one in checkup.findings if 'certificate:' in one.key],
                         ['unread:certificate:atlas', 'certificate:titan'])

    def test_one_check_that_fails_hides_no_other(self):
        self.world.faults.add('pve GET /cluster/config/nodes', 'status', times=None)
        self.world.faults.add('pve GET /nodes/titan/storage', 'status', times=None)
        self.world.guests[4001].ha = True
        checkup = self.check()
        self.assertIs(self.found(checkup, 'unread:what-goes-dark').level, WARN)
        self.expect(checkup, 'quorum', WARN, 'not known')
        self.expect(checkup, 'high-availability', FAIL)
        self.expect(checkup, 'api', PASS)


    def test_a_failure_does_not_hide_what_the_same_check_found_before(self):
        self.lab.gateways = ['192.0.2.51']
        self.world.faults.add('pve GET /nodes/titan/storage', 'status', times=None)
        checkup = self.check()
        self.expect(checkup, 'dark:router 192.0.2.51', WARN, 'nas (4101)')
        self.assertIs(self.found(checkup, 'unread:what-goes-dark').level, WARN)

    def test_storages_whose_place_cannot_be_read(self):
        """Then nobody can say whether they go dark, and the check says so."""
        self.world.faults.add('pve GET /storage', 'status', times=None)
        del self.lab.answers['/storage']
        checkup = self.check()
        self.assertIs(self.found(checkup, 'unread:what-goes-dark').level, WARN)
        self.assertIn(('guest', 'nas (4101)'), {(one.kind, one.name) for one in checkup.dark})


class Rights(unittest.TestCase):
    """The commands for the owner, carried out the way Proxmox would."""

    def token(self, commands):
        roles, user, token = {}, {}, {}
        for command in commands:
            words = command.replace("'", '').split(maxsplit=4)
            match command.split()[1:3]:
                case ['role', 'add']:
                    roles[words[3]] = re.search(r'"(.*)"', command)[1].split()
                case ['acl', 'modify']:
                    role = roles[re.search(r'--roles (\S+)', command)[1]]
                    for option, held in (('--users hostnap@pve', user),
                                         ("--tokens 'hostnap@pve!controller'", token)):
                        if option in command:
                            held.setdefault(words[3], set()).update(role)
        self.assertEqual(user, token)
        return Token(acl={path: dict.fromkeys(rights, 1) for path, rights in token.items()})

    def lacking(self, token, release, dumps):
        simulation = simulate(small_lab(), tokens=[token], release=release)
        pve = PveClient('titan', [Endpoint('atlas', simulation.ports().pve)],
                        f'hostnap@pve!controller={token.secret}', simulation.clock)
        return pve.missing_privileges(backed_up=dumps.guests, storages=dumps.storages)

    def test_the_commands_give_exactly_what_is_needed(self):
        for release in ('8.4', '9.1'):
            for dumps in (Dumps(), Dumps((4001, 4101), ('backup1',))):
                with self.subTest(release=release, dumps=dumps):
                    self.assertEqual(self.lacking(self.token(proxmox_commands('titan', dumps)), release,
                                                  dumps), ())

    def test_no_right_is_given_that_nothing_needs(self):
        """Datastore.Audit is the one that only the report on storages needs."""
        dumps = Dumps((4001,), ('backup1',))
        for path in ('/', '/nodes/titan', '/vms', '/vms/4001', '/storage/backup1'):
            token = self.token(proxmox_commands('titan', dumps))
            for right in token.acl[path]:
                if right == 'Datastore.Audit' or (path, right) == ('/', 'VM.Audit'):
                    continue
                with self.subTest(path=path, right=right):
                    less = Token(acl={place: {name: 1 for name in held if (place, name) != (path, right)}
                                      for place, held in token.acl.items()})
                    self.assertTrue(self.lacking(less, '9.1', dumps))

    def test_backups_get_no_rights_unless_there_are_some(self):
        commands = '\n'.join(proxmox_commands('titan'))
        self.assertNotIn('Backup', commands)
        self.assertNotIn('AllocateSpace', commands)
        self.assertNotIn('root', commands)
        self.assertIn('--privsep 1', commands)


class PowerSources(Case):
    def test_a_missing_ipmitool_is_named_with_its_package(self):
        """It is only recommended by the package of hostnap, so it can be missing on a small system."""
        del self.lab.files['/usr/bin/ipmitool']
        for checkup in (self.check(), power_checkup(self.config(), self.lab.ports())):
            self.expect(checkup, 'program:/usr/bin/ipmitool', FAIL, 'Install the package ipmitool')
        self.assertEqual(checkup.findings[0].key, 'program:/usr/bin/ipmitool')      # the cause comes first

    def test_a_management_controller_that_refuses_the_password(self):
        config = self.config()
        self.write('bmc', 'not-the-password\n')
        checkup = check(config, self.lab.ports())
        self.expect(checkup, 'power:bmc', FAIL, 'session')
        self.assertEqual(power_checkup(config, self.lab.ports()).level, FAIL)

    def test_one_that_says_off_for_a_running_host(self):
        self.world.bmc.says = 'off'
        self.expect(self.check(), 'power:bmc', FAIL, 'although the host is running')

    def test_what_a_drill_has_proven(self):
        self.expect(self.check(), 'power-proof', PASS, 'management controller', 'believed')
        self.expect(self.check(proven=()), 'power-proof', WARN, 'hostnap drill')
        self.expect(self.check(self.power_table(WAKE_ON_LAN)), 'power-proof', WARN, '3m of silence')

    def test_a_plug_that_is_off_or_silent(self):
        meter = ('[host.power.meter]\nurl = "http://192.0.2.22"\nmac = "00:00:5E:00:53:02"\n'
                 'password_file = "FOLDER/plug"\n\n[[host.guest]]\nvmid = 4001')
        with_meter = {'[[host.guest]]\nvmid = 4001': meter}
        self.write('plug', self.world.plug.password + '\n')
        self.expect(self.check(swap=with_meter), 'power:meter', PASS, '98 W')
        self.world.plug.reachable = False
        self.expect(self.check(swap=with_meter), 'power:meter', WARN)       # the BMC still shows Off
        self.world.plug.reachable = True
        self.world.request_shutdown('outsider', 'person')
        self.world.advance(300)
        self.world.plug.output = False
        self.expect(self.check(swap=with_meter), 'power:meter', FAIL, 'cannot be woken')

    def test_a_ping_that_cannot_run_leaves_no_proof_of_off(self):
        self.world.probes_work = False
        self.expect(self.check(), 'power:network', FAIL, 'ping')

    def test_magic_packets_must_be_able_to_arrive(self):
        wake = self.power_table(WAKE_ON_LAN)
        self.expect(self.check(wake), 'wake', PASS)
        self.expect(self.check(wake, swap={'broadcast = "192.0.2.255"': 'broadcast = "198.51.100.255"'}),
                    'wake', FAIL, 'broadcast = "192.0.2.255"')
        everywhere = {'broadcast = "192.0.2.255"': 'broadcast = "255.255.255.255"'}
        self.expect(self.check(wake, swap=everywhere), 'wake', PASS)
        self.lab.links.append(link('198.51.100.5/24'))
        self.expect(self.check(wake, swap=everywhere), 'wake', WARN, 'several networks')
        self.lab.links = [link('198.51.100.5/24')]
        self.expect(self.check(wake), 'wake', FAIL, 'do not pass a router')
        self.lab.missing_programs = {'ip'}
        self.expect(self.check(wake), 'wake', WARN)

    def test_a_simulated_host_on_loopback_can_be_woken(self):
        self.lab.links = [link('127.0.0.1/8', kind='loopback')]
        wake = self.power_table(WAKE_ON_LAN.replace('192.0.2.255', '127.0.2.255'))
        checkup = self.check(wake, swap={'address = "192.0.2.20"': 'address = "127.0.2.20"'})
        self.expect(checkup, 'wake', PASS)

    def test_a_packet_for_another_card(self):
        self.lab.neighbours[TITAN] = '00:00:5E:00:53:99'
        self.expect(self.check(self.power_table(WAKE_ON_LAN)), 'wake-card', WARN, '00:00:5e:00:53:99')

    def test_a_program_that_is_missing(self):
        command = '[host.power]\ndriver = "command"\nturn_on = ["/opt/on"]\npresumed_off = true'
        self.expect(self.check(self.power_table(command)), 'program:/opt/on', FAIL, 'missing')
        self.lab.files['/opt/on'] = ''
        self.expect(self.check(self.power_table(command)), 'program:/opt/on', PASS)

    def test_a_management_controller_at_the_address_of_the_host(self):
        checkup = self.check(swap={'address = "192.0.2.21"': 'address = "192.0.2.20"'})
        self.expect(checkup, 'wake', FAIL, 'does not answer while titan is off')
        redfish = ('[host.power]\ndriver = "redfish"\nurl = "https://192.0.2.20"\nuser = "hostnap"\n'
                   'password_file = "FOLDER/bmc"\nsystem_trust = true')
        self.expect(self.check(self.power_table(redfish)), 'wake', FAIL, 'does not answer while titan is off')


class ClusterAndGuests(Case):
    def test_votes_without_the_host(self):
        self.world.qdevice_votes = 0
        self.expect(self.check(), 'quorum', FAIL, 'loses its quorum', 'pvecm qdevice setup', 'Never lower')

    def test_a_third_member_that_is_away(self):
        self.world.qdevice_votes = 0
        self.world.add_peer(Peer('vega', '192.0.2.11', 3))
        self.expect(self.check(), 'quorum', PASS, 'no quorum device')
        self.world.peers[-1].up = False
        self.expect(self.check(), 'quorum', FAIL, 'vega is off as well')

    def test_high_availability(self):
        self.world.guests[4101].ha = True
        self.expect(self.check(), 'high-availability', FAIL, 'nas (4101)')

    def test_guests_that_the_configuration_does_not_know(self):
        self.world.add_guest(Guest(4003, 'wiki'), running=True)
        self.world.add_guest(Guest(4004, 'old', onboot=False))
        checkup = self.check(swap={'vmid = 4002': 'vmid = 4999'})
        self.expect(checkup, 'guest-missing:4999', FAIL, 'not on titan')
        self.expect(checkup, 'guest-unlisted:4003', WARN, 'wiki (4003)', 'stays awake')
        self.assertIsInstance(self.found(checkup, 'guest-unlisted:4004'), list)     # off, and stays off

    def test_guests_that_cannot_be_asked_to_stop(self):
        self.world.guests[4001].agent = self.world.guests[4002].agent = False
        self.expect(self.check(), 'shutdown', PASS)
        self.lab.settings[4001] = {'ostype': 'l26', 'acpi': 0}
        self.lab.settings[4002] = {}
        checkup = self.check()
        self.expect(checkup, 'shutdown:4001', FAIL, 'neither the guest agent nor ACPI')
        self.expect(checkup, 'shutdown:4002', WARN, 'Nothing shows')
        self.world.guests[4001].agent = True
        self.assertIsInstance(self.found(self.check(), 'shutdown:4001'), list)

    def test_a_guest_whose_settings_cannot_be_read(self):
        self.world.guests[4001].agent = False
        self.world.faults.add('pve GET /nodes/titan/qemu/4001/config', 'status', times=None)
        checkup = self.check()
        self.expect(checkup, 'guest-unread:4001', WARN, 'media (4001)', 'not checked')
        for key in ('shutdown', 'shutdown:4001', 'guests'):     # neither praise nor a wrong suspicion
            self.assertIsInstance(self.found(checkup, key), list, key)

    def test_a_device_behind_a_resource_mapping(self):
        """Proxmox shows only its name, and the token may not look it up."""
        self.world.guests[4001].gpus = self.world.guests[4001].held_gpus = ('mapping=hba0,pcie=1',)
        self.expect(self.check(), 'disks', WARN, 'hba0 in media (4001)', 'stop_timeout')
        known = '[[host.gpu]]\nname = "big"\nmapping = "hba0"\n\n[[host.guest]]\nvmid = 4001'
        checkup = self.check(swap={'[[host.guest]]\nvmid = 4001': known})
        self.assertIsInstance(self.found(checkup, 'disks'), list)       # the owner says it is a graphics card

    def test_every_kind_of_disk_controller_counts(self):
        self.world.guests[4001].gpus = self.world.guests[4001].held_gpus = ('0000:05:00,pcie=1',)
        for kind in ('0x010802', '0x010601', '0x010400'):       # NVMe, SATA, RAID
            self.lab.answers['/nodes/titan/hardware/pci'][2]['class'] = kind
            self.expect(self.check(), 'disks:4001', WARN, '0000:05:00.0')

    def test_disks_that_belong_to_a_guest(self):
        self.world.guests[4001].gpus = ('0000:05:00,pcie=1',)
        self.world.guests[4001].held_gpus = ('0000:05:00,pcie=1',)
        self.lab.settings[4002] = {'scsi1': '/dev/disk/by-id/ata-EXAMPLE,size=4T',
                                   'scsi0': 'local:vm-1,size=9G'}
        checkup = self.check()
        self.expect(checkup, 'disks:4001', WARN, 'media (4001)', '0000:05:00.0', 'stop_timeout')
        finding = self.expect(checkup, 'disks:4002', WARN, '/dev/disk/by-id/ata-EXAMPLE')
        self.assertNotIn('0000:03:00', finding.text)        # a graphics card is no disk controller

    def test_devices_that_proxmox_does_not_describe(self):
        """No reason to ask for more rights: the token must stay as weak as it is."""
        del self.lab.answers['/nodes/titan/hardware/pci']
        self.world.faults.add('pve GET /nodes/titan/hardware/pci', 'status', times=None, status=403)
        finding = self.expect(self.check(), 'disks', WARN, 'desktop (4002)', 'stop_timeout')
        self.assertNotIn('right', finding.remedy)


class Backups(Case):
    def test_backup_jobs_of_proxmox_itself(self):
        jobs = {'all': {'all': 1}, 'one': {'vmid': '4001,9000'}, 'elsewhere': {'vmid': '9000'},
                'off': {'all': 1, 'enabled': 0}, 'atlas': {'all': 1, 'node': 'atlas'}}
        self.lab.answers['/cluster/backup'] = [{'id': name, 'schedule': '21:00', **job}
                                               for name, job in jobs.items()]
        checkup = self.check()
        for name in ('all', 'one'):
            self.expect(checkup, f'proxmox-backup:{name}', WARN, '21:00', 'backup window of hostnap')
        for name in ('elsewhere', 'off', 'atlas'):
            self.assertIsInstance(self.found(checkup, f'proxmox-backup:{name}'), list, name)

    def test_all_guests_except_those_here(self):
        self.lab.answers['/cluster/backup'] = [{'id': 'most', 'all': 1, 'exclude': '4001,4002,4101'}]
        self.expect(self.check(), 'proxmox-backup', PASS)

    def test_backups_of_other_machines_that_are_stored_here(self):
        self.lab.names['nas.example.net'] = '192.0.2.51'
        jobs = [{'id': 'atlas', 'vmid': '9000', 'node': 'atlas', 'storage': 'share', 'schedule': '21:00'},
                {'id': 'every', 'all': 1, 'storage': 'share'},
                {'id': 'ours', 'vmid': '4001', 'storage': 'share'},
                {'id': 'far', 'vmid': '9000', 'node': 'atlas', 'storage': 'backup1'},
                {'id': 'off', 'vmid': '9000', 'node': 'atlas', 'storage': 'share', 'enabled': 0},
                {'id': 'gone', 'vmid': '9000', 'node': 'titan', 'storage': 'share'}]    # sleeps as well
        self.lab.answers['/cluster/backup'] = jobs
        self.lab.answers['/storage'].append({})
        for place in ({'server': '192.0.2.51'}, {'server': 'nas.example.net'}, {'portal': '192.0.2.51:3260'}):
            self.lab.answers['/storage'][-1] = {'storage': 'share', **place}
            checkup = self.check()
            self.expect(checkup, 'proxmox-backup-storage:atlas', WARN, '21:00', 'share', 'nas (4101)',
                        'fails')
            self.assertEqual({one.key for one in checkup.findings if 'proxmox-backup' in one.key},
                             {'proxmox-backup-storage:atlas', 'proxmox-backup-storage:every',
                              'proxmox-backup:every', 'proxmox-backup:ours'})
        del self.lab.answers['/storage']
        self.world.faults.add('pve GET /storage', 'status', times=None)
        checkup = self.check()
        self.expect(checkup, 'proxmox-backup:ours', WARN)
        self.assertIs(self.found(checkup, 'unread:foreign-backups').level, WARN)

    def test_a_host_without_a_cluster_stores_nobody_elses_backups(self):
        self.lab = Lab(standalone_lab())
        self.world = self.lab.world
        self.lab.answers['/cluster/backup'] = [{'id': 'every', 'all': 1, 'storage': 'share'}]
        self.lab.answers['/storage'].append({'storage': 'share', 'server': '192.0.2.51'})
        checkup = self.check(swap={'"https://192.0.2.10:8006", ': ''})
        self.assertEqual([one.key for one in checkup.findings if 'proxmox-backup' in one.key],
                         ['proxmox-backup:every'])

    def test_replication_to_the_host(self):
        self.lab.answers['/cluster/replication'] = [
            {'id': '9000-0', 'guest': 9000, 'target': 'titan'},
            {'id': '4001-0', 'guest': 4001, 'target': 'atlas'},
            {'id': '9001-0', 'guest': 9001, 'target': 'titan', 'disable': 1}]
        checkup = self.check()
        self.expect(checkup, 'replication:9000-0', WARN, 'Guest 9000', 'mail')
        self.assertEqual([one.key for one in checkup.findings if one.level is not PASS],
                         ['replication:9000-0'])

    def test_a_storage_for_backups(self):
        self.world.storages['backup1'].content = 'images'
        self.expect(self.check(), 'storage:backup1', FAIL, 'does not take backups')
        self.lab.token.acl['/storage/backup2'] = {'Datastore.AllocateSpace': 1}
        self.expect(self.check(swap={'storage = "backup1"': 'storage = "backup2"'}), 'storage:backup2', FAIL,
                    'no storage named backup2')

    def test_nothing_is_to_be_done_about_a_check_that_has_passed(self):
        found = Checkup('titan', 0.0, (Finding('A', 'a', PASS, 'Fine.', 'It could be finer.'),
                                       Finding('A', 'b', WARN, 'Hm.', 'Look at it.')))
        self.assertIn('Good to know: It could be finer.', render(found))
        self.assertIn('What to do: Look at it.', render(found))

    def test_a_program_of_the_owner_that_is_missing(self):
        """An alert that nobody can send is missed only on the day it is needed."""
        self.expect(self.check(), 'program:/usr/local/bin/notify', PASS)
        check = '[[host.check]]\nname = "queue"\ncommand = ["/usr/local/bin/queue", "--count"]\n[[front]]'
        self.lab.files.pop('/usr/local/bin/notify')
        checkup = self.check(swap={'[[front]]': check})
        self.expect(checkup, 'program:/usr/local/bin/notify', FAIL, 'is missing')
        self.expect(checkup, 'program:/usr/local/bin/queue', FAIL, 'is missing')

    def test_a_hook_program_that_is_missing_is_named_and_never_run(self):
        """The check looks for the file of a hook program, as it does for the checks' own programs.
        It never runs the program itself."""
        hook = ('[[host.hook]]\nmoment = "before-stop"\nname = "gate"\nguest = 4001\n'
                'command = ["/usr/local/bin/my-hook"]\n')
        checkup = self.check(swap={'[[front]]': hook + '\n[[front]]'})
        self.expect(checkup, 'program:/usr/local/bin/my-hook', FAIL, 'is missing')
        started = self.lab.simulation.runner.started
        self.assertEqual([run.argv for run in started if run.argv[0].endswith('my-hook')], [],
                         'the check ran the hook program')

    def test_a_target_that_does_not_let_hostnap_in(self):
        nas = self.world.machines['nas']
        nas.refuses_login = True
        self.expect(self.check(), 'ssh:nas', FAIL, 'refused the SSH login of jobs')
        nas.refuses_login, nas.host_key_changed = False, True
        self.expect(self.check(), 'ssh:nas', FAIL, 'host key')

    def test_a_login_that_may_not_start_units(self):
        nas = self.world.machines['nas']
        nas.programs['sudo -n systemctl is-system-running'] = Program(0, exit_code=1)
        self.expect(self.check(), 'ssh:nas', FAIL, 'sudo', 'systemd-run')
        self.expect(self.check(swap={'user = "jobs"': 'user = "root"'}), 'ssh:nas', PASS)

    def test_a_target_that_is_down_now(self):
        self.world.guests[4101].status = 'stopped'
        self.expect(self.check(), 'ssh:nas', WARN, 'not running')

    def test_what_a_job_needs_on_its_target(self):
        nas = self.world.machines['nas']
        nas.programs.clear()
        nas.services.clear()
        checkup = self.check()
        self.expect(checkup, 'job:photos', FAIL, '/usr/local/bin/save-photos')
        self.expect(checkup, 'service:save-database.service', FAIL, 'has no service')

    def test_the_program_that_verifies_counts_as_well(self):
        for job, line in (('photos', 'command = ["/usr/local/bin/save-photos"]'),
                          ('database', 'unit = "save-database.service"')):
            checkup = self.check(swap={line: f'{line}\nverify = ["/usr/local/bin/look"]'})
            self.expect(checkup, f'job:{job}', FAIL, '/usr/local/bin/look')

    def test_a_job_that_is_switched_off_is_not_looked_at(self):
        self.world.machines['nas'].programs.clear()
        line = 'command = ["/usr/local/bin/save-photos"]'
        checkup = self.check(swap={line: f'{line}\nenabled = false'})
        self.assertIsInstance(self.found(checkup, 'job:photos'), list)

    def test_a_question_that_fails_costs_only_its_job(self):
        """A lost connection in the middle must hide neither the login nor another job."""
        nas = self.world.machines['nas']
        nas.programs['command -v /usr/local/bin/save-photos'] = Program(0, exit_code=255)
        nas.services.clear()
        checkup = self.check()
        self.expect(checkup, 'ssh:nas', PASS)
        self.assertIs(self.found(checkup, 'unread:job:photos').level, WARN)
        self.expect(checkup, 'service:save-database.service', FAIL, 'has no service')

    def test_a_service_with_a_timer_of_its_own(self):
        nas = self.world.machines['nas']
        nas.services['save-database.service'] = Service(Program(), timer=True)
        self.expect(self.check(), 'timer:save-database.timer', WARN, 'run twice',
                    'systemctl disable --now save-database.timer')

    def test_a_service_that_never_ends(self):
        nas = self.world.machines['nas']
        question = ('systemctl show --property=LoadState,Type,Restart,RemainAfterExit,TriggeredBy '
                    'save-database.service')
        for shown, level, word in (('Type=oneshot\nRemainAfterExit=yes', FAIL, 'never ends'),
                                   ('Type=notify\nRemainAfterExit=no', WARN, 'Type=notify'),
                                   ('Type=simple\nRestart=no', WARN, 'Type=simple'),
                                   ('Type=exec\nRestart=on-failure', WARN, 'Type=exec'),
                                   ('Type=forking\nRestart=no', WARN, 'in the background (Type=forking)'),
                                   ('Type=simple\nRestart=always', FAIL, 'Restart=always'),
                                   ('Type=simple\nRestart=on-success', FAIL, 'Restart=on-success'),
                                   ('Type=oneshot\nRestart=on-failure', PASS, 'can run as a backup')):
            nas.programs[question] = Program(0, output=f'LoadState=loaded\nTriggeredBy=\n{shown}\n')
            self.expect(self.check(), 'service:save-database.service', level, word)


class Access(Case):
    def test_a_front_at_a_foreign_address(self):
        self.expect(self.check(swap={'"192.0.2.5:8096"': '"192.0.2.6:8096"'}), 'front:media', FAIL,
                    'not an address of this machine')

    def test_a_port_that_somebody_else_uses(self):
        for used in ('0.0.0.0:8096', '*:8096', '[::]:8096', '192.0.2.5:8096'):
            self.lab.sockets.append(f'tcp LISTEN 0 128 {used} 0.0.0.0:*')
            self.expect(self.check(), 'front:media', FAIL, 'another program', '8096')
            self.lab.service['ActiveState'] = 'active'      # then it is hostnapd that listens
            self.expect(self.check(), 'front:media', PASS)
            self.lab.service['ActiveState'] = 'inactive'
            self.lab.sockets.pop()
        self.lab.sockets.append('udp UNCONN 0 0 0.0.0.0:8096 0.0.0.0:*')
        self.lab.sockets.append('tcp LISTEN 0 128 192.0.2.7:8096 0.0.0.0:*')
        self.expect(self.check(), 'front:media', PASS)

    def test_a_port_that_needs_a_right(self):
        packet = '[[front]]\nkind = "wol"\nname = "packets"\nmacs = ["00:00:5E:00:53:51"]\n' \
                 'allow = ["192.0.2.0/24"]\n\n[notify]'
        self.expect(self.check(swap={'[notify]': packet}), 'front:packets', FAIL, 'port 9',
                    'CAP_NET_BIND_SERVICE')
        self.lab.service['AmbientCapabilities'] = 'cap_net_bind_service'
        self.expect(self.check(swap={'[notify]': packet}), 'front:packets', PASS)
        self.lab.sockets.append('udp UNCONN 0 0 0.0.0.0:9 0.0.0.0:*')
        self.expect(self.check(swap={'[notify]': packet}), 'front:packets', FAIL, 'UDP port 9')

    def test_an_open_api(self):
        self.expect(self.check(), 'api', PASS, 'no HTTP address')
        api = '[api]\nlisten = "{}"\n\n[[api.token]]\nname = "panel"\nsha256 = "' + 'ab' * 32 \
              + '"\nrights = ["read", "operate"]\n\n[notify]'

        def at(listen):
            return self.check(swap={'[notify]': api.format(listen)})
        self.expect(at('127.0.0.1:8300'), 'api', PASS, 'reached from this machine, and only with a tok')
        open_to_all = self.check(swap={'[notify]': '[api]\nlisten = "127.0.0.1:8300"\n[notify]'})
        self.expect(open_to_all, 'api', PASS, 'Everybody on it may read the status page', '[[api.token]]')
        self.expect(at('192.0.2.5:8300'), 'api', WARN, 'not encrypted', 'panel can even put titan to sleep')
        self.expect(at('192.0.2.6:8300'), 'api', FAIL)

    def test_ports_that_cannot_be_looked_at(self):
        api = ('[api]\nlisten = "127.0.0.1:8300"\n\n[[api.token]]\nname = "panel"\nsha256 = "' + 'ab' * 32
               + '"\nrights = ["read"]\n\n[notify]')
        for missing in ({'ss'}, {'ip'}):
            self.lab.missing_programs = missing
            checkup = self.check(swap={'[notify]': api})
            self.expect(checkup, 'front:media', WARN, 'could not be checked', '"ss"')
            self.expect(checkup, 'api-port', WARN, 'could not be checked', '"ss"')
        self.lab.missing_programs = {'ss'}
        self.lab.service['ActiveState'] = 'active'      # then its own status shows it
        checkup = self.check(swap={'[notify]': api})
        self.expect(checkup, 'front:media', PASS)
        self.assertIsInstance(self.found(checkup, 'api-port'), list)

    def test_listeners_are_understood(self):
        self.lab.sockets.append('nonsense')
        found = look_at_controller(self.lab.simulation.runner).listeners
        self.assertEqual(found, {Listener('tcp', '', 22), Listener('udp', '127.0.0.53', 53)})


class Answering(Case):
    """The table [answer]. Each test runs the answering check alone, so that a test sees the
    findings of this check only; the lab says what the machine shows."""
    ANSWER = '''
[answer]
interface = "end0"
management = "end1"
lan_cidr = "192.0.2.0/24"

[[answer.address]]
address = "192.0.2.41"
'''
    CLAIM_CARD, MANAGEMENT_CARD = '00:00:5E:00:53:07', '00:00:5E:00:53:08'
    KERNEL: ClassVar[dict[str, str]] = {
        '/proc/sys/net/ipv4/conf/all/arp_ignore': '1\n',
        '/proc/sys/net/ipv4/conf/all/arp_announce': '0\n',
        '/proc/sys/net/ipv4/conf/all/rp_filter': '0\n',
        '/proc/sys/net/ipv4/conf/end0/arp_ignore': '8\n',
        '/proc/sys/net/ipv4/conf/end0/arp_announce': '2\n',
        '/proc/sys/net/ipv4/conf/end0/rp_filter': '2\n',
        '/proc/sys/net/ipv4/conf/end1/arp_ignore': '1\n',
        '/proc/sys/net/ipv4/conf/end1/arp_announce': '2\n'}

    def setUp(self):
        super().setUp()
        self.lab.ifaces = [iface('end0', self.CLAIM_CARD), iface('end1', self.MANAGEMENT_CARD)]
        self.lab.files.update(self.KERNEL)
        self.lab.service['AmbientCapabilities'] = 'cap_net_admin cap_net_raw'
        self.lab.service['ExecStopPost'] = '-+/usr/bin/hostnap answer release'

    def look(self, text=CONFIG + ANSWER):
        """What the answering check says about the lab, which the test has made."""
        exam = doctor._Examination(self.config(text), self.lab.ports(), ('bmc',))
        return Checkup('titan', 0.0, tuple(exam.answering()))

    def test_a_clean_machine_passes_with_one_finding(self):
        found = self.look()
        self.assertEqual([(one.key, one.level) for one in found.findings], [('answer', PASS)])
        self.assertIn('end0', found.findings[0].text)

    def test_without_an_address_no_program_runs(self):
        exam = doctor._Examination(self.config(), self.lab.ports(), ('bmc',))
        began = len(self.lab.simulation.runner.started)
        found = list(exam.answering())
        self.assertEqual(self.lab.simulation.runner.started[began:], [])
        self.assertEqual([(one.key, one.level) for one in found], [('answer', PASS)])

    def test_a_missing_ip_program_fails(self):
        self.lab.missing_programs = {'ip'}
        self.expect(self.look(), 'answer:ip', FAIL, 'iproute2')

    def test_a_missing_claim_interface_fails(self):
        self.lab.ifaces = [iface('end1', self.MANAGEMENT_CARD)]
        self.expect(self.look(), 'answer:interface', FAIL, 'end0', 'does not exist')

    def test_a_claim_interface_that_is_down_fails(self):
        self.lab.ifaces = [iface('end0', self.CLAIM_CARD, up=False), iface('end1', self.MANAGEMENT_CARD)]
        self.expect(self.look(), 'answer:interface', FAIL, 'end0', 'is down')

    def test_a_missing_management_interface_fails(self):
        self.lab.ifaces = [iface('end0', self.CLAIM_CARD)]
        for path in list(self.lab.files):        # a missing interface has no kernel settings
            if '/end1/' in path:
                del self.lab.files[path]
        found = self.look()
        self.expect(found, 'answer:mac', FAIL, 'end1', 'does not exist')
        said = [one for one in found.findings if one.level is FAIL]
        self.assertEqual(len(said), 1, said)        # and not once more for each of its settings

    def test_a_management_interface_that_is_down_fails(self):
        self.lab.ifaces = [iface('end0', self.CLAIM_CARD), iface('end1', self.MANAGEMENT_CARD, up=False)]
        self.expect(self.look(), 'answer:management', FAIL, 'end1', 'is down')

    def test_one_card_address_on_both_interfaces_fails(self):
        self.lab.ifaces = [iface('end0', self.CLAIM_CARD), iface('end1', self.CLAIM_CARD)]
        self.expect(self.look(), 'answer:mac', FAIL, 'same card')

    def test_an_arp_ignore_of_2_on_the_claim_interface_is_named(self):
        self.lab.files['/proc/sys/net/ipv4/conf/end0/arp_ignore'] = '2\n'
        self.expect(self.look(), 'answer:sysctl', FAIL,
                    'net.ipv4.conf.end0.arp_ignore is in effect 2 and must be 8')

    def test_an_arp_ignore_of_8_on_the_management_interface_is_named(self):
        self.lab.files['/proc/sys/net/ipv4/conf/end1/arp_ignore'] = '8\n'
        self.expect(self.look(), 'answer:sysctl', FAIL,
                    'net.ipv4.conf.end1.arp_ignore is in effect 8 and must be 1 or 2')

    def test_an_arp_announce_of_1_on_the_management_interface_is_named(self):
        self.lab.files['/proc/sys/net/ipv4/conf/end1/arp_announce'] = '1\n'
        self.expect(self.look(), 'answer:sysctl', FAIL,
                    'net.ipv4.conf.end1.arp_announce is in effect 1 and must be 2')

    def test_an_rp_filter_of_1_on_the_claim_interface_is_named(self):
        self.lab.files['/proc/sys/net/ipv4/conf/end0/rp_filter'] = '1\n'
        self.expect(self.look(), 'answer:sysctl', FAIL,
                    'net.ipv4.conf.end0.rp_filter is in effect 1 and must be 0 or 2')

    def test_the_larger_of_all_and_the_device_counts(self):
        self.lab.files['/proc/sys/net/ipv4/conf/all/rp_filter'] = '1\n'
        self.lab.files['/proc/sys/net/ipv4/conf/end0/rp_filter'] = '2\n'
        self.expect(self.look(), 'answer', PASS, 'end0')
        self.lab.files['/proc/sys/net/ipv4/conf/all/arp_announce'] = '2\n'
        self.lab.files['/proc/sys/net/ipv4/conf/end0/arp_announce'] = '0\n'
        self.expect(self.look(), 'answer', PASS, 'end0')

    def test_a_setting_that_cannot_be_read_fails(self):
        del self.lab.files['/proc/sys/net/ipv4/conf/end0/arp_announce']
        self.expect(self.look(), 'answer:sysctl', FAIL, 'net.ipv4.conf.end0.arp_announce cannot be read')
        self.lab.files['/proc/sys/net/ipv4/conf/end0/arp_announce'] = '2\n'
        del self.lab.files['/proc/sys/net/ipv4/conf/all/arp_ignore']
        self.expect(self.look(), 'answer:sysctl', FAIL, 'net.ipv4.conf.end0.arp_ignore cannot be read')

    def test_missing_rights_fail(self):
        self.lab.service['AmbientCapabilities'] = ''
        self.expect(self.look(), 'answer:rights', FAIL, 'CAP_NET_ADMIN', 'CAP_NET_RAW')

    def test_rules_already_in_the_table_warn(self):
        self.lab.rules = '100:\tfrom 192.0.2.41/32 lookup 2070\n'
        self.expect(self.look(), 'answer:table', WARN, '2070', 'holds rules already')

    def test_a_missing_stop_hook_warns(self):
        self.lab.service.pop('ExecStopPost')
        self.expect(self.look(), 'answer:hook', WARN, 'stop hook', 'answer release')

    def test_the_check_runs_no_program_that_changes_anything(self):
        exam = doctor._Examination(self.config(CONFIG + self.ANSWER), self.lab.ports(), ('bmc',))
        began = len(self.lab.simulation.runner.started)
        self.assertTrue(list(exam.answering()))
        ran = [tuple(run.argv) for run in self.lab.simulation.runner.started[began:]]
        self.assertTrue(ran)
        for argv in ran:
            self.assertTrue(argv[:4] == ('ip', '-j', 'link', 'show')
                            or (argv[0] == 'cat' and argv[1].startswith('/proc/sys/net/ipv4/conf/'))
                            or argv[:3] == ('ip', 'rule', 'show')
                            or argv[:2] == ('systemctl', 'show'), argv)


class GoesDark(Case):
    def test_guests_storages_and_places_for_backups(self):
        self.lab.changed['/nodes/titan/storage'] = lambda rows: [
            *rows, {'storage': 'local', 'content': 'iso,backup', 'shared': 0},
            {'storage': 'tank', 'content': 'images', 'shared': 0},
            {'storage': 'share', 'content': 'images', 'shared': 1},
            {'storage': 'unused', 'content': 'images', 'shared': 0, 'enabled': 0}]
        self.lab.answers['/storage'].append({'storage': 'share', 'server': '192.0.2.51'})
        dark = {(one.kind, one.name): one.text for one in self.check().dark}
        self.assertEqual(set(dark), {('guest', 'media (4001)'), ('guest', 'nas (4101)'), ('backup', 'local'),
                                     ('storage', 'tank'), ('storage', 'share')})
        self.assertIn('nas (4101)', dark['storage', 'share'])       # known by its network card alone

    def test_a_guest_that_is_off_now_but_starts_with_the_host(self):
        self.world.guests[4001].status = 'stopped'
        self.assertIn(('guest', 'media (4001)'), {(one.kind, one.name) for one in self.check().dark})

    def test_the_router_and_the_name_server(self):
        self.lab.gateways = ['192.0.2.51']
        checkup = self.check()
        self.assertIn(Dark('service', 'router 192.0.2.51', 'is nas (4101)'), checkup.dark)
        self.expect(checkup, 'dark:router 192.0.2.51', WARN, 'stops working')

    def test_storages_that_the_token_may_not_see(self):
        self.lab.changed['/nodes/titan/storage'] = lambda rows: []
        self.expect(self.check(), 'storages', WARN, 'Datastore.Audit')

    def test_each_sign_that_an_address_belongs_to_a_guest_is_enough(self):
        """A fixed address in Proxmox, or the network card that answers for the address."""
        self.lab.settings[4101] = {'net0': f'name=eth0,hwaddr={NAS_CARD},ip=192.0.2.53/24,ip6=auto'}
        sheet = GuestSheet(GuestState(4101, 'lxc', 'nas', 'running'), self.lab.settings[4101])
        self.assertEqual(sheet.addresses, {'192.0.2.53'})
        for gateway, neighbours in (('192.0.2.53', {}), ('192.0.2.54', {'192.0.2.54': NAS_CARD})):
            self.lab.gateways, self.lab.neighbours = [gateway], neighbours
            self.assertIn(Dark('service', f'router {gateway}', 'is nas (4101)'), self.check().dark)
        self.lab.neighbours = {}
        self.assertEqual([one for one in self.check().dark if one.kind == 'service'], [])


STATUS = {
    'host': 'titan', 'phase': 'awake', 'mode': 'observe',
    'guests': [{'vmid': 4001, 'name': 'Grandma Photos', 'role': 'service', 'status': 'running'},
               {'vmid': 4009, 'name': 'backup', 'role': None, 'status': 'running'}],
    'reasons': [{'kind': 'in_use', 'key': 'traffic:4001',
                 'text': 'Grandma Photos is in use: it transfers 220 KiB/s.', 'since': 1772434800.0},
                {'kind': 'in_use', 'key': 'lease:l-7f3a9c', 'since': 1772434800.0,
                 'text': 'miriam keeps the host on: restore the old window.'}],
    'leases': [{'id': 'l-7f3a9c', 'owner': 'miriam', 'reason': 'Restore the old window',
                'expires': 1772434900.0}]}
EVENTS = [
    {'seq': 1, 'at': 1772434800.0, 'cause': 'lease-acquired', 'detail': {'id': 'l-7f3a9c'},
     'text': 'miriam keeps the host on: a surprise'},
    {'seq': 2, 'at': 1772434801.0, 'cause': 'tick-failed', 'detail': {'key': 'api'},
     'text': 'hostnap cannot reach 192.0.2.10 or 2001:db8::7 (00:00:5E:00:53:51), said Zebulon at 10:15:30.'}]


class SupportBundle(Case):
    def bundle(self):
        self.lab.machine_name = 'titan'
        checkup = self.check()
        return support_bundle(checkup, load(self.folder / 'hostnap.toml'), status=STATUS, events=EVENTS)

    def test_nothing_of_the_owner_gets_in(self):
        bundle = self.bundle()
        everything = '\n'.join(file.content for file in bundle.files)
        for private in ('titan', 'atlas', 'media', 'nas', 'grandma', 'photos', 'miriam', 'old window',
                        'surprise', 'zebulon', 'l-7f3a9c', '7f3a9c', '192.0.2.', '2001:db8', '00:00:5e',
                        'nightly', 'berlin', self.folder.name, self.lab.token.secret, self.world.bmc.password,
                        self.lab.mark('atlas')[:11], self.lab.mark('atlas').replace(':', '').lower()[:12]):
            self.assertNotRegex(everything.lower(), rf'(?<![a-z]){re.escape(private.lower())}(?![a-z])')

    def test_it_stays_readable(self):
        files = {file.name: file.content for file in self.bundle().files}
        events, status = json.loads(files['events.json']), json.loads(files['status.json'])
        self.assertEqual(status['reasons'][0]['text'],
                         f'{status["guests"][0]["name"]} is in use: it transfers 220 KiB/s.')
        self.assertEqual((status['phase'], status['guests'][0]['vmid']), ('awake', 4001))
        self.assertRegex(events[1]['text'], r'^hostnap cannot reach address-\d+ or address-\d+ '
                                            r'\(mac-\d+\), said word-\d+ at 10:15:30\.$')
        self.assertEqual((events[0]['text'], status['leases'][0]['id']), ('(left out)', '(left out)'))
        settings = {row['path']: row for row in json.loads(files['configuration.json'])}
        self.assertEqual(settings['host.sleep.idle']['value'], '30m')
        self.assertEqual(settings['host.power.driver']['value'], 'ipmi')
        self.assertIn(settings['host.address']['value'], settings['host.proxmox.endpoints']['value'])
        checks = json.loads(files['checks.json'])
        self.assertIn(f'Signs that this machine runs on {settings["host.name"]["value"]} itself',
                      ' '.join(one['text'] for one in checks['findings']))

    def test_arguments_of_commands_are_left_out(self):
        """No rule can tell that a number behind "-P" is a password."""
        secret = '20231984'
        table = ('[host.power]\ndriver = "command"\n'
                 f'turn_on = ["/opt/on", "-P", "{secret}"]\nread = ["/opt/read", "{secret}"]')
        check_table = f'[[host.check]]\nname = "busy"\ncommand = ["/opt/busy", "{secret}"]\n\n[[host.guest]]'
        config = self.config(self.power_table(table), swap={
            '"/usr/local/bin/notify"': f'"/usr/local/bin/notify", "--phone", "{secret}"',
            '"/usr/local/bin/save-photos"]': f'"/bin/save", "{secret}"]\nverify = ["/bin/look", "{secret}"]',
            '[[host.guest]]\nvmid = 4101': f'{check_table}\nvmid = 4101'})
        files = {file.name: file.content for file in support_bundle(
            check(config, self.lab.ports()), config).files}
        self.assertNotIn(secret, ''.join(files.values()))
        self.assertEqual(files['configuration.json'].count('(arguments left out)'), 6)

    def test_every_setting_that_holds_a_command_is_known(self):
        readers = {config_module._command, config_module._remote_command}
        tables = [kind for kind in vars(config_module).values() if is_dataclass(kind)]
        commands = {key for kind in tables for _, key, spec in config_module._specs(kind)
                    if getattr(spec, 'read', None) in readers}
        self.assertEqual(commands, doctor._COMMANDS)

    def test_addresses_in_all_their_forms(self):
        hidden = doctor._StandIns()
        for text in ('192.0.2.20', '::ffff:192.0.2.20', 'host-192-0-2-20.dyn.example.net', 'v192.0.2.20',
                     'tcp:192.0.2.20.51234', 'ip_192_0_2_20', 'http://192.0.2.20:8006/x', '192.0.2.20.',
                     '192.0.2.20/24'):
            self.assertRegex(hidden.text(text), r'address-1(?!\d)', text)
            self.assertNotRegex(hidden.text(text), r'(?<!\d)(192|20)(?!\d)', text)
        for text in ('2001:db8::7: refused', 'at:2001:db8::7', '[2001:db8::7]:8006', '2001:0db8:0::7 x'):
            self.assertIn('address-2', hidden.text(text), text)
            self.assertNotIn('db8', hidden.text(text), text)
        self.assertEqual(hidden.text('192.0.2.21 at 10:15:30, 02:30'), 'address-3 at 10:15:30, 02:30')
        self.assertEqual(hidden.text('0.0.0.0 and ::1'), '0.0.0.0 and ::1')

    def test_fingerprints_cards_and_people(self):
        hidden = doctor._StandIns()
        mark = ('36:17:05:7D:44:04:36:DF:A9:8A:49:B3:55:EA:43:6B:'
                'EE:ED:AC:11:ED:8D:50:BB:F3:3D:DD:67:92:87:28:0C')
        self.assertEqual(hidden.text(f'{mark} {mark.replace(":", "").lower()}'), 'code-1 code-1')
        self.assertEqual(hidden.text('00-00-5E-00-53-01 0000.5e00.5301 00:00:5e:00:53:01'),
                         'mac-1 mac-1 mac-1')
        self.assertEqual(hidden.text('mark@example.net and root@pve'), 'user-1@example.net and root@pve')
        self.assertEqual(hidden.text('/home/mark/on'), '/home/user-1/on')
        self.assertEqual(hidden.text('call 491701234567 in 45 s'), 'call word-1 in 45 s')

    def test_a_guest_whose_name_is_a_word_of_hostnap(self):
        self.world.add_guest(Guest(4010, 'window'), running=True)
        checks = next(file.content for file in self.bundle().files if file.name == 'checks.json')
        self.assertRegex(checks, r'name-\d+ \(4010\) is not in the configuration')

    def test_the_archive_and_the_question_before_it(self):
        bundle, said, written = self.bundle(), [], {}
        asked = []

        def confirm(question):
            asked.append((question, list(said)))
            return len(asked) > 1
        arguments = {'say': said.append, 'confirm': confirm, 'write': written.__setitem__}
        self.assertFalse(write_support_bundle(bundle, '/tmp/x.tar.gz', 5.0, **arguments))
        self.assertEqual(written, {})
        self.assertTrue(write_support_bundle(bundle, '/tmp/x.tar.gz', 5.0, **arguments))
        for file in bundle.files:
            self.assertIn(file.name, asked[0][1][0])        # the list came before the question
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(written['/tmp/x.tar.gz']))) as tar:
            names = [entry.name for entry in tar.getmembers()]
            self.assertEqual({entry.mode for entry in tar.getmembers()}, {0o600})
            readme = tar.extractfile('hostnap-support/README.txt').read().decode()
        self.assertEqual(names, [f'hostnap-support/{file.name}' for file in bundle.files])
        self.assertIn('events.json', readme)
        self.assertEqual(bundle.archive(5.0), written['/tmp/x.tar.gz'])

    def test_a_broken_configuration_can_be_reported_too(self):
        finding = Finding('Configuration', 'config', FAIL, '/home/zebulon/x.toml: no')
        text = support_bundle(Checkup('', 1.0, (finding,))).files[2].content
        self.assertNotIn('zebulon', text)
        self.assertIn('Configuration', text)


class ControllerFacts(Case):
    def test_missing_programs_are_not_an_empty_machine(self):
        self.lab.missing_programs = {'ip', 'ss', 'cat', 'uname', 'id', 'systemctl'}
        self.assertEqual(look_at_controller(self.lab.simulation.runner), Controller())
        checkup = self.check()
        self.expect(checkup, 'front:media', WARN, 'ss')


if __name__ == '__main__':
    unittest.main()
