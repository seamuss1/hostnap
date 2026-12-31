"""The texts of systemd and ssh in this file were recorded from systemd 257 and OpenSSH 10. Whether the
real ones still say so is tested in tests/contract."""
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from hostnap.model import BadConfig, HostnapError, Refused, Unavailable
from hostnap.ports import Finished
from hostnap.remote import Handle, RemoteHost, Run, RunState, SshTarget, unit_name

BOOT = 'b7e15162-8aed-4a6a-bf71-58809cf4f3c7'
BOOT_ID = BOOT.replace('-', '')
OTHER_BOOT = '5a0c7d1e-0000-4000-8000-0123456789ab'
UNIT = 'hostnap-a1.service'
LIMITS = {'max_runtime_s': 7200.0, 'stop_timeout_s': 300.0}


def show(**changes: str) -> str:
    """``systemctl show`` in systemd's own order. The defaults are those of an unknown unit."""
    fields = {'Result': 'success', 'ExecMainCode': '0', 'ExecMainStatus': '0', 'TasksCurrent': '[not set]',
              'LoadState': 'not-found', 'ActiveState': 'inactive', 'SubState': 'dead', 'Job': '',
              'InvocationID': ''}
    return ''.join(f'{key}={value}\n' for key, value in (fields | changes).items())


# Added to what a unit shows: our own unit ended, and the service began before or after that.
MAIN_ENDED = 'ExecMainExitTimestampMonotonic=5000000\n'
EARLIER, LATER = 'InactiveExitTimestampMonotonic=4000000\n', 'InactiveExitTimestampMonotonic=6000000\n'
LOADED = {'LoadState': 'loaded', 'InvocationID': '55377007cbc644b88402e9e3cecf2b44'}
ABSENT = show()
RUNNING = show(**LOADED, ActiveState='active', SubState='running', TasksCurrent='1')
DONE = show(**LOADED, ActiveState='active', SubState='exited', ExecMainCode='1')
LEFTOVER = show(**LOADED, ActiveState='active', SubState='exited', ExecMainCode='1', TasksCurrent='1')
FAILED = show(**LOADED, ActiveState='failed', SubState='failed', Result='exit-code', ExecMainCode='1',
              ExecMainStatus='7')
TIMED_OUT = show(**LOADED, ActiveState='failed', SubState='failed', Result='timeout', ExecMainCode='2',
                 ExecMainStatus='15')
ENDED_AT_ITS_LIMIT = show(**LOADED, ActiveState='failed', SubState='failed', Result='timeout',
                          ExecMainCode='1')             # it answered SIGTERM with exit status 0
ENDED_FROM_OUTSIDE = show(**LOADED, ActiveState='active', SubState='exited', ExecMainCode='2',
                          ExecMainStatus='15')          # to systemd SIGTERM is a clean end
STUBBORN = show(**LOADED, ActiveState='failed', SubState='failed', Result='timeout', TasksCurrent='2')
FORGOTTEN = show(LoadState='loaded')
SERVICE_RUNS = show(**LOADED, ActiveState='activating', SubState='start', TasksCurrent='1')
SERVICE_DONE = show(**LOADED, ExecMainCode='1')
SERVICE_LEFTOVER = show(**LOADED, ExecMainCode='1', TasksCurrent='1')     # with KillMode=process
QUEUED = show(LoadState='loaded', Job='414')
SKIPPED, BUSY, UNFINISHED = (show(**LOADED, ActiveState='failed', SubState='failed', Result='exit-code',
                      ExecMainCode='1', ExecMainStatus=str(status)) for status in (81, 82, 83))


class FakeSsh:
    """Answers the remote scripts. ``units`` is what ``systemctl show`` prints for each unit."""

    def __init__(self, units: dict[str, str] | None = None, *, boot: str = BOOT, start: int = 0,
                 always: Finished | None = None) -> None:
        self.units = units or {}
        self.boot = boot
        self.start = start
        self.always = always
        self.argv: list[list[str]] = []
        self.limits: list[float] = []

    def run(self, argv, *, stdin='', env=None, timeout_s=20.0):
        self.argv.append(list(argv))
        self.limits.append(timeout_s)
        script = argv[-1]
        if self.always is not None:
            return self.always
        if 'systemd-run' in script:
            return Finished(self.start, f'{self.boot}\n' if self.start == 0 else '', '')
        if 'systemctl show' in script:
            return Finished(0, f'{self.boot}\n{self.units.get(script.split()[-1], ABSENT)}', '')
        return Finished(0, f'{self.boot}\n' if 'boot_id' in script else '', '')

    @property
    def scripts(self) -> list[str]:
        return [argv[-1] for argv in self.argv]

    @property
    def changes(self) -> list[str]:
        return [script for script in self.scripts if 'show' not in script]


def host(ssh: FakeSsh, user: str = 'root') -> RemoteHost:
    return RemoteHost(ssh, SshTarget('titan', '192.0.2.20', user, '/etc/hostnap/id',
                                     '/etc/hostnap/known_hosts'))


class Connection(unittest.TestCase):
    def test_only_the_confirmed_key_and_no_prompt_or_user_settings(self) -> None:
        ssh = FakeSsh()
        self.assertEqual(BOOT_ID, host(ssh).boot_id())
        argv = ssh.argv[0]
        self.assertEqual(['ssh', '-F', '/dev/null'], argv[:3])
        for option in ('BatchMode=yes', 'StrictHostKeyChecking=yes', 'UpdateHostKeys=no',
                       'IdentitiesOnly=yes', 'UserKnownHostsFile=/etc/hostnap/known_hosts',
                       'GlobalKnownHostsFile=/dev/null', 'IdentityFile=/etc/hostnap/id',
                       'PreferredAuthentications=publickey', 'ControlPath=none'):
            self.assertIn(option, argv)
        self.assertEqual(['--', '192.0.2.20'], argv[-3:-1])

    def test_every_connection_has_a_limit(self) -> None:
        ssh = FakeSsh({UNIT: RUNNING})
        target = SshTarget('titan', '192.0.2.20', 'root', '/k', '/h', timeout_s=12.5)
        subject = RemoteHost(ssh, target)
        subject.boot_id()
        subject.stop(subject.start_command('a1', ['true'], **LIMITS))
        self.assertEqual({12.5}, set(ssh.limits))
        options = dict(word.split('=', 1) for word in ssh.argv[0] if '=' in word)
        self.assertTrue(1 <= int(options['ConnectTimeout']) <= 10)
        # A connection that went dead is given up before the limit, with an answer of ssh itself.
        self.assertTrue(1 <= int(options['ServerAliveInterval']) * int(options['ServerAliveCountMax']) <= 12)

    def test_targets_that_ssh_would_misread_are_refused(self) -> None:
        good = {'name': 'titan', 'address': '192.0.2.20', 'user': 'root', 'key_file': '/k',
                'known_hosts_file': '/h'}
        SshTarget(**good)
        for change in ({'address': '-oProxyCommand=x'}, {'user': '-x'}, {'key_file': '/a b'},
                       {'known_hosts_file': '/a%h'}, {'key_file': 'k'}, {'known_hosts_file': '/dev/null /x'}):
            with self.subTest(change), self.assertRaises(BadConfig):
                SshTarget(**good | change)

    def failure(self, code: int | None, err: str = '', out: str = '') -> Unavailable:
        with self.assertRaises(Unavailable) as caught:
            host(FakeSsh(always=Finished(code, out, err))).start_command('a1', ['true'], **LIMITS)
        return caught.exception

    def test_only_a_login_that_failed_proves_that_nothing_ran(self) -> None:
        for err, code in (
                ('No ED25519 host key is known for 192.0.2.20 and you have requested strict checking.\r\n'
                 'Host key verification failed.\r\n', 'pin_mismatch'),
                ('root@192.0.2.20: Permission denied (publickey).\r\n', 'login_refused'),
                ('ssh: connect to host 192.0.2.20 port 22: No route to host\r\n', 'unreachable'),
                ('Connection timed out during banner exchange\r\n', 'unreachable'),
                ('kex_exchange_identification: read: Connection reset by peer\r\n', 'unreachable')):
            with self.subTest(err):
                found = self.failure(255, err)
                self.assertEqual((code, False), (found.code, found.sent))
        for exit_code, err in ((None, ''), (255, ''),
                               (255, 'Connection to 192.0.2.20 closed by remote host.'),
                               (255, 'client_loop: send disconnect: Broken pipe'),
                               (255, 'cat: x: Permission denied')):
            with self.subTest(exit_code=exit_code, err=err):
                self.assertTrue(self.failure(exit_code, err).sent)

    def test_a_key_that_was_never_confirmed_is_not_called_a_wrong_one(self) -> None:
        unknown = self.failure(255, 'No ED25519 host key is known for 192.0.2.20 and you have requested '
                                    'strict checking.\r\nHost key verification failed.\r\n')
        self.assertIn('not confirmed yet', str(unknown))
        self.assertIn('/etc/hostnap/known_hosts', unknown.hint)
        changed = self.failure(255, 'Host key for 192.0.2.20 has changed and you have requested strict '
                                    'checking.\r\nHost key verification failed.\r\n')
        self.assertEqual((changed.code, changed.sent), ('pin_mismatch', False))
        self.assertIn('not the confirmed one', str(changed))

    def test_a_question_gives_its_answer_whatever_its_exit_status(self) -> None:
        answer = Finished(3, 'inactive\n', '')
        self.assertEqual(answer, host(FakeSsh(always=answer)).ask('x'))
        with self.assertRaises(Unavailable):
            host(FakeSsh(always=Finished(255, '', ''))).ask('x')

    def test_a_boot_id_is_never_guessed(self) -> None:
        for out in ('', 'Welcome!\n' + BOOT, BOOT[:-1], 'z' * 32):
            with self.subTest(out), self.assertRaises(Unavailable):
                host(FakeSsh(always=Finished(0, out, ''))).boot_id()

    def test_raw_output_stays_out_of_messages(self) -> None:
        found = self.failure(255, 'ssh: something with a hunter2 in it')
        self.assertNotIn('hunter2', str(found) + found.hint)


class Start(unittest.TestCase):
    def test_a_command_becomes_a_unit_that_keeps_its_result(self) -> None:
        ssh = FakeSsh()
        self.assertEqual(Handle(UNIT, BOOT_ID),
                         host(ssh).start_command('a1', ['pg_dump', '--file', '/var/b k'], **LIMITS))
        words = shlex.split(ssh.scripts[0])
        self.assertEqual('systemd-run', words[0])
        self.assertIn(f'--unit={UNIT}', words)
        for setting in ('RemainAfterExit=yes', 'Type=exec', 'RuntimeMaxSec=7200', 'TimeoutStopSec=300',
                        'SendSIGKILL=no', 'TasksAccounting=yes'):
            self.assertIn(f'--property={setting}', words)
        self.assertNotIn('--collect', words)
        self.assertIn('--no-block', words)
        end = words.index('--')
        self.assertEqual(['pg_dump', '--file', '/var/b k', '&&'], words[end + 1:end + 5])

    def test_arguments_arrive_unchanged(self) -> None:
        ssh = FakeSsh()
        host(ssh).start_command('a1', ['sh', '-c', 'echo "$HOME"; rm \'x\''], **LIMITS)
        words = shlex.split(ssh.scripts[0])
        self.assertIn('echo "$$HOME"; rm \'x\'', words)     # systemd turns $$ back into $

    def test_another_user_gets_sudo_for_systemd_but_not_for_the_command(self) -> None:
        ssh = FakeSsh()
        host(ssh, 'backup1').start_command('a1', ['true'], **LIMITS)
        self.assertTrue(ssh.scripts[0].startswith('sudo -n systemd-run '))
        self.assertIn('--uid=backup1', ssh.scripts[0])

    def test_a_service_is_started_by_a_unit_that_refers_to_it(self) -> None:
        ssh = FakeSsh()
        self.assertEqual(Handle(UNIT, BOOT_ID, 'job.service'),
                         host(ssh, 'backup1').start_service('a1', 'job.service', **LIMITS))
        words = shlex.split(ssh.scripts[0])
        self.assertIn('--property=Before=job.service', words)
        self.assertFalse([word for word in words if 'After=' in word], 'it would wait and look absent')
        self.assertFalse([word for word in words if word.startswith('--uid')], 'only root may start it')

    def test_a_service_with_an_escaped_name_is_the_one_that_is_kept(self) -> None:
        ssh = FakeSsh()
        host(ssh).start_service('a1', 'back\\x2dup.service', **LIMITS)
        # systemd reads "\\\\" as "\\", and a single one it would drop.
        self.assertIn('--property=Before=back\\\\x2dup.service', shlex.split(ssh.scripts[0]))

    def test_our_unit_is_kept_with_the_moment_of_its_end_when_it_is_stopped(self) -> None:
        ssh = FakeSsh()
        host(ssh).start_service('a1', 'job.service', **LIMITS)
        self.assertIn('--property=KillSignal=SIGUSR1', shlex.split(ssh.scripts[0]))
        host(ssh).start_command('a2', ['true'], **LIMITS)
        self.assertNotIn('KillSignal', ssh.scripts[1], 'a command is asked in the usual way')

    def test_a_lost_answer_leaves_the_start_open_and_nothing_is_sent_twice(self) -> None:
        ssh = FakeSsh(always=Finished(None, '', ''))
        with self.assertRaises(Unavailable) as caught:
            host(ssh).start_command('a1', ['true'], **LIMITS)
        self.assertTrue(caught.exception.sent)
        self.assertEqual(1, len(ssh.scripts))

    def test_a_name_that_exists_already_is_the_earlier_request(self) -> None:
        for shown in (RUNNING, DONE, FAILED):
            ssh = FakeSsh({UNIT: shown}, start=1)
            self.assertEqual(Handle(UNIT, BOOT_ID), host(ssh).start_command('a1', ['true'], **LIMITS))
            self.assertEqual(1, sum('systemd-run' in script for script in ssh.scripts))

    def test_a_refused_start_is_an_error_without_the_command(self) -> None:
        with self.assertRaises(HostnapError) as caught:
            host(FakeSsh(start=1)).start_command('a1', ['/no/such', 'private'], **LIMITS)
        self.assertNotIsInstance(caught.exception, Unavailable)
        self.assertNotIn('private', str(caught.exception) + caught.exception.hint)

    def test_a_refused_start_is_not_mistaken_for_a_service_somebody_else_runs(self) -> None:
        ssh = FakeSsh({'job.service': SERVICE_RUNS}, start=1)
        with self.assertRaises(HostnapError):
            host(ssh).start_service('a1', 'job.service', **LIMITS)

    def test_a_refusal_that_cannot_be_settled_stays_open(self) -> None:
        class ThenGone(FakeSsh):
            def run(self, argv, **options):
                if self.argv:
                    self.always = Finished(255, '', 'ssh: connect to host 192.0.2.20: No route')
                return super().run(argv, **options)

        with self.assertRaises(Unavailable) as caught:
            host(ThenGone(start=1)).start_command('a1', ['true'], **LIMITS)
        self.assertTrue(caught.exception.sent)

    def test_names_are_checked(self) -> None:
        self.assertEqual(UNIT, unit_name('a1'))
        for name in ('', '-x', 'a b', 'a/b', 'a.service', 'ä', 'x' * 200):
            with self.subTest(name), self.assertRaises(ValueError):
                unit_name(name)
        for service in ('--all', 'job', 'a b.service', 'job.timer'):
            with self.subTest(service), self.assertRaises(BadConfig):
                host(FakeSsh()).start_service('a1', service, **LIMITS)


class Look(unittest.TestCase):
    def look(self, shown: str, handle: Handle | None = None, *, service: str = ABSENT,
             boot: str = BOOT) -> Run:
        ssh = FakeSsh({UNIT: shown, 'job.service': service}, boot=boot)
        return host(ssh).look(handle or Handle(UNIT, BOOT_ID))

    def test_states_of_a_command(self) -> None:
        for shown, expected in (
                (RUNNING, Run(RunState.RUNNING, BOOT_ID)),
                (DONE, Run(RunState.ENDED, BOOT_ID, 0, 'success')),
                (LEFTOVER, Run(RunState.RUNNING, BOOT_ID)),
                (QUEUED, Run(RunState.RUNNING, BOOT_ID)),       # it will still start
                (FAILED, Run(RunState.ENDED, BOOT_ID, 7, 'exit-code')),
                (SKIPPED, Run(RunState.ENDED, BOOT_ID, 81, 'exit-code')),   # its own status
                (TIMED_OUT, Run(RunState.ENDED, BOOT_ID, None, 'timeout')),
                (ENDED_AT_ITS_LIMIT, Run(RunState.ENDED, BOOT_ID, 0, 'timeout')),
                (ENDED_FROM_OUTSIDE, Run(RunState.ENDED, BOOT_ID, None, 'success')),
                (STUBBORN, Run(RunState.RUNNING, BOOT_ID)),
                (ABSENT, Run(RunState.ABSENT, BOOT_ID))):
            with self.subTest(shown):
                found = self.look(shown)
                self.assertEqual(expected, found)
                self.assertEqual(shown is DONE, found.ok)

    def test_a_good_exit_status_counts_only_when_certainly_nothing_works_any_more(self) -> None:
        good = {**LOADED, 'ActiveState': 'active', 'SubState': 'exited', 'ExecMainCode': '1'}
        self.assertTrue(self.look(show(**good)).ok)
        for changes, expected in (({'TasksCurrent': ''}, RunState.RUNNING),
                                  ({'TasksCurrent': 'unknown'}, RunState.RUNNING),
                                  ({'TasksCurrent': '3'}, RunState.RUNNING),
                                  ({'ActiveState': 'deactivating', 'SubState': 'stop'}, RunState.RUNNING),
                                  ({'InvocationID': ''}, RunState.ABSENT)):
            with self.subTest(changes):
                self.assertEqual(self.look(show(**good | changes)), Run(expected, BOOT_ID))
        untold = show(**good).replace('TasksCurrent=[not set]\n', '')
        with self.assertRaises(Unavailable):
            self.look(untold)

    def test_the_defaults_of_a_forgotten_unit_are_not_a_success(self) -> None:
        self.assertEqual(RunState.ABSENT, self.look(FORGOTTEN).state)

    def test_another_boot_ends_every_run(self) -> None:
        for shown in (ABSENT, RUNNING, DONE):
            self.assertEqual(RunState.REBOOTED, self.look(shown, boot=OTHER_BOOT).state)

    def test_a_run_whose_start_was_lost_is_found_by_name(self) -> None:
        found = self.look(RUNNING, Handle(UNIT))
        self.assertEqual((RunState.RUNNING, BOOT_ID), (found.state, found.boot_id))

    def test_no_clear_answer_is_never_absent(self) -> None:
        for answer in (Finished(None, '', ''), Finished(255, '', ''), Finished(1, BOOT, ''),
                       Finished(0, BOOT + '\n', ''), Finished(0, BOOT + '\nLoadState=not-found\n', ''),
                       Finished(0, ABSENT, '')):
            with self.subTest(answer), self.assertRaises(Unavailable):
                host(FakeSsh(always=answer)).look(Handle(UNIT, BOOT_ID))

    def test_a_service_counts_until_it_has_really_ended(self) -> None:
        started = Handle(UNIT, BOOT_ID, 'job.service')
        for shown, service, expected in (
                (RUNNING, SERVICE_RUNS, RunState.RUNNING),
                (DONE, SERVICE_DONE, RunState.ENDED),
                (DONE, SERVICE_RUNS, RunState.ENDED),       # a later run, started by its own timer
                (DONE, SERVICE_LEFTOVER, RunState.RUNNING),     # it left a child behind that still works
                (BUSY, SERVICE_LEFTOVER, RunState.ENDED),
                (SKIPPED, SERVICE_RUNS, RunState.ENDED),
                (BUSY, SERVICE_RUNS, RunState.ENDED),       # somebody else's run
                (FAILED, SERVICE_RUNS, RunState.RUNNING),       # systemctl may have lost systemd
                (TIMED_OUT, SERVICE_RUNS, RunState.RUNNING),    # our waiting ended, the service did not
                (ABSENT, SERVICE_RUNS, RunState.RUNNING),       # stopping
                (ABSENT, SERVICE_DONE, RunState.ABSENT)):
            with self.subTest(expected=expected, shown=shown):
                self.assertEqual(expected, self.look(shown, started, service=service).state)

    def test_a_later_run_of_the_service_is_not_ours(self) -> None:
        """Not after a failure and not after our limit either. A person may have repaired it."""
        started = Handle(UNIT, BOOT_ID, 'job.service')
        for unit in (FAILED, TIMED_OUT):
            for began, restarts, state in ((LATER, 0, RunState.ENDED), (EARLIER, 0, RunState.RUNNING),
                                           (LATER, 1, RunState.RUNNING)):    # systemd tries it again itself
                with self.subTest(unit=unit, began=began, restarts=restarts):
                    ssh = FakeSsh({UNIT: unit + MAIN_ENDED,
                                   'job.service': f'{SERVICE_RUNS}{began}NRestarts={restarts}\n'})
                    self.assertEqual(state, host(ssh).look(started).state)
                    host(ssh).stop(started)
                    self.assertEqual(state is RunState.RUNNING, bool(ssh.changes))

    def test_without_our_unit_a_service_still_counts_as_work(self) -> None:
        """Somebody removed it, and with it all that tells whose run this is."""
        ssh = FakeSsh({'job.service': SERVICE_RUNS + LATER})
        self.assertEqual(RunState.RUNNING, host(ssh).look(Handle(UNIT, BOOT_ID, 'job.service')).state)

    def test_a_service_somebody_else_started_is_not_adopted(self) -> None:
        lost = Handle(UNIT, '', 'job.service')
        self.assertEqual(RunState.ABSENT, self.look(ABSENT, lost, service=SERVICE_RUNS).state)

    def test_a_run_that_did_nothing_or_was_cut_short_is_no_success(self) -> None:
        for shown, result, code in ((SKIPPED, 'skipped', 81), (BUSY, 'busy', 82),
                                    (UNFINISHED, 'unfinished', None)):
            # Whatever the service does afterwards is not ours.
            for service in (SERVICE_DONE, SERVICE_RUNS, ABSENT):
                found = self.look(shown, Handle(UNIT, BOOT_ID, 'job.service'), service=service)
                self.assertEqual(Run(RunState.ENDED, BOOT_ID, code, result), found)
                self.assertFalse(found.ok)

    def test_service_busy(self) -> None:
        for shown, busy in ((SERVICE_RUNS, True), (SERVICE_DONE, False), (LEFTOVER, True), (ABSENT, False),
                            (QUEUED, True)):
            self.assertIs(busy, host(FakeSsh({'job.service': shown})).service_busy('job.service'))


class Verdict(unittest.TestCase):
    """The script that starts a service, in a real shell with a ``systemctl`` that plays a part."""

    SYSTEMCTL = '''#!/bin/sh
echo "$*" >> calls
[ -e race ] && [ "$(wc -l < calls)" = 2 ] && { echo activating > state; echo cccc > id; }
case "$1 $2 $3" in
    "show --value --property=ActiveState") cat state ;;
    "show --value --property=InvocationID") cat id ;;
    "show --value --property=Result") echo "$RESULT" ;;
    "show --value --property=ExecMainCode") echo "$CODE" ;;
    "reset-failed "*) echo inactive > state ;;
    "start --wait "*) [ -n "$THEN" ] && { echo "$AFTER" > id; echo "$THEN" > state; exit "$STATUS"; }
         grep -q failed state && exit 1    # also if it is skipped
         echo "$AFTER" > id; exit "$STATUS" ;;
    *) exit 99 ;;
esac
'''

    def judge(self, *, state: str = 'inactive', before: str = '', after: str = '', status: int = 0,
              service: str = 'job.service', race: bool = False, result: str = 'success',
              code: str = '1', then: str = '') -> tuple[int, list[str]]:
        """With ``race`` somebody else starts the service after our first question. ``then`` is the state
        of the service after the run."""
        ssh = FakeSsh()
        host(ssh).start_service('a1', service, **LIMITS)
        words = shlex.split(ssh.scripts[0])
        command = words[words.index('--') + 1:words.index('&&')]
        self.assertEqual(['sh', '-c'], command[:2])
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder, 'systemctl')
            program.write_text(self.SYSTEMCTL)
            program.chmod(0o755)
            Path(folder, 'state').write_text(state + '\n')
            Path(folder, 'id').write_text(before + '\n')
            if race:
                Path(folder, 'race').touch()
            done = subprocess.run(
                ['sh', '-c', command[2].replace('$$', '$')], cwd=folder, timeout=10,    # as systemd does
                env={'PATH': f'{folder}:/usr/bin:/bin', 'AFTER': after, 'STATUS': str(status),
                     'RESULT': result, 'CODE': code, 'THEN': then})
            return done.returncode, Path(folder, 'calls').read_text().splitlines()

    def test_a_new_run_that_ended_well_is_a_success(self) -> None:
        for state in ('inactive', 'failed'):
            for before in ('', 'aaaa'):
                self.assertEqual(0, self.judge(state=state, before=before, after='bbbb')[0])

    def test_the_wrapper_waits_for_the_end_of_the_service(self) -> None:
        _, calls = self.judge(after='bbbb', service='job@a\\x2db.service')
        self.assertIn('start --wait job@a\\x2db.service', calls)

    def test_a_start_without_a_new_run_was_skipped(self) -> None:
        for before in ('', 'aaaa'):
            self.assertEqual(81, self.judge(before=before, after=before)[0])
        self.assertEqual(81, self.judge(before='aaaa', after='')[0], 'an id that cannot be read')

    def test_an_old_failure_is_not_reported_as_the_outcome_of_a_skipped_start(self) -> None:
        self.assertEqual(81, self.judge(state='failed', before='aaaa', after='aaaa')[0])

    def test_an_active_service_is_left_alone(self) -> None:
        for state in ('active', 'activating', 'deactivating', 'reloading', ''):
            with self.subTest(state):
                code, calls = self.judge(state=state, before='aaaa', after='bbbb')
                self.assertEqual(82, code)
                self.assertFalse([call for call in calls if call.startswith('start')])

    def test_a_service_that_somebody_starts_at_the_same_moment_is_busy_and_not_skipped(self) -> None:
        self.assertEqual(82, self.judge(before='aaaa', after='cccc', race=True)[0])

    def test_a_run_that_systemctl_calls_good_is_not_always_one(self) -> None:
        for result, code, verdict in (('exec-condition', '0', 81), ('success', '2', 83), ('success', '3', 83),
                                      ('success', '0', 83), ('success', '', 83), ('', '1', 83)):
            with self.subTest(result=result, code=code):
                self.assertEqual(verdict, self.judge(after='bbbb', result=result, code=code)[0])

    def test_a_failure_keeps_its_exit_status(self) -> None:
        for status in (1, 5):
            self.assertEqual(status, self.judge(after='bbbb', status=status)[0])
            self.assertEqual(status, self.judge(after='bbbb', status=status, then='failed')[0])

    def test_a_run_that_a_signal_ended_did_not_fail_by_itself(self) -> None:
        for code in ('2', '3'):
            self.assertEqual(83, self.judge(after='bbbb', status=1, code=code, then='failed')[0])
        for state, code in (('activating', '2'), ('failed', '0')):  # systemd tries again; it never began
            with self.subTest(state=state, code=code):
                self.assertEqual(1, self.judge(after='bbbb', status=1, code=code, then=state)[0])
        self.assertEqual(1, self.judge(before='aaaa', after='aaaa', status=1, code='2', then='failed')[0],
                         'an old run')


class StopAndCleanUp(unittest.TestCase):
    def test_stop_asks_without_waiting_and_the_wrapper_goes_first(self) -> None:
        ssh = FakeSsh({UNIT: RUNNING, 'job.service': SERVICE_RUNS})
        host(ssh).stop(Handle(UNIT, BOOT_ID, 'job.service'))
        # "&&", because without our unit nothing tells whose run it is.
        self.assertEqual([f'systemctl stop --no-block {UNIT} && systemctl stop --no-block job.service'],
                         ssh.changes)

    def test_nothing_is_stopped_when_the_run_is_over(self) -> None:
        for shown in (DONE, FAILED, ABSENT):
            ssh = FakeSsh({UNIT: shown, 'job.service': SERVICE_DONE})
            host(ssh).stop(Handle(UNIT, BOOT_ID, 'job.service'))
            self.assertEqual([], ssh.changes)
        ssh = FakeSsh({UNIT: DONE, 'job.service': SERVICE_RUNS})
        host(ssh).stop(Handle(UNIT, BOOT_ID, 'job.service'))
        self.assertEqual([], ssh.changes, 'the service is in a later run that is not ours')

    def test_clean_up_never_ends_work(self) -> None:
        for shown in (RUNNING, LEFTOVER, STUBBORN):
            ssh = FakeSsh({UNIT: shown})
            with self.assertRaises(Refused):
                host(ssh).clean_up(Handle(UNIT, BOOT_ID))
            self.assertEqual([], ssh.changes)

    def test_clean_up_can_be_repeated(self) -> None:
        for shown, changes in ((DONE, 1), (FAILED, 1), (ABSENT, 0)):
            ssh = FakeSsh({UNIT: shown})
            host(ssh, 'backup1').clean_up(Handle(UNIT, BOOT_ID))
            self.assertEqual(changes, len(ssh.changes))
            self.assertEqual(changes, sum('reset-failed' in script and 'sudo -n' in script
                                          for script in ssh.scripts))


if __name__ == '__main__':
    unittest.main()
