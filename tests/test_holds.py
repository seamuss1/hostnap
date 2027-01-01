"""Demands, leases and the pause: who wants the host on, and that every such wish ends."""
from __future__ import annotations

import tempfile
import threading
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from pathlib import Path
from typing import Any

from hostnap import holds
from hostnap.holds import DEMAND_S, MAX_HOLD_S, WakeLimits
from hostnap.model import HostnapError, Kind, Mode, Phase, Refused
from hostnap.store import DAY_S, Operation, Store, Tx

NOON = 1_800_000_000.0
IN_MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None   # every commit syncs the disk
LIMITS = WakeLimits(linger_s=900, cooldown_s=300, automatic_per_day=3)
WHOLE_S = DEMAND_S + LIMITS.linger_s


class FakeClock:
    def __init__(self) -> None:
        self.wall, self.mono, self.synced = NOON, 1000.0, True
        self.boot = 'boot-1'

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def boot_id(self) -> str:
        return self.boot

    def synchronised(self) -> bool:
        return self.synced

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    def reboot(self, wall: float) -> None:
        """The controller restarts with a wrong clock that nothing corrects."""
        self.boot += '+'
        self.wall, self.mono, self.synced = wall, 10.0, False


class HoldsCase(unittest.TestCase):
    phase = Phase.AWAKE

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'hostnap.sqlite3'
        self.clock = FakeClock()
        self.store = Store(self.path, self.clock)
        self.addCleanup(lambda: self.store.close())
        self.set_phase(self.phase)

    def set_phase(self, phase: Phase) -> None:
        with self.store.tx() as tx:
            tx.save_operation(Operation(phase=phase))

    def do(self, function: Callable[..., Any], *args: Any, **options: Any) -> Any:
        with self.store.tx() as tx:
            return function(tx, *args, **options)

    def refused(self, words: str = '') -> AbstractContextManager[Any]:
        return self.assertRaisesRegex(Refused, words)

    def keys(self) -> list[str]:
        with self.store.read() as tx:
            return [blocker.key for blocker in holds.blockers(tx)]

    def causes(self) -> list[str]:
        with self.store.read() as tx:
            return [event.cause for event in tx.events_after(0)][1:]

    def ask(self, source: str = 'cli', *, explicit: bool = True, **options: Any) -> holds.DemandState:
        return self.do(holds.demand, source, 'work', explicit=explicit, limits=LIMITS, **options)

    def packet(self, source: str = 'wol') -> holds.DemandState:
        return self.ask(source, explicit=False)

    def waiting(self) -> int:
        return len(self.do(holds.waiting))


class Demands(HoldsCase):
    phase = Phase.ASLEEP

    def test_a_demand_wakes_and_ends_by_itself(self) -> None:
        asked = self.ask()
        self.assertEqual((asked.state, asked.joined), ('waiting', False))
        self.assertEqual(self.waiting(), 1)
        self.assertEqual(self.keys(), [f'demand:{asked.demand.id}'])
        self.clock.advance(WHOLE_S)
        self.assertEqual(self.waiting(), 0)                 # nothing had to clean up
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.do(holds.find_demand, asked.demand.id).state, 'expired')

    def test_waking_works_in_every_phase_and_with_an_untrusted_clock(self) -> None:
        self.clock.synced = False
        for phase in Phase:
            with self.subTest(phase=phase):
                self.set_phase(phase)
                self.do(lambda tx: tx.set_mode(Mode.OBSERVE))
                self.assertEqual(self.ask(f'claim:{phase.value}').state, 'waiting')

    def test_many_at_once_begin_one_wake(self) -> None:
        barrier = threading.Barrier(8)
        results: list[holds.DemandState] = []

        def knock(number: int) -> None:
            barrier.wait()
            results.append(self.packet('wol' if number % 2 else f'front:web{number}'))

        threads = [threading.Thread(target=knock, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(r.joined for r in results), [False] + [True] * 7)
        with self.store.read() as tx:
            self.assertEqual(tx.query('SELECT sum(wakes) FROM demands')[0][0], 1)
            self.assertEqual(len(tx.query("SELECT 1 FROM demands WHERE source = 'wol'")), 1)

    def test_a_demand_lasts_a_linger_time_after_ready(self) -> None:
        asked = self.ask()
        self.clock.advance(120)
        self.assertEqual(self.do(holds.met, LIMITS), 1)
        self.assertEqual(self.do(holds.met, LIMITS), 0)     # called again on every tick
        self.set_phase(Phase.AWAKE)
        self.assertEqual(self.waiting(), 0)
        self.clock.advance(899)
        self.assertEqual(self.do(holds.met, LIMITS), 0)
        self.assertEqual(len(self.keys()), 1)
        self.clock.advance(1)
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.do(holds.find_demand, asked.demand.id).state, 'met')

    def test_ready_never_makes_a_demand_longer_than_it_was(self) -> None:
        asked = self.ask(ttl_s=600)
        self.clock.advance(500)
        self.do(holds.met, LIMITS)
        self.assertEqual(self.do(holds.find_demand, asked.demand.id).demand.expires, NOON + 600)

    def test_a_long_linger_time_is_given_in_full(self) -> None:
        limits = WakeLimits(linger_s=4 * 3600)
        asked = self.do(holds.demand, 'cli', 'work', explicit=True, limits=limits)
        self.clock.advance(DEMAND_S - 1)
        self.do(holds.met, limits)
        self.assertEqual(self.do(holds.find_demand, asked.demand.id).demand.expires,
                         self.clock.now() + 4 * 3600)

    def test_asking_again_while_the_host_is_on_starts_the_linger_time_anew(self) -> None:
        self.ask()
        self.do(holds.met, LIMITS)
        self.set_phase(Phase.AWAKE)
        self.clock.advance(800)
        again = self.ask()
        self.assertTrue(again.joined)
        self.assertEqual(again.demand.expires, self.clock.now() + 900)
        self.assertEqual(self.waiting(), 0)

    def test_joining_never_shortens(self) -> None:
        self.ask(ttl_s=7200)
        self.assertEqual(self.ask(ttl_s=600).demand.expires, NOON + 7200)
        self.assertEqual(self.ask(ttl_s=9000).demand.expires, NOON + 9000)

    def test_a_met_demand_does_not_wake_a_host_somebody_switched_off(self) -> None:
        self.ask()
        self.do(holds.met, LIMITS)
        self.assertEqual(self.waiting(), 0)                 # the phase is still asleep
        self.assertFalse(self.ask().joined)                 # but asking again wakes it
        self.assertEqual(self.waiting(), 1)

    def test_cooldown_holds_back_packets_but_not_people(self) -> None:
        first = self.packet()
        self.do(holds.withdraw, first.demand.id)
        self.clock.advance(299)
        with self.refused('another 1 seconds') as caught:
            self.packet('front:web')
        self.assertIn('hostnap wake', caught.exception.hint)
        asked = self.ask()
        self.do(holds.withdraw, asked.demand.id)
        self.clock.advance(300)
        self.assertEqual(self.packet('front:web').state, 'waiting')

    def test_the_cooldown_counts_from_the_failure_too(self) -> None:
        first = self.packet()
        self.clock.advance(1000)
        self.do(holds.wake_failed, 'no answer')
        self.do(holds.withdraw, first.demand.id)
        self.clock.advance(100)
        with self.refused('moment ago'):
            self.packet()

    def use_up_budget(self) -> None:
        for _ in range(LIMITS.automatic_per_day):
            self.do(holds.withdraw, self.packet().demand.id)
            self.clock.advance(301)

    def test_the_daily_budget_binds_packets_survives_a_restart_and_alerts_once(self) -> None:
        self.ask()                                          # a person's wake does not count
        self.clock.advance(WHOLE_S)
        self.use_up_budget()
        self.store.close()
        self.store = Store(self.path, self.clock)
        with self.refused('3 times within 24 hours'):
            self.packet()
        with self.refused():
            self.packet('front:web')
        self.assertEqual(self.causes().count('wake-budget'), 1)
        self.assertEqual(self.ask('schedule').state, 'waiting')
        self.do(holds.withdraw, self.ask('schedule').demand.id)
        self.clock.advance(DAY_S - 3 * 301 + 1)
        self.assertEqual(self.packet().state, 'waiting')

    def test_a_demand_for_a_host_that_is_on_costs_no_budget(self) -> None:
        self.use_up_budget()
        for phase in (Phase.AWAKE, Phase.DRAINING, Phase.RESTORING):
            self.set_phase(phase)
            self.do(holds.withdraw, self.packet().demand.id)
        self.set_phase(Phase.WAKING)                        # and neither does joining a wake
        self.assertTrue(self.packet().joined)
        self.set_phase(Phase.POWERING_OFF)
        self.do(holds.withdraw, self.packet().demand.id)
        with self.refused('24 hours'):
            self.packet()

    def quiet(self, phase: Phase = Phase.ASLEEP, cause: str = 'idle') -> WakeLimits:
        """The host goes to sleep now, and this is the owner's quiet time."""
        with self.store.tx() as tx:
            tx.save_operation(Operation(phase=phase, cause=cause, started=tx.now))
        return WakeLimits(cooldown_s=0, quiet_s=600)

    def test_after_an_idle_sleep_only_explicit_demands_wake_for_a_while(self) -> None:
        limits = self.quiet()
        self.clock.advance(300)
        with self.refused('gone to sleep.* another 300 seconds') as caught:
            self.do(holds.demand, 'front:web', 'a page', explicit=False, limits=limits)
        self.assertIn('hostnap wake', caught.exception.hint)
        self.assertEqual(self.waiting(), 0)
        asked = self.do(holds.demand, 'schedule', 'it is time', explicit=True, limits=limits)
        self.assertEqual(asked.state, 'waiting')
        self.do(holds.withdraw, asked.demand.id)
        self.clock.advance(300)
        self.assertEqual(self.do(holds.demand, 'front:web', 'a page', explicit=False, limits=limits).state,
                         'waiting')

    def test_the_quiet_time_begins_when_the_host_is_off(self) -> None:
        limits = self.quiet(Phase.POWERING_OFF)
        self.clock.advance(900)                             # a slow shutdown
        with self.refused('another 600 seconds'):
            self.do(holds.demand, 'front:web', 'a page', explicit=False, limits=limits)

    def test_no_quiet_time_unless_hostnap_ended_an_idle_host(self) -> None:
        for cause in ('external', 'found', 'request', 'drill'):
            with self.subTest(cause):
                limits = self.quiet(cause=cause)
                asked = self.do(holds.demand, 'front:web', 'a page', explicit=False, limits=limits)
                self.assertEqual(asked.state, 'waiting')
                self.do(holds.withdraw, asked.demand.id)
        self.quiet()                                        # and without the setting there is none
        asked = self.do(holds.demand, 'front:web', 'a page', explicit=False, limits=WakeLimits(cooldown_s=0))
        self.assertEqual(asked.state, 'waiting')

    def test_a_refusal_writes_nothing(self) -> None:
        self.use_up_budget()
        before = self.causes()
        for _ in range(50):
            with self.refused():
                self.packet()
        self.assertEqual(self.causes(), before)

    def test_the_cooldown_counts_from_the_last_failure_whoever_was_waiting(self) -> None:
        first = self.packet('front:web')
        self.packet('front:ssh')
        self.do(holds.withdraw, first.demand.id)
        self.clock.advance(1000)
        self.do(holds.wake_failed, 'no answer')
        self.do(holds.withdraw, self.packet('front:ssh').demand.id)
        self.clock.advance(299)
        with self.refused('moment ago'):
            self.packet('front:web')
        self.clock.advance(1)
        self.packet('front:web')

    def test_marks_from_a_wrong_clock_lock_nobody_out(self) -> None:
        with self.store.tx() as tx:
            for number in range(LIMITS.automatic_per_day):
                tx.execute("INSERT INTO demands VALUES (?, 'wol', 'r', ?, ?, 'expired', '', 1, 1, NULL, ?)",
                           f'd{number}', tx.now + DAY_S, tx.now + DAY_S, tx.now + DAY_S)
        self.assertEqual(self.packet().state, 'waiting')

    def test_an_unknown_phase_does_not_open_the_guards(self) -> None:
        self.use_up_budget()
        self.set_phase(Phase.UNKNOWN)
        with self.refused('24 hours'):
            self.packet()

    def test_after_a_failure_a_person_can_try_again_at_once(self) -> None:
        first = self.ask()
        self.clock.advance(600)
        self.do(holds.wake_failed, 'the BMC does not answer')
        failed_at = self.clock.now()
        self.assertEqual(self.do(holds.find_demand, first.demand.id).note, 'the BMC does not answer')
        self.assertFalse(self.do(holds.asked_since, failed_at))
        self.clock.advance(5)
        self.packet()
        self.assertFalse(self.do(holds.asked_since, failed_at))
        again = self.ask(person=True)
        self.assertTrue(self.do(holds.asked_since, failed_at))
        self.assertEqual(again.demand.id, first.demand.id)
        self.assertEqual(again.demand.expires, self.clock.now() + WHOLE_S)

    def test_a_person_who_asks_for_the_first_time_after_a_failure_counts_too(self) -> None:
        self.packet()
        self.do(holds.wake_failed, 'no answer')
        failed_at = self.clock.now()
        self.clock.advance(5)
        self.ask(person=True)
        self.assertTrue(self.do(holds.asked_since, failed_at))

    def test_a_person_who_asks_after_a_reboot_with_an_early_clock_counts_too(self) -> None:
        self.ask()
        self.do(holds.wake_failed, 'no answer')
        failed_at = self.clock.now()
        self.store.close()
        self.clock.reboot(wall=NOON - 7 * DAY_S)
        self.store = Store(self.path, self.clock)
        self.clock.advance(5)
        self.assertFalse(self.do(holds.asked_since, failed_at))
        self.ask(person=True)
        self.clock.advance(5)
        self.assertTrue(self.do(holds.asked_since, failed_at))

    def test_a_backup_or_the_schedule_that_asks_again_does_not_skip_the_backoff(self) -> None:
        self.ask('backup')
        self.do(holds.wake_failed, 'no answer')
        failed_at = self.clock.now()
        for source in ('backup', 'schedule'):               # one joins its own, one is new
            self.clock.advance(5)
            self.ask(source)
            self.assertFalse(self.do(holds.asked_since, failed_at), source)

    def test_a_person_is_never_a_machine(self) -> None:
        with self.assertRaises(ValueError):
            self.ask(explicit=False, person=True)

    def broken_host(self, sources: dict[str, int], hours: int) -> tuple[int, int]:
        """Machines knock every minute, each from its own minute on, at a host that never comes
        up. Returns the wakes they began and the minutes in which nobody waited."""
        quiet, was_quiet = 0, False
        for minute in range(hours * 60):
            with self.store.tx() as tx:
                nobody = not holds.waiting(tx)
                if not nobody:
                    tx.save_operation(Operation(phase=Phase.WAKING))
                    if minute % 10 == 9:
                        holds.wake_failed(tx, 'no answer')
                else:
                    # The engine notices one tick after the last demand has ended.
                    if was_quiet:
                        tx.save_operation(Operation(phase=Phase.ASLEEP))
                    quiet += 1
                was_quiet = nobody
                for source, first in sources.items():
                    if minute >= first:
                        with suppress(Refused):
                            holds.demand(tx, source, 'work', explicit=False, limits=LIMITS)
            self.clock.advance(60)
        with self.store.read() as tx:
            return tx.query('SELECT coalesce(sum(wakes), 0) FROM demands')[0][0], quiet

    def test_machines_that_take_turns_do_not_keep_a_broken_wake_alive(self) -> None:
        # The second knocks before the first failure or after it, at the end, or all the time.
        for others in ({'front:ssh': 5}, {'front:ssh': 30}, {'front:ssh': 40, 'wol': 73}):
            with self.subTest(others=others):
                self.do(lambda tx: tx.execute('DELETE FROM demands'))
                self.set_phase(Phase.ASLEEP)
                wakes, quiet = self.broken_host({'front:web': 0, **others}, 12)
                self.assertEqual(wakes, LIMITS.automatic_per_day)
                self.assertGreater(quiet, 6 * 60)

    def test_a_machine_that_joins_a_failed_wake_learns_why_and_ends_with_it(self) -> None:
        first = self.packet('front:web')
        self.do(holds.wake_failed, 'no answer')
        self.clock.advance(1000)
        joined = self.packet('front:ssh')
        self.assertEqual((joined.joined, joined.note), (True, 'no answer'))
        self.assertEqual(joined.demand.expires, first.demand.expires)
        person = self.ask(person=True)                      # a person still gets the whole time
        self.assertEqual(person.demand.expires, self.clock.now() + WHOLE_S)
        self.assertEqual(self.packet('wol').demand.expires, person.demand.expires)

    def test_a_failure_that_is_over_does_not_burden_the_next_demand(self) -> None:
        first = self.packet('front:web')
        self.do(holds.wake_failed, 'no answer')
        self.set_phase(Phase.AWAKE)                         # it came up after all
        self.clock.advance(1000)
        second = self.packet('front:ssh')
        self.assertEqual((second.demand.expires, second.note), (self.clock.now() + WHOLE_S, ''))
        self.do(holds.met, LIMITS)
        self.do(holds.withdraw, second.demand.id)
        self.assertEqual(self.do(holds.find_demand, first.demand.id).state, 'met')
        self.set_phase(Phase.WAKING)                        # switched off and on by hand
        self.assertTrue(self.packet('wol').joined)

    def test_what_is_over_is_not_met(self) -> None:
        asked = self.ask()
        self.clock.advance(WHOLE_S)
        self.assertEqual(self.do(holds.met, LIMITS), 0)
        self.assertEqual(self.do(holds.find_demand, asked.demand.id).state, 'expired')

    def test_a_wake_that_worked_in_the_end_leaves_no_complaint(self) -> None:
        asked = self.ask()
        self.do(holds.wake_failed, 'no answer')
        self.do(holds.met, LIMITS)
        self.assertEqual(self.do(holds.find_demand, asked.demand.id).note, '')

    def test_a_machine_that_keeps_asking_does_not_keep_a_broken_wake_alive(self) -> None:
        self.packet()
        self.clock.advance(600)
        self.do(holds.wake_failed, 'no answer')
        for _ in range(100):
            self.clock.advance(29)
            self.packet()
        self.clock.advance(WHOLE_S - 600 - 2900)
        self.assertEqual(self.waiting(), 0)

    def test_an_unmet_demand_ends_with_an_event_that_says_why(self) -> None:
        self.ask()
        self.do(holds.wake_failed, 'no answer')
        self.do(holds.tidy)
        self.clock.advance(WHOLE_S)
        self.do(holds.tidy)
        self.do(holds.tidy)
        with self.store.read() as tx:
            self.assertEqual(self.causes_of(tx, 'demand-expired'),
                             ['cli waited for the host in vain. The last attempt failed: no answer'])

    def causes_of(self, tx: Tx, cause: str) -> list[str]:
        return [event.text for event in tx.latest_events(10, cause)]

    def test_withdrawing_ends_only_that_demand(self) -> None:
        claim, backup = self.ask('claim:1'), self.ask('backup')
        for _ in range(2):
            self.do(holds.withdraw, claim.demand.id)
        self.assertEqual(self.keys(), [f'demand:{backup.demand.id}'])
        self.assertEqual(self.causes().count('demand-withdrawn'), 1)

    def test_a_demand_and_the_row_it_belongs_to_are_saved_together(self) -> None:
        with self.assertRaises(ZeroDivisionError), self.store.tx() as tx:
            holds.demand(tx, 'backup', 'nightly', explicit=True)
            1 / 0  # noqa: B018
        self.assertEqual(self.waiting(), 0)


class Leases(HoldsCase):
    def take(self, owner: str = 'alice', ttl_s: float = 600) -> str:
        return self.do(holds.acquire, owner, 'render job', ttl_s).id

    def test_a_lease_ends_on_time_without_a_cleaner(self) -> None:
        lease = self.take()
        self.clock.advance(599)
        self.assertEqual(self.keys(), [f'lease:{lease}'])
        self.clock.advance(1)
        self.assertEqual(self.keys(), [])

    def test_many_leases_live_side_by_side_until_the_last_ends(self) -> None:
        self.take('alice', 600)
        second = self.take('bob', 1200)
        self.clock.advance(600)
        self.assertEqual(self.keys(), [f'lease:{second}'])

    def test_a_lease_that_ended_stays_ended(self) -> None:
        old = self.take()
        self.clock.advance(600)
        new = self.take('bob')
        for function, args in ((holds.renew, (old, 600)), (holds.release, (old,))):
            with self.refused('no live lease'):
                self.do(function, *args)
        self.assertEqual(self.keys(), [f'lease:{new}'])

    def test_renewing_only_extends(self) -> None:
        lease = self.take(ttl_s=10_800)
        self.assertEqual(self.do(holds.renew, lease, 3600).expires, NOON + 10_800)
        self.clock.advance(9000)
        self.assertEqual(self.do(holds.renew, lease, 3600).expires, NOON + 12_600)
        self.assertEqual(self.do(holds.renew, lease, MAX_HOLD_S).expires, self.clock.now() + DAY_S)

    def test_only_the_id_opens_a_lease(self) -> None:
        lease = self.take()
        for wrong in ('', 'alice', lease[:-1], f'{lease} ', '%'):
            with self.refused():
                self.do(holds.release, wrong)
            with self.refused():
                self.do(holds.renew, wrong, 600)
        self.assertNotEqual(self.take()[2:10], lease[2:10])
        self.do(holds.release, lease)
        self.assertNotIn(f'lease:{lease}', self.keys())

    def test_durations_are_bounded(self) -> None:
        for bad in (0, -600, 59, DAY_S + 1, float('inf'), float('nan'), True, '600'):
            with self.subTest(ttl=bad):
                with self.refused('between 1 minute and 24 hours'):
                    self.do(holds.acquire, 'alice', 'work', bad)
                with self.refused('between 1 minute and 24 hours'):
                    self.do(holds.demand, 'cli', 'work', explicit=True, ttl_s=bad)
        self.assertEqual(self.keys(), [])

    def test_names_and_reasons(self) -> None:
        for bad in ('', ' alice', '-x', 'a b', 'a' * 65, 'alice\n', 'a;b'):
            with self.subTest(owner=bad), self.refused('name'):
                self.do(holds.acquire, bad, 'work', 600)
        with self.refused('reason'):
            self.do(holds.acquire, 'alice', ' \n\x1b', 600)
        lease = self.do(holds.acquire, 'a@b.example:1', 'two\nlines \x1b[31m' + 'x' * 500, 600)
        self.assertTrue(lease.reason.startswith('two lines [31mxxx'))
        self.assertEqual(len(lease.reason), 200)

    def test_during_a_drain_a_lease_blocks_and_after_the_request_it_is_too_late(self) -> None:
        self.set_phase(Phase.DRAINING)
        lease = self.take()
        self.assertEqual(self.keys(), [f'lease:{lease}'])
        self.do(holds.release, lease)
        self.set_phase(Phase.POWERING_OFF)
        with self.refused('Too late'):
            self.take()
        self.set_phase(Phase.ASLEEP)
        with self.refused('asleep'):
            self.take()
        self.assertEqual(self.keys(), [])
        asked = self.ask()
        self.do(holds.met, LIMITS)                          # its wake is over, somebody else
        with self.refused('asleep'):                        # switched the host off again
            self.take()
        self.do(holds.withdraw, asked.demand.id)
        self.ask()                                          # with a wake on its way it is fine
        self.take()
        self.set_phase(Phase.UNKNOWN)
        self.take()

    def test_the_engine_and_a_lease_never_miss_each_other(self) -> None:
        """Whichever comes first: a lease that was granted is seen before the power-off."""
        for _ in range(15):
            self.set_phase(Phase.DRAINING)
            barrier = threading.Barrier(2)
            granted: list[str] = []
            went_off: list[bool] = []

            def lease(barrier: threading.Barrier = barrier, granted: list[str] = granted) -> None:
                barrier.wait()
                with suppress(Refused):
                    granted.append(self.take())

            def engine(barrier: threading.Barrier = barrier, went_off: list[bool] = went_off) -> None:
                barrier.wait()
                with self.store.tx() as tx:
                    if not holds.blockers(tx):
                        tx.save_operation(Operation(phase=Phase.POWERING_OFF))
                        went_off.append(True)

            threads = [threading.Thread(target=lease), threading.Thread(target=engine)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(len(granted) + len(went_off), 1)
            for one in granted:
                self.do(holds.release, one)

    def test_a_restart_and_a_clock_that_is_set_do_not_change_the_length(self) -> None:
        lease = self.take(ttl_s=600)
        self.store.close()
        self.clock.wall -= DAY_S
        self.store = Store(self.path, self.clock)
        self.clock.advance(599)
        self.assertEqual(self.keys(), [f'lease:{lease}'])
        self.clock.advance(2)
        self.assertEqual(self.keys(), [])

    def test_an_expired_lease_is_recorded_once(self) -> None:
        self.take()
        self.clock.advance(600)
        self.do(holds.tidy)
        self.do(holds.tidy)
        self.assertEqual(self.causes(), ['lease-acquired', 'lease-expired'])


class Pause(HoldsCase):
    def test_a_pause_ends_after_two_hours_unless_told_otherwise(self) -> None:
        paused = self.do(holds.pause, 'alice')
        self.assertFalse(paused.too_late)
        self.assertEqual(paused.lease.expires, NOON + 7200)
        self.clock.advance(7199)
        self.assertEqual(self.keys(), ['pause'])
        self.clock.advance(1)
        self.assertEqual(self.keys(), [])
        self.do(holds.tidy)
        self.assertEqual(self.causes(), ['paused', 'pause-ended'])

    def test_a_pause_with_an_end_lasts_a_week_at_most(self) -> None:
        self.do(holds.pause, 'alice', 'new fan', 7 * DAY_S)
        with self.refused('168 hours'):
            self.do(holds.pause, 'alice', 'new fan', 7 * DAY_S + 1)

    def test_an_endless_pause_is_reminded_of_even_if_the_clock_stays_wrong(self) -> None:
        self.do(holds.pause, 'alice', 'new fan', None)
        self.store.close()
        self.clock.reboot(wall=NOON - 30 * DAY_S)
        self.store = Store(self.path, self.clock)
        for _ in range(48):
            self.clock.advance(3600)
            self.do(holds.tidy)
        self.assertEqual(self.causes().count('pause-reminder'), 2)

    def test_a_pause_without_an_end_is_reminded_of_daily(self) -> None:
        self.do(holds.pause, 'alice', 'new fan', None)
        for _ in range(3 * 24):
            self.clock.advance(3600)
            self.do(holds.tidy)
        self.assertEqual(self.keys(), ['pause'])
        self.assertEqual(self.causes(), ['paused'] + ['pause-reminder'] * 3)
        with self.store.read() as tx:
            self.assertIn('3 days ago', tx.latest_events(1)[0].text)

    def test_leases_never_touch_the_pause_and_resume_never_touches_leases(self) -> None:
        pause = self.do(holds.pause, 'alice', 'new fan', None).lease
        lease = self.do(holds.acquire, 'alice', 'work', 600)
        for function, args in ((holds.renew, (pause.id, 600)), (holds.release, (pause.id,))):
            with self.refused():
                self.do(function, *args)
        self.do(holds.release, lease.id)
        self.assertEqual(self.keys(), ['pause'])
        lease = self.do(holds.acquire, 'alice', 'work', 600)
        self.assertTrue(self.do(holds.resume))
        self.assertFalse(self.do(holds.resume))
        self.assertEqual(self.keys(), [f'lease:{lease.id}'])
        self.assertEqual(self.causes().count('resumed'), 1)

    def test_expiring_and_releasing_leases_preserve_an_existing_pause(self) -> None:
        pause = self.do(holds.pause, 'alice', 'maintenance', None).lease
        self.do(holds.acquire, 'alice', 'first task', 600)
        self.clock.advance(600)
        self.do(holds.tidy)
        self.assertEqual(self.do(holds.live_leases), (pause,))
        second = self.do(holds.acquire, 'alice', 'second task', 600)
        self.do(holds.release, second.id)
        self.assertEqual(self.do(holds.live_leases), (pause,))
        self.assertEqual(self.keys(), ['pause'])

    def test_a_new_pause_replaces_the_old_one(self) -> None:
        self.do(holds.pause, 'alice', 'new fan', None)
        self.do(holds.pause, 'bob', 'test', 600)
        self.assertEqual(self.keys(), ['pause'])
        self.clock.advance(600)
        self.assertEqual(self.keys(), [])

    def test_a_pause_that_comes_too_late_says_so_and_counts_from_the_next_wake(self) -> None:
        for phase in (Phase.POWERING_OFF, Phase.ASLEEP):
            self.set_phase(phase)
            self.assertTrue(self.do(holds.pause, 'alice').too_late)
            self.assertEqual(self.waiting(), 0)
        self.set_phase(Phase.AWAKE)
        self.assertEqual(self.keys(), ['pause'])


class Blockers(HoldsCase):
    def test_every_hold_is_use_with_a_sentence_and_an_end(self) -> None:
        self.ask('front:web')
        self.do(holds.acquire, 'bob', 'render job', 600)
        self.do(holds.pause, 'alice', 'new fan', None)
        with self.store.read() as tx:
            found = holds.blockers(tx)
        self.assertEqual({blocker.kind for blocker in found}, {Kind.IN_USE})
        self.assertEqual([blocker.reason for blocker in found],
                         ['front:web asked for the host: work',
                          'bob keeps the host on: render job',
                          'alice paused sleeping until it is resumed: new fan'])
        self.assertEqual([blocker.until for blocker in found], [NOON + WHOLE_S, NOON + 600, None])

    def test_every_refusal_is_for_people(self) -> None:
        with self.assertRaises(HostnapError) as caught:
            self.do(holds.release, 'nope')
        self.assertTrue(caught.exception.hint)


if __name__ == '__main__':
    unittest.main()
