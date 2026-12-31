"""The owner's own programs at four fixed moments, run one in a tick and judged by their exit alone.

These tests hold the ``HookRunner`` to its word: what it runs, what it records, what it tells a
person of, and what it deletes when the operation is over. The engine's use of the four moments is
tested in ``test_engine``.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from hostnap import hooks
from hostnap.config import HostConfig, parse
from hostnap.model import HookMoment, Unavailable
from hostnap.ports import Finished
from hostnap.store import Store

NOON = 1_800_000_000.0
IN_MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None

BASE = '''
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://atlas.example.net:8006"]
token_file = "/etc/hostnap/token"
system_trust = true
[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/bmc"
[[host.guest]]
vmid = 4001
[[host.guest]]
vmid = 4101
'''


class FakeClock:
    def __init__(self) -> None:
        self.wall = NOON

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return 1000.0

    def boot_id(self) -> str:
        return 'boot-1'

    def synchronised(self) -> bool:
        return True


class FakeRunner:
    """Stands in for the machine's processes. Every call is remembered; each answer comes from a list.
    An entry that is an exception is raised, as when a program cannot be started."""
    def __init__(self, answers: list[Any] | None = None) -> None:
        self.answers = list(answers or [])
        self.calls: list[tuple[tuple[str, ...], str, dict[str, str], float]] = []

    def run(self, argv, *, stdin: str = '', env=None, timeout_s: float = 20.0) -> Finished:
        self.calls.append((tuple(argv), stdin, dict(env or {}), timeout_s))
        answer = self.answers.pop(0) if self.answers else Finished(0, '', '')
        if isinstance(answer, BaseException):
            raise answer
        return answer


def host_with(*hook_lines: str) -> HostConfig:
    return parse(BASE + ''.join(hook_lines)).host


def hook(moment: str, name: str, *, guest: int | None = None, timeout: str | None = None,
         command: str = '/usr/local/bin/my-hook') -> str:
    lines = ['[[host.hook]]', f'moment = "{moment}"', f'name = "{name}"', f'command = ["{command}"]']
    if guest is not None:
        lines.append(f'guest = {guest}')
    if timeout is not None:
        lines.append(f'timeout = "{timeout}"')
    return '\n'.join(lines) + '\n'


class HooksCase(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(self.folder.cleanup)
        self.stores: list[Store] = []
        self.addCleanup(self._close_all)
        self.count = 0
        self.clock = FakeClock()
        self.runner = FakeRunner()
        self._open_store()

    def _close_all(self) -> None:
        for store in self.stores:
            store.close()

    def _open_store(self) -> None:
        self.count += 1
        self.path = Path(self.folder.name) / f'hostnap-{self.count}.sqlite3'
        self.store = Store(self.path, self.clock)
        self.stores.append(self.store)

    def fresh(self, *answers: Any) -> None:
        """A new database and a runner that gives these answers, for a scenario that must start
        from nothing: the records of one run are no verdict for the next."""
        self._open_store()
        self.runner = FakeRunner(list(answers))

    def runner_for(self, host: HostConfig) -> hooks.HookRunner:
        return hooks.HookRunner(host, self.runner, self.store)

    def record(self, moment: str, guest: int | None, op: str, name: str) -> dict[str, Any] | None:
        with self.store.read() as tx:
            return tx.get(hooks.key(moment, guest, op, name))

    def put(self, moment: str, guest: int | None, op: str, name: str, state: str, lost: int = 0) -> None:
        """A record as if a crash had left it, without running the program."""
        with self.store.tx() as tx:
            tx.put(hooks.key(moment, guest, op, name),
                   {'moment': moment, 'guest': guest, 'name': name, 'op': op,
                    'state': state, 'at': NOON, 'detail': '', 'lost': lost})

    def hook_rows(self) -> list[str]:
        with self.store.read() as tx:
            return sorted(row['key'] for row in tx.query("SELECT key FROM meta WHERE key LIKE 'hook:%'"))

    def causes(self) -> list[str]:
        with self.store.read() as tx:
            return [event.cause for event in tx.events_after(0)]


class TheVerdict(HooksCase):
    def test_a_hook_verdict_is_its_exit_status_and_never_its_output(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        # A program that ends well, whatever it printed, is done; what it printed is nowhere.
        self.fresh(Finished(0, 'all is well\n', 'a warning\n'))
        verdict = self.runner_for(host).step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookPassed)
        saved = self.record('before-drain', None, '', 'gate')
        self.assertEqual(saved['state'], 'done')
        self.assertNotIn('all is well', str(saved))
        self.assertNotIn('a warning', str(saved))

        # Any other exit is the failure of the moment, and the reason names the exit, not the output.
        self.fresh(Finished(3, 'boom\n', ''))
        verdict = self.runner_for(host).step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertIn('exit code 3', verdict.reason)
        self.assertNotIn('boom', verdict.reason)

    def test_a_timeout_is_the_failure_of_the_moment(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        self.runner = FakeRunner([Finished(None, '', '')])          # killed at the time limit
        verdict = self.runner_for(host).step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertIn('did not finish', verdict.reason)

    def test_a_program_that_cannot_be_started_is_the_failure_of_the_moment(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        self.runner = FakeRunner([Unavailable('no such program', sent=False)])
        verdict = self.runner_for(host).step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertIn('could not be started', verdict.reason)

    def test_a_done_hook_is_not_run_again_for_the_same_attempt(self) -> None:
        host = host_with(hook('before-stop', 'gate'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(0, '', '')]
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.runner.answers = [Finished(7, '', '')]                 # would fail, but it is not run
        verdict = runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 1)


class TheLostResult(HooksCase):
    def test_a_lost_hook_result_is_run_again_at_most_twice(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        runner = self.runner_for(host)

        # The first run's result was lost with the controller. It is run again, and this time it ends.
        self.put('before-drain', None, '', 'gate', 'running', lost=0)
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 1)

        # The second run's result is lost too. It is run again.
        self.put('before-drain', None, '', 'gate', 'lost', lost=1)
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 2)

        # The third loss ends it: the program is not run again, and the moment failed.
        self.put('before-drain', None, '', 'gate', 'lost', lost=2)
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertIn('lost its result', verdict.reason)
        self.assertEqual(len(self.runner.calls), 2)


class TheAttempts(HooksCase):
    def test_a_done_verdict_of_another_attempt_is_no_verdict(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=1)
        self.assertEqual(self.record('before-drain', None, '', 'gate')['attempt'], 1)
        # A later attempt runs the program again, and its record replaces the old one.
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=2)
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 2)
        self.assertEqual(self.record('before-drain', None, '', 'gate')['attempt'], 2)

    def test_a_failed_verdict_of_another_attempt_is_no_verdict(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(3, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=1)
        self.assertIsInstance(verdict, hooks.HookFailed)
        # The failure stands for its attempt, and for no other.
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=1)
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertEqual(len(self.runner.calls), 1)
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=2)
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 2)

    def test_a_lost_result_keeps_its_count_whatever_the_attempt(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        runner = self.runner_for(host)
        # A crash left the record lost twice, in another attempt than this one. The count stands:
        # the program is not run again, and the moment failed.
        self.put('before-drain', None, '', 'gate', 'lost', lost=2)
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=5)
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertIn('lost its result', verdict.reason)
        self.assertEqual(len(self.runner.calls), 0)

        # A record that says running in another attempt is run again, and keeps its count.
        self.put('before-drain', None, '', 'gate', 'running', lost=1)
        self.runner.answers = [Finished(0, '', '')]
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=3)
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 1)
        saved = self.record('before-drain', None, '', 'gate')
        self.assertEqual((saved['state'], saved['attempt'], saved['lost']), ('done', 3, 2))

    def test_a_verdict_of_another_attempt_is_no_lost_result(self) -> None:
        """Only a crash loses a result. A hook that ended, well or badly, begins anew in the next
        attempt, however often its result was lost before."""
        host = host_with(hook('before-drain', 'gate'))
        runner = self.runner_for(host)
        for attempt in range(1, 6):
            runner.begin_tick()
            verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=attempt)
            self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 5)
        self.assertEqual(self.record('before-drain', None, '', 'gate')['lost'], 0)
        # Two results were lost and the third run ended well: the next attempt runs it again.
        self.put('before-drain', None, '', 'gate', 'running', lost=1)
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=6)
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=7)
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 7)

    def test_a_failure_stands_for_the_blocker_until_the_hook_passes(self) -> None:
        """The fault of a hook does not end with the attempt it failed in: it ends when the hook
        passes. Every hook that failed is found, not only the first."""
        host = host_with(hook('before-drain', 'first'), hook('before-drain', 'second'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(0, '', ''), Finished(3, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=1)
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=1)
        with self.store.read() as tx:
            self.assertEqual([one.name for one in runner.failures(tx, HookMoment.BEFORE_DRAIN, None, '')],
                             ['second'])
        # The next attempt has run the first hook only: the failure of the second still stands.
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=2)
        with self.store.read() as tx:
            self.assertEqual([one.name for one in runner.failures(tx, HookMoment.BEFORE_DRAIN, None, '')],
                             ['second'])
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '', attempt=2)
        with self.store.read() as tx:
            self.assertEqual(runner.failures(tx, HookMoment.BEFORE_DRAIN, None, ''), ())


class TheTelling(HooksCase):
    def test_a_failure_is_told_once_and_its_end_with_the_same_key(self) -> None:
        host = host_with(hook('before-stop', 'gate', guest=4001))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(2, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        told = [one for one in self.events() if one.cause == hooks.FAILED]
        self.assertEqual(len(told), 1)
        self.assertIn('gate', told[0].text)
        self.assertEqual(told[0].detail['key'], hooks.event_key('gate', 4001))
        # The marker is what lets the end be found after the records are gone.
        self.assertIsNotNone(self.record_marker('gate', 4001))

        # The failed record stands until the operation is over and the hook runs again for a new
        # one. When that run ends well, the end is told under the same key and the marker goes.
        with self.store.tx() as tx:
            tx.delete(hooks.key('before-stop', 4001, 'o-1', 'gate'))
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-2')
        self.assertIsNone(self.record_marker('gate', 4001))
        ended = [one for one in self.events() if one.cause == 'fault-cleared']
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0].detail['key'], hooks.event_key('gate', 4001))

    def test_a_before_drain_end_is_told_of_by_the_engine_not_by_the_runner(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(2, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsNotNone(self.record_marker('gate'))
        # The engine's ledger writes the fault-cleared of this key when the fault goes. The runner
        # only takes the marker away, so that a later failure of the hook is told again.
        with self.store.tx() as tx:
            tx.delete(hooks.key('before-drain', None, '', 'gate'))
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertIsNone(self.record_marker('gate'))
        self.assertNotIn('fault-cleared', self.causes())

    def test_a_passing_hook_is_told_of_nothing(self) -> None:
        host = host_with(hook('before-drain', 'gate'))
        self.runner.answers = [Finished(0, '', '')]
        self.runner_for(host).step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertNotIn(hooks.FAILED, self.causes())
        self.assertNotIn('fault-cleared', self.causes())

    def test_the_end_of_one_guest_does_not_end_the_telling_for_another(self) -> None:
        host = host_with(hook('before-stop', 'gate'))     # a hook without guest, for every guest
        runner = self.runner_for(host)
        self.runner.answers = [Finished(2, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4101, 'o-1')
        self.assertIsNotNone(self.record_marker('gate', 4001))
        self.assertIsNone(self.record_marker('gate', 4101))
        self.assertEqual([one for one in self.events() if one.cause == 'fault-cleared'], [],
                         'the pass for 4101 does not end the failure of 4001')

        # The same guest fails again in a later operation: the telling stands, no second event.
        with self.store.tx() as tx:
            tx.delete(hooks.key('before-stop', 4001, 'o-1', 'gate'))
        self.runner.answers = [Finished(2, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-2')
        self.assertEqual(len([one for one in self.events() if one.cause == hooks.FAILED]), 1)

        # Then it passes for that guest: the end is told once, under the same key.
        with self.store.tx() as tx:
            tx.delete(hooks.key('before-stop', 4001, 'o-2', 'gate'))
        self.runner.answers = [Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-3')
        ended = [one for one in self.events() if one.cause == 'fault-cleared']
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0].detail['key'], hooks.event_key('gate', 4001))
        self.assertIsNone(self.record_marker('gate', 4001))

    def events(self):
        with self.store.read() as tx:
            return tx.events_after(0)

    def record_marker(self, name: str, guest: int | None = None) -> Any:
        with self.store.read() as tx:
            return tx.get(hooks.event_key(name, guest))


class TheGuestsAndTheOrder(HooksCase):
    def test_a_hook_without_a_guest_runs_for_every_guest_and_one_with_it_only_for_that_guest(self) -> None:
        host = host_with(
            hook('before-stop', 'all-guests'),
            hook('before-stop', 'for-media', guest=4001),
            hook('before-stop', 'for-nas', guest=4101),
        )
        runner = self.runner_for(host)
        self.assertEqual([one.name for one in runner.hooks_of(HookMoment.BEFORE_STOP, 4001)],
                         ['all-guests', 'for-media'])
        self.assertEqual([one.name for one in runner.hooks_of(HookMoment.BEFORE_STOP, 4101)],
                         ['all-guests', 'for-nas'])
        # The host-wide moments have no guest to match.
        self.assertEqual(runner.hooks_of(HookMoment.BEFORE_DRAIN, None), ())

    def test_one_hook_runs_per_tick_in_configuration_order(self) -> None:
        host = host_with(hook('before-stop', 'first'), hook('before-stop', 'second'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(0, '', ''), Finished(0, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.assertIsInstance(verdict, hooks.HookAgain)         # one ran, the other is still to come
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.runner.calls[0][0], ('/usr/local/bin/my-hook',))
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertEqual(len(self.runner.calls), 2)

    def test_the_first_failure_ends_the_sequence(self) -> None:
        host = host_with(hook('before-stop', 'first'), hook('before-stop', 'second'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(1, '', '')]
        verdict = runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.assertIsInstance(verdict, hooks.HookFailed)
        self.assertEqual(len(self.runner.calls), 1)            # the second was not run

    def test_a_second_hook_of_the_tick_runs_nothing_whatever_asks_for_it(self) -> None:
        """One hook program runs in one tick, in the whole of hostnap: whoever asks, the engine or
        one of its parts, a second program of the same tick is not run. The step answers
        ``HookAgain``, and the caller acts in the next tick, after ``begin_tick``."""
        host = host_with(hook('before-stop', 'gate'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(0, '', ''), Finished(0, '', '')]
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertTrue(verdict.ran)
        self.assertEqual(len(self.runner.calls), 1)

        # A verdict that stands is answered without running anything.
        verdict = runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertFalse(verdict.ran)
        self.assertEqual(len(self.runner.calls), 1)

        # Another hook, in the same tick: no program runs and no record is made; the caller comes
        # again in the next tick.
        verdict = runner.step(HookMoment.BEFORE_STOP, 4101, 'o-1')
        self.assertIsInstance(verdict, hooks.HookAgain)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIsNone(self.record('before-stop', 4101, 'o-1', 'gate'))

        # In the next tick it runs.
        runner.begin_tick()
        verdict = runner.step(HookMoment.BEFORE_STOP, 4101, 'o-1')
        self.assertIsInstance(verdict, hooks.HookPassed)
        self.assertTrue(verdict.ran)
        self.assertEqual(len(self.runner.calls), 2)
        self.assertEqual(self.record('before-stop', 4101, 'o-1', 'gate')['state'], 'done')

    def test_the_program_is_told_what_it_is_by_environment_alone(self) -> None:
        host = host_with(hook('before-stop', 'gate', guest=4001))
        self.runner.answers = [Finished(0, '', '')]
        self.runner_for(host).step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        _argv, stdin, env, timeout_s = self.runner.calls[0]
        self.assertEqual(stdin, '')                            # nothing on the input
        self.assertEqual(env['HOSTNAP_HOOK'], 'gate')
        self.assertEqual(env['HOSTNAP_MOMENT'], 'before-stop')
        self.assertEqual(env['HOSTNAP_HOST'], 'titan')
        self.assertEqual(env['HOSTNAP_GUEST'], '4001')
        self.assertEqual(timeout_s, 20.0)

        # A host-wide moment is told of no guest.
        host = host_with(hook('after-wake', 'gate'))
        self.runner = FakeRunner([Finished(0, '', '')])
        self.runner_for(host).step(HookMoment.AFTER_WAKE, None, 'o-1')
        self.assertNotIn('HOSTNAP_GUEST', self.runner.calls[0][2])

    def test_the_timeout_of_the_hook_reaches_the_program(self) -> None:
        host = host_with(hook('before-drain', 'gate', timeout='2m'))
        self.runner.answers = [Finished(0, '', '')]
        self.runner_for(host).step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertEqual(self.runner.calls[0][3], 120.0)


class TheRecords(HooksCase):
    def test_the_record_key_names_the_moment_guest_and_operation(self) -> None:
        self.assertEqual(hooks.key('before-drain', None, '', 'gate'), 'hook::before-drain::gate')
        self.assertEqual(hooks.key('before-stop', 4001, 'o-1', 'gate'), 'hook:o-1:before-stop:4001:gate')
        self.assertEqual(hooks.key('after-wake', None, 'o-2', 'gate'), 'hook:o-2:after-wake::gate')

    def test_the_key_of_the_telling_names_the_guest_when_the_run_has_one(self) -> None:
        self.assertEqual(hooks.event_key('gate'), 'hook-failed:gate')
        self.assertEqual(hooks.event_key('gate', 4001), 'hook-failed:gate:4001')

    def test_the_records_are_deleted_when_the_operation_is_over(self) -> None:
        host = host_with(hook('before-stop', 'stop-gate', guest=4001),
                         hook('after-wake', 'wake-gate'),
                         hook('before-drain', 'drain-gate'))
        runner = self.runner_for(host)
        self.runner.answers = [Finished(0, '', ''), Finished(0, '', ''), Finished(0, '', '')]
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_STOP, 4001, 'o-1')
        runner.begin_tick()
        runner.step(HookMoment.AFTER_WAKE, None, 'o-1')
        runner.begin_tick()
        runner.step(HookMoment.BEFORE_DRAIN, None, '')
        self.assertEqual(self.hook_rows(),
                         ['hook::before-drain::drain-gate', 'hook:o-1:after-wake::wake-gate',
                          'hook:o-1:before-stop:4001:stop-gate'])

        # When the operation ends, its records go with it; the before-drain record of the next drain
        # is keyed under '' and goes when that drain begins.
        with self.store.tx() as tx:
            runner.forget(tx, None, 'o-1')
        self.assertEqual(self.hook_rows(), ['hook::before-drain::drain-gate'])
        with self.store.tx() as tx:
            runner.forget(tx, HookMoment.BEFORE_DRAIN, '')
        self.assertEqual(self.hook_rows(), [])

    def test_an_unreadable_record_is_no_verdict(self) -> None:
        self.assertIsNone(hooks.HookRun.parse('not a record'))
        self.assertIsNone(hooks.HookRun.parse({'moment': 'before-drain', 'state': 'running'}))
        self.assertIsNone(hooks.HookRun.parse({'moment': 'before-drain', 'guest': None, 'name': 'g',
                                               'op': '', 'state': 'half-done', 'at': NOON}))
        found = hooks.HookRun.parse({'moment': 'before-drain', 'guest': None, 'name': 'g', 'op': '',
                                     'state': 'running', 'at': NOON, 'detail': '', 'lost': 0})
        self.assertIsNotNone(found)
        self.assertEqual(found.state, 'running')


if __name__ == '__main__':
    unittest.main()
