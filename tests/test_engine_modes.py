"""Observe mode, arming and the drill: what has to happen before hostnap may switch a host off."""
from __future__ import annotations

import sqlite3
import unittest
from functools import partial
from typing import Any

from hostnap import holds
from hostnap.engine import day_hours, drilled, report
from hostnap.model import Blocker, Kind, Mode, Phase, Refused
from hostnap.sim.crash import Lifeline
from hostnap.sim.truth import Actor
from hostnap.sim.world import START, HostState
from hostnap.store import StoreError
from tests.test_engine_support import WOL, Lab, config

MINUTE, HOUR = 60.0, 3600.0


class ModesTest(unittest.TestCase):
    def lab(self, *args: Any, **options: Any) -> Lab:
        lab = Lab(*args, **{'armed': False, **options})
        self.addCleanup(lab.close)
        lab.run(2 * MINUTE)
        return lab

    def touched(self, lab: Lab) -> list[str]:
        """Everything that hostnap did to the host or its guests."""
        return [entry.what for entry in lab.world.ledger if entry.actor is Actor.CONTROLLER]


class Observing(ModesTest):
    def test_it_runs_up_to_the_first_effect_and_changes_nothing(self) -> None:
        lab = self.lab()
        lab.run(6 * HOUR)
        self.assertEqual(self.touched(lab), [])
        self.assertEqual((lab.phase, lab.engine.snapshot.mode), (Phase.AWAKE, Mode.OBSERVE))
        self.assertTrue(lab.engine.snapshot.ready)
        self.assertFalse(drilled(lab.store, lab.process.panel))
        with self.assertRaisesRegex(Refused, 'only after a drill has passed'):
            lab.engine.arm('alice')
        self.assertEqual((len(lab.events('would-sleep')), lab.events('would-wake')), (1, []))
        self.assertIsNotNone(lab.engine.snapshot.virtual_sleep)
        self.assertEqual(lab.events('awake-long'), [], 'it would have slept')

    def test_a_virtual_sleep_ends_with_use_and_not_with_what_is_broken(self) -> None:
        lab = self.lab()
        lab.run(6 * MINUTE)
        self.assertIsNotNone(lab.engine.snapshot.virtual_sleep)
        lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Odd.'), Blocker(Kind.JOB, 'job', 'A job.')]
        lab.run(5 * MINUTE)
        self.assertIsNotNone(lab.engine.snapshot.virtual_sleep)
        lab.world.person_arrives(4001)
        lab.run(3 * MINUTE)
        self.assertIsNone(lab.engine.snapshot.virtual_sleep)
        ended = lab.events('would-wake')[0]
        self.assertEqual((ended.detail['early'], 'media' in ended.text), (True, True))

    def test_the_report_counts_what_would_have_been(self) -> None:
        lab = self.lab()
        lab.world.after(HOUR, lambda: lab.world.person_arrives(4001))
        lab.world.after(3 * HOUR, lambda: lab.world.person_leaves(4001))
        lab.run(8 * HOUR)
        with lab.store.read() as tx:
            found = report(tx, START)
        self.assertEqual((found.sleeps, found.would_sleeps, found.used_early), (0, 2, 0))
        self.assertAlmostEqual(found.seconds['virtual-sleep'], 5.8 * HOUR, delta=5 * MINUTE)
        self.assertAlmostEqual(found.awake_for['traffic:4001'], 2 * HOUR, delta=3 * MINUTE)
        self.assertAlmostEqual(sum(found.seconds.values()), found.until - START, delta=MINUTE)

    def test_the_report_carries_the_days(self) -> None:
        lab = self.lab()
        lab.run(20 * HOUR)                        # from 07:00 UTC until 03:00 the next day
        with lab.store.read() as tx:
            found = report(tx, START)
            hours = day_hours(tx, START, lab.config.controller.time_zone)
        self.assertEqual([one.day for one in hours], ['2026-03-02', '2026-03-03'])
        self.assertEqual([one.off_s for one in hours], [0.0, 0.0],
                         'a sleep of observe mode counts as on, never as off')
        self.assertAlmostEqual(sum(one.off_s + one.on_s + one.unlogged_s for one in hours),
                               found.until - START, delta=0.05)
        self.assertLess(sum(one.unlogged_s for one in hours), 3 * MINUTE,
                        'the ticks are closer than the gap that ends a run')

    def test_a_report_before_the_first_look_is_empty(self) -> None:
        lab = Lab(armed=False)
        self.addCleanup(lab.close)
        store = lab.start(lab.simulation.ports(), Lifeline(lab.world)).store
        with store.read() as tx:
            found = report(tx, START - HOUR)
        self.assertEqual((found.seconds, found.awake_for, found.sleeps), ({}, {}, 0))

    def test_the_history_names_who_and_never_an_id(self) -> None:
        lab = self.lab()
        lease = lab.tx(lambda tx: holds.acquire(tx, 'me', 'work', 3000.0))
        lab.run(HOUR)
        claim = lab.demand(source='claim:c-0123456789abcdef')
        lab.run(5 * HOUR)
        with lab.store.read() as tx:
            keys = set(report(tx, START).awake_for)
        self.assertLessEqual({'lease:me', 'demand:claim'}, keys)
        self.assertFalse(any(one in ' '.join(keys) for one in (lease.id, claim.demand.id, 'c-0123')), keys)

    def test_a_clock_that_is_set_does_not_lengthen_a_virtual_sleep(self) -> None:
        lab = self.lab()
        lab.run(10 * MINUTE)
        lab.clock.jump(5 * HOUR)
        lab.demand()
        lab.run(MINUTE)
        self.assertLess(lab.events('would-wake')[0].detail['slept_s'], 10 * MINUTE)

    def test_a_restart_goes_on_with_the_virtual_sleep(self) -> None:
        lab = self.lab()
        lab.run(5 * MINUTE)
        lab.restart()
        lab.run(20 * MINUTE)
        self.assertEqual((len(lab.events('would-sleep')), lab.events('would-wake')), (1, []))

    def test_a_demand_wakes_the_host_in_observe_mode_too(self) -> None:
        lab = self.lab(awake=False)
        self.assertEqual(lab.phase, Phase.UNKNOWN, 'without a drill nothing proves that it is off')
        lab.demand()
        lab.until(Phase.AWAKE)


class Arming(ModesTest):
    def test_the_question_and_the_request_get_the_same_answer(self) -> None:
        lab = self.lab()
        self.assertIsNone(lab.engine.refusal('drill'))
        for what, ask in (('arm', lab.engine.arm), ('drill', lab.engine.start_drill)):
            if what == 'drill':
                lab.engine.start_drill('me')
            with self.subTest(what), self.assertRaises(Refused) as caught:
                ask('me')
            reason = lab.engine.refusal(what)   # type: ignore[arg-type]
            self.assertEqual((str(reason), getattr(reason, 'hint', '')), (str(caught.exception),
                                                                          caught.exception.hint))
        self.drill(lab)
        lab.run(30 * MINUTE)
        self.assertIsNone(lab.engine.refusal('arm'))
        lab.store._leave_disk(sqlite3.OperationalError('disk full'))
        for what in ('arm', 'drill'):
            self.assertIn('cannot write to its disk', str(lab.engine.refusal(what)))    # type: ignore[arg-type]

    def test_it_needs_a_passed_drill_and_a_completed_countdown(self) -> None:
        lab = self.lab()
        with self.assertRaisesRegex(Refused, 'after a drill has passed'):
            lab.engine.arm('me')
        lab.engine.start_drill('me')
        self.drill(lab)
        with self.assertRaisesRegex(Refused, 'not been idle long enough'):
            lab.engine.arm('me')
        lab.run(30 * MINUTE)
        self.assertEqual(len(lab.events('would-sleep')), 1)
        lab.engine.arm('me')
        since = lab.world.now
        lab.until(Phase.ASLEEP)
        self.assertGreaterEqual(lab.world.now - since, 5 * MINUTE)
        self.assertEqual(lab.engine.snapshot.virtual_sleep, None)

    def drill(self, lab: Lab) -> None:
        if not lab.run(HOUR, lambda: lab.engine.snapshot.drill.state in ('passed', 'failed')):
            raise AssertionError(lab.story())

    def test_a_full_idle_interval_follows(self) -> None:
        lab = self.lab(armed=True)
        lab.engine.disarm('me')
        lab.run(MINUTE)
        lab.engine.arm('me')
        since = lab.world.now
        lab.until(Phase.DRAINING)
        self.assertGreaterEqual(lab.world.now - since, 5 * MINUTE)

    def test_other_power_settings_need_a_new_drill(self) -> None:
        lab = self.lab(armed=True)
        lab.engine._panel.fingerprint = 'another'
        self.assertFalse(drilled(lab.store, lab.process.panel))
        lab.run(HOUR)
        self.assertEqual((lab.keys(), self.touched(lab)), ({'wake-unproven'}, []))
        lab.engine.disarm('me')
        with self.assertRaisesRegex(Refused, 'have changed'):
            lab.engine.arm('me')

    def test_an_unexplained_off_is_not_a_planned_sleep(self) -> None:
        """The events carry the causes a verdict reads: a completed shutdown says the off was
        planned and carries its drain seconds; a wake with no completed shutdown after it, and then
        an off by somebody else, says the last off was not planned."""
        lab = self.lab(config(idle='30m'), armed=True)
        lab.until(Phase.ASLEEP, 45 * MINUTE)
        drained, asleep = lab.events('drain-started')[-1], lab.events('asleep')[-1]
        self.assertEqual(asleep.detail['took_s'], round(asleep.at - drained.at),
                         'every completed shutdown carries its drain seconds, from its begin')
        lab.world.power_on(Actor.OUTSIDER, 'button')
        lab.until(Phase.AWAKE, 3 * MINUTE)
        self.assertTrue(lab.run(HOUR, lambda: lab.world.host.state is HostState.ON),
                        'the host is not fully on, so an outside switch-off would have no effect')
        lab.world.request_shutdown(Actor.OUTSIDER, 'button')
        lab.until(Phase.ASLEEP, 5 * MINUTE)
        causes = lab.causes()
        woke = max(index for index, cause in enumerate(causes) if cause in ('external-on', 'wake-started'))
        after = causes[woke:]
        self.assertEqual(after[-1], 'unexpected-off', 'the last power-off was not hostnap\'s')
        self.assertNotIn('asleep', after, 'no completed shutdown since the wake: not a planned sleep')


class Drilling(ModesTest):
    def drill(self, lab: Lab, within_s: float = HOUR) -> Any:
        lab.engine.start_drill('me')
        if not lab.run(within_s, lambda: lab.engine.snapshot.drill.state in ('passed', 'failed')):
            raise AssertionError(f'{lab.engine.snapshot.drill}\n{lab.story()}')
        return lab.engine.snapshot.drill

    def test_it_proves_the_power_source_and_brings_everything_back(self) -> None:
        for meter in (False, True):
            with self.subTest(meter=meter):
                lab = self.lab(meter=meter)
                self.assertEqual(lab.engine.snapshot.power_proven, ())
                drill = self.drill(lab)
                self.assertEqual((drill.state, drill.rounds), ('passed', 1), drill.note)
                self.assertTrue(drill.off_s > 20 and drill.ready_s > 60)
                self.assertEqual(lab.engine.snapshot.power_proven, ('bmc', 'meter') if meter else ('bmc',))
                self.assertTrue(drilled(lab.store, lab.process.panel))
                off, on = (lab.world.entries(what)[0].at for what in ('host.off', 'host.on'))
                self.assertGreaterEqual(on - off, MINUTE, 'it stays off a while')
                lab.settled()
                self.assertEqual(lab.engine.snapshot.mode, Mode.OBSERVE)
                self.assertEqual(lab.boots(), 2)

    def test_wake_on_lan_has_to_work_twice(self) -> None:
        lab = self.lab(config(power=WOL), standalone=True)
        drill = self.drill(lab)
        self.assertEqual((drill.state, drill.rounds, drill.round), ('passed', 2, 2), drill.note)
        self.assertEqual(lab.boots(), 3)
        lab.settled()

        lab = self.lab(config(power=WOL), standalone=True)
        lab.engine.start_drill('me')
        self.assertTrue(lab.run(HOUR, lambda: lab.boots() == 2))
        lab.world.host.mac = '00:00:5E:00:53:99'    # the card no longer listens
        self.assertTrue(lab.run(HOUR, lambda: lab.engine.snapshot.drill.state == 'failed'))
        self.assertIn('on by hand', lab.engine.snapshot.drill.note)

    def test_a_host_that_does_not_come_back_fails_it_and_is_still_wanted(self) -> None:
        lab = self.lab()
        lab.world.bmc.ignores = ('on',)
        drill = self.drill(lab)
        self.assertEqual((drill.state, lab.phase), ('failed', Phase.WAKING))
        with self.assertRaises(Refused):
            lab.engine.arm('me')
        lab.world.bmc.ignores = ()
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertEqual(lab.engine.snapshot.drill.state, 'failed')

    def test_a_host_that_switches_itself_on_fails_it(self) -> None:
        lab = self.lab()
        lab.engine.start_drill('me')
        lab.until(Phase.ASLEEP)
        lab.world.power_on(Actor.OUTSIDER, 'broadcast')
        self.assertTrue(lab.run(HOUR, lambda: lab.engine.snapshot.drill.state == 'failed'))
        self.assertIn('itself on again', lab.engine.snapshot.drill.note)
        lab.run(5 * MINUTE)
        lab.settled()

    def test_a_guest_that_does_not_come_back_fails_it(self) -> None:
        lab = self.lab()
        lab.engine.start_drill('me')
        lab.until(Phase.ASLEEP)
        lab.world.guests[4101].lock = 'migrate'
        self.assertTrue(lab.run(HOUR, lambda: lab.engine.snapshot.drill.state == 'failed'))
        self.assertIn('nas (4101)', lab.engine.snapshot.drill.note)

    def test_it_waits_for_people_and_gives_up_after_a_while(self) -> None:
        lab = self.lab()
        lab.world.person_arrives(4001)
        lab.run(2 * MINUTE)
        drill = self.drill(lab)
        self.assertEqual((drill.state, self.touched(lab), lab.events('drain-started')), ('failed', [], []))
        self.assertIn('media (4001) is in use', drill.note)

    def test_a_demand_cancels_it(self) -> None:
        lab = self.lab()
        lab.engine.start_drill('me')
        lab.until(Phase.DRAINING)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertEqual((lab.engine.snapshot.drill.state, lab.boots()), ('failed', 1))

    def test_disarming_stops_it_until_the_host_is_asked_to_shut_down(self) -> None:
        lab = self.lab()
        lab.world.person_arrives(4001)
        lab.run(2 * MINUTE)
        lab.engine.start_drill('me')
        lab.run(10)
        lab.engine.disarm('me')
        lab.run(10)
        self.assertEqual((lab.engine.snapshot.drill.state, self.touched(lab)), ('failed', []))
        for at_the_last_moment in (False, True):
            with self.subTest(at_the_last_moment=at_the_last_moment):
                lab = self.lab()
                lab.engine.start_drill('me')
                if at_the_last_moment:
                    lab.before_commit(Phase.DRAINING, lambda lab=lab: lab.engine.disarm('me'))
                lab.until(Phase.DRAINING)
                if not at_the_last_moment:
                    lab.engine.disarm('me')
                lab.until(Phase.AWAKE)
                self.assertEqual((lab.engine.snapshot.drill.state, lab.boots()), ('failed', 1))
                self.assertIn('me stopped it', lab.engine.snapshot.drill.note)
                lab.settled()

    def test_a_drill_that_ends_before_the_power_off_leaves_the_earlier_proof(self) -> None:
        def stopped(lab: Lab) -> None:
            lab.engine.disarm('me')

        def wanted(lab: Lab) -> None:
            lab.until(Phase.DRAINING)
            lab.demand()

        def failed(lab: Lab) -> None:
            lab.until(Phase.DRAINING)
            lab.world.guests[4001].ignores_shutdown = True
        for end in (stopped, wanted, failed):
            for again in (False, True):
                with self.subTest(end.__name__, again=again):
                    lab = self.lab(armed=True)
                    for _ in range(1 + again):
                        lab.engine.start_drill('me')
                        end(lab)
                        self.assertTrue(lab.run(HOUR, lambda lab=lab: lab.phase is Phase.AWAKE
                                                and lab.engine.snapshot.drill.state == 'failed'), lab.story())
                    self.assertTrue(drilled(lab.store, lab.process.panel))
                    self.assertNotIn('wake-unproven', lab.keys())
                    lab.engine.arm('me')
                    lab.engine._panel.fingerprint = 'another'
                    self.assertIn('have changed', str(lab.engine.refusal('arm')))

    def test_a_drill_that_fails_after_the_power_off_takes_the_earlier_proof_away(self) -> None:
        lab = self.lab(armed=True)
        lab.world.bmc.ignores = ('on',)
        self.assertEqual(self.drill(lab).state, 'failed')
        self.assertFalse(drilled(lab.store, lab.process.panel))
        self.assertIn('after a drill has passed', str(lab.engine.refusal('arm')))

    def test_the_events_say_who_asked(self) -> None:
        lab = self.lab()
        lab.run(6 * MINUTE)
        self.drill(lab)
        self.assertEqual(lab.events('drill-started')[0].text,
                         'me started a drill: titan goes off and is woken again.')
        begun = lab.events('drain-started')[0]
        self.assertEqual((begun.text, begun.detail['who']),
                         ('titan goes off for the drill that me started.', 'me'))
        self.assertRegex(lab.events('would-wake')[0].text,
                         r'^titan would have slept for .* until now\. Now it goes off for a drill\.$')
        self.assertFalse(lab.events('would-wake')[0].detail['early'], 'nobody used it')
        lab.run(HOUR)
        lab.engine.arm('me')
        lab.engine.sleep_now('ann')
        lab.until(Phase.DRAINING)
        begun = lab.events('drain-started')[-1]
        self.assertEqual((begun.text, begun.detail['who']),
                         ('titan goes to sleep because ann asked for it.', 'ann'))
        lab = self.lab(config(power=WOL), standalone=True)
        lab.engine.start_drill('me')
        self.assertTrue(lab.events('drill-started')[0].text.endswith('goes off and is woken again, twice.'))

    def test_disarming_later_does_not_leave_the_host_off(self) -> None:
        for phase in (Phase.POWERING_OFF, Phase.ASLEEP):
            with self.subTest(phase):
                lab = self.lab()
                lab.engine.start_drill('me')
                lab.until(phase)
                lab.engine.disarm('me')
                self.assertTrue(lab.run(HOUR, lambda lab=lab: lab.engine.snapshot.drill.state == 'passed'))
                lab.settled()

    def test_a_clock_that_is_corrected_does_not_end_a_drill_that_waits(self) -> None:
        for jump_s in (20 * MINUTE, -20 * MINUTE):
            with self.subTest(jump_s=jump_s):
                lab = self.lab()
                lab.world.person_arrives(4001)
                lab.run(2 * MINUTE)
                lab.engine.start_drill('me')
                lab.run(30)
                lab.clock.jump(jump_s)
                lab.run(17 * MINUTE)
                self.assertEqual(lab.engine.snapshot.drill.state, 'waiting')
                lab.run(4 * MINUTE)
                self.assertEqual(lab.engine.snapshot.drill.state, 'failed')

    def test_a_record_of_another_version_is_read_as_far_as_possible(self) -> None:
        lab = self.lab(armed=True)
        for known in (True, False):
            with self.subTest(known=known):
                lab.tx(lambda tx, known=known: tx.put('drill', {
                    **(tx.get('drill') if known else {'state': 'passed'}), 'colour': 'blue'}))
                lab.run(MINUTE)
                self.assertEqual((lab.engine.snapshot.problem, lab.engine.snapshot.drill is not None),
                                 ('', known))

    def test_a_source_that_says_nothing_true_fails_it_before_anything_stops(self) -> None:
        lab = self.lab()
        lab.world.bmc.reachable = False
        lab.run(3 * MINUTE)
        drill = self.drill(lab)
        self.assertEqual((drill.state, self.touched(lab)), ('failed', []))

    def test_a_disk_that_fails_ends_it_before_the_host_goes_off(self) -> None:
        def full() -> None:
            raise OSError('No space left on device')

        def fail(lab: Lab) -> None:
            lab.store._open_disk = full     # type: ignore[assignment,method-assign]
            lab.store._leave_disk(sqlite3.OperationalError('disk full'))
        for at_the_last_moment in (False, True):
            with self.subTest(at_the_last_moment=at_the_last_moment):
                lab = self.lab()
                lab.engine.start_drill('me')
                if at_the_last_moment:
                    lab.before_commit(Phase.DRAINING, partial(fail, lab))
                lab.until(Phase.DRAINING)
                if not at_the_last_moment:
                    fail(lab)
                lab.until(Phase.AWAKE)
                self.assertFalse(lab.store.durable)
                self.assertEqual((lab.engine.snapshot.drill.state, lab.boots()), ('failed', 1))
                with self.assertRaisesRegex(Refused, 'cannot write'):
                    lab.engine.start_drill('me')

    def test_a_drill_that_waits_ends_even_if_the_host_disappears(self) -> None:
        lab = self.lab()
        lab.world.person_arrives(4001)
        lab.run(2 * MINUTE)
        lab.engine.start_drill('me')
        lab.run(MINUTE)
        lab.world.host.after_mains = 'off'
        lab.world.cut_mains()
        lab.run(20 * MINUTE)
        self.assertEqual(lab.engine.snapshot.drill.state, 'failed')

    def test_a_drill_whose_journal_is_lost_does_not_block_the_next_one(self) -> None:
        for lost, phase in (('operation', Phase.DRAINING), ('drill', Phase.ASLEEP)):
            with self.subTest(lost):
                lab = self.lab()
                lab.engine.start_drill('me')
                lab.until(phase)
                lab.tx(lambda tx, lost=lost: tx.delete(lost))
                lab.run(3 * MINUTE)
                if lost == 'drill':
                    self.assertFalse(lab.op.drill)
                    lab.demand()
                lab.until(Phase.AWAKE)
                lab.run(2 * MINUTE)
                self.assertEqual(self.drill(lab).state, 'passed')

    def test_only_one_at_a_time_and_only_while_awake(self) -> None:
        lab = self.lab()
        lab.engine.start_drill('me')
        with self.assertRaisesRegex(Refused, 'under way'):
            lab.engine.start_drill('you')
        lab = self.lab(awake=False)
        with self.assertRaisesRegex(Refused, 'not awake'):
            lab.engine.start_drill('me')

    def test_a_proof_that_cannot_be_saved_does_not_get_lost(self) -> None:
        lab = self.lab()
        lab.engine.start_drill('me')
        lab.until(Phase.POWERING_OFF)
        save, failed = lab.store.save_proofs, []

        def fail(proofs: Any) -> None:
            if failed:
                save(proofs)
            else:
                failed.append(1)
                raise StoreError('The disk hiccuped.')
        lab.store.save_proofs = fail    # type: ignore[method-assign]
        self.assertTrue(lab.run(HOUR, lambda: lab.engine.snapshot.drill.state == 'passed'), lab.story())
        self.assertEqual((failed, lab.engine.snapshot.power_proven), ([1], ('bmc',)))

    def test_it_works_while_armed_and_with_a_pause_in_the_way(self) -> None:
        lab = self.lab(armed=True)
        lab.tx(lambda tx: holds.pause(tx, 'me'))
        lab.engine.start_drill('me')
        lab.run(5 * MINUTE)
        self.assertEqual((lab.phase, lab.world.host.state), (Phase.AWAKE, HostState.ON))
        self.assertIn('paused sleeping', lab.engine.snapshot.drill.note)
        lab.tx(holds.resume)
        self.assertTrue(lab.run(HOUR, lambda: lab.engine.snapshot.drill.state == 'passed'))
        self.assertEqual(lab.engine.snapshot.mode, Mode.ARMED)


if __name__ == '__main__':
    unittest.main()
