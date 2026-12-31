"""``hostnap.remote`` against a real systemd, and the simulator against the same."""
from __future__ import annotations

import re
import time
import unittest
from collections.abc import Callable
from difflib import unified_diff

from machines import Machine, RealMachine, SimulatedMachine, Work, as_root

from hostnap.model import HostnapError, Refused
from hostnap.remote import Handle, RunState

ABSENT, RUNNING, ENDED, REBOOTED = RunState


class Scenarios:
    """Each is run on both machines. What ``see`` names has to be the answer of the real one."""

    # --- commands

    def ends_well(self, at: Machine) -> None:
        run = at.start(at.command(Work()))
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'success', 0)
        at.host.stop(run)               # nothing is left to be stopped, and the result stays
        at.see(run, ENDED, 'success', 0)
        at.host.clean_up(run)
        at.see(run, ABSENT)
        at.host.clean_up(run)
        at.host.stop(run)

    def fails(self, at: Machine) -> None:
        run = at.start(at.command(Work(1, exit_code=7)))
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 7)
        at.host.clean_up(run)
        at.see(run, ABSENT)

    def is_not_there(self, at: Machine) -> None:
        at.refused(lambda: at.start(['/no/such/program'], attempt='nowhere'), HostnapError)
        at.see(Handle('hostnap-nowhere.service'), ABSENT)

    def is_started_twice(self, at: Machine) -> None:
        work = at.command(Work(2, exit_code=7))
        run = at.start(work, attempt='twice')
        for state in ('it runs', 'it has failed'):
            at.record.append(state)
            again = at.start(at.command(Work(1), 'other'), attempt='twice')
            at.record.append(f'the same: {again == run}')
            at.settle(run)
        at.see(run, ENDED, 'exit-code', 7)

    def was_started_and_the_answer_got_lost(self, at: Machine) -> None:
        """All that is left of it is the name."""
        run = at.start(at.command(Work()))
        lost = Handle(run.unit)
        at.see(lost, RUNNING)
        at.settle(lost)
        at.see(lost, ENDED, 'success', 0)

    def leaves_a_child(self, at: Machine) -> None:
        run = at.start(at.command(Work(0, child_s=4)))
        at.see(run, RUNNING)
        at.refused(lambda: at.host.clean_up(run), Refused)
        at.settle(run)
        at.see(run, ENDED, 'success', 0)

    def fails_and_leaves_a_child(self, at: Machine) -> None:
        run = at.start(at.command(Work(0, exit_code=7, child_s=30)))
        at.wait(1)
        at.see(run, ENDED, 'exit-code', 7)      # systemd has ended the child as well

    def is_stopped(self, at: Machine) -> None:
        run = at.start(at.command(Work(30)))
        at.host.stop(run)
        at.settle(run)
        at.see(run, ABSENT)

    def is_stopped_while_only_a_child_is_left(self, at: Machine) -> None:
        run = at.start(at.command(Work(0, child_s=30)))
        at.see(run, RUNNING)
        at.host.stop(run)
        at.settle(run)
        at.see(run, ABSENT)

    def does_not_stop_when_asked(self, at: Machine) -> None:
        run = at.start(at.command(Work(12, stubborn=True)), stop_s=2)
        at.host.stop(run)
        at.see(run, RUNNING)
        at.wait(6)                      # nobody waits for it any more, and it is not killed
        at.see(run, RUNNING)
        at.host.stop(run)
        at.settle(run)
        at.see(run, ENDED, 'timeout')

    def takes_too_long(self, at: Machine) -> None:
        run = at.start(at.command(Work(30)), limit_s=2)
        at.settle(run)
        at.see(run, ENDED, 'timeout')

    def takes_too_long_and_does_not_stop(self, at: Machine) -> None:
        run = at.start(at.command(Work(12, stubborn=True)), limit_s=2, stop_s=2)
        at.wait(8)
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'timeout')

    def has_a_result_that_outlives_the_limit(self, at: Machine) -> None:
        run = at.start(at.command(Work(0)), limit_s=2)
        at.wait(4)
        at.see(run, ENDED, 'success', 0)

    # --- services

    def service_ends_well(self, at: Machine) -> None:
        service = at.service(Work())
        at.record.append(f'busy: {at.host.service_busy(service)}')
        run = at.start(service)
        at.see(run, RUNNING)
        at.record.append(f'busy: {at.host.service_busy(service)}')
        at.settle(run)
        at.see(run, ENDED, 'success', 0)
        at.service(Work(5, exit_code=1))
        at.somebody_starts(service)     # a later run changes nothing
        at.see(run, ENDED, 'success', 0)
        at.host.stop(run)               # and it is not ours to stop
        at.record.append(f'busy: {at.host.service_busy(service)}')
        at.wait(8)
        at.see(run, ENDED, 'success', 0)
        at.host.clean_up(run)
        at.see(run, ABSENT)

    def service_fails(self, at: Machine) -> None:
        service = at.service(Work(1, exit_code=7))
        run = at.start(service)
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 1)
        at.service(Work(10))
        self.somebody_uses_it_later(at, run, 'exit-code', 1)

    def somebody_uses_it_later(self, at: Machine, run: Handle, result: str, code: int | None = None) -> None:
        """Such a run is not ours: it changes no answer, and hostnap must not stop it."""
        at.somebody_starts(run.service)
        at.wait(1)
        at.see(run, ENDED, result, code)
        at.host.stop(run)
        at.wait(1)
        at.record.append(f'busy: {at.host.service_busy(run.service)}')
        while at.host.service_busy(run.service):
            at.wait(1)
        at.see(run, ENDED, result, code)

    def service_runs_again_after_our_limit(self, at: Machine) -> None:
        service = at.service(Work(5))
        run = at.start(service, limit_s=2)
        at.settle(run)
        at.see(run, ENDED, 'timeout')
        at.service(Work(10))
        self.somebody_uses_it_later(at, run, 'timeout')

    def service_is_stopped_by_somebody(self, at: Machine) -> None:
        """systemd calls that a success, unless the service is a oneshot. It is none of its own failures
        either way."""
        for kind in ('exec', 'oneshot'):
            service = at.service(Work(30), kind=kind)
            run = at.start(service)
            at.wait(1)
            at.somebody_stops(service)
            at.settle(run)
            at.see(run, ENDED, 'unfinished')

    def service_is_skipped(self, at: Machine) -> None:
        run = at.start(at.service(Work(1), possible=False))
        at.settle(run)
        at.see(run, ENDED, 'skipped', 81)

    def service_is_skipped_after_it_had_failed(self, at: Machine) -> None:
        service = at.service(Work(0, exit_code=7))
        run = at.start(service)
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 1)
        at.service(Work(0), possible=False)
        second = at.start(service)
        at.settle(second)
        at.see(second, ENDED, 'skipped', 81)

    def service_of_somebody_else(self, at: Machine) -> None:
        service = at.service(Work(4))
        at.somebody_starts(service)
        at.record.append(f'busy: {at.host.service_busy(service)}')
        run = at.start(service)
        at.wait(1)
        at.see(run, ENDED, 'busy', 82)

    def service_does_not_exist(self, at: Machine) -> None:
        run = at.start('nothing.service')
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 5)

    def service_is_stopped(self, at: Machine) -> None:
        service = at.service(Work(30))
        run = at.start(service)
        at.wait(1)
        at.host.stop(run)
        at.settle(run)
        at.see(run, ENDED, 'signal')
        at.record.append(f'busy: {at.host.service_busy(service)}')
        at.host.clean_up(run)
        at.see(run, ABSENT)

    def service_outlives_the_unit_that_waits_for_it(self, at: Machine) -> None:
        run = at.start(at.service(Work(8)), limit_s=2)
        at.wait(4)
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'timeout')

    def service_leaves_a_child(self, at: Machine) -> None:
        run = at.start(at.service(Work(1, child_s=6)))
        at.wait(2)
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'success', 0)

    def service_with_a_timer(self, at: Machine) -> None:
        """systemd remembers such a service also when no unit of ours refers to it."""
        service = at.service(Work(1), timer=True)
        for _ in range(2):
            run = at.start(service)
            at.settle(run)
            at.see(run, ENDED, 'success', 0)
            at.host.clean_up(run)
            at.see(run, ABSENT)

    def service_is_stopped_while_only_a_child_is_left(self, at: Machine) -> None:
        """Its unit file tells systemd to leave the child alone, so the request changes nothing."""
        run = at.start(at.service(Work(0, child_s=6)))
        at.wait(1)
        at.host.stop(run)
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ABSENT)

    # --- a restart in the middle

    def machine_restarts(self, at: Machine) -> None:
        done, runs = at.start(at.command(Work(0))), at.start(at.command(Work(60), 'long'))
        service = at.start(at.service(Work(60)))
        at.settle(done)
        at.see(runs, RUNNING)
        at.restart()
        for run in (done, runs, service):
            at.see(run, REBOOTED)
        at.see(Handle(runs.unit), ABSENT)       # the answer to the start had been lost
        again = at.start(at.command(Work(0)))
        at.settle(again)
        at.see(again, ENDED, 'success', 0)


# What the simulator is known to get wrong, and what is right. Its test is skipped as long as it does, and
# fails once it does not.
KNOWN_DIFFERENCES = {
    'fails_and_leaves_a_child': 'systemd ends what a failed command leaves behind',
    'service_is_skipped_after_it_had_failed': 'a loaded service keeps the id and exit status of its last run',
    'properties': 'there is a property Job, empty if nothing is queued'}
SCENARIOS = tuple(name for name in vars(Scenarios) if not name.startswith(('_', 'somebody')))


def played(name: str, machine: type[RealMachine] | type[SimulatedMachine]) -> Machine:
    at = machine(name)
    steps: Callable[[Machine], None] = getattr(Scenarios(), name)
    try:
        steps(at)
    except AssertionError as error:
        error.add_note('\n'.join(at.record))
        raise
    return at


class Answers(unittest.TestCase):
    """One test for each scenario. Added below, so that each can be run alone."""

    def play(self, name: str) -> None:
        real = played(name, RealMachine).record
        with self.subTest('the simulator says the same'):
            simulated = played(name, SimulatedMachine).record
            if not any(' Job=' in line for line in simulated):      # that is a difference of its own, below
                real = [re.sub(' Job=.*', '', line) for line in real]
            self.judge(name, '\n'.join(unified_diff(simulated, real, 'simulated', 'real', n=1, lineterm='')))

    def judge(self, name: str, difference: str) -> None:
        """An entry that is no longer needed would hide the next difference in the same scenario."""
        if name not in KNOWN_DIFFERENCES:
            self.assertEqual(difference, '')
        elif difference:
            self.skipTest(f'The simulator is wrong, {KNOWN_DIFFERENCES[name]}:\n{difference}')
        else:
            self.fail(f'The simulator is right about "{name}" now. Take it out of KNOWN_DIFFERENCES.')

    def test_the_simulator_shows_every_property(self) -> None:
        shown = SimulatedMachine('properties').raw('nothing.service')
        self.judge('properties', '' if ' Job=' in shown else shown)

    def test_every_known_difference_belongs_to_a_test(self) -> None:
        self.assertLessEqual(set(KNOWN_DIFFERENCES), {*SCENARIOS, 'properties'})


for _name in SCENARIOS:
    setattr(Answers, f'test_{_name}', lambda self, name=_name: self.play(name))


class OnlyReal(unittest.TestCase):
    """What the simulator does not play."""

    def machine(self) -> RealMachine:
        return RealMachine(self.id().rpartition('test_')[2])

    def test_arguments_arrive_as_they_are(self) -> None:
        at = self.machine()
        words = ['a b', '$HOME', '${HOME}', '$$', '%h', '%%', ';', '', '-x', '"', "'", '\\n', 'ä€', '*', '@x',
                 'two\nlines', '~', '`id`', '#']
        run = at.start(['sh', '-c', 'printf "%s\\0" "$@" > /var/tmp/words', 'sh', *words])
        at.settle(run)
        at.see(run, ENDED, 'success', 0)
        self.assertEqual(as_root('cat /var/tmp/words').split('\0')[:-1], words)

    def test_a_command_that_is_killed(self) -> None:
        at = self.machine()
        run = at.start(['sh', '-c', 'kill -KILL $$'])
        at.settle(run)
        at.see(run, ENDED, 'signal')

    def test_a_command_that_is_ended_by_somebody(self) -> None:
        """For systemd SIGTERM is a clean end, so its result alone would be a success."""
        at = self.machine()
        run = at.start(at.command(Work(30)))
        as_root(f'systemctl kill {run.unit}')
        at.settle(run)
        at.see(run, ENDED, 'success', None)

    def test_a_command_that_calls_its_end_at_the_limit_a_success(self) -> None:
        at = self.machine()
        run = at.start(['sh', '-c', 'trap "exit 0" TERM; sleep 30 & wait'], limit_s=2)
        at.settle(run)
        at.see(run, ENDED, 'timeout', 0)

    def test_a_command_that_notices_that_it_is_stopped(self) -> None:
        for code, expected in ((0, (ABSENT, '', None)), (3, (ENDED, 'exit-code', 3)),
                               (143, (ENDED, 'exit-code', 143))):
            with self.subTest(code):
                at = self.machine()
                run = at.start(['sh', '-c', f'trap "exit {code}" TERM; sleep 30 & wait'],
                               attempt=f'notices-{code}')
                at.wait(0.5)
                at.host.stop(run)
                at.settle(run)
                at.see(run, *expected)

    def test_a_file_that_is_no_program(self) -> None:
        """Older versions of systemd-run refuse it, newer ones let the run fail."""
        at = self.machine()
        try:
            run = at.start(['/etc/hostname'])
        except HostnapError:
            return
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 203)

    def test_a_service_whose_own_condition_command_says_no(self) -> None:
        """Unlike ``ConditionPathExists=``, this gives the service a new invocation id."""
        at = self.machine()
        service = at.service(Work(1))
        as_root(f'mkdir -p /etc/systemd/system/{service}.d')
        at.unit_file(f'{service}.d/condition.conf', '[Service]\nExecCondition=/bin/false\n')
        run = at.start(service)
        at.settle(run)
        at.see(run, ENDED, 'skipped', 81)
        self.assertEqual(at.runs('job'), 0)

    def test_a_service_with_an_escaped_name(self) -> None:
        at = self.machine()
        for name, program, expected in (('good', 'sleep 1', ('success', 0)),
                                        ('bad', 'false', ('exit-code', 1))):
            with self.subTest(name):
                service = f'back\\x2dup-{name}.service'
                at.unit_file(service, f'[Service]\nType=oneshot\nExecStart=/bin/{program}\n')
                run = at.start(service)
                at.settle(run)
                at.see(run, ENDED, *expected)

    def test_a_service_that_systemd_tries_again(self) -> None:
        """We saw it fail, but it is still our work that goes on, and it can be stopped."""
        at = self.machine()
        service = at.service(Work(2, exit_code=1))
        as_root(f'mkdir -p /etc/systemd/system/{service}.d')
        at.unit_file(f'{service}.d/again.conf', '[Service]\nRestart=on-failure\nRestartSec=1\n')
        run = at.start(service)
        at.wait(4.5)
        self.assertEqual(at.runs('job'), 2)
        at.see(run, RUNNING)
        at.host.stop(run)
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 1)
        self.assertFalse(at.host.service_busy(service))

    def test_a_service_that_nobody_waits_for_any_more(self) -> None:
        """Our unit has failed and the service has not, so the service is still ours."""
        at = self.machine()
        service = at.service(Work(30))
        run = at.start(service)
        at.wait(1)
        as_root(f'pkill -f "^systemctl [s]tart --wait {service}"')
        at.wait(1)
        at.see(run, RUNNING)
        at.host.stop(run)
        at.settle(run)
        self.assertFalse(at.host.service_busy(service))
        self.assertFalse(at.host.look(run).ok)

    def test_our_unit_is_removed_while_the_service_works(self) -> None:
        """Nothing is left that tells whose run it is: it counts as work, and is not stopped."""
        at = self.machine()
        service = at.service(Work(8))
        run = at.start(service)
        at.wait(1)
        as_root(f'systemctl stop {run.unit}; systemctl reset-failed {run.unit}')
        at.see(run, RUNNING)
        at.host.stop(run)
        at.wait(1)
        self.assertTrue(at.host.service_busy(service))
        at.settle(run)
        at.see(run, ABSENT)

    def test_a_service_that_has_to_wait_for_another(self) -> None:
        at = self.machine()
        first, second = at.service(Work(4), 'first'), at.service(Work(1), 'second')
        as_root(f'mkdir -p /etc/systemd/system/{second}.d')
        at.unit_file(f'{second}.d/order.conf', f'[Unit]\nAfter={first}\n')
        at.somebody_starts(first)
        run = at.start(second)
        self.assertTrue(at.host.service_busy(second))
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'success', 0)
        self.assertEqual(at.runs('second'), 1)

    def test_a_service_that_remains_active_only_reaches_the_limit(self) -> None:
        at = self.machine()
        service = at.service(Work(0))
        as_root(f'mkdir -p /etc/systemd/system/{service}.d')
        at.unit_file(f'{service}.d/remain.conf', '[Service]\nRemainAfterExit=yes\n')
        run = at.start(service, limit_s=3)
        at.wait(1)
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'timeout')
        self.assertFalse(at.host.service_busy(service))
        again = at.start(service)
        at.wait(1)
        at.see(again, ENDED, 'busy', 82)
        self.assertEqual(at.runs('job'), 1)

    def test_a_service_that_a_timer_starts_all_the_time(self) -> None:
        """Each of our runs is either a whole run of the service or started nothing."""
        at = self.machine()
        service = at.service(Work(1))
        name = service.removesuffix('.service')
        as_root(f'mkdir -p /etc/systemd/system/{service}.d')
        at.unit_file(f'{service}.d/often.conf', '[Unit]\nStartLimitIntervalSec=0\n')
        at.unit_file(f'{name}.timer', '[Timer]\nOnCalendar=*:*:0/2\nAccuracySec=1ms\n')
        as_root(f'systemctl start {name}.timer')
        self.addCleanup(as_root, f'systemctl stop {name}.timer')
        found = set()
        for number in range(12):
            time.sleep(0.17 * (number % 6))
            run = at.start(service)
            at.settle(run)
            seen = at.host.look(run)
            self.assertIn((seen.state, seen.result), {(ENDED, 'success'), (ENDED, 'busy')})
            found.add(seen.result)
        self.assertEqual(found, {'success', 'busy'}, 'one of the two never happened')

    def test_a_service_that_is_forbidden(self) -> None:
        at = self.machine()
        as_root('systemctl mask --runtime forbidden.service')
        run = at.start('forbidden.service')
        at.settle(run)
        at.see(run, ENDED, 'exit-code', 1)

    def test_a_power_cut(self) -> None:
        at = self.machine()
        run = at.start(at.command(Work(60)))
        at.see(run, RUNNING)
        at.restart('cut the power')
        at.see(run, REBOOTED)
        at.see(Handle(run.unit), ABSENT)
        self.assertEqual(at.runs(), 1)


class AnotherUser(unittest.TestCase):
    """A login that is not root and may use only systemd-run and systemctl through sudo."""

    def test_a_command_runs_as_the_user(self) -> None:
        at = RealMachine('user', 'backup1')
        run = at.start(['sh', '-c', 'id -un > /var/tmp/user; sleep 2'])
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'success', 0)
        self.assertEqual(as_root('cat /var/tmp/user').strip(), 'backup1')
        at.host.clean_up(run)
        at.see(run, ABSENT)
        stopped = at.start(['sleep', '30'])
        at.host.stop(stopped)
        at.settle(stopped)
        at.see(stopped, ABSENT)

    def test_a_service_runs_as_its_unit_says(self) -> None:
        at = RealMachine('user_service', 'backup1')
        run = at.start(at.service(Work(2)))
        at.see(run, RUNNING)
        at.settle(run)
        at.see(run, ENDED, 'success', 0)
        self.assertEqual(at.runs('job'), 1)

    def test_without_the_right_to_use_sudo_nothing_starts(self) -> None:
        as_root('mv /etc/sudoers.d/backup1 /root/')
        self.addCleanup(as_root, 'mv /root/backup1 /etc/sudoers.d/')
        at = RealMachine('user_refused', 'backup1')
        with self.assertRaisesRegex(HostnapError, 'did not start') as caught:
            at.start(['true'], attempt='refused')
        self.assertIn('sudo', caught.exception.hint)
        at.see(Handle('hostnap-refused.service'), ABSENT)


if __name__ == '__main__':
    unittest.main()
