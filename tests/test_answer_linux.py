"""The real answerer against a real kernel, told by a made-up one: the claim interface read from
sysfs and procfs, the ``ip`` commands as argv, and the failures the kernel is fond of."""
from __future__ import annotations

import contextlib
import ipaddress
import json
import unittest
from collections.abc import Iterator, Sequence
from pathlib import Path
from unittest import mock

from hostnap import system
from hostnap.config import AnswerConfig
from hostnap.model import HostnapError, Unavailable
from hostnap.ports import Finished

CLAIM = '00:00:5e:00:53:fe'
MANAGEMENT_CARD = '00:00:5e:00:53:fd'
ADDRESS = '192.0.2.41'
CONF = '/proc/sys/net/ipv4/conf'
OTHER = '192.0.2.77'


def answer_config(**changes) -> AnswerConfig:
    fields = {'interface': 'end0', 'management': 'end1',
              'lan_cidr': ipaddress.ip_network('192.0.2.0/24'), 'table': 2070,
              'addresses': ()}
    fields.update(changes)
    return AnswerConfig(**fields)


@contextlib.contextmanager
def fake_files(files: dict[str, str]) -> Iterator[None]:
    """The sysfs and procfs of a test: every path the answerer reads, in one dict."""
    with mock.patch.object(system, '_read_file', side_effect=lambda path: files.get(path)):
        yield


class FakeIpRunner:
    """Answers ``ip``: every call is recorded, and a chosen head of the argv can be told to fail."""

    def __init__(self, fail: dict[tuple[str, ...], object] | None = None,
                 json_answers: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail or {}
        self.json_answers = json_answers or {}

    def run(self, argv: Sequence[str], *, stdin: str = '', env=None, timeout_s: float = 20.0) -> Finished:
        self.calls.append(list(argv))
        answer = next((found for head, found in self.fail.items() if tuple(argv[:len(head)]) == head),
                      None)
        if answer is not None:
            if isinstance(answer, BaseException):
                raise answer
            assert isinstance(answer, Finished)
            return answer
        if argv[:2] == ['ip', '-j']:
            key = ' '.join(argv[2:])
            return Finished(0, self.json_answers.get(key, '[]'), '')
        return Finished(0, '', '')


def up_files(**extra: str) -> dict[str, str]:
    """Two interfaces that are up, with the settings the self-test asks for."""
    files = {
        '/sys/class/net/end0/address': CLAIM.upper(),
        '/sys/class/net/end0/flags': '0x1003',
        '/sys/class/net/end0/type': '1',
        '/sys/class/net/end1/type': '1',
        '/sys/class/net/end1/flags': '0x1003',
        '/sys/class/net/end1/address': MANAGEMENT_CARD,
        '/proc/sys/net/ipv4/conf/all/arp_ignore': '1',
        '/proc/sys/net/ipv4/conf/all/arp_announce': '2',
        '/proc/sys/net/ipv4/conf/all/rp_filter': '0',
        '/proc/sys/net/ipv4/conf/end0/arp_ignore': '8',
        '/proc/sys/net/ipv4/conf/end0/arp_announce': '2',
        '/proc/sys/net/ipv4/conf/end0/rp_filter': '2',
        '/proc/sys/net/ipv4/conf/end1/arp_ignore': '1',
        '/proc/sys/net/ipv4/conf/end1/arp_announce': '0',
    }
    files.update(extra)
    return files


class TheInterface(unittest.TestCase):
    def test_the_claim_card_is_read_from_sys(self) -> None:
        with fake_files(up_files()):
            net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
            self.assertEqual(net.claim_mac(), CLAIM)

    def test_a_missing_claim_interface_is_refused(self) -> None:
        with fake_files({}):
            net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
            with self.assertRaises(HostnapError) as raised:
                net.claim_mac()
        self.assertIn('does not exist', str(raised.exception))

    def test_no_interface_at_all_is_refused(self) -> None:
        net = system.LinuxAnswerNet(answer_config(interface=None), FakeIpRunner())
        with self.assertRaises(HostnapError) as raised:
            net.claim_mac()
        self.assertIn('No claim interface', str(raised.exception))

    def test_our_macs_are_every_ethernet_card(self) -> None:
        with fake_files(up_files()), \
                mock.patch.object(system.os, 'listdir', return_value=['end0', 'end1', 'lo']):
            net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
            self.assertEqual(net.our_macs(), frozenset({CLAIM, MANAGEMENT_CARD}))

    def test_a_failed_listing_of_interfaces_is_refused(self) -> None:
        with mock.patch.object(system.os, 'listdir', side_effect=OSError('no sys')):
            net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
            with self.assertRaises(HostnapError) as raised:
                net.our_macs()
        self.assertIn('could not be listed', str(raised.exception))


class TheSelftest(unittest.TestCase):
    def problems(self, config=None, runner=None, **files: str | None) -> list[str]:
        given = up_files()
        for path, value in files.items():
            if value is None:
                given.pop(path)
            else:
                given[path] = value
        with fake_files(given):
            net = system.LinuxAnswerNet(config or answer_config(), runner or FakeIpRunner())
            return net.selftest()

    def test_a_clean_pair_of_interfaces_passes_and_installs_the_route_of_the_claim_table(self) -> None:
        runner = FakeIpRunner()
        self.assertEqual(self.problems(runner=runner), [])
        self.assertEqual(runner.calls, [
            ['ip', '-4', 'route', 'replace', '192.0.2.0/24', 'dev', 'end0', 'table', '2070']])

    def test_a_table_without_its_three_settings_is_a_problem_not_a_crash(self) -> None:
        for missing in ('interface', 'management', 'lan_cidr'):
            with self.subTest(missing):
                found = self.problems(answer_config(**{missing: None}))
                self.assertEqual(len(found), 1)
                self.assertIn('[answer]', found[0])

    def test_an_interface_that_is_down_or_missing_is_a_problem(self) -> None:
        down = self.problems(**{'/sys/class/net/end0/flags': '0x1002'})
        self.assertIn('end0 does not exist or is down', down[0])
        missing = self.problems(**{'/sys/class/net/end1/flags': None})
        self.assertIn('end1 does not exist or is down', missing[0])

    def test_one_card_address_for_both_interfaces_is_refused(self) -> None:
        found = self.problems(**{'/sys/class/net/end1/address': CLAIM})
        self.assertEqual(len(found), 1)
        self.assertIn('same network card address', found[0])

    def test_each_wrong_setting_is_named(self) -> None:
        for setting, value, named in (
                ('end0/arp_ignore', '2', 'end0.arp_ignore is in effect 2 and must be 8'),
                ('end1/arp_ignore', '8', 'end1.arp_ignore is in effect 8 and must be 1 or 2'),
                ('all/arp_announce', '1', 'end1.arp_announce is in effect 1 and must be 2'),
                ('end0/rp_filter', '1', 'end0.rp_filter is in effect 1 and must be 0 or 2')):
            with self.subTest(setting, value=value):
                found = self.problems(**{f'{CONF}/{setting}': value})
                self.assertEqual(len(found), 1, found)
                self.assertIn(f'net.ipv4.conf.{named}', found[0])

    def test_the_larger_of_all_and_the_interface_counts(self) -> None:
        # "all" at 0 changes nothing: each interface has its own setting.
        self.assertEqual(self.problems(**{f'{CONF}/all/arp_ignore': '0'}), [])
        # The management interface at 0 still has the 1 of "all".
        self.assertEqual(self.problems(**{f'{CONF}/end1/arp_ignore': '0'}), [])
        # A strict "all" is overruled by the claim interface's own 2.
        self.assertEqual(self.problems(**{f'{CONF}/all/rp_filter': '1'}), [])

    def test_the_settings_in_the_example_are_those_that_are_asked_for(self) -> None:
        text = (Path(__file__).parent.parent / 'packaging/60-hostnap-answer.conf').read_text('utf-8')
        # A kernel as it comes, with a strict rp_filter as some distributions set it.
        given = {path: '0' if path.startswith(CONF) else value for path, value in up_files().items()}
        given[f'{CONF}/all/rp_filter'] = '1'
        for line in text.splitlines():
            if line and not line.startswith('#'):
                name, _, value = line.partition('=')
                name = name.strip().replace('.answer0.', '.end0.').replace('.eth0.', '.end1.')
                given['/proc/sys/' + name.replace('.', '/')] = value.strip()
        self.assertEqual(self.problems(**given), [])

    def test_a_management_interface_that_answers_for_other_addresses_is_refused(self) -> None:
        found = self.problems(**{f'{CONF}/all/arp_ignore': '0', f'{CONF}/end1/arp_ignore': '0'})
        self.assertEqual(len(found), 1)
        self.assertIn('net.ipv4.conf.end1.arp_ignore is in effect 0 and must be 1 or 2', found[0])

    def test_a_setting_that_cannot_be_read_is_a_problem(self) -> None:
        found = self.problems(**{'/proc/sys/net/ipv4/conf/end0/arp_ignore': None})
        self.assertEqual(found, ['net.ipv4.conf.end0.arp_ignore cannot be read.'])
        found = self.problems(**{'/proc/sys/net/ipv4/conf/all/arp_announce': 'many'})
        self.assertEqual(len(found), 2, 'on both interfaces')

    def test_a_route_table_that_cannot_be_installed_is_a_problem(self) -> None:
        runner = FakeIpRunner(fail={('ip', '-4', 'route'): Finished(2, '', 'Operation not permitted')})
        found = self.problems(runner=runner)
        self.assertEqual(len(found), 1)
        self.assertIn('Operation not permitted', found[0])

    def test_nothing_is_installed_while_something_is_wrong(self) -> None:
        runner = FakeIpRunner()
        self.assertTrue(self.problems(runner=runner, **{'/proc/sys/net/ipv4/conf/end0/arp_ignore': '1'}))
        self.assertEqual(runner.calls, [])


class TheAddresses(unittest.TestCase):
    SHOWN = '-4 addr show dev end0'

    def setUp(self) -> None:
        self.runner = FakeIpRunner()
        self.net = system.LinuxAnswerNet(answer_config(), self.runner)

    def on_interface(self, *addresses: str) -> None:
        self.runner.json_answers[self.SHOWN] = json.dumps(
            [{'addr_info': [{'family': 'inet', 'local': address, 'prefixlen': 32} for address in addresses]}])

    def test_addresses_reads_what_the_kernel_says(self) -> None:
        self.runner.json_answers[self.SHOWN] = json.dumps([
            {'addr_info': [{'family': 'inet', 'local': ADDRESS, 'prefixlen': 32},
                           {'family': 'inet6', 'local': 'fe80::1'}]},
            {'addr_info': 'not a list'},
            'not a row'])
        self.assertEqual(self.net.addresses(), frozenset({ADDRESS}))

    def test_an_address_is_added_with_a_finite_life_and_kept_out_of_source_selection(self) -> None:
        self.net.add_address(ADDRESS, 27)
        self.assertEqual(self.runner.calls, [
            ['ip', '-4', 'addr', 'add', f'{ADDRESS}/32', 'dev', 'end0', 'noprefixroute',
             'valid_lft', '27', 'preferred_lft', '0'],
            ['ip', '-4', 'rule', 'show', 'from', f'{ADDRESS}/32', 'table', '2070'],
            ['ip', '-4', 'rule', 'add', 'from', f'{ADDRESS}/32', 'table', '2070', 'priority', '2070'],
        ])
        self.assertLess(system.RULE_PRIORITY, 32766, 'before the rule of the main table')

    def test_a_rule_that_is_already_there_is_not_added_again(self) -> None:
        there = Finished(0, f'2070: from {ADDRESS} lookup 2070\n', '')
        self.runner.fail = {('ip', '-4', 'rule', 'show'): there}
        self.net.add_address(ADDRESS, 27)
        self.assertEqual([call[2:4] for call in self.runner.calls], [['addr', 'add'], ['rule', 'show']])

    def test_an_address_the_kernel_refuses_is_a_failure_and_gets_no_rule(self) -> None:
        refused = Finished(2, '', 'RTNETLINK answers: Operation not permitted')
        self.runner.fail = {('ip', '-4', 'addr', 'add'): refused}
        with self.assertRaises(HostnapError) as raised:
            self.net.add_address(ADDRESS, 27)
        self.assertIn('Operation not permitted', str(raised.exception))
        self.assertEqual(len(self.runner.calls), 1)

    def test_a_renewal_gives_the_same_address_a_new_life(self) -> None:
        self.net.renew_address(ADDRESS, 8)
        self.assertEqual(self.runner.calls, [
            ['ip', '-4', 'addr', 'change', f'{ADDRESS}/32', 'dev', 'end0', 'noprefixroute',
             'valid_lft', '8', 'preferred_lft', '0']])

    def test_a_removal_takes_the_rule_and_then_the_address(self) -> None:
        self.net.remove_address(ADDRESS)
        self.assertEqual(self.runner.calls, [
            ['ip', '-4', 'rule', 'del', 'from', f'{ADDRESS}/32', 'table', '2070'],
            ['ip', '-4', 'addr', 'del', f'{ADDRESS}/32', 'dev', 'end0']])

    def test_removing_what_the_kernel_has_already_dropped_is_done(self) -> None:
        self.runner.fail = {('ip', '-4', 'rule', 'del'): Finished(2, '', 'No such file or directory'),
                            ('ip', '-4', 'addr', 'del'): Finished(2, '', 'Cannot assign requested address')}
        self.net.remove_address(ADDRESS)       # the address is not on the interface: nothing is wrong

    def test_a_removal_that_leaves_the_address_is_a_failure(self) -> None:
        self.on_interface(ADDRESS)
        self.runner.fail = {('ip', '-4', 'addr', 'del'): Finished(2, '', 'Operation not permitted')}
        with self.assertRaises(HostnapError) as raised:
            self.net.remove_address(ADDRESS)
        self.assertIn('Operation not permitted', str(raised.exception))

    def test_remove_all_takes_every_address_and_every_rule_of_the_table(self) -> None:
        self.on_interface(ADDRESS, OTHER)
        left = [3]      # rules that point at the table and belong to no address any more

        def rules(argv):
            left[0] -= 1
            return Finished(0 if left[0] >= 0 else 2, '', '')
        runner = self.runner
        original = runner.run

        def run(argv, **options):
            if list(argv[:6]) == ['ip', '-4', 'rule', 'del', 'table', '2070']:
                runner.calls.append(list(argv))
                return rules(argv)
            return original(argv, **options)
        runner.run = run        # type: ignore[method-assign]
        self.net.remove_all()
        dels = [call for call in runner.calls if call[2:4] == ['addr', 'del']]
        self.assertEqual([call[4] for call in dels], [f'{ADDRESS}/32', f'{OTHER}/32'])
        sweeps = [call for call in runner.calls if call[2:6] == ['rule', 'del', 'table', '2070']]
        self.assertEqual(len(sweeps), 4, 'three rules, and the try that found none')

    def test_an_address_that_is_not_canonical_never_reaches_ip(self) -> None:
        for odd in ('192.0.2.041', '192.0.2.41/32', ' 192.0.2.41', '192.0.2.41; reboot', '0xC0.0.2.41', ''):
            with self.subTest(odd):
                for act in (lambda odd=odd: self.net.add_address(odd, 27),
                            lambda odd=odd: self.net.renew_address(odd, 27),
                            lambda odd=odd: self.net.remove_address(odd)):
                    with self.assertRaises(HostnapError):
                        act()
        self.assertEqual(self.runner.calls, [])


class TheFrames(unittest.TestCase):
    class FakeSource:
        def __init__(self) -> None:
            self.sent: list[bytes] = []
            self.frames: list[bytes] = []
            self.closed = False

        def send(self, frame: bytes) -> None:
            self.sent.append(frame)

        def recv(self, timeout_s: float) -> bytes | None:
            return self.frames.pop(0) if self.frames else None

        def close(self) -> None:
            self.closed = True

    def test_one_socket_carries_the_frames(self) -> None:
        net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
        source = self.FakeSource()
        net._source = source
        net.send(b'a frame')
        source.frames.append(b'a who-has')
        self.assertEqual(net.recv(1.0), b'a who-has')
        self.assertEqual(source.sent, [b'a frame'])
        self.assertIs(net._open_source(), source)        # the one socket is kept

    def test_close_ends_the_socket_and_the_next_use_opens_a_new_one(self) -> None:
        net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
        source = self.FakeSource()
        net._source = source
        net.close()
        self.assertTrue(source.closed)
        self.assertIsNone(net._source)
        net.close()                                      # twice is fine

    def test_a_send_that_fails_says_what_to_check(self) -> None:
        net = system.LinuxAnswerNet(answer_config(), FakeIpRunner())
        with (
            mock.patch.object(system.AFPacketSource, 'send',
                              side_effect=Unavailable('no', 'check', sent=False)),
            self.assertRaises(Unavailable),
        ):
            net.send(b'a frame')


class TheIpItself(unittest.TestCase):
    def test_a_program_that_cannot_be_run_is_a_plain_failure(self) -> None:
        runner = FakeIpRunner()
        runner.fail = {('ip', '-j', '-4'): Unavailable('no ip', 'install iproute2', sent=False)}
        net = system.LinuxAnswerNet(answer_config(), runner)
        with self.assertRaises(HostnapError) as raised:
            net.addresses()
        self.assertIn('could not be run', str(raised.exception))
        self.assertIn('iproute2', raised.exception.hint)

    def test_an_answer_that_is_not_json_is_refused(self) -> None:
        runner = FakeIpRunner(json_answers={'-4 addr show dev end0': 'not json at all'})
        net = system.LinuxAnswerNet(answer_config(), runner)
        with self.assertRaises(HostnapError) as raised:
            net.addresses()
        self.assertIn('JSON', str(raised.exception))

    def test_a_failed_command_reports_the_kernel(self) -> None:
        runner = FakeIpRunner(fail={('ip', '-4', 'addr', 'add'): Finished(2, '', 'Device does not exist')})
        net = system.LinuxAnswerNet(answer_config(), runner)
        with self.assertRaises(HostnapError) as raised:
            net.add_address(ADDRESS, 27)
        self.assertIn('Device does not exist', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
