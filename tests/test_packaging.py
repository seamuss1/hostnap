"""The files around the program: that they fit it, and that they keep their promises.

What needs a real systemd is tested in packaging/test, inside containers.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import ModuleType
from unittest import mock

from hostnap import __version__, cli, client, daemon
from hostnap.config import ControllerConfig
from hostnap.store import MIGRATIONS, Store
from hostnap.system import ProcessRunner, SystemClock
from hostnap.wiring import DATABASE
from tests import test_answer_netns

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / 'packaging'
WORKFLOWS = sorted((ROOT / '.github/workflows').glob('*.yml'))
SCRIPTS = (*(PACKAGING / name for name in ('build-deb.sh', 'install.sh', 'database.sh')),
           *sorted((PACKAGING / 'test').glob('*.sh')), *sorted((ROOT / 'tests').rglob('*.sh')),
           *(path for path in sorted((ROOT / 'tests/acceptance/desk').iterdir()) if not path.suffix),
           *(PACKAGING / 'debian' / name for name in ('preinst', 'postinst', 'prerm', 'postrm')))


def text_of(path: Path) -> str:
    return path.read_bytes().decode()


def module(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    loaded = sys.modules[path.stem] = importlib.util.module_from_spec(spec)     # dataclasses look there
    spec.loader.exec_module(loaded)
    return loaded


def unit(path: Path) -> dict[str, list[str]]:
    """The settings of a unit file, with the section in front: 'Service.User'."""
    found, section = defaultdict(list), ''
    for line in text_of(path).splitlines():
        if line.startswith('['):
            section = line.strip('[]')
        elif line and not line.startswith('#'):
            key, _, value = line.partition('=')
            found[f'{section}.{key}'].append(value)
    return dict(found)


generate = module(PACKAGING / 'generate.py')
addresses = module(PACKAGING / 'ci/check_addresses.py')
placeholders = module(PACKAGING / 'ci/check_placeholders.py')      # it uses check_addresses
release_notes = module(PACKAGING / 'ci/release_notes.py')


class ServiceUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.unit = unit(PACKAGING / 'hostnapd.service')

    def one(self, key: str) -> str:
        [value] = self.unit[key]
        return value

    def test_nothing_starts_without_a_configuration(self) -> None:
        self.assertEqual(self.one('Unit.ConditionPathExists'), str(daemon.DEFAULT_CONFIG))
        self.assertEqual(cli.CONFIG_FILE, daemon.DEFAULT_CONFIG)

    def test_it_is_started_again_for_ever(self) -> None:
        """While the host sleeps, a service that systemd has given up would leave it asleep."""
        self.assertEqual(self.one('Service.Restart'), 'on-failure')
        self.assertEqual(self.one('Unit.StartLimitIntervalSec'), '0')

    def test_a_refused_start_is_tried_again_slowly(self) -> None:
        """The reason may go away by itself, and nobody looks at the controller at that moment."""
        self.assertEqual(self.one('Service.RestartPreventExitStatus'), str(daemon.REFUSED))
        again = next(one for one in self.unit['Service.ExecStopPost'] if 'hostnapd-retry.timer' in one)
        self.assertIn(f'[ "$EXIT_STATUS" != {daemon.REFUSED} ] || ', again)
        self.assertTrue(again.endswith(" restart hostnapd-retry.timer'"), again)
        timer = unit(PACKAGING / 'hostnapd-retry.timer')
        self.assertEqual(timer['Timer.Unit'], ['hostnapd.service'])
        self.assertGreaterEqual(int(timer['Timer.OnActiveSec'][0]), 60)

    def test_the_answers_are_given_back_at_a_stop(self) -> None:
        """A stop or a restart ends the claims at once; without the hook the addresses would sit on
        the claim interface until their leases end."""
        posts = self.unit['Service.ExecStopPost']
        self.assertTrue(any('hostnap answer release' in one for one in posts), posts)

    def test_an_owner_who_stops_it_stops_the_next_try_as_well(self) -> None:
        self.assertEqual(unit(PACKAGING / 'hostnapd-retry.timer')['Unit.PartOf'], ['hostnapd.service'])
        self.assertNotIn('Unit.OnFailure', self.unit)   # that would also start it after a stop that failed

    def test_the_configuration_can_put_the_records_in_another_place(self) -> None:
        self.assertEqual(self.one('Service.ProtectSystem'), 'full')     # "strict" closes every other folder

    def test_the_watchdog_is_more_patient_than_the_daemon_is_slow(self) -> None:
        self.assertEqual(self.one('Service.Type'), 'notify')
        self.assertGreaterEqual(float(self.one('Service.WatchdogSec')), 3 * daemon.REPORT_S)

    def test_a_stop_leaves_time_for_the_step_that_is_under_way(self) -> None:
        self.assertGreater(float(self.one('Service.TimeoutStopSec')),
                           daemon.STOP_WAIT_S + daemon.LINGER_S + 10)
        self.assertEqual(self.one('Service.KillMode'), 'mixed')     # or its ssh would be ended at once

    def test_the_folders_are_those_that_the_program_expects(self) -> None:
        self.assertEqual(Path('/var/lib', self.one('Service.StateDirectory')), ControllerConfig().state_dir)
        self.assertEqual(self.one('Service.StateDirectoryMode'), '0700')
        self.assertEqual(Path('/run', self.one('Service.RuntimeDirectory')),
                         Path(client.DEFAULT_SOCKET).parent)
        self.assertEqual(self.one('Service.User'), cli.SERVICE_USER)

    def test_it_has_only_the_rights_for_low_ports_ping_and_answering(self) -> None:
        rights = {'CAP_NET_BIND_SERVICE', 'CAP_NET_RAW', 'CAP_NET_ADMIN'}
        self.assertEqual(set(self.one('Service.AmbientCapabilities').split()), rights)
        self.assertEqual(set(self.one('Service.CapabilityBoundingSet').split()), rights)
        self.assertEqual(self.one('Service.NoNewPrivileges'), 'yes')

    def test_it_sees_and_changes_little_of_the_machine(self) -> None:
        for key in ('PrivateTmp', 'PrivateDevices', 'ProtectKernelTunables', 'ProtectKernelModules',
                    'ProtectControlGroups', 'RestrictSUIDSGID', 'RestrictNamespaces', 'LockPersonality'):
            self.assertEqual(self.one(f'Service.{key}'), 'yes', key)
        self.assertEqual(self.one('Service.ProtectHome'), 'read-only')
        self.assertIn('AF_NETLINK', self.one('Service.RestrictAddressFamilies').split())   # for "ip"
        self.assertLessEqual(float(self.one('Service.WatchdogSec')), 120)

    def test_the_answerer_socket_is_not_cut_off(self) -> None:
        """The answerer sends its frames through one AF_PACKET socket on the claim interface."""
        self.assertIn('AF_PACKET', self.one('Service.RestrictAddressFamilies').split())

    def test_secrets_do_not_get_into_a_core_dump(self) -> None:
        self.assertEqual(self.one('Service.LimitCORE'), '0')

    def test_nothing_makes_a_check_of_the_owner_wrong_or_the_clock_unreadable(self) -> None:
        for key in ('ProtectProc', 'ProtectClock', 'MemoryDenyWriteExecute', 'PrivateNetwork',
                    'PrivateUsers'):
            self.assertNotIn(f'Service.{key}', self.unit)
        self.assertIn('adjtimex', self.one('Service.SystemCallFilter').split())

    def test_the_file_for_containers_gives_up_the_view_of_the_files_and_nothing_else(self) -> None:
        relaxed = unit(PACKAGING / 'hostnapd-lxc.conf')
        own_view = {key for key in self.unit if key.startswith(('Service.Protect', 'Service.Private'))}
        self.assertEqual(relaxed, {key: ['no'] for key in own_view})


class Generated(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.command = generate.hostnap_command()

    def test_the_manual_has_every_command_and_option(self) -> None:
        manual = generate.manual_of_command(self.command)
        for one in self.command.everything():
            if one.path and not one.commands:
                self.assertIn(f'\n.SS {" ".join(one.path)}\n'.replace('-', '\\-'), manual)
            for option in one.options:
                self.assertIn(option.names[-1].replace('-', '\\-'), manual)
        for path in (daemon.DEFAULT_CONFIG, client.DEFAULT_SOCKET, ControllerConfig().state_dir):
            self.assertIn(str(path).replace('-', '\\-'), manual)
        for name in re.findall(r'\bHOSTNAP_[A-Z_]+', text_of(ROOT / 'src/hostnap/cli.py')):
            self.assertIn(name, manual)

    def test_the_manual_of_the_service_has_its_options(self) -> None:
        manual = generate.manual_of_daemon(generate.hostnapd_command())
        self.assertIn('\\-\\-config', manual)
        self.assertIn('\\-\\-check', manual)

    def test_text_cannot_become_a_command_of_the_manual(self) -> None:
        self.assertEqual(generate.roff(".so x\n'y\na\\b-c"), "\\&.so x\n\\&'y\na\\eb\\-c")

    def test_the_debian_changelog_has_the_version_and_the_day(self) -> None:
        text = generate.debian_changelog(f'# Changes\n\n## {__version__} - 2026-02-03\n',
                                         'Maintainer: A <a@example.org>\n')
        self.assertTrue(text.startswith(f'hostnap ({__version__}) '))
        self.assertTrue(text.endswith('\n -- A <a@example.org>  Tue, 03 Feb 2026 00:00:00 +0000\n'), text)

    def test_a_changelog_for_another_version_stops_the_build(self) -> None:
        with self.assertRaises(SystemExit):
            generate.debian_changelog('## 99.0.0 - 2026-02-03\n', 'Maintainer: A <a@example.org>\n')

    def test_the_changelog_begins_with_this_version(self) -> None:
        self.assertEqual(generate.newest_release(text_of(ROOT / 'CHANGELOG.md'))[0], __version__)

    def test_the_release_notes_are_the_part_about_the_version(self) -> None:
        changelog = '# C\n\n## 0.2.0 - 2026-03-01\n\n- new\n\n## 0.1.0 - 2026-01-01\n\n- old\n'
        notes = release_notes.notes(changelog, '0.2.0', 'owner/name')
        self.assertTrue(notes.startswith('- new\n'))
        self.assertNotIn('old', notes)
        with self.assertRaises(SystemExit):
            release_notes.notes(changelog, '0.3.0', 'owner/name')


class Completion(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.script = Path(folder.name, 'completion')
        cls.script.write_text(generate.completion(generate.hostnap_command()), encoding='utf-8')

    def after(self, *words: str) -> set[str]:
        """What bash offers for the last word."""
        done = subprocess.run(
            ['bash', '-c', '. "$1"; shift; COMP_WORDS=("$@"); COMP_CWORD=$(($# - 1)); compopt() { :; }; '
             '_hostnap; printf "%s\\n" "${COMPREPLY[@]}"', 'bash', str(self.script), 'hostnap', *words],
            capture_output=True, text=True, check=True, timeout=10)
        self.assertEqual(done.stderr, '')
        return set(done.stdout.split())

    def test_commands(self) -> None:
        self.assertEqual(self.after('wa'), {'wake'})
        self.assertEqual(self.after('lease', ''), {'acquire', 'renew', 'release', 'list'})
        self.assertEqual(self.after('--json', '--server', '/x', 'claim', 're'), {'renew', 'release'})

    def test_options_and_their_values(self) -> None:
        self.assertIn('--until-resumed', self.after('pause', '--'))
        self.assertIn('lost-backup', self.after('simulate', '--fault', ''))
        self.assertEqual(self.after('claim', 'acquire', '--gpu', ''), set())
        self.assertNotIn('--json', self.after('claim', 'run', '--gpu', 'card0', '--'))

    def test_behind_two_dashes_stands_any_command(self) -> None:
        self.assertIn('bash', self.after('claim', 'run', '--', 'bas'))


class Addresses(unittest.TestCase):
    def test_addresses_of_somebody_are_found(self) -> None:
        # Put together here, because this file is checked as well.
        for parts in (('10', '1', '2', '3'), ('192', '168', '1', '20'), ('8', '8', '8', '8')):
            self.assertEqual(list(addresses.problems(f'at "{".".join(parts)}:80"')), ['.'.join(parts)])
        for text in (':'.join(('2a00', '1450', '', '1')), ':'.join(('3c', '22', 'fb', '01', '02', '03')),
                     'somebody' + '@' + 'mail.com'):
            self.assertEqual(list(addresses.problems(f'x {text} y')), [text])

    def test_those_for_documentation_are_fine(self) -> None:
        self.assertEqual([], list(addresses.problems(
            '192.0.2.7 198.51.100.0/24 203.0.113.9:80 127.0.2.20 0.0.0.0 255.255.255.255 2001:db8::1 ::1 '
            '00:00:5E:00:53:20 FF:FF:FF:FF:FF:FF a@example.org 12:30:45 1.2.3 xs[::2] Members@odata.count')))

    def test_the_address_that_github_makes_for_an_account_is_fine(self) -> None:
        """The maintainer of the package has one. Mail to it reaches nobody."""
        self.assertEqual([], list(addresses.problems('A <1+a@users.noreply.github.com>')))
        other = 'a' + '@' + 'noreply.github.com'
        self.assertEqual([other], list(addresses.problems(f'A <{other}>')))

    def test_this_repository_has_none(self) -> None:
        for path in addresses.files(ROOT):
            if path.suffix not in addresses.SKIPPED:
                with self.subTest(path=path.relative_to(ROOT)):
                    text = path.read_text(encoding='utf-8', errors='replace')
                    self.assertEqual(list(addresses.problems(text)), [])


class Placeholders(unittest.TestCase):
    def test_a_release_with_one_is_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / 'packaging').mkdir()
            page = root / 'packaging/README.md'
            page.write_text('https://github.com/somebody/hostnap, somebody@example.org')
            self.assertEqual(list(placeholders.problems(root)), [])
            for one in placeholders.PLACEHOLDERS:
                page.write_text(f'\nSee {one}.')
                with self.subTest(one), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(placeholders.main(root), 1)
                self.assertIn(f'README.md:2: {one} stands for', out.getvalue().replace(os.sep, '/'))
        release = text_of(ROOT / '.github/workflows/release.yml')
        self.assertIn('run: python3 packaging/ci/check_placeholders.py', release)
        self.assertRegex(release, r'(?s)  checks:.*?needs: placeholders.*  release:.*?needs: checks')

    def test_none_is_left(self) -> None:
        self.assertEqual(list(placeholders.problems(ROOT)), [])


class Workflows(unittest.TestCase):
    def test_the_job_for_the_real_kernel_cannot_pass_by_skipping(self) -> None:
        self.assertIn('--env HOSTNAP_NETNS=1', text_of(ROOT / '.github/workflows/ci.yml'))
        with mock.patch.object(test_answer_netns, 'can_make_namespaces', return_value=False):
            for wanted, ends in (('1', RuntimeError), ('', unittest.SkipTest)):
                with mock.patch.dict(os.environ, HOSTNAP_NETNS=wanted):
                    try:
                        test_answer_netns.TheRealKernel.setUpClass()
                    except (RuntimeError, unittest.SkipTest) as error:      # a skip would skip this test
                        self.assertIs(type(error), ends)
                    else:
                        self.fail('nothing was missing')

    def test_every_action_is_pinned_to_a_commit(self) -> None:
        """A tag can be moved to other code by whoever takes over the action."""
        self.assertTrue(WORKFLOWS)
        for path in WORKFLOWS:
            for used in re.findall(r'uses: (.+)', text_of(path)):
                if not used.startswith('./'):
                    self.assertRegex(used, r'^[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$')

    def test_every_foreign_image_is_pinned(self) -> None:
        for path in WORKFLOWS:
            for image in re.findall(r'(?:ghcr\.io/|koalaman/|rhysd/)\S+', text_of(path)):
                self.assertRegex(image, r'@sha256:[0-9a-f]{64}$')
        for path in (PACKAGING / 'deb.Dockerfile', PACKAGING / 'demo/Dockerfile'):
            for image in re.findall(r'^FROM (\S+)', text_of(path), re.MULTILINE):
                self.assertRegex(image, r'@sha256:[0-9a-f]{64}$|^scratch$')

    def test_every_shell_script_is_looked_at_by_shellcheck(self) -> None:
        step = text_of(ROOT / '.github/workflows/ci.yml').partition('koalaman/shellcheck')[2]
        words = step.partition('- name:')[0].split()
        for path in SCRIPTS:
            self.assertIn(path.relative_to(ROOT).as_posix(), words)

    def test_the_tools_have_the_same_version_here_and_there(self) -> None:
        here = set(re.findall(r'(?:ruff|mypy)==\S+', text_of(ROOT / 'tests/dev.Dockerfile')))
        self.assertEqual(here, set(re.findall(r'(?:ruff|mypy)==\S+', text_of(WORKFLOWS[0]))))
        self.assertEqual(len(here), 2)

    def test_only_the_release_may_write_and_nothing_runs_foreign_code_with_rights(self) -> None:
        for path in WORKFLOWS:
            text = text_of(path)
            self.assertIn('\npermissions:\n  contents: read\n', text)
            self.assertNotIn('pull_request_target', text)
            self.assertEqual(len(re.findall('persist-credentials: false', text)),
                             len(re.findall('uses: actions/checkout@', text)))
            if path.name != 'release.yml':
                self.assertNotRegex(text, r': write\b')
                self.assertNotIn('secrets.', text)

    def test_the_name_of_a_branch_is_never_part_of_a_script(self) -> None:
        for path in WORKFLOWS:
            for expression in re.findall(r'\$\{\{(.+?)\}\}', text_of(path)):
                self.assertNotRegex(expression, r'github\.(head_ref|event\.(?!_name))')


class Files(unittest.TestCase):
    def test_the_package_brings_what_the_program_cannot_do_without(self) -> None:
        """Without "ip" hostnap cannot see that it runs on another machine than the host, so neither a drill
        nor arming would be possible, and without "ping" the host would never count as off."""
        depends = re.search(r'^Depends: (.+)', text_of(PACKAGING / 'debian/control'), re.MULTILINE)
        assert depends is not None
        self.assertLessEqual({'iproute2', 'iputils-ping', 'tzdata'}, set(depends[1].split(', ')))

    def test_shell_scripts_can_be_read_and_have_unix_line_ends(self) -> None:
        for path in SCRIPTS:
            with self.subTest(path=path.name):
                shell = 'bash' if b'bash' in path.read_bytes().splitlines()[0] else 'sh'
                subprocess.run([shell, '-n', str(path)], check=True, timeout=10)
        for path in (*PACKAGING.rglob('*'), *WORKFLOWS, ROOT / 'CHANGELOG.md', ROOT / '.editorconfig'):
            if path.is_file() and '__pycache__' not in path.parts:
                self.assertNotIn(b'\r', path.read_bytes(), path)

    def test_the_commands_find_the_folder_of_the_package(self) -> None:
        self.assertIn('src/hostnap usr/share/hostnap\n', text_of(PACKAGING / 'debian/hostnap.install'))
        for name in ('hostnap', 'hostnapd'):
            text = text_of(PACKAGING / 'bin' / name)
            # With -I, neither the environment nor the folder one stands in can bring other modules in.
            self.assertTrue(text.startswith('#!/usr/bin/python3 -I\n'))
            self.assertIn("sys.path.insert(0, '/usr/share/hostnap')", text)

    def test_only_a_purge_deletes_what_belongs_to_the_owner(self) -> None:
        for name in ('preinst', 'postinst', 'prerm'):
            self.assertNotIn('rm -rf', text_of(PACKAGING / 'debian' / name))
        _, _, purge = text_of(PACKAGING / 'debian/postrm').partition('if [ "$1" = purge ]; then')
        self.assertIn('rm -rf /etc/hostnap /var/lib/hostnap', purge)


class NewerDatabase(unittest.TestCase):
    """packaging/database.sh, with a configuration and a database in a folder of the test."""
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.configuration, self.usual = self.folder / 'hostnap.toml', self.folder / 'usual'
        self.usual.mkdir()
        script = text_of(PACKAGING / 'database.sh')
        for path, instead in ((daemon.DEFAULT_CONFIG, self.configuration),
                              (ControllerConfig().state_dir, self.usual)):
            self.assertIn(f'"{path}"', script)
            script = script.replace(f'"{path}"', f'"{instead}"')
        self.script = f'runuser() {{ shift 3; "$@"; }}\n{script}'

    def database(self, folder: Path, version: int = 0) -> None:
        Store(folder / DATABASE, SystemClock(ProcessRunner())).close()
        if version:
            with contextlib.closing(sqlite3.connect(folder / DATABASE)) as db:
                db.execute(f'PRAGMA user_version = {version}')

    def install(self, code: int) -> str:
        done = subprocess.run(['sh', '-euc', f'{self.script}\nstop_if_database_is_newer "$0" "$1"',
                               sys.executable, str(len(MIGRATIONS))],
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, code, done.stderr)
        return done.stderr

    def test_a_database_of_a_newer_version_stops_the_installation(self) -> None:
        self.database(self.usual, len(MIGRATIONS) + 1)
        self.assertIn('newer version of hostnap', self.install(1))

    def test_it_is_found_where_the_configuration_says(self) -> None:
        other = self.folder / 'other'
        other.mkdir()
        self.configuration.write_text(f'[controller]\nstate_dir = "{other}"\n')
        self.database(self.usual)
        self.database(other, len(MIGRATIONS) + 1)
        self.install(1)

    def test_a_mistake_in_the_configuration_does_not_hide_it(self) -> None:
        self.configuration.write_text('[controller\n')
        self.database(self.usual, len(MIGRATIONS) + 1)
        self.install(1)

    def test_a_newer_format_counts_before_it_is_in_the_main_file(self) -> None:
        self.database(self.usual)
        with contextlib.closing(sqlite3.connect(self.usual / DATABASE)) as running:
            running.execute(f'PRAGMA user_version = {len(MIGRATIONS) + 1}')
            self.assertGreater((self.usual / f'{DATABASE}-wal').stat().st_size, 0)
            self.install(1)

    def test_everything_that_hostnapd_can_handle_is_no_reason_to_stop(self) -> None:
        self.assertEqual(self.install(0), '')           # nothing there
        self.database(self.usual)
        self.assertEqual(self.install(0), '')           # its own
        (self.usual / DATABASE).write_bytes(b'damaged' * 1000)
        self.assertEqual(self.install(0), '')           # it sets that aside

    def test_the_package_looks_before_it_changes_anything(self) -> None:
        preinst = text_of(PACKAGING / 'debian/preinst')
        self.assertIn('\n#DATABASE#\n', preinst)
        self.assertLess(preinst.index('        stop_if_database_is_newer '), preinst.index(': > /run/'))
        rules = text_of(PACKAGING / 'debian/rules')
        self.assertIn('--define DATABASE=@packaging/database.sh', rules)
        self.assertIn('--define OWN_FORMAT=', rules)


class InstallScript(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.calls = self.folder / 'calls'
        tools = self.folder / 'tools'
        tools.mkdir()
        for tool in ('systemctl', 'useradd', 'groupadd', 'runuser'):
            (tools / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> "{self.calls}"\n')
            (tools / tool).chmod(0o755)
        self.environ = {**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}'}

    def run_script(self, *options: str, code: int = 0, **environ: str) -> str:
        done = subprocess.run(['sh', str(PACKAGING / 'install.sh'), *options], capture_output=True, text=True,
                              env={**self.environ, **environ}, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def below(self, folder: Path) -> set[str]:
        return {str(path.relative_to(folder)) for path in folder.rglob('*') if path.is_file()}

    @unittest.skipIf(Path('/usr/sbin/hostnapd').exists(), 'hostnap is installed here')
    def test_a_dry_run_names_everything_and_changes_nothing(self) -> None:
        places = [Path(one) for one in ('/usr/local', '/etc')]
        before = [sorted(place.rglob('*hostnap*')) for place in places]
        said = self.run_script('--dry-run')
        self.assertEqual([sorted(place.rglob('*hostnap*')) for place in places], before)
        for path in ('/usr/local/lib/hostnap', '/usr/local/bin/hostnap', '/usr/local/sbin/hostnapd',
                     '/etc/systemd/system/hostnapd.service', '/etc/hostnap', 'useradd', 'systemctl enable'):
            self.assertIn(path, said)
        done = self.calls.read_text().splitlines()
        self.assertEqual(done, ['systemctl is-active hostnapd.service'])

    def test_files_for_a_packager_go_below_a_folder_and_can_be_removed_again(self) -> None:
        there = self.folder / 'there'
        self.run_script(DESTDIR=str(there))
        found = self.below(there)
        self.assertIn('usr/local/lib/hostnap/hostnap/engine.py', found)
        self.assertIn('usr/local/share/man/man1/hostnap.1', found)
        self.assertIn("'/usr/local/lib/hostnap'", (there / 'usr/local/bin/hostnap').read_text())
        settings = unit(there / 'etc/systemd/system/hostnapd.service')
        self.assertEqual(settings['Service.ExecStart'], ['/usr/local/sbin/hostnapd'])
        self.assertIn('etc/systemd/system/hostnapd-retry.timer', found)
        self.run_script('--uninstall', DESTDIR=str(there))
        self.assertEqual(self.below(there), set())
        self.assertFalse(self.calls.exists() and 'enable' in self.calls.read_text())

    @unittest.skipUnless(hasattr(os, 'geteuid') and os.geteuid() == 0 and shutil.which('setpriv'),
                         'only root can become somebody else')
    def test_without_root_it_says_so_and_stops(self) -> None:
        self.folder.chmod(0o755)
        done = subprocess.run(
            ['setpriv', '--reuid=65534', '--regid=65534', '--clear-groups', 'sh',
             str(PACKAGING / 'install.sh')],
            capture_output=True, text=True, env=self.environ, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn('sudo', done.stderr)

    def test_the_package_knows_where_this_script_puts_the_service(self) -> None:
        """Otherwise it would go on beside that installation, and have no effect."""
        [daemon_path] = re.findall(r'^daemon=(\S+)', text_of(PACKAGING / 'install.sh'), re.MULTILINE)
        self.assertIn(f'if [ -e {daemon_path} ]; then', text_of(PACKAGING / 'debian/preinst'))

    def test_an_unknown_option_does_nothing(self) -> None:
        self.assertIn('is not known', self.run_script('--unistall', code=1))
        self.assertFalse(self.calls.exists())


if __name__ == '__main__':
    unittest.main()
