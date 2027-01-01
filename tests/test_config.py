"""The configuration: what is accepted, and above all what is refused and how."""
from __future__ import annotations

import dataclasses
import ipaddress
import os
import re
import tempfile
import unittest
from collections.abc import Callable
from datetime import time
from pathlib import Path
from unittest import mock

from hostnap import config, holds
from hostnap.config import Config, ConfigProblems, FileFacts, Problem
from hostnap.model import BadConfig, HookMoment, Kind, Phase, Role
from hostnap.store import Operation, Store

EXAMPLES = Path(__file__).parent.parent / 'examples'
PIN = '00112233445566778899aabbccddeeff' * 2
DIGEST = '0123456789abcdef' * 4

HOST = f'''
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.20:8006"]
token_file = "/etc/hostnap/token"
fingerprints = ["{PIN}"]
'''
IPMI = '''
[host.power]
driver = "ipmi"
address = "192.0.2.30"
user = "hostnap"
password_file = "/etc/hostnap/ipmi"
'''
BASE = HOST + IPMI
ZONE = '[controller]\ntime_zone = "Europe/Berlin"\n'
GUEST = '[[host.guest]]\nvmid = 4001\n'
TARGET = '''
[[backup.target]]
name = "database"
address = "192.0.2.41"
user = "jobs"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
'''
WINDOW = '[[backup.window]]\nname = "nightly"\nat = "02:30"\n'
JOB = '''
[[backup.window.job]]
name = "dump"
kind = "command"
target = "database"
command = ["dump-database"]
max_runtime = "1h"
'''
BACKUP = ZONE + BASE + TARGET + WINDOW + JOB
DUMP = '''
[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [4001]
storage = "backup1"
'''
TCP = '''
[[front]]
kind = "tcp"
name = "desktop"
listen = "192.0.2.5:3389"
target = "192.0.2.43:3389"
allow = ["192.0.2.0/24"]
'''


class StillClock:
    def now(self) -> float:
        return 1_800_000_000.0

    def monotonic(self) -> float:
        return 1000.0

    def boot_id(self) -> str:
        return 'boot-1'

    def synchronised(self) -> bool:
        return True


def refused(text: str) -> tuple[Problem, ...]:
    """The problems this text is refused with; none if it is accepted."""
    try:
        config.parse(text)
    except ConfigProblems as found:
        return found.problems
    return ()


class Case(unittest.TestCase):
    def assert_refused(self, text: str, *paths: str) -> tuple[Problem, ...]:
        found = refused(text)
        self.assertEqual([problem.path for problem in found], list(paths), [str(one) for one in found])
        return found

    def swap(self, text: str, old: str, new: str) -> str:
        self.assertIn(old, text)
        return text.replace(old, new)


class Accepted(Case):
    def test_the_least_configuration_gets_the_documented_defaults(self) -> None:
        found = config.parse(BASE)
        sleep, wake = found.host.sleep, found.host.wake
        self.assertEqual(sleep.idle_s, 1800)
        self.assertEqual(sleep.traffic_limit, 65536)
        self.assertEqual(sleep.fault_tolerance_s, 3600)
        self.assertEqual(sleep.drain_retry_s, (300, 900, 3600, 14400))
        self.assertEqual((sleep.max_per_day, sleep.skip_before_wake_s), (6, 1200))
        self.assertEqual((sleep.awake_alert_s, sleep.lease_alert_s), (4 * 3600, 12 * 3600))
        self.assertEqual((sleep.off_timeout_s, sleep.lost_after_s), (240, 600))
        self.assertEqual((wake.linger_s, wake.automatic_per_day), (900, 12))
        self.assertEqual((wake.cooldown_s, wake.autostart_grace_s, found.host.api_port), (300, 180, 8006))
        self.assertEqual((found.controller.check_every_s, found.controller.step_every_s), (60, 5))
        self.assertEqual((found.host.power.off_confirm_s, found.host.power.presumed_off_after_s), (10, 180))
        self.assertEqual(found.host.power.soft_off, 'proxmox')
        self.assertIsNone(found.host.power.meter)
        self.assertEqual(found.host.proxmox.node, 'titan')
        self.assertEqual((found.backup.windows, found.fronts, found.api.listen), ((), (), None))

    def test_the_defaults_of_entries_are_the_careful_ones(self) -> None:
        check = '[[host.check]]\nname = "queue"\ncommand = ["/bin/queue"]\n'
        http = self.swap(self.swap(TCP, '"tcp"', '"http"'), ':3389"\ntarget', ':8080"\ntarget')
        found = config.parse(BACKUP + DUMP + 'max_runtime = "1h"\n' + GUEST + check + TCP
                             + self.swap(http, '"desktop"', '"web"'))
        guest = found.host.guests[0]
        self.assertIs(guest.role, Role.SERVICE)       # its traffic counts as use
        self.assertFalse(guest.reclaimable)           # no claim may shut it down
        self.assertIs(found.host.checks[0].kind, Kind.IN_USE)
        desktop, web = found.fronts
        assert isinstance(desktop, config.TcpFront) and isinstance(web, config.HttpFront)
        self.assertEqual((desktop.wake_on, web.mode, web.wake_paths), ('first_bytes', 'page', ()))
        dump = found.backup.windows[0].jobs[1]
        assert isinstance(dump, config.VzdumpJob) and isinstance(found.host.power, config.IpmiPower)
        self.assertEqual((dump.mode, dump.enabled), ('snapshot', True))
        self.assertEqual(found.host.power.privilege, 'OPERATOR')

    def test_settings_that_follow_others(self) -> None:
        ssh = ('[host.ssh]\nuser = "x"\nkey_file = "/etc/k"\nknown_hosts_file = "/etc/h"\n'
               '[host.wake]\ncatch_up = "3h"\n[[host.wake.schedule]]\nname = "a"\nat = "07:00"\n')
        host = config.parse(ZONE + BASE + ssh).host
        assert host.ssh
        self.assertEqual((host.ssh.address, host.wake.schedules[0].catch_up_s), ('192.0.2.20', 3 * 3600))

    def test_the_cluster_table_loads_and_refuses(self) -> None:
        found = config.parse(BASE).host.cluster
        self.assertIs(found.watch, False, 'the watch is off until the owner turns it on')
        self.assertEqual(found.confirmations, 3)
        on = config.parse(BASE + '[host.cluster]\nwatch = true\nconfirmations = 5\n').host.cluster
        self.assertEqual((on.watch, on.confirmations), (True, 5))
        self.assert_refused(BASE + '[host.cluster]\nconfirmations = 0\n', 'host.cluster.confirmations')
        self.assert_refused(BASE + '[host.cluster]\nconfirmations = 11\n', 'host.cluster.confirmations')
        self.assert_refused(BASE + '[host.cluster]\nwatching = true\n', 'host.cluster.watching')

    def test_the_limits_act_in_the_right_order(self) -> None:
        found = config.parse(BACKUP)
        sleep, window = found.host.sleep, found.backup.windows[0]
        order = [found.controller.step_every_s, found.controller.check_every_s, sleep.sample_max_age_s,
                 sleep.off_timeout_s, sleep.lost_after_s, sleep.idle_s, window.lease_s, sleep.awake_alert_s,
                 window.hard_stop_s, sleep.lease_alert_s]
        self.assertEqual(order, sorted(set(order)))
        self.assertGreater(window.hard_stop_s, window.start_deadline_s)

    def test_every_class_picked_by_a_word(self) -> None:
        found = config.parse(BACKUP + TCP)
        self.assertIsInstance(found.host.power, config.IpmiPower)
        self.assertIsInstance(found.backup.windows[0].jobs[0], config.CommandJob)
        self.assertIsInstance(found.fronts[0], config.TcpFront)

    def test_values_arrive_converted(self) -> None:
        found = config.parse(self.swap(BASE, f'"{PIN}"', f'"{":".join(re.findall("..", PIN.upper()))}"')
                             + GUEST + 'role = "on_demand"\nstop_timeout = "5m"\ntraffic_limit = "2 MiB/s"\n'
                             '[[host.gpu]]\nname = "card0"\npci = "03:00"\nguests = [4001]\n'
                             '[[host.check]]\nname = "queue"\ncommand = ["/bin/queue"]\nkind = "job"\n')
        self.assertEqual(found.host.proxmox.fingerprints, (PIN,))
        guest = found.host.guest(4001)
        assert guest
        self.assertEqual((guest.role, guest.stop_timeout_s, guest.traffic_limit),
                         (Role.ON_DEMAND, 300, 2 * 1024 * 1024))
        self.assertIsNone(found.host.guest(4002))
        self.assertEqual(found.host.gpus[0].pci, '0000:03:00.0')
        self.assertIs(found.host.checks[0].kind, Kind.JOB)

    def test_a_guest_follows_the_general_setting_unless_it_has_its_own(self) -> None:
        found = config.parse(BASE + GUEST + '[[host.guest]]\nvmid = 4002\ntraffic_limit = 1000\n'
                             '[host.sleep]\ntraffic_limit = 5000\nguest_stop_timeout = "4m"\n')
        self.assertEqual([guest.traffic_limit for guest in found.host.guests], [5000, 1000])
        self.assertEqual([guest.stop_timeout_s for guest in found.host.guests], [240, 240])

    def test_the_idle_window_comes_with_the_on_demand_role(self) -> None:
        desktop = BASE + GUEST + 'role = "on_demand"\n'
        found = config.parse(desktop + 'idle_stop = "15m"\ntraffic_limit = "50KiB/s"\n')
        [guest] = found.host.guests
        self.assertEqual((guest.vmid, guest.idle_stop_s, guest.traffic_limit), (4001, 900, 51200))
        self.assertIsNone(config.parse(desktop).host.guests[0].idle_stop_s)

    def test_schedules_are_ready_to_use(self) -> None:
        text = ZONE + BASE + ('[[host.wake.schedule]]\nname = "office"\nat = 08:00:00\nuntil = "18:00"\n'
                              'days = ["mon"]\n[[host.wake.schedule]]\nname = "far"\nat = "09:00"\n'
                              'time_zone = "Asia/Tokyo"\ncatch_up = 60\n')
        office, far = config.parse(text).host.wake.schedules
        self.assertEqual((office.schedule.at, office.schedule.until), (time(8), time(18)))
        self.assertEqual((office.schedule.zone.key, office.schedule.days), ('Europe/Berlin', {0}))
        self.assertEqual((office.catch_up_s, far.catch_up_s), (7200, 60))
        self.assertEqual(far.schedule.zone.key, 'Asia/Tokyo')

    def test_the_hard_stop_leaves_room_for_the_longest_job(self) -> None:
        self.assertEqual(config.parse(BACKUP).backup.windows[0].hard_stop_s, 6 * 3600)
        long = self.swap(BACKUP, 'max_runtime = "1h"', 'max_runtime = "10h"')
        self.assertEqual(config.parse(long).backup.windows[0].hard_stop_s, (2.5 + 10 + 0.5) * 3600 + 300)
        many = ZONE + BASE + GUEST + '[[host.guest]]\nvmid = 4002\n' + WINDOW + (
            '[[backup.window.job]]\nname = "guests"\nkind = "vzdump"\nguests = [4001, 4002]\n'
            'storage = "backup1"\nmax_runtime = "3h"\n')
        self.assertEqual(config.parse(many).backup.windows[0].hard_stop_s, (2.5 + 6 + 0.5) * 3600 + 600)

    def test_loading_never_depends_on_the_files_it_names(self) -> None:
        self.assertFalse(Path('/etc/hostnap/token').exists())
        self.assertIsInstance(config.parse(BASE), Config)


class Durations(unittest.TestCase):
    def test_read(self) -> None:
        for value, seconds in (('45s', 45), ('30m', 1800), ('2h', 7200), ('1d', 86400), ('1.5h', 5400),
                               ('30 m', 1800), (90, 90), (0.5, 0.5)):
            with self.subTest(value):
                self.assertEqual(config.parse_duration(value), seconds)

    def test_refused(self) -> None:
        for value in ('30', '30min', '1h30m', '-5m', '', 'soon', 'infs', True, float('nan'), float('inf'),
                      10**400, '9' * 400 + 's', None, ['30m']):
            with self.subTest(value), self.assertRaises(BadConfig):
                config.parse_duration(value)  # type: ignore[arg-type]

    def test_written_so_that_it_can_be_read_again(self) -> None:
        for seconds in (0, 0.5, 59, 60, 90, 3600, 9000, 86400, 90000, 345599.5, 1234567):
            text = config.format_duration(seconds)
            with self.subTest(text):
                self.assertEqual(config.parse_duration(text), seconds)


class WrongValues(Case):
    def assert_values_refused(self, path: str, *values: str) -> None:
        table, _, key = path.rpartition('.')
        for value in values:
            with self.subTest(path, value=value):
                found = self.assert_refused(f'{BASE}[{table}]\n{key} = {value}\n', path)
                self.assertTrue(found[0].message)

    def test_types_and_ranges(self) -> None:
        self.assert_values_refused('host.sleep.idle', 'true', 'nan', 'inf', '-60', '"0s"', '"59s"', '"25h"',
                                   '[]', '"soon"')
        self.assert_values_refused('host.sleep.max_per_day', 'true', '1.0', '"6"', '0', '49')
        self.assert_values_refused('host.sleep.traffic_limit', 'true', '0', '1.5', '"64 KiB"', '"64"',
                                   '"2 TiB/s"')
        self.assert_values_refused('host.sleep.drain_retry', '"5m"', '[]', '[true]', '["5m", "1s"]')
        self.assert_values_refused('controller.time_zone', '"Europe/Atlantis"', '"../../etc/passwd"', '1')
        self.assert_values_refused('controller.state_dir', '"var/lib"', '"/var/../etc"', '""', '"~/state"')
        self.assert_values_refused('controller.log_level', '"loud"', 'true')

    def test_numbers_that_no_machine_can_hold(self) -> None:
        huge = '1' + '0' * 400
        self.assert_values_refused('host.sleep.idle', huge)
        self.assert_values_refused('host.sleep.traffic_limit', huge, f'"{huge} B/s"')
        meter = '[host.power.meter]\nurl = "http://192.0.2.21"\nmac = "00:00:5E:00:53:21"\n'
        self.assert_refused(BASE + meter + f'on_above_watts = {huge}\n', 'host.power.meter.on_above_watts')

    def test_the_idle_time_has_a_floor_of_its_own(self) -> None:
        self.assert_refused(BASE + '[controller]\ncheck_every = "5s"\n[host.sleep]\nidle = "30s"\n',
                            'host.sleep.idle')

    def test_what_nobody_needs_can_never_keep_the_host_on_for_ever(self) -> None:
        self.assert_values_refused('host.sleep.fault_tolerance', '"2d"', 'inf')
        self.assert_values_refused('host.sleep.skip_before_wake', '"7h"')

    def test_silence_must_last_before_it_counts_as_off(self) -> None:
        self.assert_refused(HOST + '[host.power]\ndriver = "wol"\nmac = "00:00:5E:00:53:01"\n'
                            'presumed_off = true\npresumed_off_after = "59s"\n',
                            'host.power.presumed_off_after')

    def test_the_two_readings_that_prove_off_stay_apart(self) -> None:
        self.assert_refused(BASE + 'off_confirm = "9s"\n', 'host.power.off_confirm')

    def test_addresses(self) -> None:
        for value in ('-oProxyCommand=x', 'https://192.0.2.20', '192.0.2.20:22', '192.0.2.300', 'a b', ''):
            with self.subTest(value):
                self.assert_refused(self.swap(BASE, 'address = "192.0.2.20"', f'address = "{value}"'),
                                    'host.address')

    def test_endpoints(self) -> None:
        for value in ('http://192.0.2.20:8006', '192.0.2.20:8006', 'https://192.0.2.20/api2',
                      'https://192.0.2.20:99999', 'https://', 'https://192.0.2.20:8006?x=1', 'https://192.0.2.20:0'):
            with self.subTest(value):
                self.assert_refused(self.swap(BASE, 'https://192.0.2.20:8006', value),
                                    'host.proxmox.endpoints')

    def test_names_that_reach_a_url_or_a_command_line(self) -> None:
        for value in ('../x', 'a/b', '-n', 'titan.example.net', 'ti tan'):
            with self.subTest(value):
                self.assert_refused(self.swap(BASE, '"titan"', f'"{value}"'), 'host.name')
        for value in ('-oX', 'a b', 'a;b', 'a:b'):
            with self.subTest(value):
                self.assert_refused(self.swap(BASE, 'user = "hostnap"', f'user = "{value}"'),
                                    'host.power.user')

    def test_mac_addresses(self) -> None:
        text = HOST + '[host.power]\ndriver = "wol"\npresumed_off = true\nmac = "%s"\n'
        for value in ('00:00:5E:00:53', '01:00:5E:00:53:01', '00:00:00:00:00:00', 'FF:FF:FF:FF:FF:FF', 'x'):
            with self.subTest(value):
                self.assert_refused(text % value, 'host.power.mac')
        power = config.parse(text % '00-00-5E-00-53-01').host.power
        assert isinstance(power, config.WolPower)
        self.assertEqual(power.mac, '00:00:5e:00:53:01')

    def test_a_custom_check_cannot_claim_to_be_a_fault(self) -> None:
        check = BASE + '[[host.check]]\nname = "x"\ncommand = ["/bin/x"]\nkind = "%s"\n'
        self.assert_refused(check % 'fault', 'host.check[1].kind')
        self.assertIs(config.parse(check % 'unsafe').host.checks[0].kind, Kind.UNSAFE)

    def test_a_check_can_only_ask_a_guest_that_is_described(self) -> None:
        check = '[[host.check]]\nname = "x"\ncommand = ["/bin/x"]\nguest = %s\n'
        self.assertIsNone(config.parse(BASE + '[[host.check]]\nname = "x"\ncommand = ["/bin/x"]\n')
                          .host.checks[0].guest)
        self.assert_refused(BASE + check % 4999, 'host.check[1].guest')
        guest = '[[host.guest]]\nvmid = 4999\n'
        self.assertEqual(config.parse(BASE + guest + check % 4999).host.checks[0].guest, 4999)

    def test_only_a_job_can_be_called_stuck(self) -> None:
        check = BASE + '[[host.check]]\nname = "x"\ncommand = ["/bin/x"]\n'
        job = check + 'kind = "job"\n'
        self.assertIsNone(config.parse(job).host.checks[0].stuck_after_s)
        self.assertEqual(config.parse(job + 'stuck_after = "6h"\n').host.checks[0].stuck_after_s, 6 * 3600)
        for text in (check, check + 'kind = "in_use"\n', check + 'kind = "unsafe"\n'):
            self.assert_refused(text + 'stuck_after = "6h"\n', 'host.check[1].stuck_after')
        self.assert_refused(job + 'stuck_after = "30m"\n', 'host.check[1].stuck_after')

    def test_idle_stop_is_off_unless_it_is_set_and_takes_its_window_and_limit(self) -> None:
        guest = BASE + GUEST + 'role = "on_demand"\n'
        self.assertIsNone(config.parse(guest).host.guests[0].idle_stop_s)
        found = config.parse(guest + 'idle_stop = "45m"\ntraffic_limit = 51200\n').host.guests[0]
        self.assertEqual((found.vmid, found.idle_stop_s, found.traffic_limit), (4001, 2700, 51200))
        self.assert_refused(guest + 'idle_stop = 0\n', 'host.guest[1].idle_stop')

    def test_idle_stop_belongs_to_an_on_demand_guest(self) -> None:
        self.assert_refused(BASE + GUEST + 'idle_stop = "15m"\n', 'host.guest[1].idle_stop')
        self.assert_refused(BASE + GUEST + 'role = "ignore"\nidle_stop = "15m"\n', 'host.guest[1].idle_stop')
        for value in ('"30s"', '"2d"', 'true'):
            with self.subTest(value):
                self.assert_refused(BASE + GUEST + 'role = "on_demand"\n' + f'idle_stop = {value}\n',
                                    'host.guest[1].idle_stop')

    def test_commands(self) -> None:
        for value in ('"/bin/x --all"', '[]', '["x"]', '["/bin/x", 1]', '["-x"]', '[""]'):
            with self.subTest(value):
                self.assert_refused(BASE + f'[notify]\ncommand = {value}\n', 'notify.command')

    def test_commands_on_a_target(self) -> None:
        self.assertEqual(refused(BACKUP), ())   # there the full path is not needed
        for value in ('["-x"]', '[" "]', '["dump\\u0000"]'):
            with self.subTest(value):
                self.assert_refused(self.swap(BACKUP, '["dump-database"]', value),
                                    'backup.window[1].job[1].command')

    def test_the_remaining_kinds_of_value(self) -> None:
        for value in ('/etc/my key', '/etc/%h/key', 'key'):
            self.assert_refused(self.swap(BACKUP, '/etc/hostnap/key', value), 'backup.target[1].key_file')
        for value in ('1', '"false"'):
            self.assert_refused(BASE + GUEST + f'reclaimable = {value}\n', 'host.guest[1].reclaimable')
        meter = '[host.power.meter]\nurl = "http://192.0.2.21"\nmac = "00:00:5E:00:53:21"\n'
        for value in ('true', '"15"', 'nan', '-1'):
            self.assert_refused(BASE + meter + f'off_below_watts = {value}\n',
                                'host.power.meter.off_below_watts')
        for value in ('""', f'"{"x" * 101}"', '"a\\nb"', '1'):
            self.assert_refused(BASE + GUEST + f'name = {value}\n', 'host.guest[1].name')
        for value in ('03:00:0', '0000:3:00.0', '0000:03:00.8'):
            self.assert_refused(BASE + f'[[host.gpu]]\nname = "c"\npci = "{value}"\n', 'host.gpu[1].pci')
        for value in ('health', '//health', '/a b'):
            self.assert_refused(BASE + self.swap(TCP, '"tcp"', '"http"') + f'ready_path = "{value}"\n',
                                'front[1].ready_path')
        found = self.assert_refused(self.swap(BASE, f'["{PIN}"]', f'"{PIN}"'), 'host.proxmox.fingerprints')
        self.assertIn('square brackets', found[0].hint)
        self.assert_refused(HOST + '[host.power]\ndriver = "wol"\nmac = "00:00:5E:00:53:01"\n'
                            'presumed_off = true\nbroadcast = "2001:db8::1"\n', 'host.power.broadcast')


class Hooks(Case):
    def hook(self, moment='before-stop', name='gate', *, guest=None, timeout=None,
             command='/usr/local/bin/my-hook'):
        lines = ['[[host.hook]]', f'moment = "{moment}"', f'name = "{name}"', f'command = ["{command}"]']
        if guest is not None:
            lines.append(f'guest = {guest}')
        if timeout is not None:
            lines.append(f'timeout = "{timeout}"')
        return '\n'.join(lines) + '\n'

    def test_a_hook_is_read_with_its_defaults(self) -> None:
        found = config.parse(BASE + self.hook()).host.hooks[0]
        self.assertIs(found.moment, HookMoment.BEFORE_STOP)
        self.assertEqual(found.name, 'gate')
        self.assertEqual(found.command, ('/usr/local/bin/my-hook',))
        self.assertEqual(found.timeout_s, 20.0)
        self.assertIsNone(found.guest)

    def test_hook_settings_are_validated_and_named(self) -> None:
        # The moment must be one of the four.
        self.assert_refused(BASE + self.hook(moment='whenever'), 'host.hook[1].moment')
        # A guest belongs to a moment that is about one guest.
        self.assert_refused(BASE + GUEST + self.hook(moment='before-drain', guest=4001),
                            'host.hook[1].guest')
        self.assert_refused(BASE + GUEST + self.hook(moment='after-wake', guest=4001),
                            'host.hook[1].guest')
        # A guest that is named must be described, as with a check.
        self.assert_refused(BASE + self.hook(guest=4999), 'host.hook[1].guest')
        self.assertEqual(refused(BASE + GUEST + self.hook(guest=4001)), ())
        # The same name twice would tell one hook's failure as the other's, in the alerts and on
        # the fault ledger. The name must be unique, whatever the moment and guest.
        two = BASE + GUEST + '[[host.guest]]\nvmid = 4101\n'
        self.assert_refused(BASE + GUEST + self.hook(guest=4001) + self.hook(guest=4001),
                            'host.hook[2].name')
        self.assert_refused(two + self.hook(guest=4001) + self.hook(guest=4101),
                            'host.hook[2].name')
        self.assert_refused(two + self.hook(moment='before-drain') + self.hook(guest=4001),
                            'host.hook[2].name')
        self.assertEqual(refused(two + self.hook(guest=4001, name='a')
                                 + self.hook(guest=4001, name='b')), ())
        # The time limit is from one second to five minutes; the ends are allowed.
        for value in ('0.5s', '6m', '1h', 'true'):
            with self.subTest(value):
                self.assert_refused(BASE + self.hook(timeout=value), 'host.hook[1].timeout')
        for value in ('1s', '5m', '20s'):
            with self.subTest(value):
                self.assertEqual(refused(BASE + self.hook(timeout=value)), ())

    def test_a_hook_must_name_its_program_by_a_full_path(self) -> None:
        self.assert_refused(BASE + self.hook(command='my-hook'), 'host.hook[1].command')
        self.assert_refused(BASE + self.hook(command='-x'), 'host.hook[1].command')


class Everything(Case):
    def test_all_problems_are_reported_at_once_with_their_paths(self) -> None:
        text = '''
        surprise = 1
        [controller]
        check_every = "1s"
        [host]
        adress = "192.0.2.20"
        [host.power]
        driver = "ipmi"
        address = "192.0.2.30"
        cipher_suite = 5
        [host.sleep]
        idle_s = 60
        [[host.guest]]
        vmid = 4001
        [[host.guest]]
        vmid = 4001
        [[host.gpu]]
        name = "card0"
        pci = "0000:03:00.0"
        guests = [4009]
        [[front]]
        kind = "smtp"
        '''
        paths = {problem.path for problem in refused(text)}
        self.assertEqual(paths, {
            'surprise', 'controller.check_every', 'host.name', 'host.address', 'host.adress', 'host.proxmox',
            'host.power.user', 'host.power.password_file', 'host.power.cipher_suite', 'host.sleep.idle_s',
            'host.guest[2].vmid', 'host.gpu[1].guests', 'front[1].kind'})

    def test_the_message_reads_as_sentences(self) -> None:
        with self.assertRaises(ConfigProblems) as caught:
            config.parse(BASE + '[host.sleep]\nidel = "30m"\n', '/etc/hostnap/hostnap.toml')
        self.assertEqual(str(caught.exception), '/etc/hostnap/hostnap.toml has one problem:\n'
                         '  host.sleep.idel is not a setting. Did you mean "idle"?')
        self.assertIn('hostnap config check', caught.exception.hint)

    def test_nothing_at_all(self) -> None:
        self.assert_refused('', 'host')

    def test_an_unreadable_value_causes_no_second_complaint(self) -> None:
        self.assert_refused(BASE + '[[host.guest]]\nvmid = "4001"\n'
                            '[[host.gpu]]\nname = "c"\npci = "03:00.0"\nguests = [4001]\n',
                            'host.guest[1].vmid')
        self.assert_refused(self.swap(BACKUP, 'Europe/Berlin', 'Europe/Atlantis'), 'controller.time_zone')
        self.assert_refused(self.swap(BACKUP, '"command"', '"comand"'), 'backup.window[1].job[1].kind')

    def test_a_table_in_the_place_of_a_list_and_the_other_way_round(self) -> None:
        self.assert_refused(BASE + '[host.guest]\nvmid = 4001\n', 'host.guest')
        self.assert_refused(BASE + '[[host.sleep]]\nidle = "1h"\n', 'host.sleep')
        self.assert_refused('host = "titan"', 'host')

    def test_a_setting_of_another_driver_says_so(self) -> None:
        found = self.assert_refused(BASE + 'mac = "00:00:5E:00:53:01"\n', 'host.power.mac')
        self.assertIn('driver = "wol"', found[0].hint)

    def test_not_toml_and_no_file(self) -> None:
        for text in ('[host', 'a = ', 'a = 1\na = 2', 'a = ' + '9' * 5000, 'a = ' + '[' * 5000):
            with self.subTest(text[:12]), self.assertRaises(BadConfig):
                config.parse(text)
        with self.assertRaises(BadConfig) as caught:
            config.load('/nowhere/hostnap.toml')
        self.assertIn('hostnap setup', caught.exception.hint)
        with self.assertRaises(BadConfig):
            config.load(EXAMPLES)
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(BadConfig):
            path = Path(folder, 'x.toml')
            path.write_bytes(b'# caf\xe9\n')
            config.load(path)


class Secrets(Case):
    SECRET = 'correct-horse-battery'

    def assert_kept(self, text: str, *paths: str) -> tuple[Problem, ...]:
        found = self.assert_refused(text, *paths)
        with self.assertRaises(ConfigProblems) as caught:
            config.parse(text)
        self.assertNotIn(self.SECRET, f'{caught.exception}{caught.exception!r}{found}')
        return found

    def test_written_into_the_file(self) -> None:
        found = self.assert_kept(BASE + f'password = "{self.SECRET}"\n', 'host.power.password')
        self.assertIn('password_file', found[0].hint)
        found = self.assert_kept(self.swap(BASE, 'token_file = "/etc/hostnap/token"',
                                           f'token_file = "/etc/x"\ntoken = "{self.SECRET}"'),
                                 'host.proxmox.token')
        self.assertIn('token_file', found[0].hint)
        self.assert_kept(BASE + f'[notify]\napi_key = "{self.SECRET}"\n', 'notify.api_key')

    def test_written_where_the_file_name_belongs(self) -> None:
        self.assert_kept(self.swap(BASE, '"/etc/hostnap/ipmi"', f'"{self.SECRET}"'),
                         'host.power.password_file')

    def test_an_api_token_instead_of_its_hash(self) -> None:
        text = BASE + '[api]\nlisten = "127.0.0.1:8420"\n[[api.token]]\nname = "x"\nrights = ["read"]\n'
        found = self.assert_kept(f'{text}sha256 = "{DIGEST}"\ntoken = "{self.SECRET}"\n',
                                 'api.token[1].token')
        self.assertIn('sha256', found[0].hint)
        self.assert_kept(f'{text}sha256 = "{self.SECRET}"\n', 'api.token[1].sha256')

    def test_in_an_address(self) -> None:
        self.assert_kept(self.swap(BASE, 'https://', f'https://root:{self.SECRET}@'),
                         'host.proxmox.endpoints')

    def test_in_arguments(self) -> None:
        for argument in (f'--password={self.SECRET}', f'token: {self.SECRET}', f'API_KEY={self.SECRET}',
                         f'Authorization: Bearer {self.SECRET}', f'https://me:{self.SECRET}@example.net/'):
            with self.subTest(argument):
                self.assert_kept(BASE + f'[notify]\ncommand = ["/bin/x", "{argument}"]\n', 'notify.command')

    def test_in_two_arguments(self) -> None:
        for option in ('--password', '--db-password', '-pass', '--token', '--api-key', '--SECRET_KEY'):
            with self.subTest(option):
                self.assert_kept(BASE + f'[notify]\ncommand = ["/bin/x", "{option}", "{self.SECRET}"]\n',
                                 'notify.command')
        for option in ('-u', '--user'):
            with self.subTest(option):
                self.assert_kept(BASE + f'[notify]\ncommand = ["/bin/x", "{option}", "me:{self.SECRET}"]\n',
                                 'notify.command')

    def test_in_headers_and_data(self) -> None:
        for argument in (f'X-Auth-Key: {self.SECRET}', f'x-api-key: {self.SECRET}', f'Bearer {self.SECRET}',
                         f'{{"password": "{self.SECRET}"}}', f"{{'token':'{self.SECRET}'}}",
                         f'AWS_SECRET_ACCESS_KEY={self.SECRET}'):
            with self.subTest(argument):
                self.assert_kept(BASE + f"[notify]\ncommand = ['/bin/x', '-H', '''{argument}''']\n",
                                 'notify.command')

    def test_in_a_command_on_a_target(self) -> None:
        for key in ('command', 'verify'):
            text = self.swap(BACKUP, 'command = ["dump-database"]\n', 'command = ["dump"]\n'
                             if key == 'verify' else '')
            self.assert_kept(f'{text}{key} = ["dump", "--password", "{self.SECRET}"]\n',
                             f'backup.window[1].job[1].{key}')

    def test_commands_without_a_secret(self) -> None:
        for arguments in ('"--password-file=/etc/x", "--token-file", "/etc/y"', '"--password", "/etc/x"',
                          '"--password", "--all"', '"-pass", "file:/etc/x"', '"--all", "--password"',
                          '"-u", "backup"', '"-u", "1000:1000"', '"-u", "nas:/data"', '"compass", "north"'):
            with self.subTest(arguments):
                self.assertEqual(refused(BASE + f'[notify]\ncommand = ["/bin/x", {arguments}]\n'), ())

    def test_shown_configuration_hides_what_follows_the_host_in_an_address(self) -> None:
        """The topic of a push service is its password, and a support bundle is shown to strangers."""
        found = config.parse(BASE + '[notify]\ncommand = ["/usr/bin/curl", "-d", "@-", '
                             '"https://ntfy.example.org/my-own-topic?x=1", "https://ntfy.example.org"]\n')
        shown = {line.path: line.value for line in config.describe(found)}
        self.assertEqual(shown['notify.command'], '/usr/bin/curl, -d, @-, https://ntfy.example.org/(hidden), '
                                                  'https://ntfy.example.org')
        self.assertEqual(found.notify.command[3], 'https://ntfy.example.org/my-own-topic?x=1')

    def test_shown_configuration_hides_token_hashes(self) -> None:
        found = config.parse(BASE + '[api]\nlisten = "127.0.0.1:8420"\n[[api.token]]\nname = "x"\n'
                             f'rights = ["read"]\nsha256 = "{DIGEST}"\n')
        self.assertNotIn(DIGEST, repr(found) + repr(config.describe(found)))


class DangerousCombinations(Case):
    def test_exactly_one_way_to_trust_the_server(self) -> None:
        pins = f'fingerprints = ["{PIN}"]\n'
        self.assert_refused(self.swap(BASE, pins, ''), 'host.proxmox')
        self.assert_refused(self.swap(BASE, pins, 'system_trust = false\n'), 'host.proxmox')
        self.assert_refused(self.swap(BASE, pins, pins + 'ca_file = "/etc/ca.pem"\n'), 'host.proxmox')
        self.assert_refused(self.swap(BASE, pins, pins + 'system_trust = true\n'), 'host.proxmox')
        self.assertEqual(refused(self.swap(BASE, pins, 'ca_file = "/etc/ca.pem"\n')), ())
        redfish = ('[host.power]\ndriver = "redfish"\nurl = "https://192.0.2.30"\nuser = "x"\n'
                   'password_file = "/etc/x"\n')
        self.assert_refused(HOST + redfish, 'host.power')

    def test_something_must_be_able_to_prove_off(self) -> None:
        wol = HOST + '[host.power]\ndriver = "wol"\nmac = "00:00:5E:00:53:01"\n'
        meter = '[host.power.meter]\nurl = "http://192.0.2.21"\nmac = "00:00:5E:00:53:21"\n'
        self.assert_refused(wol, 'host.power')
        self.assertEqual(refused(wol + 'presumed_off = true\n'), ())
        self.assertEqual(refused(wol + meter), ())
        watts = config.parse(wol + meter).host.power.meter
        assert watts
        self.assertEqual((watts.off_below_watts, watts.on_above_watts), (15, 30))
        self.assert_refused(wol + 'presumed_off = true\n' + meter, 'host.power.presumed_off')
        self.assert_refused(BASE + 'presumed_off = true\n', 'host.power.presumed_off')
        command = HOST + '[host.power]\ndriver = "command"\nturn_on = ["/bin/on"]\n'
        self.assert_refused(command, 'host.power')
        self.assertEqual(refused(command + 'read = ["/bin/read"]\n'), ())

    def test_only_a_management_controller_can_do_a_soft_off(self) -> None:
        self.assertEqual(refused(BASE + 'soft_off = "bmc"\n'), ())
        self.assert_refused(HOST + '[host.power]\ndriver = "wol"\nmac = "00:00:5E:00:53:01"\n'
                            'presumed_off = true\nsoft_off = "bmc"\n', 'host.power.soft_off')

    def test_no_hard_way_to_switch_off_exists(self) -> None:
        for value in ('hard', 'force', 'cycle', 'reset'):
            self.assert_refused(BASE + f'soft_off = "{value}"\n', 'host.power.soft_off')
        words = ' '.join(shown.path for shown in config.describe(config.parse(BACKUP + GUEST + TCP)))
        self.assertNotRegex(words, 'force|hard_off|reset|cycle|votes')

    def test_meter_thresholds_need_a_gap(self) -> None:
        meter = '[host.power.meter]\nurl = "http://192.0.2.21"\nmac = "00:00:5E:00:53:21"\n'
        for low in (30, 40):
            self.assert_refused(BASE + meter + f'off_below_watts = {low}\non_above_watts = 30\n',
                                'host.power.meter.off_below_watts')

    def test_limits_that_would_defeat_each_other(self) -> None:
        self.assert_refused(BASE + '[controller]\ncheck_every = "5m"\n', 'host.sleep.sample_max_age')
        self.assert_refused(BASE + '[controller]\ncheck_every = "90s"\n[host.sleep]\nidle = "1m"\n',
                            'host.sleep.idle')
        self.assert_refused(BASE + '[host.sleep]\noff_timeout = "10m"\n', 'host.sleep.lost_after')
        self.assert_refused(BASE + '[controller]\ncheck_every = "10s"\nstep_every = "11s"\n',
                            'controller.step_every')
        self.assertEqual(refused(BASE + '[host.sleep]\ndrain_retry = ["5m", "5m", "1h"]\n'), ())

    def test_a_magic_packet_is_not_sent_to_a_sleeping_address(self) -> None:
        self.assert_refused(HOST + '[host.power]\ndriver = "wol"\nmac = "00:00:5E:00:53:01"\n'
                            'presumed_off = true\nbroadcast = "192.0.2.20"\n', 'host.power.broadcast')

    def test_guests_named_elsewhere_must_be_described(self) -> None:
        gpu = '[[host.gpu]]\nname = "card0"\npci = "03:00.0"\nguests = [4002]\n'
        self.assert_refused(BASE + GUEST + gpu, 'host.gpu[1].guests')
        self.assert_refused(BASE + GUEST + TCP + 'guest = 4002\n', 'front[1].guest')
        self.assert_refused(self.swap(BACKUP, TARGET, TARGET + 'guest = 4002\n'), 'backup.target[1].guest')
        dump = ('[[backup.window.job]]\nname = "g"\nkind = "vzdump"\nguests = [4002]\nstorage = "s"\n'
                'max_runtime = 60\n')
        self.assert_refused(BACKUP + dump, 'backup.window[1].job[2].guests')

    def test_a_card_is_found_in_exactly_one_way(self) -> None:
        card = '[[host.gpu]]\nname = "card0"\n'
        self.assert_refused(BASE + card, 'host.gpu[1]')
        self.assert_refused(BASE + card + 'pci = "03:00.0"\nmapping = "card"\n', 'host.gpu[1]')

    def test_repeated_names(self) -> None:
        card = '[[host.gpu]]\nname = "%s"\npci = "%s"\n'
        self.assert_refused(BASE + card % ('a', '03:00.0') + card % ('a', '04:00.0'), 'host.gpu[2].name')
        self.assert_refused(BASE + card % ('a', '03:00.0') + card % ('b', '0000:03:00'), 'host.gpu[2].pci')
        self.assert_refused(BASE + GUEST + GUEST, 'host.guest[2].vmid')
        self.assert_refused(BACKUP + JOB, 'backup.window[1].job[2].name')
        self.assert_refused(BACKUP + WINDOW + JOB, 'backup.window[2].name')
        self.assert_refused(BACKUP + TARGET, 'backup.target[2].name')
        check = '[[host.check]]\nname = "a"\ncommand = ["/bin/a"]\n'
        self.assert_refused(BASE + check + check, 'host.check[2].name')
        self.assert_refused(ZONE + BASE + Schedules.WAKE + Schedules.WAKE, 'host.wake.schedule[2].name')
        self.assert_refused(BASE + TCP + self.swap(TCP, '192.0.2.5:3389', '192.0.2.5:3390'), 'front[2].name')
        self.assert_refused(BASE + '[api]\nlisten = "127.0.0.1:1"\n' + Api.TOKEN
                            + self.swap(Api.TOKEN, DIGEST, DIGEST[::-1]), 'api.token[2].name')

    def test_every_front_that_is_accepted_can_wake_the_host(self) -> None:
        longest = max(length for length in range(1, 80) if not refused(self.named('x' * length)))
        self.assert_refused(self.named('x' * (longest + 1)), 'front[1].name')
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder, 'x.sqlite3'), StillClock())
            self.addCleanup(store.close)
            with store.tx() as tx:
                tx.save_operation(Operation(phase=Phase.ASLEEP))
                asked = holds.demand(tx, f'front:{"x" * longest}', 'a connection', explicit=False)
        self.assertEqual(asked.state, 'waiting')

    def named(self, name: str) -> str:
        return BASE + self.swap(TCP, '"desktop"', f'"{name}"')

    def test_names_given_by_others_may_be_longer(self) -> None:
        card = f'[[host.gpu]]\nname = "a"\nmapping = "{"x" * 64}"\n'
        self.assertEqual(refused(BASE + card), ())


class Schedules(Case):
    WAKE = '[[host.wake.schedule]]\nname = "morning"\nat = "07:00"\n'

    def test_a_time_needs_a_zone(self) -> None:
        self.assert_refused(BASE + self.WAKE, 'host.wake.schedule[1].at')
        self.assert_refused(self.swap(BACKUP, ZONE, ''), 'backup.window[1].at')
        self.assertEqual(refused(BASE + self.WAKE + 'time_zone = "UTC"\n'), ())

    def test_bad_times_and_days(self) -> None:
        for line in ('at = "25:00"', 'at = 7', 'at = 07:00:30'):
            with self.subTest(line):
                self.assert_refused(ZONE + BASE + self.swap(self.WAKE, 'at = "07:00"', line),
                                    'host.wake.schedule[1].at')
        for days in ('["noday"]', '[]', '"mon"'):
            with self.subTest(days):
                self.assert_refused(ZONE + BASE + self.WAKE + f'days = {days}\n',
                                    'host.wake.schedule[1].days')

    def test_a_window_that_ends_when_it_starts(self) -> None:
        self.assert_refused(ZONE + BASE + self.WAKE + 'until = "07:00"\n', 'host.wake.schedule[1].until')


class Backups(Case):
    def test_every_job_needs_a_limit(self) -> None:
        self.assert_refused(self.swap(BACKUP, 'max_runtime = "1h"\n', ''),
                            'backup.window[1].job[1].max_runtime')

    def test_a_job_needs_a_known_target_with_a_pinned_host_key(self) -> None:
        self.assert_refused(self.swap(BACKUP, 'target = "database"', 'target = "other"'),
                            'backup.window[1].job[1].target')
        self.assert_refused(self.swap(BACKUP, 'known_hosts_file = "/etc/hostnap/known_hosts"\n', ''),
                            'backup.target[1].known_hosts_file')

    def test_a_window_without_jobs(self) -> None:
        self.assert_refused(ZONE + BASE + WINDOW, 'backup.window[1]')

    def test_jobs_that_wait_for_each_other(self) -> None:
        second = self.swap(JOB, '"dump"', '"copy"')
        self.assert_refused(BACKUP + 'needs = ["dump"]\n', 'backup.window[1].job[1].needs')
        self.assert_refused(BACKUP + 'needs = ["other"]\n', 'backup.window[1].job[1].needs')
        self.assert_refused(BACKUP + 'needs = ["copy"]\n' + second + 'needs = ["dump"]\n',
                            'backup.window[1].job[1].needs', 'backup.window[1].job[2].needs')
        self.assertEqual(refused(BACKUP + second + 'needs = ["dump"]\n'), ())

    def test_a_job_that_needs_a_disabled_one(self) -> None:
        second = self.swap(JOB, '"dump"', '"copy"') + 'needs = ["dump"]\n'
        found = self.assert_refused(BACKUP + 'enabled = false\n' + second, 'backup.window[1].job[2].needs')
        self.assertIn('enabled = false', str(found[0]))
        third = self.swap(JOB, '"dump"', '"other"')
        self.assertEqual(refused(BACKUP + 'enabled = false\n' + second + 'enabled = false\n' + third), ())

    def test_a_window_with_nothing_to_do(self) -> None:
        self.assert_refused(BACKUP + 'enabled = false\n', 'backup.window[1]')

    def test_a_disabled_job_does_not_count_for_the_time(self) -> None:
        text = BACKUP + self.swap(self.swap(JOB, '"dump"', '"old"'), '"1h"', '"2d"') + 'enabled = false\n'
        self.assertEqual(config.parse(text).backup.windows[0].hard_stop_s, 6 * 3600)
        self.assertEqual(refused(self.swap(text, 'at = "02:30"\n', 'at = "02:30"\nhard_stop = "5h"\n')), ())

    def test_a_job_may_start_at_the_last_moment_and_still_end(self) -> None:
        text = self.swap(BACKUP, 'at = "02:30"\n', 'at = "02:30"\nhard_stop = "3h"\n')
        self.assertEqual(refused(self.swap(text, '"1h"', '"25m"')), ())     # 2h30m + 25m + 5m to stop
        found = self.assert_refused(self.swap(text, '"1h"', '"26m"'), 'backup.window[1].job[1].max_runtime')
        self.assertIn('Raise hard_stop', found[0].hint)

    def test_no_window_is_longer_than_four_days(self) -> None:
        guests = ''.join(f'[[host.guest]]\nvmid = {4001 + number}\n' for number in range(10))
        dump = self.swap(DUMP, '[4001]', str([4001 + number for number in range(10)]))
        text = ZONE + BASE + guests + WINDOW + dump + 'max_runtime = "%s"\n'
        found = self.assert_refused(text % '1d', 'backup.window[1].job[1].max_runtime')
        self.assertIn('take 240.8 h for all its guests', found[0].hint)
        self.assertIn('hard_stop is 4d. No window may be longer', found[0].hint)
        many = self.swap(DUMP, '[4001]', str(list(range(4001, 4051))))
        found = refused(text.replace(dump, many) % '2d')
        self.assertIn('take 2404.2 h for', found[0].hint)
        accepted = config.parse(text % '9h')
        self.assertLessEqual(accepted.backup.windows[0].hard_stop_s, 4 * 86400)

    def test_advice_about_windows_that_overlap(self) -> None:
        text = self.swap(BACKUP, '"1h"', '"30h"')
        text = self.swap(text, 'at = "02:30"\n', 'at = "02:30"\ndays = %s\n')
        for days, overlap in (('["mon", "tue", "wed", "thu", "fri", "sat", "sun"]', True),
                              ('["mon", "tue"]', True), ('["sun", "mon"]', True),
                              ('["mon", "wed", "fri"]', False), ('["sat"]', False)):
            with self.subTest(days):
                found = config.advice(config.parse(text % days))
                self.assertEqual('backup.window[1].hard_stop' in [one.path for one in found], overlap)

    def test_a_hard_stop_that_would_give_up_a_healthy_job(self) -> None:
        self.assert_refused(self.swap(BACKUP, 'at = "02:30"\n', 'at = "02:30"\nhard_stop = "3h"\n')
                            .replace('max_runtime = "1h"', 'max_runtime = "3h"'),
                            'backup.window[1].job[1].max_runtime')
        self.assert_refused(self.swap(BACKUP, 'at = "02:30"\n', 'at = "02:30"\nhard_stop = "2h"\n'),
                            'backup.window[1].start_deadline')
        self.assert_refused(self.swap(BACKUP, 'at = "02:30"\n', 'at = "02:30"\nlease = "6h"\n'),
                            'backup.window[1].lease')

    def test_only_services_can_be_started_as_units(self) -> None:
        text = self.swap(BACKUP, 'kind = "command"', 'kind = "unit"')
        for unit in ('backup.timer', 'backup', '-x.service', 'a b.service', '../x.service'):
            with self.subTest(unit):
                self.assert_refused(self.swap(text, 'command = ["dump-database"]', f'unit = "{unit}"'),
                                    'backup.window[1].job[1].unit')

    def test_advice_about_a_queue_that_is_too_long(self) -> None:
        config_ = config.parse(self.swap(BACKUP, '"1h"', '"4h"') + self.swap(JOB, '"dump"', '"copy"'))
        self.assertEqual([one.path for one in config.advice(config_)], ['backup.window[1].job[2]', 'notify'])
        self.assertEqual([one.path for one in config.advice(config.parse(BACKUP))], ['notify'])
        off = config.parse(self.swap(BACKUP, '"1h"', '"4h"') + 'enabled = false\n'
                           + self.swap(JOB, '"dump"', '"copy"'))
        self.assertEqual([one.path for one in config.advice(off)], ['notify'])


class Fronts(Case):
    def test_somebody_must_be_allowed(self) -> None:
        for allow in ('', 'allow = []\n', 'allow = ["everybody"]\n', 'allow = ["192.0.2.1/24"]\n'):
            with self.subTest(allow):
                self.assert_refused(BASE + self.swap(TCP, 'allow = ["192.0.2.0/24"]\n', allow),
                                    'front[1].allow')

    def test_listening_addresses(self) -> None:
        for listen in ('0.0.0.0:3389', '[::]:3389', 'desktop:3389', '192.0.2.5', '192.0.2.5:0'):
            with self.subTest(listen):
                self.assert_refused(BASE + self.swap(TCP, '192.0.2.5:3389', listen), 'front[1].listen')

    def test_a_front_never_takes_the_address_of_the_host(self) -> None:
        self.assert_refused(BASE + self.swap(TCP, '192.0.2.5:3389', '192.0.2.20:3389'), 'front[1].listen')

    def test_a_front_does_not_lead_to_itself(self) -> None:
        self.assert_refused(BASE + self.swap(TCP, '192.0.2.43', '192.0.2.5'), 'front[1].target')

    def test_two_listeners_on_one_port(self) -> None:
        second = self.swap(TCP, '"desktop"', '"other"')
        self.assert_refused(BASE + TCP + second, 'front[2].listen')
        api = '[api]\nlisten = "192.0.2.5:3389"\n' + Api.TOKEN
        self.assert_refused(BASE + TCP + api, 'api.listen')

    def test_waking_on_any_connection_is_only_for_few_machines(self) -> None:
        text = BASE + TCP + 'wake_on = "connect"\n'
        self.assertEqual(refused(text), ())
        self.assert_refused(self.swap(text, '192.0.2.0/24', '10.0.0.0/8'), 'front[1].allow')
        self.assert_refused(self.swap(text, '192.0.2.0/24', '::/0'), 'front[1].allow')
        self.assertEqual(refused(BASE + self.swap(TCP, '192.0.2.0/24', '10.0.0.0/8')), ())

    def test_paths_that_wake(self) -> None:
        text = BASE + self.swap(TCP, '"tcp"', '"http"') + 'wake_paths = ["%s"]\n'
        front = config.parse(text % 'POST /api/run').fronts[0]
        assert isinstance(front, config.HttpFront)
        self.assertEqual(front.wake_paths, (('POST', '/api/run'),))
        for route in ('/api/run', 'HEAD /', 'POST api', 'POST //api', 'POST /a/../b', 'POST /a?b=c',
                      'POST /%2e', 'POST /..'):
            with self.subTest(route):
                self.assert_refused(text.replace('%s', route), 'front[1].wake_paths')

    def test_headers_that_count_as_a_login(self) -> None:
        text = BASE + self.swap(TCP, '"tcp"', '"http"')
        front = config.parse(text).fronts[0]
        assert isinstance(front, config.HttpFront)
        self.assertEqual((front.strip_headers, front.trusted_proxies), ((), ()))
        front = config.parse(text + 'strip_headers = ["X_My_User", "X-Team-*"]\n').fronts[0]
        assert isinstance(front, config.HttpFront)
        self.assertEqual(front.strip_headers, ('x-my-user', 'x-team-*'))
        for name in ('', '*', 'X User', 'X-*-User', 'X-User:', 'X-User\\n'):
            with self.subTest(name):
                self.assert_refused(f'{text}strip_headers = ["{name}"]\n', 'front[1].strip_headers')
        self.assert_refused(text + 'strip_headers = ["X-User", "x_user"]\n', 'front[1].strip_headers')

    def test_a_trusted_proxy_is_somebody_who_is_let_in_and_not_everybody(self) -> None:
        text = BASE + self.swap(TCP, '"tcp"', '"http"')
        for proxy in ('192.0.2.7', '192.0.2.0/28', '192.0.0.0/16'):
            self.assertEqual(refused(f'{text}trusted_proxies = ["{proxy}"]\n'), ())
        for proxy in ('0.0.0.0/0', '::/0', '198.51.100.7', '2001:db8::7'):
            with self.subTest(proxy):
                self.assert_refused(f'{text}trusted_proxies = ["{proxy}"]\n', 'front[1].trusted_proxies')
        tcp = BASE + TCP
        self.assert_refused(f'{tcp}trusted_proxies = ["192.0.2.7"]\n', 'front[1].trusted_proxies')

    def test_two_fronts_for_one_magic_packet(self) -> None:
        front = ('[[front]]\nkind = "wol"\nname = "%s"\nmacs = ["00:00:5E:00:53:01"]\n'
                 'allow = ["192.0.2.0/24"]\n')
        self.assert_refused(BASE + front % 'a' + front % 'b', 'front[2].macs')
        self.assertEqual(refused(BASE + front % 'a' + front % 'b' + 'ports = [7]\n'), ())

    def test_a_front_for_magic_packets_listens_on_port_9(self) -> None:
        front, = config.parse(BASE + '[[front]]\nkind = "wol"\nname = "magic"\nallow = ["192.0.2.0/24"]\n'
                                     'macs = ["00:00:5E:00:53:01"]\n').fronts
        assert isinstance(front, config.WolFront)
        self.assertEqual(front.ports, (9,))

    CARD = '[[host.gpu]]\nname = "card0"\npci = "03:00"\nguests = [4001]\n'

    def test_a_front_can_claim_a_card_for_its_guest(self) -> None:
        base, tcp = BASE + GUEST + self.CARD, TCP + 'guest = 4001\n'
        self.assertIsNone(config.parse(base + tcp).fronts[0].claim_s)
        self.assertEqual(config.parse(base + tcp + 'claim = "30m"\n').fronts[0].claim_s, 1800)
        self.assertEqual(config.parse(base + tcp + 'claim = "2h"\n').fronts[0].claim_s, 7200)
        wol = ('[[front]]\nkind = "wol"\nname = "magic"\nmacs = ["00:00:5E:00:53:01"]\n'
               'allow = ["192.0.2.0/24"]\nguest = 4001\nclaim = "45m"\n')
        self.assertEqual(config.parse(base + wol).fronts[0].claim_s, 2700)

    def test_a_claim_needs_a_guest_and_a_card_that_names_it(self) -> None:
        """A claim is for the cards of the guest the front starts. Without such a guest, or without
        a card for it, the setting would never do anything, and nobody would learn why."""
        self.assert_refused(BASE + TCP + 'claim = "30m"\n', 'front[1].claim')
        self.assert_refused(BASE + GUEST + TCP + 'guest = 4001\nclaim = "30m"\n', 'front[1].claim')
        other = '[[host.guest]]\nvmid = 4002\n'
        self.assert_refused(BASE + GUEST + other + self.CARD + TCP + 'guest = 4002\nclaim = "30m"\n',
                            'front[1].claim')
        self.assertEqual(refused(BASE + GUEST + self.CARD + TCP + 'guest = 4001\nclaim = "30m"\n'), ())

    def test_a_claim_is_a_time_between_a_minute_and_a_day(self) -> None:
        text = BASE + GUEST + self.CARD + TCP + 'guest = 4001\nclaim = "%s"\n'
        for claim in ('30s', '25h', '1d1h', 'soon', '-5m', '1e3s', ''):
            with self.subTest(claim):
                self.assert_refused(text % claim, 'front[1].claim')


class Answering(Case):
    """[[answer.address]]: the addresses the controller answers for while a machine sleeps. The
    claim has no listener without a front that targets it, and the settings have their own rules."""

    ANSWER = '''
[answer]
interface = "end0"
management = "end1"
lan_cidr = "192.0.2.0/24"

[[answer.address]]
address = "192.0.2.41"
mac = "00:00:5E:00:53:01"
'''
    LISTENER = '''
[[front]]
kind = "tcp"
name = "desktop"
listen = "192.0.2.5:3389"
target = "192.0.2.41:3389"
allow = ["192.0.2.0/24"]
'''

    def test_the_defaults_leave_answering_alone(self) -> None:
        answer = config.parse(BASE).answer
        self.assertEqual((answer.interface, answer.management, answer.lan_cidr, answer.table,
                          answer.addresses), (None, None, None, 2070, ()))

    def test_a_good_answer_is_accepted(self) -> None:
        text = BASE + self.ANSWER + self.LISTENER
        self.assertEqual(refused(text), ())
        (entry,) = config.parse(text).answer.addresses
        self.assertEqual(entry.address, '192.0.2.41')
        self.assertEqual(entry.mac, '00:00:5e:00:53:01')
        self.assertIsNone(entry.guest)

    def test_every_address_needs_the_three_settings(self) -> None:
        text = BASE + '\n[answer]\ninterface = "end0"\n\n[[answer.address]]\naddress = "192.0.2.41"\n' \
            + self.LISTENER
        self.assert_refused(text, 'answer.management', 'answer.lan_cidr')

    def test_the_claim_interface_is_not_the_management_interface(self) -> None:
        text = self.ANSWER.replace('management = "end1"', 'management = "end0"')
        self.assert_refused(BASE + text + self.LISTENER, 'answer.interface')

    def test_an_address_is_claimed_once_and_only_once(self) -> None:
        second = '\n[[answer.address]]\naddress = "192.0.2.41"\n'
        self.assert_refused(BASE + self.ANSWER + second + self.LISTENER, 'answer.address[2].address')

    def test_a_claimed_address_is_not_a_listen_address(self) -> None:
        front = ('[[front]]\nkind = "tcp"\nname = "media"\nlisten = "192.0.2.6:80"\n'
                 'target = "192.0.2.5:80"\nallow = ["192.0.2.0/24"]\n')
        text = self.ANSWER.replace('192.0.2.41', '192.0.2.5')
        self.assert_refused(BASE + text + self.LISTENER + front, 'answer.address[1].address')

    def test_two_fronts_cannot_share_a_port_of_a_claimed_address(self) -> None:
        """Each front listens on the claimed address at the port of its target."""
        second = self.LISTENER.replace('name = "desktop"', 'name = "desk2"').replace(
            'listen = "192.0.2.5:3389"', 'listen = "192.0.2.5:3390"')
        self.assert_refused(BASE + self.ANSWER + self.LISTENER + second, 'front[2].target')
        apart = second.replace('target = "192.0.2.41:3389"', 'target = "192.0.2.41:3390"')
        self.assertEqual(refused(BASE + self.ANSWER + self.LISTENER + apart), ())
        # Two fronts for one port of a machine nobody answers for stay allowed.
        self.assertEqual(refused(BASE + self.LISTENER + second), ())

    def test_an_address_nobody_targets_is_refused(self) -> None:
        other = self.LISTENER.replace('target = "192.0.2.41:3389"', 'target = "192.0.2.43:3389"')
        self.assert_refused(BASE + self.ANSWER + other, 'answer.address[1]')

    def test_a_guest_must_be_a_described_guest(self) -> None:
        guest = self.ANSWER.replace('mac = "00:00:5E:00:53:01"', 'mac = "00:00:5E:00:53:01"\nguest = %s')
        self.assert_refused(BASE + GUEST + (guest % 4002) + self.LISTENER, 'answer.address[1].guest')
        self.assertEqual(refused(BASE + GUEST + (guest % 4001) + self.LISTENER), ())

    def test_the_settings_have_their_own_rules(self) -> None:
        for line, bad, path in (
                ('address = "192.0.2.41"', 'address = "not an address"', 'answer.address[1].address'),
                ('address = "192.0.2.41"', 'address = "192.0.2.256"', 'answer.address[1].address'),
                ('mac = "00:00:5E:00:53:01"', 'mac = "00:00:5E:00:53"', 'answer.address[1].mac'),
                ('mac = "00:00:5E:00:53:01"', 'mac = "zz:00:5E:00:53:01"', 'answer.address[1].mac'),
                ('mac = "00:00:5E:00:53:01"', 'mac = "00:00:5E:00:53:01"\nguest = "soon"',
                 'answer.address[1].guest'),
                ('management = "end1"', 'management = ""', 'answer.management'),
                ('interface = "end0"', 'interface = "a-very-long-interface-name"', 'answer.interface'),
                ('[answer]', '[answer]\ntable = 999', 'answer.table'),
                ('[answer]', '[answer]\ntable = 252001', 'answer.table'),
        ):
            with self.subTest(bad):
                self.assert_refused(BASE + self.ANSWER.replace(line, bad) + self.LISTENER, path)


class Api(Case):
    TOKEN = f'[[api.token]]\nname = "x"\nrights = ["read"]\nsha256 = "{DIGEST}"\n'

    def test_the_network_needs_a_token(self) -> None:
        self.assert_refused(BASE + '[api]\nlisten = "192.0.2.5:8420"\n', 'api.listen')
        self.assertEqual(refused(BASE + '[api]\nlisten = "192.0.2.5:8420"\n' + self.TOKEN), ())
        self.assertEqual(refused(BASE + '[api]\nlisten = "127.0.0.1:8420"\n'), ())
        self.assert_refused(BASE + self.TOKEN, 'api.token')

    def test_rights(self) -> None:
        for rights in ('[]', '["root"]', '"read"', '["read", "read"]'):
            with self.subTest(rights):
                self.assert_refused(BASE + '[api]\nlisten = "127.0.0.1:1"\n'
                                    + self.swap(self.TOKEN, '["read"]', rights), 'api.token[1].rights')

    def test_one_token_is_one_user(self) -> None:
        self.assert_refused(BASE + '[api]\nlisten = "127.0.0.1:1"\n' + self.TOKEN
                            + self.swap(self.TOKEN, '"x"', '"y"'), 'api.token[2].sha256')


class Describing(Case):
    def test_value_and_origin(self) -> None:
        found = config.parse(BACKUP + GUEST + '[host.sleep]\nidle = 2700\n')
        shown = {line.path: (line.value, line.origin) for line in config.describe(found)}
        self.assertEqual(shown['host.sleep.idle'], ('45m', 'file'))
        self.assertEqual(shown['host.sleep.traffic_limit'], ('64 KiB/s', 'default'))
        self.assertEqual(shown['host.guest[1].traffic_limit'], ('64 KiB/s', 'host.sleep.traffic_limit'))
        self.assertEqual(shown['backup.window[1].hard_stop'], ('6h', 'derived'))
        self.assertEqual(shown['backup.window[1].days'], ('every day', 'default'))
        self.assertEqual(shown['backup.window[1].time_zone'], ('Europe/Berlin', 'controller.time_zone'))
        self.assertEqual(shown['host.power.driver'], ('ipmi', 'file'))
        self.assertEqual(shown['notify.command'], ('(not set)', 'default'))

    def test_every_setting_is_shown_once_and_explained(self) -> None:
        for path in EXAMPLES.glob('*.toml'):
            lines = config.describe(config.load(path))
            self.assertEqual(len({line.path for line in lines}), len(lines))
            for line in lines:
                self.assertTrue(line.value and line.doc, line.path)

    def test_nothing_can_be_changed_after_loading(self) -> None:
        with self.assertRaises(dataclasses.FrozenInstanceError):
            config.parse(BASE).host.sleep.idle_s = 1  # type: ignore[misc]


class Examples(unittest.TestCase):
    def test_all_load(self) -> None:
        paths = sorted(EXAMPLES.glob('*.toml'))
        self.assertEqual([path.name for path in paths],
                         ['cluster-ipmi-backup.toml', 'gpu-sharing-redfish.toml', 'wake-on-lan.toml'])
        for path in paths:
            with self.subTest(path.name):
                found = config.load(path)
                self.assertEqual([one.path for one in config.advice(found) if one.path != 'notify'], [])

    def test_only_documentation_addresses_and_names(self) -> None:
        allowed = [ipaddress.ip_network(net) for net in ('192.0.2.0/24', '198.51.100.0/24')]
        for path in EXAMPLES.glob('*.toml'):
            text = path.read_text(encoding='utf-8')
            with self.subTest(path.name):
                for address in re.findall(r'\b\d+\.\d+\.\d+\.\d+\b', text):
                    self.assertTrue(any(ipaddress.ip_address(address) in net for net in allowed), address)
                for mac in re.findall(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![:0-9A-Fa-f])', text):
                    if f':{mac}' not in text:   # the end of a fingerprint is no address
                        self.assertTrue(mac.upper().startswith('00:00:5E:00:53:'), mac)
                for name in re.findall(r'\b[a-z0-9-]+\.(?:com|net|org|lan|local|home)\b', text):
                    self.assertTrue(name.startswith('example.'), name)


class SecretFiles(unittest.TestCase):
    GOOD = FileFacts(regular=True, symlink=False, mode=0o600, owner=990)

    def test_the_rules(self) -> None:
        self.assertIsNone(config.secret_file_problem(self.GOOD, 990))
        by_root = dataclasses.replace(self.GOOD, mode=0o400, owner=0)
        self.assertIsNone(config.secret_file_problem(by_root, 990))
        for change in ({'symlink': True}, {'regular': False}, {'owner': 1000}, {'mode': 0o640},
                       {'mode': 0o604}, {'mode': 0o620}, {'mode': 0o601}, {'mode': 0o610}):
            with self.subTest(change):
                found = config.secret_file_problem(dataclasses.replace(self.GOOD, **change), 990)
                self.assertIsInstance(found, BadConfig)

    def test_files_that_others_may_read_but_not_change(self) -> None:
        good = dataclasses.replace(self.GOOD, mode=0o644)
        self.assertIsNone(config.public_file_problem(good, 990))
        self.assertIsNone(config.public_file_problem(dataclasses.replace(good, owner=0), 990))
        for change in ({'mode': 0o664}, {'mode': 0o646}, {'regular': False}, {'owner': 1000}):
            with self.subTest(change):
                self.assertIsNotNone(config.public_file_problem(dataclasses.replace(good, **change), 990))


@unittest.skipUnless(hasattr(os, 'geteuid'), 'needs POSIX file permissions')
class FilesOnDisk(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write(self, name: str, content: bytes, mode: int = 0o600) -> Path:
        path = self.folder / name
        path.write_bytes(content)
        path.chmod(mode)
        return path

    def test_reading_a_secret(self) -> None:
        self.assertEqual(config.read_secret(self.write('a', b'pass word\n')), 'pass word')
        self.assertEqual(config.read_secret(self.write('b', b'secret', 0o400)), 'secret')

    def test_refusals_never_show_the_content(self) -> None:
        good = self.write('good', b'hunter2')
        link = self.folder / 'link'
        link.symlink_to(good)
        pipe = self.folder / 'pipe'
        os.mkfifo(pipe, 0o600)
        bad = [link, pipe, self.folder, self.folder / 'missing', self.write('open', b'hunter2', 0o644),
               self.write('empty', b'\n'), self.write('lines', b'hunter2\nhunter2\n'),
               self.write('binary', b'hunter2\xff'), self.write('long', b'hunter2' * 1000)]
        for path in bad:
            with self.subTest(path.name), self.assertRaises(BadConfig) as caught:
                config.read_secret(path)
            self.assertNotIn('hunter2', f'{caught.exception} {caught.exception.hint}')
            if path == link:
                self.assertIn('the file itself', caught.exception.hint)
            self.assertIn(str(path), str(caught.exception))

    def test_a_configuration_without_a_file_names_only_its_own_files(self) -> None:
        self.assertEqual([one.path for one in config.file_problems(config.parse(BASE))],
                         ['host.proxmox.token_file', 'host.power.password_file'])

    def test_all_files_of_a_configuration_are_looked_at(self) -> None:
        token = self.write('token', b'x')
        password = self.write('ipmi', b'x', 0o640)
        authority = self.write('ca.pem', b'x', 0o666)
        text = (BASE.replace('/etc/hostnap/token', str(token)).replace('/etc/hostnap/ipmi', str(password))
                .replace(f'fingerprints = ["{PIN}"]', f'ca_file = "{authority}"'))
        path = self.write('hostnap.toml', text.encode(), 0o666)
        found = config.file_problems(config.load(path))
        self.assertEqual([one.path for one in found],
                         ['the configuration file', 'host.proxmox.ca_file', 'host.power.password_file'])
        path.chmod(0o640)
        password.chmod(0o600)
        authority.chmod(0o644)
        self.assertEqual(config.file_problems(config.load(path)), ())
        token.unlink()
        self.assertEqual([one.path for one in config.file_problems(config.load(path))],
                         ['host.proxmox.token_file'])

    def in_folder(self, text: str) -> str:
        """The same configuration, with every /etc/hostnap file in the test's folder."""
        for name in re.findall(r'"/etc/hostnap/([^"]+)"', text):
            self.write(name, b'x')
        return text.replace('/etc/hostnap', str(self.folder))

    def paths_at(self, mode: int, loaded: Config) -> set[str]:
        for file in self.folder.iterdir():
            file.chmod(mode)
        return {one.path for one in config.file_problems(loaded)}

    def test_every_setting_that_names_a_file_is_checked_for_what_it_is(self) -> None:
        login = 'user = "x"\nkey_file = "/etc/hostnap/key"\nknown_hosts_file = "/etc/hostnap/known_hosts"\n'
        meter = ('[host.power.meter]\nurl = "http://192.0.2.21"\nmac = "00:00:5E:00:53:21"\n'
                 'password_file = "/etc/hostnap/plug"\n')
        ipmi = (BACKUP + meter + f'[host.ssh]\n{login}'
                '[notify]\nwebhook_url_file = "/etc/hostnap/webhook"\n')
        redfish = HOST + ('[host.power]\ndriver = "redfish"\nurl = "https://192.0.2.30"\nuser = "x"\n'
                          'password_file = "/etc/hostnap/bmc"\nca_file = "/etc/hostnap/ca.pem"\n')
        token = 'host.proxmox.token_file'
        cases = (
            (ipmi, {token, 'host.power.password_file', 'host.power.meter.password_file', 'host.ssh.key_file',
                    'backup.target[1].key_file', 'notify.webhook_url_file'},
             {'host.ssh.known_hosts_file', 'backup.target[1].known_hosts_file'}),
            (redfish, {token, 'host.power.password_file'}, {'host.power.ca_file'}))
        for text, secret, public in cases:
            loaded = config.parse(self.in_folder(text))
            self.assertEqual(self.paths_at(0o600, loaded), set())
            self.assertEqual(self.paths_at(0o644, loaded), secret)
            self.assertEqual(self.paths_at(0o666, loaded), secret | public)

    def test_a_file_of_another_user_can_be_changed_by_that_user(self) -> None:
        text = self.in_folder(BASE.replace(f'fingerprints = ["{PIN}"]', 'ca_file = "/etc/hostnap/ca.pem"'))
        loaded = config.load(self.write('hostnap.toml', text.encode()))
        real: Callable[[os.stat_result], FileFacts] = config._facts
        mine = os.geteuid()
        with mock.patch.object(config, '_facts', lambda found: dataclasses.replace(real(found), owner=4242)):
            with mock.patch('os.geteuid', return_value=4242):
                self.assertEqual(config.file_problems(loaded), ())
            with mock.patch('os.geteuid', return_value=mine):
                self.assertEqual({one.path for one in config.file_problems(loaded)},
                                 {'the configuration file', 'host.proxmox.token_file', 'host.proxmox.ca_file',
                                  'host.power.password_file'})


if __name__ == '__main__':
    unittest.main()
