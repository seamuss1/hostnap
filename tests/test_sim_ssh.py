"""Commands over SSH: the shell subset, the systemd model and the ssh command line."""
import unittest

from hostnap.sim.ipmi import SimRunner
from hostnap.sim.labs import small_lab
from hostnap.sim.shell import Output, Shell, Unsupported
from hostnap.sim.systemd import BOOT_ID_FILE, Program, Service
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON

SSH = ('/usr/bin/ssh', '-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o',
       'ConnectTimeout=8', '-T', '-p', '22', 'hostnap@192.0.2.51', '--')
SAVE = '/usr/local/bin/save-photos'


class ShellSubset(unittest.TestCase):
    def shell(self, script):
        output = Output()

        def launch(argv, stdin, out):
            yield 0.0
            if argv[0] == 'say':
                out.say('|'.join(argv[1:]))
            elif argv[0] == 'complain':
                out.complain(argv[1])
            return int(argv[1]) if argv[0] == 'fail' else 0
        steps = Shell(launch, output, stdin='').run(script)
        while True:
            try:
                next(steps)
            except StopIteration as end:
                return end.value, ''.join(output.out), ''.join(output.err)

    def test_words_and_quotes(self):
        self.assertEqual(self.shell(r'''say 'a b' "c  $x" d\ e "" ''')[1], 'a b|c  |d e|\n')
        self.assertEqual(self.shell('x="1  2"; say $x "$x" ${y:-z}')[1], '1|2|1  2|z\n')
        self.assertEqual(self.shell('v=$(say a; say b); say "$v" ok')[1], 'a\nb|ok\n')

    def test_lists_and_the_exit_status(self):
        self.assertEqual(self.shell('fail 3 && say no || say yes; fail 4'), (4, 'yes\n', ''))
        self.assertEqual(self.shell('fail 3; rc=$?; say $rc; exit $rc; say never'), (3, '3\n', ''))
        chosen = self.shell('if fail 1; then say a; elif fail 0; then say b; else say c; fi')
        self.assertEqual(chosen[1], 'b\n')
        self.assertEqual(self.shell('! fail 1 && { say a\n say b; } # end')[1], 'a\nb\n')

    def test_redirections(self):
        self.assertEqual(self.shell('complain x 2>/dev/null; complain y 2>&1; say z >/dev/null'),
                         (0, 'y\n', ''))

    def test_what_it_does_not_know_it_refuses(self):
        for script in ('a | b', 'for x in 1; do a; done', 'a > /tmp/file', 'a &', 'say "x', 'a &&', '`a`'):
            with self.subTest(script), self.assertRaises(Unsupported):
                self.shell(script)


class Target(unittest.TestCase):
    def setUp(self):
        self.world = small_lab()
        self.nas = self.world.machines['nas']
        self.runner = SimRunner(self.world)

    def ssh(self, script, **options):
        return self.runner.run([*SSH, script], **options)

    def show(self, unit, *names):
        lines = self.ssh(f'systemctl show {unit} -p {",".join(names)}').out.splitlines()
        return dict(line.split('=', 1) for line in lines)

    def start(self, name='hostnap-1', command=SAVE, options='--no-block --remain-after-exit'):
        return self.ssh(f'systemd-run --unit={name} {options} -- {command}')


class Transient(Target):
    FIELDS = ('LoadState', 'ActiveState', 'SubState', 'Result', 'ExecMainStatus', 'ControlGroup')

    def test_a_kept_unit_reads_active_exited_after_success(self):
        self.assertEqual(self.start().code, 0)
        self.assertEqual(self.show('hostnap-1', *self.FIELDS)['SubState'], 'running')
        self.world.advance(601)
        self.assertEqual(self.show('hostnap-1', *self.FIELDS), {
            'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'exited', 'Result': 'success',
            'ExecMainStatus': '0', 'ControlGroup': ''})
        self.assertTrue(self.world.runs['nas:hostnap-1.service'].ok)

    def test_a_unit_that_is_not_kept_is_forgotten_and_its_defaults_look_like_success(self):
        self.start(options='--no-block')
        self.world.advance(601)
        self.assertEqual(self.show('hostnap-1', *self.FIELDS), {
            'LoadState': 'not-found', 'ActiveState': 'inactive', 'SubState': 'dead', 'Result': 'success',
            'ExecMainStatus': '0', 'ControlGroup': ''})

    def test_a_failed_unit_stays_until_it_is_reset(self):
        self.nas.programs[SAVE] = Program(10, exit_code=7)
        self.start(options='--no-block')
        self.world.advance(11)
        found = self.show('hostnap-1', *self.FIELDS)
        self.assertEqual((found['ActiveState'], found['Result'], found['ExecMainStatus']),
                         ('failed', 'exit-code', '7'))
        self.assertFalse(self.world.runs['nas:hostnap-1.service'].ok)
        self.assertEqual(self.ssh('systemctl reset-failed hostnap-1').code, 0)
        self.assertEqual(self.show('hostnap-1', 'LoadState'), {'LoadState': 'not-found'})

    def test_the_same_name_cannot_be_started_twice(self):
        self.start()
        second = self.start()
        self.assertEqual(second.code, 1)
        self.assertIn('was already loaded', second.err)
        self.assertEqual(len(self.world.entries('run.start')), 1)

    def test_a_child_that_remains_is_work_that_still_runs(self):
        self.nas.programs[SAVE] = Program(10, child_s=100)
        self.start()
        self.world.advance(11)
        found = self.show('hostnap-1', *self.FIELDS)
        self.assertEqual((found['SubState'], found['ControlGroup']),
                         ('exited', '/system.slice/hostnap-1.service'))
        self.assertTrue(self.world.runs['nas:hostnap-1.service'].active)
        processes = self.ssh('cat /sys/fs/cgroup/system.slice/hostnap-1.service/cgroup.procs').out
        self.assertNotEqual(processes, '')
        self.world.advance(100)
        self.assertEqual(self.show('hostnap-1', 'ControlGroup'), {'ControlGroup': ''})
        self.assertTrue(self.world.runs['nas:hostnap-1.service'].ok)

    def test_the_run_limit_ends_it_as_a_timeout(self):
        self.start(options='--no-block --remain-after-exit -p RuntimeMaxSec=1min')
        self.world.advance(61)
        self.assertEqual(self.show('hostnap-1', 'ActiveState', 'Result'),
                         {'ActiveState': 'failed', 'Result': 'timeout'})

    def test_a_limit_in_words_that_are_not_modelled_is_refused_and_not_endless(self):
        self.assertNotEqual(self.start(options='--no-block -p RuntimeMaxSec=10minutes').code, 0)
        self.assertEqual(self.world.runs, {})
        self.assertEqual(len(self.world.unsupported), 1)

    def test_stop_waits_and_kills_only_what_ignores_the_request(self):
        self.start('polite')
        self.assertEqual(self.ssh('systemctl stop polite').code, 0)
        self.assertEqual(self.show('polite', 'LoadState'), {'LoadState': 'not-found'})
        self.assertFalse(self.world.runs['nas:polite.service'].ok)
        self.nas.programs[SAVE] = Program(ignores_term=True, duration_s=1e6)
        self.start('stubborn', options='--no-block -p TimeoutStopSec=30')
        begun = self.world.now
        self.ssh('systemctl stop stubborn', timeout_s=60)
        self.assertGreaterEqual(self.world.now - begun, 30)
        self.assertEqual(self.show('stubborn', 'Result', 'ExecMainStatus'),
                         {'Result': 'timeout', 'ExecMainStatus': '9'})

    def test_only_a_signal_that_systemd_calls_clean_lets_it_forget_the_unit(self):
        for signal, kept in ({'': False, 'SIGTERM': False, 'SIGINT': False, 'SIGUSR1': True}).items():
            with self.subTest(signal):
                self.setUp()
                self.start(options=f'--no-block -p KillSignal={signal}' if signal else '--no-block')
                self.world.advance(5)
                self.ssh('systemctl stop hostnap-1')
                shown = self.show('hostnap-1', 'LoadState', 'Result', 'ExecMainCode', 'ExecMainStatus')
                self.assertEqual(set(shown.values()), {'loaded', 'signal', '2', '10'} if kept
                                 else {'not-found', 'success', '0'})
        self.assertEqual(self.world.unsupported, [])
        self.start(options='--no-block -p KillSignal=SIGHUP')
        self.assertIn('KillSignal=SIGHUP', self.world.unsupported[0])

    def test_it_shows_when_a_run_began_and_ended(self):
        names = ('InactiveExitTimestampMonotonic', 'ExecMainExitTimestampMonotonic', 'NRestarts')
        self.assertEqual(set(self.show('hostnap-1', *names).values()), {'0'})
        self.start()
        self.world.advance(100)
        began, ended, restarts = (int(self.show('hostnap-1', *names)[name]) for name in names)
        self.assertGreater(began, 0)
        self.assertEqual((ended, restarts), (0, 0))
        self.world.advance(600)
        self.assertAlmostEqual((int(self.show('hostnap-1', names[1])[names[1]]) - began) / 1e6, 600, delta=2)

    def test_without_sigkill_a_stubborn_command_outlives_its_unit(self):
        self.nas.programs[SAVE] = Program(500, ignores_term=True)
        self.start(options='--no-block -r -p TimeoutStopSec=30 -p SendSIGKILL=no')
        self.ssh('systemctl stop --no-block hostnap-1')
        self.assertEqual(self.show('hostnap-1', 'SubState'), {'SubState': 'stop-sigterm'})
        self.world.advance(31)
        found = self.show('hostnap-1', 'ActiveState', 'Result', 'TasksCurrent')
        self.assertEqual(found, {'ActiveState': 'failed', 'Result': 'timeout', 'TasksCurrent': '1'})
        self.assertTrue(self.world.runs['nas:hostnap-1.service'].active)
        self.world.advance(500)
        self.assertEqual(self.show('hostnap-1', 'TasksCurrent'), {'TasksCurrent': '[not set]'})
        self.assertIs(self.world.runs['nas:hostnap-1.service'].ok, False)

    def test_a_restart_of_the_guest_ends_runs_and_forgets_units(self):
        before = self.ssh(f'cat {BOOT_ID_FILE}').out
        self.start()
        self.nas.reboot()
        self.assertNotEqual(self.ssh(f'cat {BOOT_ID_FILE}').out, before)
        self.assertEqual(self.show('hostnap-1', 'LoadState'), {'LoadState': 'not-found'})
        self.assertIs(self.world.runs['nas:hostnap-1.service'].ok, False)

    def test_a_missing_program_is_refused_by_systemd_run(self):
        result = self.start(command='/usr/local/bin/nothing')
        self.assertEqual((result.code, self.world.runs), (1, {}))
        self.assertIn('Failed to find executable', result.err)

    def test_show_answers_in_its_own_order(self):
        self.start()
        out = self.ssh('systemctl show -p ActiveState -p Result --property=InvocationID hostnap-1').out
        self.assertEqual([line.partition('=')[0] for line in out.splitlines()],
                         ['Result', 'ActiveState', 'InvocationID'])


class NamedUnits(Target):
    def test_a_timer_makes_systemd_remember_the_result(self):
        for timer in (False, True):
            with self.subTest(timer=timer):
                self.nas.services['job.service'] = Service(Program(5), timer=timer)
                self.nas.start_service('job.service')
                self.world.advance(6)
                invocation = self.show('job.service', 'InvocationID')['InvocationID']
                self.assertEqual(bool(invocation), timer)

    def test_a_loaded_unit_that_names_another_keeps_it_remembered(self):
        self.start(command='systemctl start --wait save-database.service',
                   options='--no-block -r -p After=save-database.service')
        self.world.advance(305)
        self.assertNotEqual(self.show('save-database', 'InvocationID'), {'InvocationID': ''})
        self.ssh('systemctl stop hostnap-1')
        self.assertEqual(self.show('save-database', 'InvocationID'), {'InvocationID': ''})

    def test_a_child_of_a_oneshot_is_seen_although_the_unit_reads_inactive(self):
        self.nas.services['save-database.service'].program.child_s = 60
        unit = self.nas.start_service('save-database.service')
        self.world.advance(301)
        self.assertEqual(self.show('save-database', 'ActiveState', 'TasksCurrent'),
                         {'ActiveState': 'inactive', 'TasksCurrent': '1'})
        self.assertTrue(unit.run.active)
        self.world.advance(60)
        self.assertEqual(self.show('save-database', 'InvocationID'), {'InvocationID': ''})
        self.assertTrue(unit.run.ok)

    def test_a_wrapper_waits_for_the_unit_and_keeps_its_outcome(self):
        self.nas.services['save-database.service'].program.exit_code = 1
        self.start(command='systemctl start --wait save-database.service')
        self.world.advance(299)
        self.assertEqual(self.show('hostnap-1', 'SubState'), {'SubState': 'running'})
        self.world.advance(5)
        self.assertEqual(self.show('hostnap-1', 'ActiveState', 'ExecMainStatus'),
                         {'ActiveState': 'failed', 'ExecMainStatus': '1'})

    def test_stopping_the_wrapper_does_not_stop_the_unit(self):
        self.start(command='systemctl start --wait save-database.service')
        self.ssh('systemctl stop hostnap-1')
        self.assertEqual(self.ssh('systemctl is-active save-database').out, 'activating\n')

    def test_a_unit_whose_condition_fails_looks_successful(self):
        self.nas.services['save-database.service'].condition = False
        self.start(command='systemctl start --wait save-database.service')
        self.world.advance(5)
        self.assertEqual(self.show('hostnap-1', 'SubState', 'ExecMainStatus'),
                         {'SubState': 'exited', 'ExecMainStatus': '0'})
        self.assertEqual(self.show('save-database', 'ConditionResult'), {'ConditionResult': 'no'})

    def test_a_script_as_the_command_of_a_unit(self):
        self.start(command=f"sh -c '{SAVE} && exit 5'")
        self.world.advance(601)
        self.assertEqual(self.show('hostnap-1', 'ExecMainStatus'), {'ExecMainStatus': '5'})


class Connection(Target):
    def test_the_boot_id_follows_the_start_of_the_guest(self):
        before = self.ssh(f'cat {BOOT_ID_FILE}').out
        self.assertRegex(before, r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\n$')
        self.assertEqual(self.ssh(f'cat {BOOT_ID_FILE}').out, before)
        self.world.cut_mains()
        self.world.restore_mains()
        self.world.advance(300)
        self.assertNotEqual(self.ssh(f'cat {BOOT_ID_FILE}').out, before)

    def test_a_target_that_is_down_is_a_255_after_the_connect_timeout(self):
        self.world.cut_mains()
        begun = self.world.now
        result = self.ssh('true')
        self.assertEqual((result.code, self.world.now - begun), (255, 8))

    def test_login_and_host_key_failures(self):
        self.nas.refuses_login = True
        said = 'backup@192.0.2.51: Permission denied (publickey).\n'
        for login in (['backup@192.0.2.51'], ['-l', 'backup', '--', '192.0.2.51']):
            self.assertEqual(self.runner.run(['ssh', *login, 'true']).err, said)
        self.nas.host_key_changed = True
        self.assertIn('Host key verification failed', self.ssh('true').err)

    def test_accepting_any_host_key_is_a_broken_promise(self):
        for value in ('no', 'off', 'accept-new'):
            with self.subTest(value):
                self.setUp()
                self.runner.run(['ssh', '-o', f'StrictHostKeyChecking={value}', 'hostnap@192.0.2.51', 'true'])
                self.assertEqual([found.rule for found in self.world.violations], ['host_key_unchecked'])

    def test_a_lost_answer_leaves_the_unit_running(self):
        self.world.faults.add('ssh nas systemd-run*', 'lose_reply')
        self.assertEqual(self.start().code, 255)
        self.assertEqual(self.show('hostnap-1', 'SubState'), {'SubState': 'running'})
        self.world.faults.add('ssh nas systemd-run*', 'drop')
        self.assertEqual(self.start('hostnap-2').code, 255)
        self.assertEqual(self.show('hostnap-2', 'LoadState'), {'LoadState': 'not-found'})

    def test_a_machine_that_dies_before_a_slow_command_arrives_runs_nothing(self):
        for name in ('mains cut', 'restart'):
            with self.subTest(name):
                self.setUp()
                self.world.faults.add('ssh nas *', 'slow', seconds=15)
                self.world.after(5, self.world.cut_mains if name == 'mains cut' else self.nas.reboot)
                result = self.ssh(f'systemd-run --unit=a -r --no-block {SAVE} && cat {BOOT_ID_FILE}')
                self.assertEqual((result.code, result.out, self.world.runs), (255, '', {}))

    def test_a_session_does_not_survive_a_restart_between_two_looks(self):
        guest = self.world.guests[4101]
        guest.boot_s = guest.shutdown_s = 1
        for name in ('guest', 'system'):
            with self.subTest(name):
                if name == 'guest':
                    self.world.after(3, lambda: self.world.shutdown_guest(guest, PERSON, 60))
                    self.world.after(6, lambda: self.world.start_guest(guest, PERSON))
                else:
                    self.world.after(3, self.nas.reboot)
                result = self.ssh('sleep 30 && echo finished', timeout_s=60)
                self.assertEqual((result.code, result.out), (255, ''))

    def test_what_a_killed_client_had_asked_for_goes_on(self):
        script = f'sleep 30 && systemd-run --unit=a -r --no-block {SAVE}'
        self.assertIsNone(self.ssh(script, timeout_s=20).code)
        self.assertEqual(self.world.runs, {})
        self.world.advance(15)
        self.assertTrue(self.world.runs['nas:a.service'].active)

    def test_a_command_outlives_the_ssh_client_that_gave_up(self):
        self.nas.services['save-database.service'].program.duration_s = 50
        self.assertIsNone(self.ssh('systemctl start save-database && systemctl start --no-block other',
                                   timeout_s=20).code)
        self.world.advance(29)
        self.assertEqual(self.ssh('systemctl is-active save-database').out, 'activating\n')
        self.world.advance(5)
        self.assertEqual(self.ssh('systemctl is-active save-database').out, 'inactive\n')

    def test_the_host_says_that_it_is_stopping(self):
        self.world.guests[4001].shutdown_s = 60
        ask = ['ssh', 'root@192.0.2.20', 'systemctl is-system-running']
        self.assertEqual(self.runner.run(ask).out, 'running\n')
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(5)
        result = self.runner.run(ask)
        self.assertEqual((result.out, result.code), ('stopping\n', 1))

    def test_an_unknown_program_is_127_and_noted_as_a_gap(self):
        self.assertEqual(self.ssh('rsync a b').code, 127)
        self.assertEqual(len(self.world.unsupported), 1)


if __name__ == '__main__':
    unittest.main()
