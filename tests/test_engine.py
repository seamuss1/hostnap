"""The state machine in the simulated lab: every detail of DESIGN section 4, and what the parts, the
operator and the schedules may expect. Crashes are in test_engine_crash.py, the drill and observe
mode in test_engine_modes.py."""
from __future__ import annotations

import unittest
from dataclasses import replace
from functools import partial
from itertools import pairwise
from typing import Any
from unittest import mock

from hostnap import holds
from hostnap.backup import BackupWindow
from hostnap.engine import report
from hostnap.fronts import Fronts, State
from hostnap.fronts.listener import RelayListener
from hostnap.model import Blocker, HookMoment, Kind, Mode, Phase, Refused
from hostnap.ports import Finished
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, HostState
from hostnap.store import CAUSES, DAY_S, Operation, StoreBusy, StoreError, Tx
from tests.test_engine_support import IPMI, WOL, Lab, config

MINUTE, HOUR = 60.0, 3600.0
IDLE_S = 300.0
SLOWLY = 'sample_max_age = "10m"'     # with check = "5m": a calmer pace for tests that last a day


class EngineTest(unittest.TestCase):
    def lab(self, *args: Any, **options: Any) -> Lab:
        lab = Lab(*args, **options)
        self.addCleanup(lab.close)
        return lab

    def asleep(self, *args: Any, **options: Any) -> Lab:
        """A lab whose host hostnap has just put to sleep."""
        lab = self.lab(*args, **options)
        lab.until(Phase.ASLEEP)
        return lab

    def asked(self, lab: Lab, what: str, actor: Actor = Actor.CONTROLLER) -> list[Any]:
        return lab.world.entries(what, actor=actor)


class Sleeping(EngineTest):
    def test_an_idle_host_goes_down_in_order_and_comes_back_when_asked(self) -> None:
        lab = self.lab()
        begun = lab.world.now
        lab.until(Phase.DRAINING)
        self.assertGreaterEqual(lab.world.now - begun, IDLE_S)
        lab.until(Phase.ASLEEP)
        stops = [entry.subject for entry in self.asked(lab, 'guest.shutdown')]
        self.assertEqual(stops, ['guest:4001', 'guest:4101'], 'in ascending stop_order')
        first = lab.world.entries('guest.stopped', 'guest:4001')[0].at
        self.assertGreaterEqual(self.asked(lab, 'guest.shutdown', )[1].at, first, 'one at a time')
        self.assertIn('nas', lab.events('guest-stopped')[1].text)
        lab.run(HOUR)
        self.assertEqual(lab.phase, Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertEqual(len(self.asked(lab, 'host.on')), 1)
        self.assertEqual(set(lab.causes()) - set(CAUSES), set())

    def test_host_shutdown_follows_the_last_guest_stop(self) -> None:
        lab = self.lab()
        lab.world.guests[4101].shutdown_s = 175.0
        lab.until(Phase.ASLEEP)
        [shutdown] = self.asked(lab, 'host.shutdown')
        for vmid in (4001, 4101):
            [stopped] = lab.world.entries('guest.stopped', f'guest:{vmid}')
            self.assertGreaterEqual(shutdown.at, stopped.at)

    def test_idle_drain_started_precedes_asleep(self) -> None:
        lab = self.asleep()
        events = [event for event in lab.events() if event.cause in ('drain-started', 'asleep')]
        self.assertEqual([event.cause for event in events], ['drain-started', 'asleep'])
        self.assertEqual(events[0].detail['cause'], 'idle')

    def test_the_other_way_to_ask_for_the_shutdown_is_the_bmc(self) -> None:
        lab = self.asleep(config(power='driver = "ipmi"\naddress = "192.0.2.21"\nuser = "hostnap"\n'
                                       'password_file = "/etc/hostnap/bmc"\nsoft_off = "bmc"'))
        self.assertEqual([entry.subject for entry in self.asked(lab, 'host.shutdown')], ['ipmi'])

    def test_a_cluster_list_that_lags_is_never_evidence(self) -> None:
        """The world repeats old figures in its cluster-wide list for some seconds; the drain needs the
        guests' own word and must neither stumble over the list nor trust it."""
        lab = self.lab()
        lab.world.guests[4001].shutdown_s = 100.0
        lab.until(Phase.ASLEEP)
        gone = lab.world.entries('guest.stopped', 'guest:4001')[0].at
        self.assertGreaterEqual(self.asked(lab, 'host.shutdown')[0].at, gone)

    def test_use_starts_the_idle_time_again_and_a_job_only_delays(self) -> None:
        lab = self.lab()
        lab.run(200)
        lab.part.found = [Blocker(Kind.JOB, 'job', 'A job runs.')]
        lab.run(200)
        self.assertEqual(lab.phase, Phase.AWAKE)
        lab.part.found = []
        lab.run(70)
        self.assertNotEqual(lab.phase, Phase.AWAKE, 'the idle time went on underneath')

        lab = self.lab()
        lab.run(200)
        lab.part.found = [Blocker(Kind.IN_USE, 'use', 'Somebody is here.')]
        lab.run(70)
        lab.part.found = []
        lab.run(IDLE_S - 65)
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertLess(lab.engine.snapshot.idle_s, IDLE_S)
        lab.until(Phase.DRAINING, 130)

    def test_a_full_idle_interval_follows_a_restart_a_pause_a_boot_and_a_gap(self) -> None:
        def restart(lab: Lab) -> None:
            lab.restart()

        def pause(lab: Lab) -> None:
            lab.tx(lambda tx: holds.pause(tx, 'owner'))
            lab.run(61)
            lab.tx(holds.resume)

        def reboot(lab: Lab) -> None:
            host = lab.world.host       # so quick that no look falls into the gap
            host.post_s = host.kernel_s = host.join_s = 5.0
            lab.world.force_off(Actor.OUTSIDER, 'reset', and_on=True)
            lab.world.advance(20)

        def nobody_looked(lab: Lab) -> None:
            lab.world.advance(400)
        for interrupt in (restart, pause, reboot, nobody_looked):
            with self.subTest(interrupt.__name__):
                # Without a guest whose traffic is measured, which would begin anew as well.
                lab = self.lab(config(role='ignore'))
                lab.run(IDLE_S - 50)
                interrupt(lab)
                since = lab.world.now
                lab.until(Phase.DRAINING)
                self.assertGreaterEqual(lab.world.now - since, IDLE_S - 1)

    def test_a_full_idle_interval_follows_a_clock_that_is_set(self) -> None:
        for jump_s in (2 * HOUR, -2 * HOUR):
            with self.subTest(jump_s=jump_s):
                lab = self.lab(config(role='ignore'))
                lab.run(IDLE_S - 50)
                self.assertGreater(lab.engine.snapshot.idle_s, IDLE_S - 70)
                lab.clock.jump(jump_s)
                since = lab.world.now
                lab.until(Phase.DRAINING)
                self.assertGreaterEqual(lab.world.now - since, IDLE_S - 1)

    def test_a_demand_restarts_the_idle_time_and_a_monitor_that_polls_does_not(self) -> None:
        lab = self.lab(config(idle='10m'))
        lab.run(4 * MINUTE)
        before = lab.engine.snapshot.idle_s
        assert before is not None
        lab.world.set_traffic(4001, 20_000.0)       # below the limit: a monitor asks the guest things
        lab.run(3 * MINUTE)
        self.assertAlmostEqual(lab.engine.snapshot.idle_s, before + 3 * MINUTE, delta=30)
        demand = lab.demand()
        lab.run(MINUTE)
        self.assertIsNone(lab.engine.snapshot.idle_s)
        lab.tx(lambda tx: holds.withdraw(tx, demand.demand.id))
        ended = lab.world.now
        lab.until(Phase.DRAINING, 15 * MINUTE)
        self.assertGreaterEqual(lab.world.now - ended, 10 * MINUTE)

    def test_no_sleep_shortly_before_a_scheduled_wake(self) -> None:
        # The lab begins at 07:00.
        lab = self.lab(config(wake='[[host.wake.schedule]]\nname = "soon"\nat = "07:24"'))
        lab.run(6 * MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'wake-soon'}))
        self.assertEqual(lab.engine.snapshot.next_wake.source, 'schedule:soon')
        lab = self.lab(config(wake='[[host.wake.schedule]]\nname = "later"\nat = "07:40"'))
        lab.until(Phase.DRAINING, 10 * MINUTE)

    def test_the_opening_of_a_backup_window_counts_as_a_wake_too(self) -> None:
        window = ('[[backup.window]]\nname = "nightly"\nat = "07:15"\n[[backup.window.job]]\nname = "all"\n'
                  'kind = "vzdump"\nguests = [4001]\nstorage = "backup1"\nmax_runtime = "1h"')
        lab = self.lab(config(more=window))
        lab.run(6 * MINUTE)
        self.assertEqual(lab.keys(), {'wake-soon'})

    def test_an_open_backup_window_holds_back_the_idle_sleep_and_the_requested_one(self) -> None:
        window = '''
[[backup.target]]
name = "nas"
guest = 4101
address = "192.0.2.51"
user = "root"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
[[backup.window]]
name = "nightly"
at = "23:00"
[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
max_runtime = "30m"
'''
        for requested in (False, True):
            with self.subTest(requested=requested):
                lab = self.lab(config(more=window, wake='linger = "1m"'))
                lab.run(1)
                ports = lab.process.ports
                backups = BackupWindow(lab.config.backup, lab.store, ports.clock, lab.engine._pve,
                                       ports.runner, holds.WakeLimits(MINUTE))
                lab.engine._parts = (*lab.engine._parts, backups)
                lab.world.stop_guest(lab.world.guests[4101], PERSON)    # so the job only waits
                backups.run_now('nightly')
                lab.run(3 * MINUTE)
                if requested:
                    lab.engine.sleep_now('me')
                lab.run(9 * MINUTE)
                self.assertGreaterEqual(lab.engine.snapshot.idle_s, IDLE_S)
                [held] = lab.keys()
                self.assertTrue(held.startswith('backup-window:'), held)
                self.assertEqual((lab.phase, lab.events('drain-started')), (Phase.AWAKE, []))
                if requested:
                    self.assertEqual(lab.engine.snapshot.sleep_request.state, 'waiting')
                lab.until(Phase.DRAINING, 10 * MINUTE)
                self.assertEqual(backups.current(), [], 'the window had ended before')

    def test_a_damaged_record_of_an_open_window_does_not_let_the_host_go(self) -> None:
        window = ('[[backup.window]]\nname = "nightly"\nat = "23:00"\n[[backup.window.job]]\nname = "all"\n'
                  'kind = "vzdump"\nguests = [4001]\nstorage = "backup1"\nmax_runtime = "1h"')
        lab = self.lab(config(more=window))
        lab.run(1)
        ports = lab.process.ports
        backups = BackupWindow(lab.config.backup, lab.store, ports.clock, lab.engine._pve, ports.runner)
        backups.run_now('nightly')
        lab.tx(lambda tx: tx.execute("UPDATE windows SET state = '{}'"))
        lab.tx(lambda tx: tx.execute('DELETE FROM demands'))
        lab.engine._parts = (*lab.engine._parts, backups)
        lab.run(30 * MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'part:backup'}))
        self.assertEqual(lab.events('drain-started'), [])

    def test_after_enough_sleeps_in_a_day_the_host_stays_on(self) -> None:
        lab = self.lab(config(check='5m', sleep=f'max_per_day = 2\n{SLOWLY}', wake='linger = "1m"'))
        for _ in range(2):
            lab.until(Phase.ASLEEP)
            lab.demand()
            lab.until(Phase.AWAKE)
        lab.run(2 * HOUR)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'sleep-limit'}))
        self.assertEqual(len(lab.events('sleep-limit')), 1)
        self.assertEqual(lab.events('awake-long'), [])
        lab.until(Phase.ASLEEP, DAY_S)

    def test_a_guest_that_is_still_missing_is_not_forgotten_by_the_next_sleep(self) -> None:
        lab = self.asleep(config(idle='2m', wake='linger = "1m"'))
        nas = lab.world.guests[4101]
        nas.onboot, nas.lock = False, 'migrate'
        lab.demand()
        lab.until(Phase.AWAKE, 20 * MINUTE)
        nas.lock = ''
        self.assertEqual(lab.op.guests, (4101,))
        lab.until(Phase.ASLEEP)
        self.assertEqual([entry.subject for entry in self.asked(lab, 'guest.shutdown')],
                         ['guest:4001', 'guest:4101', 'guest:4001'], 'what does not run is not asked to stop')
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()

    def test_a_guest_that_never_starts_is_left_to_the_owner_even_if_the_host_sleeps_often(self) -> None:
        lab = self.asleep(config(idle='2m', wake='linger = "1m"'))
        nas = lab.world.guests[4101]
        nas.onboot, nas.lock = False, 'migrate'
        for _ in range(3):
            lab.demand()
            lab.until(Phase.AWAKE, 20 * MINUTE)
            lab.run(MINUTE)
            nas.lock = ''       # a lock would keep the host awake for a while
            nas.status = 'stopped'
            lab.world.faults.add('pve POST */lxc/4101/status/start', 'status', times=None)
            lab.until(Phase.ASLEEP)
        self.assertEqual([event.detail['final'] for event in lab.events('guest-start-failed')], [False, True])
        self.assertLess(lab.events('awake')[-1].detail['took_s'], 2 * MINUTE, 'nobody waits for it any more')

    def test_without_the_time_of_the_boot_or_the_guests_there_is_no_drain(self) -> None:
        for match in ('pve GET /nodes/titan/status', 'pve GET /nodes/titan/qemu'):
            with self.subTest(match):
                lab = self.lab()
                lab.run(MINUTE)
                lab.world.faults.add(match, 'status', times=None)
                lab.run(3 * HOUR)
                self.assertEqual(self.asked(lab, 'guest.shutdown'), [])
                self.assertIn('host-unseen', lab.keys())


class Cancelling(EngineTest):
    def draining(self, **options: Any) -> Lab:
        lab = self.lab(**options)
        lab.until(Phase.DRAINING)
        lab.run(6)      # the first guest has been asked
        return lab

    def assert_restored(self, lab: Lab) -> None:
        lab.until(Phase.AWAKE, 10 * MINUTE)
        lab.settled()
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])

    def test_whoever_wants_the_host_does_not_wait_for_the_checks(self) -> None:
        """They ask programs of the owner, and one that hangs takes a minute."""
        lab = self.draining()
        asked: list[Phase] = []
        lab.part.on_blockers = lambda: asked.append(lab.op.phase)
        lab.demand()
        self.assertTrue(lab.run(10, lambda: lab.phase is Phase.RESTORING))
        self.assertNotIn(Phase.DRAINING, asked)
        self.assert_restored(lab)

    def test_danger_that_shows_only_during_a_drain_counts_as_a_failure(self) -> None:
        """Nobody wanted the host, so it must not be tried again every few minutes without a word."""
        lab = self.lab()

        def look() -> None:
            stopped = lab.world.guests[4001].status == 'stopped'
            lab.part.found = [Blocker(Kind.UNSAFE, 'odd', 'That is not safe.')] if stopped else []
        lab.part.on_blockers = look
        lab.run(3 * HOUR)
        self.assertEqual(len(lab.events('drain-started')), 4, 'after pauses of 5, 15 and 60 minutes')
        self.assertIn('not safe', lab.events('drain-failed')[0].text)
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])

    def test_no_guest_is_stopped_while_the_running_tasks_are_unknown(self) -> None:
        """Not even once that fault has been waited out."""
        lab = self.draining()
        lab.tx(lambda tx: tx.fault_seen('unread:tasks', 'The running tasks cannot be read.'))
        lab.tx(lambda tx: tx.fault_tolerated('unread:tasks'))
        lab.world.faults.add('pve GET /nodes/titan/tasks', 'status', times=None)
        lab.run(MINUTE)
        self.assertEqual((lab.phase, len(self.asked(lab, 'guest.shutdown'))), (Phase.DRAINING, 1))
        self.assert_restored(lab)
        self.assertIn('whether a backup or another task runs', lab.events('drain-failed')[0].text)
        lab.run(5 * HOUR)
        self.assertEqual(len(self.asked(lab, 'guest.shutdown')), 1, 'a backup could be cut off, at any time')
        self.assertIn('host-unseen', lab.keys())

    def test_the_alert_after_an_hour_does_not_promise_a_sleep_while_the_tasks_are_unknown(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve GET /nodes/titan/tasks', 'status', times=None)
        lab.run(HOUR + 5 * MINUTE)
        [told] = lab.events('fault-tolerated')
        self.assertIn('titan stays on until hostnap can see what runs on it.', told.text)
        self.assertNotIn('no longer keeps', told.text)

    def test_whatever_wants_the_host_cancels_a_drain(self) -> None:
        def console(lab: Lab) -> None:
            lab.world.person_works('vncproxy', '4101', 60)
        cases = {
            'a demand': lambda lab: lab.demand(),
            'a lease': lambda lab: lab.tx(lambda tx: holds.acquire(tx, 'me', 'work', 600)),
            'a pause': lambda lab: lab.tx(lambda tx: holds.pause(tx, 'me')),
            'disarm': lambda lab: lab.engine.disarm('me'),
            'a console': console,
            'traffic': lambda lab: lab.world.person_arrives(4101),
            'another guest': lambda lab: lab.world.start_guest(lab.world.guests[4002], PERSON),
        }
        for what, do in cases.items():
            with self.subTest(what):
                lab = self.draining()
                lab.world.guests[4101].shutdown_s = 100.0   # traffic needs a moment to be measured
                do(lab)
                self.assert_restored(lab)
                self.assertEqual(len(lab.events('drain-cancelled')), 1)
                self.assertEqual(lab.events('drain-failed'), [])
                if what != 'another guest':     # that may have been a watchdog
                    self.assertIsNone(lab.tx(lambda tx: tx.get('drain_failures')), 'use is no failure')

    def test_a_demand_in_the_very_moment_of_each_commit_is_never_overlooked(self) -> None:
        """Another thread asks while the parts are being asked, after the engine last read the holds."""
        for phase in (Phase.AWAKE, Phase.DRAINING):
            for when in range(2):
                with self.subTest(phase, when=when):
                    lab = self.lab()
                    seen = []

                    def ask(lab: Lab = lab, phase: Phase = phase, seen: list[int] = seen,
                            when: int = when) -> None:
                        op = lab.op
                        idle = lab.engine._idle_s() >= IDLE_S - 60
                        if op.phase is phase and (phase is Phase.DRAINING or idle):
                            seen.append(1)
                            if len(seen) == when + 1:
                                lab.demand()
                    lab.part.on_blockers = ask
                    lab.run(20 * MINUTE)
                    self.assertGreater(len(seen), when)
                    self.assertEqual(self.asked(lab, 'host.shutdown'), [])
                    lab.settled()

    def test_what_a_part_records_during_the_tick_stops_the_commit(self) -> None:
        lab = self.lab()
        lab.part.on_blockers = lambda: lab.tx(lambda tx: tx.event('claim-queued', 'A claim came in.'))
        lab.run(20 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)

    def test_the_commit_itself_looks_at_holds_mode_and_disk(self) -> None:
        """Even if nothing was recorded about the change."""
        def hold(tx: Tx) -> None:
            tx.execute("INSERT INTO demands (id, source, reason, created, expires) "
                       "VALUES ('d-1', 'cli', 'quietly', ?, ?)", tx.now, tx.now + HOUR)

        def disarm(tx: Tx) -> None:
            tx.set_mode(Mode.OBSERVE)
        for change in (hold, disarm):
            for phase, undone in ((Phase.AWAKE, 'guest.shutdown'), (Phase.DRAINING, 'host.shutdown')):
                with self.subTest(change.__name__, phase=phase):
                    lab = self.lab()
                    lab.run(MINUTE)
                    done = lab.before_commit(phase, partial(lab.tx, change))
                    lab.run(10 * MINUTE)
                    self.assertTrue(done)
                    self.assertEqual(self.asked(lab, undone), [])

    def test_a_demand_while_the_boot_id_is_read_is_seen(self) -> None:
        lab = self.lab(ssh=True)
        lab.run(MINUTE)
        read = lab.engine._boot_id

        def slowly() -> str:
            lab.demand()
            return read()
        lab.engine._boot_id = slowly    # type: ignore[method-assign]
        lab.run(20 * MINUTE)
        self.assertEqual((lab.phase, self.asked(lab, 'guest.shutdown')), (Phase.AWAKE, []))

    def test_a_drain_that_is_interrupted_again_and_again_comes_to_an_end(self) -> None:
        lab = self.lab()
        lab.until(Phase.DRAINING)
        lab.part.on_blockers = lambda: lab.tx(lambda tx: tx.event('front-ignored', 'A packet came in.'))
        lab.until(Phase.RESTORING, 10 * MINUTE)
        self.assert_restored(lab)

    def test_a_demand_after_the_commit_waits_for_off_and_then_wakes(self) -> None:
        lab = self.lab()
        lab.until(Phase.POWERING_OFF)
        lab.world.advance(1)
        with self.assertRaisesRegex(Refused, 'Too late'):
            lab.tx(lambda tx: holds.acquire(tx, 'me', 'work', 600))
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertEqual(lab.boots(), 2)
        self.assertEqual([one for one in lab.causes() if one in ('asleep', 'wake-started')],
                         ['asleep', 'wake-started'])

    def test_demand_during_a_drain_restarts_the_full_idle_interval(self) -> None:
        lab = self.lab(config(idle='20m', role='ignore'))
        lab.until(Phase.DRAINING)
        lab.run(MINUTE, lambda: not lab.world.guests[4001].running)
        self.assertFalse(lab.world.guests[4001].running)
        demand = lab.demand()
        lab.until(Phase.RESTORING)
        lab.tx(lambda tx: holds.withdraw(tx, demand.demand.id))
        lab.until(Phase.AWAKE)
        restored_at = lab.world.now
        lab.run(20 * MINUTE - 1)
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])
        lab.until(Phase.DRAINING, 2 * MINUTE)
        self.assertGreaterEqual(lab.world.now - restored_at, 20 * MINUTE)

    def test_a_demand_reports_cancellation_before_guest_recovery(self) -> None:
        lab = self.draining()
        self.assertTrue(lab.run(MINUTE, lambda: not lab.world.guests[4001].running))
        lab.demand()
        self.assert_restored(lab)
        causes = {'drain-started', 'drain-cancelled', 'guest-started', 'restored'}
        story = [cause for cause in lab.causes() if cause in causes]
        self.assertEqual(story[:2], ['drain-started', 'drain-cancelled'])
        self.assertEqual(story[-1], 'restored')
        self.assertTrue(story[2:-1])
        self.assertEqual(set(story[2:-1]), {'guest-started'})
        self.assertTrue(lab.engine.snapshot.ready)

    def test_a_job_that_interrupts_leaves_the_idle_time_but_not_at_once(self) -> None:
        lab = self.lab(config(idle='20m'))
        lab.until(Phase.DRAINING)
        lab.run(6)
        lab.part.found = [Blocker(Kind.JOB, 'job', 'A short job runs.')]
        lab.run(5)
        lab.part.found = []
        lab.until(Phase.AWAKE)
        since = lab.world.now
        lab.until(Phase.DRAINING)
        self.assertTrue(200 < lab.world.now - since < 400, lab.world.now - since)

    def test_only_service_guests_of_the_journal_are_started_again(self) -> None:
        lab = self.lab(config(more='[[host.guest]]\nvmid = 4102\nname = "cache"\nrole = "ignore"'))
        world = lab.world
        world.guests[4101].status = 'stopped'       # was not running before the drain
        world.add_guest(type(world.guests[4101])(4102, 'cache', type='lxc'), running=True)
        lab.until(Phase.DRAINING)
        lab.run(200, lambda: not world.guests[4001].running)
        world.start_guest(world.guests[4002], PERSON)
        lab.until(Phase.RESTORING)
        world.shutdown_guest(world.guests[4002], PERSON, 60)
        lab.until(Phase.AWAKE, HOUR)
        lab.run(MINUTE)
        self.assertEqual({vmid for vmid, guest in world.guests.items() if guest.running}, {4001, 4102})
        self.assertEqual({entry.subject for entry in self.asked(lab, 'guest.start')}
                         - {'guest:4001', 'guest:4102'}, set())

    def test_a_guest_that_became_on_demand_is_not_started_again(self) -> None:
        lab = self.draining()
        lab.world.guests[4002].status = 'stopped'
        lab.tx(lambda tx: tx.save_operation(replace(tx.operation(), guests=(4001, 4002, 4101))))
        lab.demand()
        self.assert_restored(lab)
        lab.run(20 * MINUTE)
        self.assertFalse(lab.world.guests[4002].running)

    def test_a_guest_that_was_stopped_and_runs_again_is_wanted(self) -> None:
        lab = self.lab()
        lab.world.guests[4101].shutdown_s = 100.0
        lab.until(Phase.DRAINING)
        lab.run(2 * MINUTE, lambda: 'nas' in lab.engine.snapshot.step)
        lab.world._guest_process(lab.world.guests[4001])     # without a task that would show it as well
        self.assert_restored(lab)
        self.assertIn('media (4001) was started', lab.events('drain-cancelled')[0].text)

    def test_a_restart_hidden_in_the_cluster_broadcast_cancels_the_drain(self) -> None:
        lab = self.lab()
        world = lab.world
        world.guests[4101].shutdown_s = 100.0
        lab.until(Phase.DRAINING)
        self.assertTrue(lab.run(2 * MINUTE, lambda: 'nas' in lab.engine.snapshot.step))
        self.assertFalse(world.guests[4001].running)
        self.assertTrue(world.guests[4101].running)
        broadcast = world.broadcasts['titan']
        self.assertEqual([broadcast.guests[vmid].status for vmid in (4001, 4101)],
                         ['stopped', 'running'])
        world._guest_process(world.guests[4001])
        lab.until(Phase.RESTORING, 9.0)
        self.assertIs(world.broadcasts['titan'], broadcast)
        self.assertIn('media (4001) was started', lab.events('drain-cancelled')[0].text)
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])

    def test_what_a_guest_does_while_it_shuts_down_is_not_use(self) -> None:
        lab = self.lab()
        lab.world.guests[4001].shutdown_s = 150.0
        lab.until(Phase.DRAINING)
        lab.run(6)
        lab.world.set_traffic(4001, 5_000_000.0)    # it saves its data
        lab.until(Phase.ASLEEP)
        self.assertEqual(lab.events('drain-cancelled'), [])

    def test_a_guest_that_somebody_uses_is_not_asked_a_second_time(self) -> None:
        """The first request was lost. The traffic of the guest is not that of its shutdown."""
        lab = self.lab()
        lab.world.faults.add('pve POST */qemu/4001/status/shutdown', 'drop')
        lab.until(Phase.DRAINING)
        lab.run(6)
        lab.world.person_arrives(4001)
        self.assert_restored(lab)
        self.assertEqual(self.asked(lab, 'guest.shutdown'), [])
        self.assertIn('media (4001) is in use', lab.events('drain-cancelled')[0].text)

    def test_a_guest_that_cannot_be_read_has_not_stopped(self) -> None:
        lab = self.draining()
        lab.world.faults.add('pve GET */qemu/4001/status/current', 'garbage', times=None)
        lab.run(2 * MINUTE)
        self.assertEqual([entry.subject for entry in self.asked(lab, 'guest.shutdown')], ['guest:4001'])
        self.assertEqual(lab.events('guest-stopped'), [])

    def test_the_engine_itself_needs_the_word_of_each_guest(self) -> None:
        """Even if no probe reports the guest that cannot be read."""
        lab = self.draining()
        lab.engine._parts = (lab.part,)
        lab.world.faults.add('pve GET */qemu/4001/status/current', 'garbage', times=None)
        lab.run(2 * MINUTE)
        self.assertEqual(len(self.asked(lab, 'guest.shutdown')), 1)

    def test_a_guest_that_stays_unreadable_is_not_asked_and_ends_the_drain(self) -> None:
        """The one whose turn has not come yet: nobody knows whether it runs."""
        lab = self.draining()
        lab.engine._parts = (lab.part,)
        lab.world.faults.add('pve GET */lxc/4101/status/current', 'garbage', times=None)
        lab.until(Phase.RESTORING, 10 * MINUTE)
        self.assertEqual([entry.subject for entry in self.asked(lab, 'guest.shutdown')], ['guest:4001'])
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])
        [failed] = lab.events('drain-failed')
        self.assertIn('It is not known whether nas (4101) has stopped.', failed.text)

    def test_the_last_guest_that_was_stopped_is_the_first_to_start(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST /nodes/titan/status', 'refuse', times=None)
        lab.until(Phase.POWERING_OFF)
        lab.demand()
        self.assert_restored(lab)
        self.assertEqual([entry.subject for entry in self.asked(lab, 'guest.start')],
                         ['guest:4101', 'guest:4001'])

    def test_a_new_fault_holds_a_drain_up_and_ends_it_if_it_stays(self) -> None:
        for lasting in (False, True):
            with self.subTest(lasting=lasting):
                lab = self.draining()
                lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Something is odd.')]
                lab.run(60)
                self.assertEqual((lab.phase, len(self.asked(lab, 'guest.shutdown'))), (Phase.DRAINING, 1))
                if lasting:
                    lab.until(Phase.RESTORING, 5 * MINUTE)
                    self.assert_restored(lab)
                else:
                    lab.part.found = []
                    lab.until(Phase.ASLEEP)

    def test_one_silent_look_is_no_reason_to_give_up(self) -> None:
        lab = self.draining()
        lab.world.faults.add('pve GET *', 'drop', times=12)
        lab.until(Phase.ASLEEP)
        self.assertEqual(lab.events('drain-cancelled') + lab.events('drain-failed'), [])

    def test_a_host_that_falls_silent_for_good_ends_the_drain_and_gets_its_guests_back(self) -> None:
        lab = self.draining()
        fault = lab.world.faults.add('pve GET *', 'refuse', times=None)
        lab.until(Phase.RESTORING)
        lab.world.faults.remove(fault)
        self.assert_restored(lab)
        self.assertEqual(len(lab.events('drain-failed')), 1)


class Failing(EngineTest):
    def test_sleeps_that_are_undone_again_and_again_become_rare_and_are_told(self) -> None:
        """Whatever undoes them. Once or twice may be chance, or a person."""
        def reboots(lab: Lab) -> None:
            off = lab.world._powers_off

            def off_and_on() -> None:
                off()
                lab.world.after(1, lambda: lab.world.power_on(Actor.HOST, 'firmware'))
            lab.world._powers_off = off_and_on  # type: ignore[method-assign]

        def started_again(lab: Lab) -> None:
            stopped, media = lab.world._guest_stopped, lab.world.guests[4001]

            def and_started(guest: Any) -> None:
                stopped(guest)
                if guest is media:
                    lab.world.after(8, lambda: lab.world._guest_process(media))
            lab.world._guest_stopped = and_started  # type: ignore[method-assign]

        def found(kind: Kind, lab: Lab) -> None:
            def look() -> None:
                stopped = lab.world.guests[4001].status == 'stopped'
                lab.part.found = [Blocker(kind, 'odd', 'Something odd.')] if stopped else []
            lab.part.on_blockers = look
        cases = {'went down and is on again': reboots, 'media (4001) was started': started_again,
                 'Something odd': partial(found, Kind.JOB), 'odd.': partial(found, Kind.FAULT)}
        for why, spoil in cases.items():
            with self.subTest(why):
                lab = self.lab(config(idle='10m', check='5m', sleep=SLOWLY))
                spoil(lab)
                lab.run(11 * HOUR)
                self.assertIn(why, lab.events('drain-failed')[0].text)
                begun = [event.at for event in lab.events('drain-started')]
                self.assertTrue(5 <= len(begun) <= 7, lab.story())
                self.assertGreaterEqual(begun[-1] - begun[-2], 4 * HOUR)
                self.assertEqual(len(lab.events('drain-cancelled')), 0 if why == 'odd.' else 2)
                self.assertNotIn('Nothing keeps it on', lab.story())
                self.assertLessEqual(lab.boots(), 8)

    def test_an_active_or_unreadable_gpu_guest_keeps_the_host_on(self) -> None:
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                lab = self.lab(config(check='5m', sleep=SLOWLY))
                guest = lab.world.guests[4002]
                self.assertTrue(guest.gpus)
                lab.world.start_guest(guest, PERSON)
                if unreadable:
                    lab.world.faults.add('pve GET */qemu/4002/status/current', 'garbage', times=None)
                lab.run(2 * HOUR)
                expected = 'unread:guest:4002' if unreadable else 'guest-on-demand:4002'
                self.assertIn(expected, {reason.key for reason in lab.engine.snapshot.reasons})
                self.assertEqual((lab.phase, self.asked(lab, 'host.shutdown')), (Phase.AWAKE, []))

    def test_a_guest_that_cannot_be_read_is_not_another_set_of_guests(self) -> None:
        lab = self.lab()
        lab.world.guests[4101].ignores_shutdown = True
        lab.run(2 * HOUR, lambda: len(lab.events('drain-failed')) == 2)
        lab.until(Phase.AWAKE)
        lab.world.faults.add('pve GET */qemu/4001/status/current', 'garbage', times=6)
        lab.run(5 * MINUTE)
        self.assertIn('drain-backoff', lab.keys())

    def test_the_pause_after_a_failure_is_as_long_as_before_when_the_clock_is_set(self) -> None:
        def restarted(lab: Lab) -> None:
            lab.run(8 * MINUTE)
            lab.restart()
            lab.clock.reboot()
        changes = {f'{jump_s:.0f} s': partial(lambda lab, jump_s: lab.clock.jump(jump_s), jump_s=jump_s)
                   for jump_s in (180 * DAY_S, HOUR, -HOUR)}
        for what, change in {**changes, 'a new boot of the controller': restarted}.items():
            with self.subTest(what):
                lab = self.lab()
                lab.world.guests[4101].ignores_shutdown = True
                lab.run(2 * HOUR, lambda lab=lab: len(lab.events('drain-failed')) == 2)
                failed = lab.world.now
                change(lab)
                lab.until(Phase.AWAKE)
                lab.until(Phase.DRAINING)
                self.assertAlmostEqual(lab.world.now - failed, 15 * MINUTE, delta=70)

    def test_a_failed_sleep_is_followed_by_a_full_idle_interval(self) -> None:
        lab = self.lab(config(idle='20m', role='ignore'))
        lab.world.guests[4001].ignores_shutdown = True
        lab.run(HOUR, lambda: bool(lab.events('drain-failed')))
        failed = lab.world.now
        lab.until(Phase.AWAKE)
        lab.until(Phase.DRAINING)
        self.assertGreaterEqual(lab.world.now - failed, 20 * MINUTE)

    def test_a_completed_sleep_forgets_earlier_failures(self) -> None:
        lab = self.lab()
        nas = lab.world.guests[4101]
        nas.ignores_shutdown = True
        lab.run(2 * HOUR, lambda: len(lab.events('drain-failed')) == 2)
        nas.ignores_shutdown = False
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        nas.ignores_shutdown = True
        lab.run(HOUR, lambda: len(lab.events('drain-failed')) == 3)
        failed = lab.world.now
        lab.until(Phase.AWAKE)
        lab.until(Phase.DRAINING)
        self.assertLess(lab.world.now - failed, 14 * MINUTE)

    def test_the_drain_failure_is_recorded_even_if_the_guest_cannot_be_restarted(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST */lxc/4101/status/shutdown', 'status', status=403)
        lab.world.faults.add('pve POST */qemu/4001/status/start', 'status', status=403, times=None)
        lab.until(Phase.RESTORING)
        [aborted] = lab.events('drain-failed')
        self.assertIn('shut down', aborted.text)
        lab.until(Phase.AWAKE, 20 * MINUTE)
        self.assertTrue(lab.events('guest-start-failed'))
        self.assertEqual(lab.events('drain-failed'), [aborted])
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])

    def test_a_guest_has_its_shutdown_time_and_margin_after_the_api_returns(self) -> None:
        lab = self.lab()
        lab.world.guests[4101].ignores_shutdown = True
        lab.until(Phase.DRAINING)
        self.assertTrue(lab.run(2 * MINUTE, lambda: lab.op.step == 'stop:4101'))
        [asked] = lab.world.entries('guest.shutdown', 'guest:4101', actor=Actor.CONTROLLER)
        self.assertGreaterEqual(lab.op.deadline - asked.at, 180 + 30)
        lab.run(179)
        self.assertEqual(lab.phase, Phase.DRAINING)
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])
        lab.until(Phase.RESTORING, MINUTE)

    def test_a_guest_that_ignores_the_shutdown_is_named_and_the_pauses_grow(self) -> None:
        lab = self.lab()
        lab.world.guests[4101].ignores_shutdown = True
        lab.run(10.5 * HOUR)
        failures = lab.events('drain-failed')
        self.assertTrue(all('nas (4101)' in event.text and event.detail['key'] == 'drain:4101'
                            for event in failures))
        gaps = [round((after.at - before.at) / 60) for before, after in pairwise(failures)]
        # Each drain takes four minutes until it is given up, and then the pause begins.
        self.assertEqual([round(gap - 4, -1) for gap in gaps[1:]], [20, 60, 240, 240])
        self.assertTrue(9 <= gaps[0] <= 11, gaps)
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])
        lab.settled()
        lab.run(20 * MINUTE)
        self.assertEqual(lab.keys(), {'drain-backoff'})
        # Another set of guests is another chance.
        lab.world.guests[4101].ignores_shutdown = False
        lab.world.shutdown_guest(lab.world.guests[4101], PERSON, 60)
        lab.until(Phase.ASLEEP, 20 * MINUTE)

    def test_a_guest_that_stops_after_all_is_started_again(self) -> None:
        lab = self.lab()
        lab.world.guests[4101].shutdown_s = 400.0
        lab.until(Phase.DRAINING)
        lab.until(Phase.AWAKE, 5 * MINUTE)
        self.assertTrue(lab.world.guests[4101].running)
        lab.run(20 * MINUTE, lambda: bool(lab.world.entries('guest.stopped', 'guest:4101')))
        self.assertEqual(len(lab.events('drain-failed')), 1)
        lab.run(3 * MINUTE)
        lab.settled()
        self.assertIn('nas', lab.events('guest-started')[-1].text)

    def test_a_refused_shutdown_ends_the_drain_at_once(self) -> None:
        for match, name in (('pve POST */lxc/4101/status/shutdown', 'nas'),
                            ('pve POST /nodes/titan/status', 'It could not be asked')):
            with self.subTest(match):
                lab = self.lab()
                lab.world.faults.add(match, 'status', status=403)
                lab.until(Phase.RESTORING)
                lab.until(Phase.AWAKE)
                lab.settled()
                self.assertIn(name, lab.events('drain-failed')[0].text)
                self.assertIn(name, lab.engine.snapshot.last_failure)

    def test_a_guest_that_is_locked_for_hours_starts_when_the_lock_is_gone(self) -> None:
        """A backup that Proxmox itself makes of a large guest, for example. hostnap used to give up
        after 25 minutes, and the guest stayed down until the next wake."""
        lab = self.asleep()
        nas = lab.world.guests[4101]
        nas.onboot, nas.lock = False, 'backup'
        lab.demand()
        lab.until(Phase.AWAKE, 20 * MINUTE)
        lab.tx(lambda tx: holds.acquire(tx, 'me', 'work', 6 * HOUR))
        lab.run(3 * HOUR)
        [failed] = lab.events('guest-start-failed')
        self.assertIn('tries again later', failed.text)
        nas.lock = ''
        lab.run(15 * MINUTE)
        lab.settled()
        self.assertEqual((len(lab.events('guest-started')), len(lab.events('guest-start-failed'))), (1, 1))

    def test_a_lock_that_never_goes_is_left_to_the_owner_in_the_end(self) -> None:
        lab = self.asleep()
        nas = lab.world.guests[4101]
        nas.onboot, nas.lock = False, 'migrate'
        lab.demand()
        lab.until(Phase.AWAKE, 20 * MINUTE)
        lab.tx(lambda tx: holds.acquire(tx, 'me', 'work', 12 * HOUR))
        lab.run(8 * HOUR)
        failed = lab.events('guest-start-failed')
        self.assertEqual([event.detail['final'] for event in failed], [False, True])
        self.assertEqual(lab.op.guests, ())

    def test_a_guest_that_does_not_start_again_is_reported_and_holds_nobody_up(self) -> None:
        lab = self.asleep()
        nas = lab.world.guests[4101]
        nas.onboot = False
        lab.world.faults.add('pve POST */lxc/4101/status/start', 'status', times=None)
        lab.demand()
        lab.until(Phase.AWAKE, 20 * MINUTE)
        lab.tx(lambda tx: holds.acquire(tx, 'me', 'work', 2 * HOUR))
        lab.settled([4001])
        lab.run(HOUR)
        failed = lab.events('guest-start-failed')
        self.assertEqual(len(failed), 3)
        self.assertIn('nas (4101)', failed[0].text)
        self.assertIn('leaves it to you', failed[-1].text)
        self.assertEqual(lab.op.guests, ())

    def test_guests_that_failed_to_start_are_tried_again_later(self) -> None:
        lab = self.asleep()
        nas = lab.world.guests[4101]
        nas.onboot, nas.lock = False, 'migrate'
        lab.demand()
        lab.until(Phase.AWAKE, 20 * MINUTE)
        nas.lock = ''
        lab.run(10 * MINUTE)
        lab.settled()
        self.assertEqual(len(lab.events('guest-started')), 1)


class SwitchingOff(EngineTest):
    def test_a_saved_powering_off_without_an_outcome_keeps_guests_fenced(self) -> None:
        lab = self.lab()
        lab.run(MINUTE)
        lab.watching = False
        for guest in lab.world.guests.values():
            guest.status = 'stopped'
        saved = Operation(phase=Phase.POWERING_OFF, guests=(4001, 4101), id='o-example',
                          cause='idle', started=lab.world.now)
        lab.tx(lambda tx: tx.save_operation(saved))
        lab.restart()
        lab.run(HOUR)
        self.assertEqual((lab.op.id, lab.phase), (saved.id, Phase.POWERING_OFF))
        self.assertEqual(self.asked(lab, 'guest.start') + self.asked(lab, 'host.shutdown'), [])
        self.assertEqual(lab.events('tick-failed') + lab.events('power-off-lost'), [])

    def test_an_old_same_boot_request_stays_fenced_while_linux_is_stopping(self) -> None:
        for state in ('stopping', 'starting', 'maintenance', 'offline', 'unknown'):
            with self.subTest(state=state):
                lab = self.lab(ssh=True)
                lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=None)
                lab.until(Phase.POWERING_OFF)
                lab.world.machines['titan'].system_state = state
                lab.run(15 * MINUTE)
                self.assertEqual(lab.phase, Phase.POWERING_OFF)
                self.assertEqual(lab.events('power-off-lost') + self.asked(lab, 'guest.start'), [])
                lab.world.machines['titan'].system_state = 'running'
                lab.until(Phase.AWAKE)
                lab.settled()

    def test_proxmox_alone_can_settle_a_lost_request_after_the_configured_hour(self) -> None:
        lab = self.lab(config(sleep='lost_after = "1h"'))
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=None)
        lab.until(Phase.POWERING_OFF)
        lab.run(HOUR - MINUTE)
        self.assertEqual(lab.phase, Phase.POWERING_OFF)
        lab.world.faults.add('pve GET /nodes/titan/tasks', 'garbage', times=None)
        lab.run(2 * MINUTE)
        self.assertEqual(lab.phase, Phase.POWERING_OFF)
        self.assertEqual(lab.events('power-off-lost') + self.asked(lab, 'guest.start'), [])
        lab.world.faults.clear()
        lab.until(Phase.AWAKE)
        self.assertEqual(len(lab.events('power-off-lost')), 1)
        lab.settled()

    def test_fresh_recovery_waits_without_restarting_guests(self) -> None:
        lab = self.lab(config(sleep='off_timeout = "5m"'))
        lab.world.faults.add('pve POST /nodes/titan/status', 'lose_reply')
        lab.stops_slowly(400)
        lab.until(Phase.POWERING_OFF)
        lab.world.advance(10)
        lab.restart()
        lab.run(5 * MINUTE)
        self.assertEqual(lab.phase, Phase.POWERING_OFF)
        self.assertEqual(self.asked(lab, 'guest.start') + lab.events('power-off-lost'), [])
        lab.until(Phase.ASLEEP)
        self.assertEqual(self.asked(lab, 'guest.start'), [])

    def test_fresh_recovery_does_not_repeat_boot_id_reads_on_the_same_boot(self) -> None:
        lab = self.lab(ssh=True)
        lab.stops_slowly(180)
        lab.until(Phase.POWERING_OFF)
        lab.restart()
        lab.run(10)
        with mock.patch.object(lab.engine._ssh, 'boot_id', wraps=lab.engine._ssh.boot_id) as read:
            lab.run(2 * MINUTE)
            self.assertEqual(lab.phase, Phase.POWERING_OFF)
            read.assert_not_called()

    def test_a_different_boot_id_with_no_live_api_cannot_unfence_guests(self) -> None:
        lab = self.lab(ssh=True)
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=None)
        lab.until(Phase.POWERING_OFF)
        lab.world.machines['titan'].reboot()
        lab.world.faults.add('pve GET /nodes/titan/status', 'garbage', times=None)
        lab.run(15 * MINUTE)
        self.assertEqual(lab.phase, Phase.POWERING_OFF)
        self.assertEqual(self.asked(lab, 'guest.start') + lab.events('power-off-lost'), [])

    def test_a_malformed_live_boot_id_does_not_confirm_recovery(self) -> None:
        lab = self.lab(ssh=True)
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=None)
        lab.until(Phase.POWERING_OFF)
        pve, ssh = lab.engine._pve, lab.engine._ssh
        live = replace(pve.view(), booted_at=lab.op.intents['power-off'] + 1)
        with mock.patch.object(pve, 'view', return_value=live):
            for output in ('', 'x' * 32):
                with self.subTest(output=output), mock.patch.object(
                        ssh, '_ask', return_value=Finished(0, output, '')) as read:
                    lab.run(20)
                    read.assert_called()
                    self.assertEqual(lab.phase, Phase.POWERING_OFF)
                    self.assertEqual(self.asked(lab, 'guest.start'), [])

    def test_only_an_uptime_after_the_request_is_evidence_of_a_new_boot(self) -> None:
        for seconds_after_request in (-1, 0, 1):
            with self.subTest(seconds_after_request=seconds_after_request):
                lab = self.lab()
                lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=None)
                lab.until(Phase.POWERING_OFF)
                pve = lab.engine._pve
                live = pve.view()
                requested = lab.op.intents['power-off']
                with mock.patch.object(pve, 'view', return_value=replace(
                        live, booted_at=requested + seconds_after_request)):
                    lab.run(20)
                self.assertEqual(lab.phase, Phase.RESTORING if seconds_after_request > 0
                                 else Phase.POWERING_OFF)

    def test_a_late_off_is_a_finished_sleep(self) -> None:
        lab = self.lab()
        lab.world.host.shutdown_s = 2 * HOUR
        lab.until(Phase.POWERING_OFF)
        lab.run(10 * MINUTE)
        self.assertEqual(len(lab.events('power-off-slow')), 1)
        lab.until(Phase.ASLEEP, 3 * HOUR)
        lab.run(HOUR)
        self.assertEqual((lab.phase, lab.boots()), (Phase.ASLEEP, 1))
        self.assertEqual(len(lab.events('power-off-slow')), 1)

    def test_a_host_that_hangs_is_never_forced_and_reported_once(self) -> None:
        lab = self.lab(config(check='2m', sleep=SLOWLY))
        lab.world.host.hangs_on_shutdown = True
        lab.until(Phase.POWERING_OFF)
        lab.run(12 * HOUR)
        self.assertEqual((lab.phase, len(lab.events('power-off-slow'))), (Phase.POWERING_OFF, 1))
        self.assertEqual((lab.world.entries('host.forced'), lab.events('awake-long')), ([], []))
        self.assertEqual(len(self.asked(lab, 'host.shutdown')), 1)
        lab.world.force_off(Actor.OUTSIDER, 'button')
        lab.until(Phase.ASLEEP)

    def test_failed_reads_while_waiting_are_no_news(self) -> None:
        lab = self.lab()
        lab.until(Phase.POWERING_OFF)
        lab.world.faults.add('ipmi chassis power status', 'garbage', times=8)
        lab.world.faults.add('pve GET *', 'garbage', times=8)
        lab.until(Phase.ASLEEP)
        self.assertEqual((len(self.asked(lab, 'host.shutdown')), lab.boots()), (1, 1))
        self.assertEqual(lab.events('drain-failed') + lab.events('drain-cancelled'), [])

    def test_a_request_that_never_arrived_is_asked_again_after_a_look(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop')
        lab.until(Phase.ASLEEP)
        self.assertEqual(len(self.asked(lab, 'host.shutdown')), 1)

    def test_a_request_that_arrived_without_an_answer_is_not_repeated(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST /nodes/titan/status', 'lose_reply')
        lab.until(Phase.ASLEEP)
        self.assertEqual(len(self.asked(lab, 'host.shutdown')), 1)

    def test_the_failure_of_a_second_request_says_nothing_about_the_first(self) -> None:
        """The first one arrived and its answer was lost. The host goes down, however slowly, so it is too
        late to cancel, and going off is a finished sleep."""
        def answer_lost(lab: Lab) -> None:
            lab.until(Phase.POWERING_OFF)

        def process_died(lab: Lab) -> None:
            lab.until(Phase.POWERING_OFF)
            op = lab.op
            lab.tx(lambda tx: tx.save_operation(replace(op, step='asking', sent={
                name: at for name, at in op.sent.items() if name != 'power-off'})))
            lab.restart()
        for first, power, second in ((answer_lost, IPMI, {'effect': 'refuse'}),
                                     (answer_lost, IPMI, {'effect': 'status', 'status': 403}),
                                     (process_died, IPMI, {'effect': 'refuse'}),
                                     (answer_lost, WOL, {'effect': 'refuse'})):
            for somebody_asks in (False, True):
                with self.subTest(first.__name__, power=power[:14], second=second, ask=somebody_asks):
                    lab = self.lab(config(power=power), standalone=True)
                    lab.stops_slowly(75)
                    if first is answer_lost:
                        lab.world.faults.add('pve POST /nodes/titan/status', 'lose_reply')
                    first(lab)
                    lab.world.faults.add('pve POST /nodes/titan/status', times=None, **second)
                    lab.run(66)
                    self.assertEqual((lab.phase, lab.op.step), (Phase.POWERING_OFF, 'asking'))
                    self.assertGreater(lab.op.intents['ask-off'], lab.op.intents['power-off'],
                                       'there was a second request')
                    if somebody_asks:
                        lab.demand()
                    # Where nothing shows that it is off, it may be switched on without a word about that.
                    if not (somebody_asks and power == WOL):
                        lab.until(Phase.ASLEEP)
                    self.assertEqual(lab.events('external-off') + lab.events('unexpected-off')
                                     + lab.events('drain-cancelled')
                                     + lab.events('drain-failed'), [])
                    self.assertEqual(self.asked(lab, 'guest.start'), [])
                    if somebody_asks:
                        lab.until(Phase.AWAKE)
                        self.assertEqual(lab.boots(), 2)

    def test_nobody_switches_on_a_host_that_may_still_be_going_down(self) -> None:
        lab = self.lab()
        lab.until(Phase.POWERING_OFF)
        lab.world.bmc.reachable = False
        asked = lab.op.intents['power-off']
        lab.world.advance(1)
        lab.demand()
        lab.until(Phase.WAKING, 6 * MINUTE)
        self.assertGreaterEqual(lab.world.now - asked, 240)

    def test_the_ten_minutes_begin_with_the_request_that_arrived(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=9)
        lab.stops_slowly(100)
        lab.until(Phase.POWERING_OFF)
        lab.until(Phase.ASLEEP)
        self.assertGreater(self.asked(lab, 'host.shutdown')[0].at - lab.events('guest-stopped')[1].at, 520)
        self.assertEqual(lab.events('power-off-lost'), [])

    def test_a_request_that_never_left_is_no_shutdown(self) -> None:
        """Silence afterwards is not Off, where nothing but silence can be seen."""
        lab = self.lab(config(power=f'{WOL}\npresumed_off_after = "1m"'), standalone=True)
        lab.world.faults.add('pve POST /nodes/titan/status', 'refuse', times=None)
        lab.until(Phase.POWERING_OFF)
        lab.run(5 * MINUTE)
        self.assertEqual(lab.op.step, 'not-sent')
        lab.world.host.unplugged = True
        lab.until(Phase.UNKNOWN, 10 * MINUTE)
        self.assertEqual(lab.events('asleep'), [])

    def test_the_request_is_repeated_only_after_a_look_at_guests_and_faults(self) -> None:
        def unreadable(lab: Lab) -> None:
            lab.world.faults.add('pve GET */lxc/4101/status/current', 'garbage', times=None)

        def odd(lab: Lab) -> None:
            lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Something is odd.')]
        for trouble in (unreadable, odd):
            with self.subTest(trouble.__name__):
                lab = self.lab()
                lab.world.faults.add('pve POST /nodes/titan/status', 'drop')
                lab.until(Phase.POWERING_OFF)
                trouble(lab)
                lab.run(4 * MINUTE)
                self.assertEqual((lab.phase, self.asked(lab, 'host.shutdown')), (Phase.POWERING_OFF, []))

    def test_a_lost_request_is_given_up_after_ten_minutes_and_not_before(self) -> None:
        for effect in ('drop', 'refuse'):
            with self.subTest(effect):
                lab = self.lab()
                lab.world.faults.add('pve POST /nodes/titan/status', effect, times=None)
                lab.until(Phase.POWERING_OFF)
                since = lab.op.intents['power-off']
                lab.run(HOUR, lambda lab=lab: lab.phase is not Phase.POWERING_OFF)
                self.assertTrue(600 <= lab.world.now - since < 620, lab.world.now - since)
                self.assertEqual((len(lab.events('power-off-lost')), len(lab.events('drain-failed'))), (1, 1))
                self.assertEqual(lab.events('power-off-slow'), [], 'one alert is enough')
                lab.until(Phase.AWAKE)
                lab.settled()

    def test_nothing_is_sent_once_somebody_waits_even_if_the_request_was_lost(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop')
        lab.until(Phase.POWERING_OFF)
        lab.world.advance(1)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertEqual((self.asked(lab, 'host.shutdown'), lab.boots()), ([], 1))
        lab.settled()

    def test_a_request_that_certainly_never_left_can_still_be_cancelled(self) -> None:
        lab = self.lab()
        lab.world.faults.add('pve POST /nodes/titan/status', 'refuse', times=None)
        lab.until(Phase.POWERING_OFF)
        lab.demand()
        lab.until(Phase.AWAKE, 5 * MINUTE)
        lab.settled()

    def test_a_boot_that_began_after_the_request_settles_it(self) -> None:
        lab = self.lab()
        lab.until(Phase.POWERING_OFF)
        lab.world.host.after_mains = 'on'
        lab.world.cut_mains()
        lab.world.advance(1)
        lab.world.restore_mains()
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertEqual((self.asked(lab, 'host.on'), lab.boots()), ([], 2))

    def test_the_boot_ids_decide_over_the_times(self) -> None:
        """The clock of the controller jumps, so the same boot seems to have begun later."""
        for ssh in (True, False):
            with self.subTest(ssh=ssh):
                lab = self.lab(ssh=ssh)
                lab.until(Phase.DRAINING)
                op = lab.op
                self.assertEqual(bool(op.boot_id), ssh)
                view = lab.engine._pve.view()
                later = type(view)(**{**vars(view), 'booted_at': view.booted_at + 100})
                self.assertEqual(lab.engine._is_later_boot(op, later), not ssh)
                nearly = type(view)(**{**vars(view), 'booted_at': view.booted_at + 29})
                self.assertFalse(lab.engine._is_later_boot(op, nearly))
                lab.world.machines['titan'].reboot()
                self.assertTrue(lab.engine._is_later_boot(op, later))

    def test_a_boot_id_that_cannot_be_read_does_not_stop_a_sleep(self) -> None:
        lab = self.lab(ssh=True)
        lab.world.machines['titan'].refuses_login = True
        lab.until(Phase.ASLEEP)


class Waking(EngineTest):
    def test_the_old_boot_that_still_answers_is_not_a_host_that_woke_up(self) -> None:
        """The request to shut down was lost and so was the network: silence looked like Off."""
        lab = self.lab(config(power=WOL), standalone=True)
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=None)
        lab.until(Phase.POWERING_OFF)
        asked = lab.op.intents['power-off']
        lab.world.host.unplugged = True
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.run(10)
        lab.world.host.unplugged = False
        lab.until(Phase.AWAKE)
        self.assertGreaterEqual(lab.world.now - asked, 600)
        self.assertEqual(lab.boots(), 1)
        lab.settled()

    def test_nothing_wakes_the_host_but_a_demand(self) -> None:
        lab = self.asleep(config(check='5m', sleep=SLOWLY))
        lab.tx(lambda tx: holds.pause(tx, 'me'))
        lab.run(DAY_S)
        self.assertEqual((self.asked(lab, 'host.on'), lab.phase), ([], Phase.ASLEEP))

    def test_a_demand_for_an_awake_host_makes_no_power_on_call(self) -> None:
        lab = self.lab()
        lab.until(Phase.AWAKE)
        asked = lab.demand()
        lab.run(MINUTE)
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'met')
        self.assertFalse(any(one.argv[-3:] == ('chassis', 'power', 'on')
                             for one in lab.simulation.runner.started))
        self.assertEqual(lab.events('wake-started'), [])

    def test_two_demands_are_one_wake_of_the_host_and_of_no_on_demand_guest(self) -> None:
        lab = self.asleep()
        boots = lab.boots()
        first, second = (lab.demand(reason, source='ssh') for reason in ('the first', 'the second'))
        self.assertEqual((first.joined, second.joined), (False, True))
        self.assertEqual(first.demand.id, second.demand.id)
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertEqual(len(self.asked(lab, 'host.on')), 1)
        self.assertEqual((len(lab.events('wake-started')), lab.boots() - boots), (1, 1))
        self.assertFalse(lab.world.guests[4002].running)
        self.assertEqual(self.asked(lab, 'guest.start'), [], 'Proxmox started the others itself')

    def test_a_cold_wake_starts_no_guest_before_the_host_is_ready(self) -> None:
        lab = self.lab()
        lab.world.guests[4001].onboot = False
        lab.until(Phase.ASLEEP)
        lab.world.host.join_s = 4 * MINUTE
        asked = lab.demand()
        lab.run(4 * MINUTE, lambda: lab.world.host.api_up)
        lab.run(MINUTE)
        self.assertIs(lab.phase, Phase.WAKING)
        self.assertFalse(lab.world.host_ready)
        self.assertEqual(len(self.asked(lab, 'host.on')), 1)
        self.assertEqual(self.asked(lab, 'guest.start'), [])
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'waiting')
        lab.until(Phase.AWAKE)
        self.assertEqual([one.subject for one in self.asked(lab, 'guest.start')], ['guest:4001'])
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'met')

    def test_power_on_is_repeated_until_the_host_has_power_and_not_after(self) -> None:
        lab = self.asleep()
        lab.world.bmc.ignores = ('on',)
        lab.demand()
        lab.run(2 * MINUTE)
        self.assertTrue(3 <= lab.controller.life.effects.count('run ipmitool') <= 5)
        lab.world.bmc.ignores = ()
        lab.until(Phase.AWAKE)
        self.assertEqual(len(self.asked(lab, 'host.on')), 1)

    def test_guests_that_do_not_start_by_themselves_wait_for_the_autostart(self) -> None:
        lab = self.lab()
        lab.world.guests[4001].onboot = False
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()
        started = self.asked(lab, 'guest.start')
        self.assertEqual([entry.subject for entry in started], ['guest:4001'])
        self.assertGreaterEqual(started[0].at - lab.world.host.booted_at, 180)

    def test_ready_means_a_member_of_a_working_cluster(self) -> None:
        lab = self.asleep()
        lab.world.host.join_s = 200.0
        asked = lab.demand()
        lab.run(20 * MINUTE, lambda: lab.world.host.api_up)
        lab.run(MINUTE)
        self.assertEqual((lab.phase, lab.engine.snapshot.ready), (Phase.WAKING, False))
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'waiting')
        lab.until(Phase.AWAKE)
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'met')

    def test_the_wake_for_quorum_completes_only_when_joined(self) -> None:
        """A wake for the cluster is over when the host is a member of a working cluster again,
        and not one moment before."""
        lab = self.asleep()
        lab.world.host.join_s = 200.0
        asked = lab.demand('the cluster lost its quorum', source='cluster')
        lab.run(20 * MINUTE, lambda: lab.world.host.api_up)
        lab.run(MINUTE)
        self.assertEqual((lab.phase, lab.engine.snapshot.ready), (Phase.WAKING, False))
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'waiting')
        self.assertEqual([one.detail['source'] for one in lab.events('wake-started')], ['cluster'])
        lab.until(Phase.AWAKE)
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'met')

    def test_a_transient_read_failure_does_not_add_power_actions(self) -> None:
        """One cluster read that fails on the way back changes nothing: no second power-on, no
        failed wake, and the wake goes on to its end."""
        lab = self.asleep()
        lab.world.host.join_s = 300.0
        asked = lab.demand('the cluster lost its quorum', source='cluster')
        lab.run(20 * MINUTE, lambda: lab.world.host.api_up)
        lab.world.faults.add('pve GET /cluster/status', 'drop', times=1)
        on = len(self.asked(lab, 'host.on'))
        lab.run(2 * MINUTE)
        self.assertEqual(len(self.asked(lab, 'host.on')), on, 'no second power-on')
        self.assertEqual(lab.events('wake-failed'), [])
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'waiting')
        lab.until(Phase.AWAKE)
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'met')

    def test_quorum_timeout_fails_the_wake_with_its_reason(self) -> None:
        """A wake for the cluster that does not result in a member fails, and says why."""
        lab = self.asleep(config(wake='ready_timeout = "2m"'))
        lab.world.host.join_s = 2 * HOUR
        asked = lab.demand('the cluster lost its quorum', source='cluster')
        lab.run(5 * MINUTE)
        failed = lab.events('wake-failed')
        self.assertEqual(len(failed), 1)
        self.assertIn('not a working member of its cluster', failed[0].text)
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'waiting')
        self.assertEqual(lab.engine.snapshot.ready, False)
        self.assertIn('not a working member', lab.engine.snapshot.last_failure)

    def test_on_but_alone_is_said_and_ends_when_it_joins(self) -> None:
        lab = self.asleep()
        lab.world.host.join_s = 2 * HOUR
        lab.tx(lambda tx: holds.pause(tx, 'me', ttl_s=DAY_S))
        lab.demand()
        lab.run(90 * MINUTE)
        self.assertEqual((lab.phase, lab.engine.snapshot.ready), (Phase.AWAKE, False))
        self.assertEqual((len(lab.events('not-joined')), len(lab.events('wake-failed'))), (1, 1))
        lab.run(50 * MINUTE)
        self.assertEqual(lab.engine.snapshot.ready, True)
        self.assertIn('not-joined', [event.detail.get('key') for event in lab.events('fault-cleared')])
        lab.settled()

    def test_a_wake_that_fails_is_tried_again_for_as_long_as_somebody_waits(self) -> None:
        lab = self.asleep()
        lab.world.bmc.reachable = False
        lab.world.guests[4001].onboot = False
        asked = lab.demand()
        lab.run(20 * MINUTE)
        self.assertEqual(lab.phase, Phase.WAKING)
        self.assertEqual((len(lab.events('wake-failed')) >= 1, bool(lab.events('wake-retry'))), (True, True))
        note = lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).note
        self.assertIn('the BMC did not open an IPMI session', note)
        lab.run(3 * HOUR)
        self.assertIn(lab.phase, (Phase.UNKNOWN, Phase.ASLEEP))
        self.assertIn('the BMC did not open', lab.engine.snapshot.last_failure)
        self.assertEqual(len(lab.events('demand-expired')), 1)
        lab.world.bmc.reachable = True
        lab.run(5 * MINUTE)
        self.assertEqual(lab.boots(), 1, 'nobody asks any more')
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()       # with the guest that ran before the drain

    def test_a_failed_host_wake_is_reported_to_the_front_without_touching_its_guest(self) -> None:
        lab = self.asleep(config(more='''
[[front]]
kind = "tcp"
name = "desktop"
guest = 4002
listen = "192.0.2.5:3389"
target = "192.0.2.43:3389"
allow = ["192.0.2.0/24"]
'''))
        pve = lab.engine._pve
        fronts = Fronts(lab.config.fronts, lab.config.host, lab.store, lab.clock, pve, lambda: None)
        [listener] = fronts.listeners
        assert isinstance(listener, RelayListener)
        lab.world.bmc.reachable = False
        self.assertTrue(listener.service.ask('a client waits'))
        transport = type(lab.process.ports.pve)
        with (mock.patch.object(lab.engine, '_parts', (*lab.engine._parts, fronts)),
              mock.patch.object(transport, 'request', autospec=True,
                                side_effect=transport.request) as request):
            self.assertTrue(lab.run(20 * MINUTE, lambda: bool(lab.events('wake-failed'))))
        self.assertFalse(lab.world.guests[4002].running)
        calls = [call.args[1:3] for call in request.call_args_list]
        self.assertIn(('GET', '/api2/json/nodes/titan/status'), calls)
        self.assertEqual([(method, path) for method, path in calls
                          if '/qemu' in path or '/lxc' in path], [])
        view = listener.service.view()
        self.assertIs(view.state, State.FAILED)
        self.assertIn('the BMC did not open an IPMI session', view.text)

    def test_after_failed_attempts_the_status_says_everything_once(self) -> None:
        lab = self.asleep()
        lab.world.bmc.ignores = ('on',)
        lab.demand()
        self.assertTrue(lab.run(HOUR, lambda: len(lab.events('wake-failed')) == 2))
        self.assertEqual(lab.engine.snapshot.step, 'The last attempt to wake titan failed: titan did not '
                                                   'switch on. hostnap tries again soon.')

    def test_the_pauses_between_attempts_grow(self) -> None:
        lab = self.asleep()
        lab.world.bmc.reachable = False
        lab.tx(lambda tx: holds.demand(tx, 'cli', 'a test', explicit=True, ttl_s=4 * HOUR))
        lab.run(3 * HOUR, lambda: len(lab.events('wake-retry')) == 5)
        pauses = [round((again.at - failed.at) / 60) for failed, again
                  in zip(lab.events('wake-failed'), lab.events('wake-retry'), strict=True)]
        self.assertEqual(pauses, [1, 5, 15, 30, 30])

    def test_after_an_attempt_to_wake_it_silence_no_longer_means_off(self) -> None:
        lab = self.asleep(config(power=WOL), standalone=True)
        lab.world.host.mac = '00:00:5E:00:53:99'    # the card no longer listens
        asked = lab.demand()
        lab.run(10)
        lab.tx(lambda tx: holds.withdraw(tx, asked.demand.id))
        lab.run(20 * MINUTE, lambda: lab.phase is not Phase.WAKING)
        self.assertEqual(lab.phase, Phase.UNKNOWN, 'it may have been switched on after all')

    def test_a_wake_whose_time_ran_out_while_hostnap_was_away_gets_it_again(self) -> None:
        lab = self.asleep()
        lab.tx(lambda tx: tx.save_operation(replace(
            tx.operation(), phase=Phase.WAKING, step='power-on', cause='cli', started=tx.now, attempts=1,
            deadline=tx.now + 10 * MINUTE)))
        lab.demand()                # and hostnap stopped before it could switch the host on
        lab.restart()
        lab.world.controller_runs = False
        lab.world.advance(25 * MINUTE)
        lab.until(Phase.AWAKE, 3 * MINUTE)
        self.assertEqual(lab.events('wake-failed'), [])

    def test_a_host_that_came_up_while_hostnap_was_away_is_not_switched_on_again(self) -> None:
        """The wake was under way when hostnap ended. What it finds then is the end of that wake."""
        def switched_on() -> int:
            return sum(one.argv[-3:] == ('chassis', 'power', 'on') for one in lab.simulation.runner.started)

        lab = self.asleep()
        asked = lab.demand()
        self.assertTrue(lab.run(MINUTE, lambda: switched_on() == 1))
        lab.restart()
        lab.world.controller_runs = False
        lab.world.advance(5 * MINUTE)
        lab.until(Phase.AWAKE, 5 * MINUTE)
        self.assertEqual(lab.tx(lambda tx: holds.find_demand(tx, asked.demand.id)).state, 'met')
        self.assertEqual((switched_on(), len(lab.events('wake-started'))), (1, 1))
        self.assertEqual(lab.events('wake-failed'), [])

    def test_a_person_who_asks_again_does_not_wait_for_the_next_attempt(self) -> None:
        lab = self.asleep()
        lab.world.bmc.reachable = False
        lab.demand()
        lab.run(HOUR, lambda: len(lab.events('wake-failed')) == 2)
        lab.world.bmc.reachable = True
        lab.run(20)
        self.assertEqual(lab.op.step, 'backoff')
        lab.demand()
        lab.run(20)
        self.assertEqual(lab.op.step, 'power-on')

    def test_a_refused_login_is_not_repeated_every_half_minute(self) -> None:
        lab = self.asleep()
        panel, tries = lab.process.panel, []

        def refuse() -> None:
            from hostnap.model import Unavailable
            tries.append(lab.world.now)
            raise Unavailable('The BMC refused the password.', sent=False, code='login_refused')
        panel.turn_on = refuse  # type: ignore[method-assign]
        lab.demand()
        lab.run(9 * MINUTE)
        self.assertEqual(len(tries), 2)

    def test_a_sleep_goes_on_if_its_time_ran_out_while_hostnap_was_away(self) -> None:
        """What was measured before has to be measured again, and that is no failure of the host."""
        lab = self.lab()
        lab.until(Phase.DRAINING)
        lab.run(5 * MINUTE, lambda: not lab.world.guests[4001].running)
        lab.restart()
        lab.world.advance(20 * MINUTE)
        lab.until(Phase.ASLEEP, 5 * MINUTE)
        self.assertEqual(lab.events('drain-failed') + lab.events('drain-cancelled'), [])
        self.assertEqual(self.asked(lab, 'guest.start'), [])

    def test_a_request_that_the_end_of_hostnap_cut_off_is_no_failure_of_the_host(self) -> None:
        calm = self.lab()
        calm.until(Phase.POWERING_OFF)
        effects = calm.controller.life.effects
        request = next(number for number, name in enumerate(effects, 1) if name.endswith('/titan/status'))
        for wanted, away_s in ((True, 30.0), (False, 30 * MINUTE)):
            with self.subTest(wanted=wanted):
                lab = self.lab(outages=[Outage(Cut(request, When.BEFORE), down_s=away_s)])
                if wanted:
                    lab.until(Phase.POWERING_OFF)
                    lab.world.advance(1)
                    lab.demand()
                self.assertTrue(lab.run(HOUR, lambda lab=lab: lab.events('power-off-lost')))
                lab.until(Phase.AWAKE, 5 * MINUTE)
                lab.settled()
                self.assertEqual(len(lab.events('power-off-lost')), 1)
                self.assertEqual(lab.events('drain-failed') + lab.events('power-off-slow'), [])
                lab.until(Phase.ASLEEP)

    def test_a_host_that_went_off_while_hostnap_was_away_was_not_slow(self) -> None:
        for power, away_s, within_s in ((IPMI, 20 * MINUTE, 2 * MINUTE), (WOL, 5, 4 * MINUTE)):
            with self.subTest(power):
                lab = self.lab(config(power=power), standalone=True)
                lab.until(Phase.POWERING_OFF)
                lab.run(2 * MINUTE if power is WOL else 0)      # its silence has to be observed once more
                lab.restart()
                lab.world.advance(away_s)
                lab.until(Phase.ASLEEP, within_s)
                self.assertEqual(lab.events('power-off-slow'), [])

    def test_waits_end_even_if_every_look_takes_longer_than_a_sample_counts(self) -> None:
        lab = self.asleep()
        lab.world.host.hangs_in_post = True
        view, step_s = lab.engine._observe, lab.engine._sleep.sample_max_age_s + 20

        def slow(op: Any) -> Any:
            lab.world.advance(step_s)
            return view(op)
        lab.engine._observe = slow      # type: ignore[method-assign]
        lab.demand()
        self.assertTrue(lab.run(HOUR, lambda: lab.events('wake-failed')))

    def test_the_host_has_its_time_from_the_request_that_reached_it(self) -> None:
        """Without an instrument three more minutes of silence have to pass until it counts as off."""
        lab = self.lab(config(power=WOL), standalone=True)
        lab.world.faults.add('pve POST /nodes/titan/status', 'drop', times=2)
        lab.until(Phase.POWERING_OFF)
        lab.until(Phase.ASLEEP, 8 * MINUTE)
        self.assertEqual(lab.events('power-off-slow'), [])

    def test_guests_get_their_time_again_if_it_ran_out_while_hostnap_was_away(self) -> None:
        """The process ended before it could start one of them, so nobody may say that it did not start."""
        lab = self.lab()
        lab.until(Phase.DRAINING)
        lab.run(5 * MINUTE, lambda: not lab.world.guests[4001].running)
        lab.world.advance(1)
        lab.demand()
        lab.until(Phase.RESTORING)
        lab.restart()
        lab.world.advance(20 * MINUTE)
        lab.until(Phase.AWAKE, 5 * MINUTE)
        lab.settled()
        self.assertEqual(lab.events('guest-start-failed'), [])

    def test_somebody_else_switches_the_host_on_or_off(self) -> None:
        lab = self.asleep()
        lab.world.power_on(Actor.OUTSIDER, 'button')
        lab.until(Phase.AWAKE, 3 * MINUTE)
        self.assertEqual((lab.op.cause, len(lab.events('external-on'))), ('external', 1))
        lab.run(5 * MINUTE)
        lab.settled()
        lab.world.request_shutdown(Actor.OUTSIDER, 'button')
        lab.until(Phase.ASLEEP, 5 * MINUTE)
        self.assertEqual((len(lab.events('unexpected-off')), len(lab.events('asleep'))), (1, 1))
        lab.run(HOUR)
        self.assertEqual(self.asked(lab, 'host.on'), [])

    def test_guests_that_hostnap_stopped_come_back_when_somebody_else_switches_the_host_on(self) -> None:
        """Also the one that Proxmox does not start by itself."""
        lab = self.lab()
        lab.world.guests[4001].onboot = False
        lab.until(Phase.ASLEEP)
        lab.world.power_on(Actor.OUTSIDER, 'button')
        lab.run(5 * MINUTE)
        lab.settled()
        self.assertEqual([entry.subject for entry in self.asked(lab, 'guest.start')], ['guest:4001'])

    def test_a_failed_sleep_is_not_called_a_failed_wake_when_the_power_goes_afterwards(self) -> None:
        for power, phase in ((IPMI, Phase.ASLEEP), (WOL, Phase.UNKNOWN)):
            with self.subTest(phase):
                lab = self.lab(config(power=power), standalone=True)
                lab.world.host.after_mains = 'off'
                lab.world.guests[4001].ignores_shutdown = True
                lab.until(Phase.RESTORING)
                self.assertNotEqual(lab.engine.snapshot.last_failure, '')
                lab.world.cut_mains()
                lab.world.restore_mains()
                lab.until(phase)
                self.assertEqual(lab.engine.snapshot.last_failure, '')
                self.assertNotIn('failed', lab.engine.snapshot.step)

    def test_one_odd_reading_is_not_a_machine_that_runs(self) -> None:
        lab = self.asleep()
        lab.world.bmc.says = 'on'
        lab.run(60, lambda: lab.engine._on_since is not None)
        lab.world.bmc.says = ''
        lab.run(5 * MINUTE)
        self.assertEqual((lab.phase, lab.events('external-on')), (Phase.ASLEEP, []))

    def test_a_host_without_a_power_sensor_that_loses_its_mains_can_be_woken(self) -> None:
        lab = self.lab(config(power=WOL), standalone=True)
        lab.world.host.after_mains = 'off'
        lab.run(MINUTE)
        lab.world.cut_mains()
        lab.world.restore_mains()
        lab.until(Phase.UNKNOWN, 10 * MINUTE)
        lab.demand()
        lab.run(20)
        self.assertEqual(lab.world.host.state, HostState.POST, 'nobody has to wait for the slow pace')
        lab.until(Phase.AWAKE)
        lab.run(MINUTE)     # Proxmox starts the guests
        lab.settled()

    def test_silence_after_the_shutdown_counts_as_off_where_nothing_can_be_read(self) -> None:
        for effect in (None, 'lose_reply'):
            with self.subTest(effect):
                lab = self.lab(config(power=WOL), standalone=True)
                if effect:
                    lab.world.faults.add('pve POST /nodes/titan/status', effect)
                lab.until(Phase.ASLEEP)
                self.assertTrue(lab.events('asleep')[0].detail['presumed'])
                lab.demand()
                lab.until(Phase.AWAKE)
                lab.settled()


class Schedules(EngineTest):
    EVENING = '[[host.wake.schedule]]\nname = "evening"\nat = "09:00"\n'

    def test_a_scheduled_wake_comes_on_time_and_once(self) -> None:
        lab = self.asleep(config(wake=self.EVENING))
        lab.run(5 * HOUR)
        wakes = lab.events('wake-started')
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0].detail['source'], 'schedule:evening')
        self.assertLess(wakes[0].at % 3600, 10)
        self.assertEqual(lab.phase, Phase.ASLEEP)

    def test_until_keeps_the_host_on_to_the_end(self) -> None:
        lab = self.asleep(config(wake=self.EVENING + 'until = "13:00"'))
        lab.run(5.9 * HOUR - lab.world.now + 1772434800)
        self.assertEqual((lab.phase, lab.boots()), (Phase.AWAKE, 2))
        lab.until(Phase.ASLEEP, HOUR)

    def test_a_wake_that_was_missed_is_caught_up_or_reported(self) -> None:
        for down_s, woken, missed in ((3 * HOUR, 1, 0), (5 * HOUR, 0, 1)):
            with self.subTest(down_s=down_s):
                lab = self.asleep(config(wake=self.EVENING))
                lab.restart()
                lab.world.controller_runs = False
                lab.world.advance(down_s)
                lab.run(MINUTE)
                self.assertEqual((len(lab.events('wake-started')), len(lab.events('schedule-missed'))),
                                 (woken, missed))

    def test_without_a_trusted_clock_schedules_wait_and_demands_do_not(self) -> None:
        lab = self.asleep(config(wake=self.EVENING))
        lab.clock.in_sync = False
        lab.run(3 * HOUR)
        self.assertEqual((lab.phase, len(lab.events('clock-unsynchronised'))), (Phase.ASLEEP, 1))
        lab.demand()
        lab.until(Phase.AWAKE)

    def test_the_owner_is_told_when_set_times_wait_for_the_clock_for_an_hour(self) -> None:
        """Without it, a controller that lost its time source made no backup for days and said nothing."""
        lab = self.asleep(config(wake=self.EVENING))
        lab.clock.in_sync = False
        lab.run(HOUR - 2 * MINUTE)
        self.assertEqual(lab.events('clock-waits'), [])
        lab.run(4 * MINUTE)
        [told] = lab.events('clock-waits')
        self.assertIn('has not been synchronised for 60 minutes', told.text)
        lab.run(3 * HOUR)
        self.assertEqual(len(lab.events('clock-waits')), 1)
        lab.clock.in_sync = True
        lab.run(2 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-cleared')], ['clock-waits'])

    def test_a_clock_that_nothing_waits_for_is_not_reported(self) -> None:
        lab = self.asleep()
        lab.clock.in_sync = False
        lab.run(3 * HOUR)
        self.assertEqual(lab.events('clock-waits') + lab.events('clock-unsynchronised'), [])

    def test_a_large_jump_of_the_clock_neither_ends_a_wait_nor_begins_a_sleep(self) -> None:
        for phase in (Phase.AWAKE, Phase.POWERING_OFF, Phase.WAKING):
            for jump_s in (180 * DAY_S, -180 * DAY_S):
                with self.subTest(phase, jump_s=jump_s):
                    lab = self.lab()
                    if phase is Phase.WAKING:
                        lab.until(Phase.ASLEEP)
                        lab.demand()
                    elif phase is Phase.AWAKE:
                        lab.run(IDLE_S / 2)
                    lab.until(phase)
                    lab.clock.jump(jump_s)
                    if phase is Phase.AWAKE:
                        lab.run(IDLE_S / 2 - 65)
                        self.assertEqual(lab.phase, Phase.AWAKE)
                    lab.until(Phase.AWAKE if phase is Phase.WAKING else Phase.ASLEEP)
                    self.assertEqual(lab.events('power-off-lost') + lab.events('wake-failed'), [])


class Reasons(EngineTest):
    def test_a_fault_is_waited_out_reported_and_not_waited_for_again(self) -> None:
        lab = self.lab()
        lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Something is odd.')]
        lab.run(HOUR - MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'odd'}))
        self.assertAlmostEqual(lab.engine.snapshot.sleeps_at,
                               lab.events()[0].at + HOUR + IDLE_S, delta=120)
        lab.until(Phase.ASLEEP, 15 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-tolerated')], ['odd'])
        lab.run(5 * HOUR)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.until(Phase.ASLEEP, 40 * MINUTE)
        self.assertEqual(len(lab.events('fault-tolerated')), 1)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.part.found = []
        lab.run(15 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-cleared')], ['odd'])

    def test_a_failure_in_one_or_two_looks_only_delays_the_sleep(self) -> None:
        """Otherwise a read that fails now and then would keep an unused host on for ever."""
        def odd(lab: Lab) -> None:
            lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Something is odd.')]

        def silent(lab: Lab) -> None:
            lab.world.faults.add('pve GET *', 'refuse', times=None)

        for name, fail in (('a fault', odd), ('no answer of the host', silent)):
            for looks, delayed in ((1, False), (2, False), (3, True)):
                with self.subTest(name, looks=looks):
                    lab = self.lab()
                    lab.run(200)
                    fail(lab)
                    lab.run(looks * MINUTE - 5)
                    self.assertIs(lab.phase, Phase.AWAKE)
                    lab.part.found = []
                    lab.world.faults.clear()
                    since = lab.world.now
                    lab.until(Phase.DRAINING, 15 * MINUTE)
                    self.assertEqual(lab.world.now - since >= IDLE_S, delayed, lab.world.now - since)

    def test_no_sleep_begins_in_a_look_that_finds_a_failure(self) -> None:
        lab = self.lab()
        lab.run(200)
        lab.part.on_blockers = lambda: setattr(lab.part, 'found', [] if lab.part.found else [
            Blocker(Kind.FAULT, 'odd', 'Something is odd.')])
        lab.until(Phase.DRAINING, 5 * MINUTE)
        self.assertEqual(lab.keys(), set())

    def test_damaged_details_neither_stop_the_engine_nor_keep_the_host_off(self) -> None:
        lab = self.asleep()
        lab.tx(lambda tx: tx.fault_seen('odd', 'Something is odd.'))
        lab.tx(lambda tx: tx.event('guest-start-failed', 'It did not start.', {'guest': 4001}))
        lab.tx(lambda tx: tx.event('wake-started', 'Somebody woke it.', {'early': True}))
        lab.tx(lambda tx: [tx.execute(f"UPDATE {table} SET detail = '{{'") for table in ('faults', 'events')])
        lab.restart()
        lab.run(5)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertEqual(lab.events('tick-failed'), [])
        self.assertEqual(lab.tx(lambda tx: report(tx, 0)).used_early, 1, 'the one with its details')

    def test_a_fault_that_shows_only_while_the_host_is_awake_stays_tolerated(self) -> None:
        lab = self.lab()

        def look() -> None:
            seen = lab.op.phase is Phase.AWAKE
            lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Something is odd.')] if seen else []
        lab.part.on_blockers = look
        lab.until(Phase.ASLEEP, HOUR + 15 * MINUTE)
        lab.run(5 * HOUR)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.until(Phase.ASLEEP, 40 * MINUTE)
        self.assertEqual((len(lab.events('fault-tolerated')), lab.events('fault-cleared')), (1, []))

    def test_several_faults_are_waited_out_together(self) -> None:
        lab = self.lab()
        lab.part.found = [Blocker(Kind.FAULT, f'odd:{number}', f'Odd {number}.') for number in range(5)]
        lab.until(Phase.ASLEEP, HOUR + 15 * MINUTE)
        self.assertEqual(len(lab.events('fault-tolerated')), 5)

    def test_a_broken_part_is_a_fault_and_the_others_still_speak(self) -> None:
        lab = self.lab()

        def crash() -> None:
            raise KeyError('secret-value')
        lab.part.on_blockers = crash
        lab.world.person_arrives(4001)
        lab.run(3 * MINUTE)
        self.assertEqual(lab.keys(), {'part:busy', 'traffic:4001'})
        reasons = ' '.join(one.text for one in lab.engine.snapshot.reasons)
        self.assertIn('KeyError at test_engine.py', reasons)
        self.assertNotIn('secret-value', reasons + lab.story())
        lab.world.person_leaves(4001)
        lab.until(Phase.ASLEEP, HOUR + 15 * MINUTE)

    def test_a_backup_and_a_backlog_each_keep_the_host_awake(self) -> None:
        checks = ('[[host.check]]\nname = "backlog"\ncommand = ["/opt/backlog"]\nkind = "job"')
        lab = self.lab(config(more=checks))
        busy = False
        lab.simulation.runner.programs['backlog'] = lambda *_: Finished(
            0, f'{{"busy": {str(busy).lower()}}}', '')
        lab.world.person_works('vzdump', '4101', 15 * MINUTE)
        lab.run(8 * MINUTE)
        self.assertTrue(any(reason.kind is Kind.JOB and 'backup' in reason.text.lower()
                            for reason in lab.engine.snapshot.reasons))
        self.assertEqual(lab.phase, Phase.AWAKE)
        busy = True
        lab.run(10 * MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'check:backlog'}))
        self.assertGreaterEqual(lab.engine.snapshot.idle_s, IDLE_S)
        busy = False
        lab.until(Phase.DRAINING, 2 * MINUTE)

    def test_a_failed_job_check_holds_then_is_skipped_while_other_checks_still_run(self) -> None:
        checks = '\n'.join(f'[[host.check]]\nname = "{name}"\ncommand = ["/opt/{name}"]\nkind = "job"'
                           for name in ('offline', 'working'))
        lab = self.lab(config(more=checks, idle='10m'))
        failed, busy = False, False

        def offline(*args):
            return Finished(1, '', '') if failed else Finished(0, '{"busy": false}', '')

        def working(*args):
            return Finished(0, '{"busy": true}' if busy else '{"busy": false}', '')

        lab.simulation.runner.programs.update(offline=offline, working=working)
        lab.run(5 * MINUTE)
        pending = lab.engine.snapshot.idle_s
        failed = True
        lab.run(MINUTE)
        self.assertGreater(lab.engine.snapshot.idle_s, pending)
        lab.run(HOUR - 2 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertEqual(lab.events('fault-tolerated'), [])
        self.assertGreaterEqual(lab.engine.snapshot.idle_s, 10 * MINUTE)
        busy = True
        lab.run(15 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-tolerated')],
                         ['check-failed:offline'])
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'check:working'}))
        busy = False
        lab.until(Phase.ASLEEP, 5 * MINUTE)

    def test_history_growth_is_reported_early_without_holding_the_host(self) -> None:
        settings = config()
        lab = self.lab(replace(settings, controller=replace(settings.controller, history_budget=1024**2)))
        lab.run(MINUTE)
        self.assertEqual(lab.events('fault-tolerated'), [])
        lab.tx(lambda tx: tx.put('example-history-data', 'x' * (850 * 1024)))
        lab.until(Phase.ASLEEP, 10 * MINUTE)
        [notice] = lab.events('fault-tolerated')
        self.assertEqual(notice.detail['key'], 'history-budget')
        self.assertLess(lab.tx(Tx.history_bytes), settings.controller.history_budget or 1024**2)
        lab.run(15 * MINUTE)
        self.assertEqual(lab.events('fault-tolerated'), [notice])
        lab.tx(lambda tx: tx.delete('example-history-data'))
        lab.run(20 * MINUTE)
        self.assertIn('history-budget', [event.detail['key'] for event in lab.events('fault-cleared')])

    def test_a_fault_repaired_before_tolerance_clears_without_an_event(self) -> None:
        lab = self.lab()
        lab.part.found = [Blocker(Kind.FAULT, 'brief-fault', 'A check failed.')]
        lab.run(10 * MINUTE)
        self.assertIn('brief-fault', {fault.key for fault in lab.tx(Tx.faults)})
        lab.part.found = [Blocker(Kind.JOB, 'temporary-job', 'A job is running.')]
        lab.run(11 * MINUTE)
        self.assertNotIn('brief-fault', {fault.key for fault in lab.tx(Tx.faults)})
        self.assertEqual(lab.events('fault-tolerated') + lab.events('fault-cleared'), [])
        lab.part.found = []
        lab.until(Phase.ASLEEP)

    def test_each_new_fault_gets_a_full_hour_after_another_is_tolerated(self) -> None:
        lab = self.lab(config(check='5m', idle='30m', sleep=SLOWLY))
        lab.part.found = [Blocker(Kind.FAULT, 'first', 'The first check failed.')]
        self.assertTrue(lab.run(HOUR + MINUTE, lambda: bool(lab.events('fault-tolerated'))))
        lab.part.found.append(Blocker(Kind.FAULT, 'second', 'The second check failed.'))
        lab.run(HOUR - MINUTE)
        first, second = lab.tx(Tx.faults)
        self.assertIsNotNone(first.tolerated_at)
        self.assertIsNone(second.tolerated_at)
        self.assertEqual(lab.phase, Phase.AWAKE)
        lab.until(Phase.ASLEEP, HOUR)
        first, second = lab.tx(Tx.faults)
        self.assertGreaterEqual(second.tolerated_at - second.first_seen, HOUR)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-tolerated')],
                         ['first', 'second'])

    def test_a_busy_job_is_never_tolerated_by_default(self) -> None:
        lab = self.lab(config(check='5m', sleep=SLOWLY))
        lab.part.found = [Blocker(Kind.JOB, 'active-job', 'A real job is running.')]
        lab.run(2 * HOUR)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'active-job'}))
        self.assertEqual(lab.events('fault-tolerated'), [])
        lab.part.found = []
        lab.until(Phase.DRAINING, 5 * MINUTE)

    def test_a_job_that_its_owner_calls_stuck_after_hours_is_told_and_passed_over(self) -> None:
        checks = ('[[host.check]]\nname = "copies"\ncommand = ["/opt/copies"]\nkind = "job"\n'
                  'stuck_after = "6h"')
        lab = self.lab(config(check='5m', sleep=SLOWLY, more=checks))
        lab.simulation.runner.programs['copies'] = lambda *_: Finished(0, '{"busy": true}', '')
        lab.run(6 * HOUR - 5 * MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'check:copies'}))
        self.assertEqual(lab.events('fault-tolerated'), [])
        lab.until(Phase.ASLEEP, 30 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-tolerated')],
                         ['check-stuck:copies'])
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.run(5 * HOUR)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'check:copies'}),
                         'after the sleep it is another run with the whole time')

    def test_a_failing_step_is_reported_once_and_stops_nothing(self) -> None:
        lab = self.lab()

        def crash() -> bool:
            raise RuntimeError
        lab.part.on_step = crash
        lab.until(Phase.ASLEEP)
        self.assertEqual(len(lab.events('tick-failed')), 1)

    def test_a_tick_never_raises_and_is_reported_once(self) -> None:
        lab = self.lab()
        lab.run(MINUTE)
        look = lab.engine._pve.view

        def crash() -> None:
            raise ZeroDivisionError
        lab.engine._pve.view = crash    # type: ignore[assignment,method-assign]
        lab.run(5 * MINUTE)
        self.assertEqual(len(lab.events('tick-failed')), 1)
        self.assertIn('ZeroDivisionError', lab.engine.snapshot.problem)
        lab.engine._pve.view = look     # type: ignore[method-assign]
        since = lab.world.now
        lab.until(Phase.DRAINING)
        self.assertGreaterEqual(lab.world.now - since, IDLE_S)

    def test_a_locked_store_is_survived(self) -> None:
        lab = self.lab()
        lab.run(MINUTE)
        begin = lab.store.tx

        def busy() -> None:
            raise StoreBusy('locked')
        lab.store.tx = busy             # type: ignore[assignment,method-assign]
        lab.run(MINUTE)
        self.assertIn('locked', lab.engine.snapshot.problem)
        lab.store.tx = begin            # type: ignore[method-assign]
        lab.until(Phase.ASLEEP)

    def test_a_disk_that_cannot_be_written_stops_sleeping_and_not_waking(self) -> None:
        lab = self.lab()
        lab.until(Phase.DRAINING)
        lab.store._db.execute('PRAGMA max_page_count = 1')

        def full() -> None:
            raise OSError('No space left on device')
        lab.store._open_disk = full     # type: ignore[assignment,method-assign]
        with self.assertRaises(StoreError):
            lab.tx(lambda tx: [tx.event('demand', 'x' * 400) for _ in range(200)])
        self.assertFalse(lab.store.durable)
        lab.until(Phase.AWAKE)
        lab.settled()
        lab.run(MINUTE)
        self.assertIn('store', lab.keys())
        steps = len(lab.part.steps)
        lab.run(MINUTE)
        self.assertEqual(len(lab.part.steps), steps, 'nothing may be started without a record')

    def test_parts_step_only_while_the_host_is_awake(self) -> None:
        lab = self.asleep()
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertEqual(set(lab.part.steps), {Phase.AWAKE})
        lab.part.on_step = lambda: True
        lab.run(70)
        before = len(lab.part.steps)
        lab.run(MINUTE)
        self.assertGreaterEqual(len(lab.part.steps) - before, 10, 'a busy part gets the fast pace')

    def test_awake_without_use_is_an_alert_whatever_the_reasons_are(self) -> None:
        lab = self.lab(config(check='5m', sleep=SLOWLY))

        def alternate() -> None:
            minute = int(lab.world.now // 300) % 2
            lab.part.found = [Blocker(Kind.JOB if minute else Kind.UNSAFE, f'odd:{minute}', 'Odd.')]
        lab.part.on_blockers = alternate
        lab.run(3.9 * HOUR)
        self.assertEqual(lab.events('awake-long'), [])
        lab.run(12 * HOUR)
        self.assertEqual(len(lab.events('awake-long')), 1)
        lab.part.on_blockers = lambda: None
        lab.part.found = []
        lab.until(Phase.ASLEEP)
        lab.run(2 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-cleared')], ['awake-long'])

    def test_a_host_that_may_be_off_is_not_said_to_be_on(self) -> None:
        """Nothing measures its power, and a person has switched it off."""
        lab = self.lab(config(power=WOL), standalone=True)
        lab.world.request_shutdown(Actor.OUTSIDER, 'power button')
        lab.until(Phase.UNKNOWN)
        lab.run(6 * HOUR)
        self.assertEqual((len(lab.events('power-unknown')), lab.events('awake-long')), (1, []))

    def test_time_in_which_nobody_looked_is_not_time_without_use(self) -> None:
        """The power of the whole site fails, and the controller may come back with an old clock."""
        for clock_right in (True, False):
            with self.subTest(clock_right=clock_right):
                lab = self.lab(config(idle='30m'))
                lab.run(5 * MINUTE)
                lab.world.host.after_mains = 'on'
                lab.world.cut_mains()
                lab.restart()
                lab.world.controller_runs = False
                lab.world.advance(5 * HOUR)
                lab.clock.reboot()
                if not clock_right:
                    lab.clock.in_sync = False
                    lab.clock.jump(-5 * HOUR)
                lab.world.restore_mains()
                lab.run(6 * MINUTE)
                if not clock_right:
                    lab.clock.in_sync = True
                    lab.clock.jump(5 * HOUR)
                lab.until(Phase.ASLEEP, 45 * MINUTE)
                self.assertEqual(lab.events('awake-long'), [])

    def test_a_controller_that_starts_with_its_clock_ahead_does_not_end_a_lease(self) -> None:
        """Until the clock was set, the lease seemed long over. The host then went to sleep under
        the work that the lease stood for."""
        lab = self.lab()
        lab.run(MINUTE)
        lab.tx(lambda tx: holds.acquire(tx, 'me', 'a long job', 6 * HOUR))
        lab.run(MINUTE)
        lab.restart()
        lab.world.controller_runs = False
        lab.world.advance(2 * MINUTE)
        lab.clock.reboot()
        lab.clock.in_sync = False
        lab.clock.jump(14 * HOUR)
        lab.world.controller_runs = True
        lab.run(20 * MINUTE)
        lab.clock.in_sync = True
        lab.clock.jump(-14 * HOUR)
        lab.run(20 * MINUTE)
        self.assertEqual((lab.phase, lab.events('lease-expired'), self.asked(lab, 'guest.shutdown')),
                         (Phase.AWAKE, [], []))
        [lease] = lab.tx(holds.live_leases)
        self.assertAlmostEqual(lease.expires - lab.clock.now(), 6 * HOUR - 43 * MINUTE, delta=MINUTE)

    def test_a_clock_that_is_set_is_no_time_without_use(self) -> None:
        lab = self.lab(config(idle='30m'))
        lab.run(5 * MINUTE)
        lab.clock.jump(180 * DAY_S)
        lab.run(5 * MINUTE)
        self.assertEqual(lab.events('awake-long'), [])
        lab.world.advance(5 * HOUR)     # hostnap itself was held up
        lab.run(5 * MINUTE)
        self.assertEqual(lab.events('awake-long'), [])

    def test_records_of_another_version_do_not_stop_the_engine(self) -> None:
        for key, value in (('watch', {'awake-long': {'since': 1.0, 'told': ''}}), ('watch', 7),
                           ('virtual_sleep', 1772434800.0), ('drain_failures', {'count': 1})):
            with self.subTest(key, value=value):
                lab = self.lab()
                lab.run(MINUTE)
                lab.tx(lambda tx, key=key, value=value: tx.put(key, value))
                lab.until(Phase.ASLEEP, 15 * MINUTE)
                self.assertEqual((lab.events('tick-failed'), lab.engine.snapshot.virtual_sleep), ([], None))

    def test_a_person_who_uses_the_host_all_day_hears_nothing(self) -> None:
        lab = self.lab(config(check='5m', sleep=SLOWLY))
        lab.world.person_arrives(4001)
        lab.run(DAY_S)
        self.assertEqual([event.cause for event in lab.events() if event.severity == 'alert'], [])
        self.assertEqual((lab.phase, self.asked(lab, 'guest.shutdown')), (Phase.AWAKE, []))

    def test_a_lease_alone_is_an_alert_after_twelve_hours(self) -> None:
        lab = self.lab(config(check='5m', sleep=SLOWLY))
        lab.run(5)
        lab.tx(lambda tx: holds.acquire(tx, 'me', 'a long job', DAY_S))
        lab.run(11.9 * HOUR)
        self.assertEqual(lab.events('hold-long'), [])
        lab.run(6 * HOUR)
        self.assertEqual(len(lab.events('hold-long')), 1)
        self.assertIn('a long job', lab.events('hold-long')[0].text)

    def test_a_maintenance_pause_never_raises_hold_long(self) -> None:
        lab = self.lab(config(check='5m', sleep=SLOWLY + '\nlease_alert = "10m"'))
        lab.run(1)
        lab.tx(lambda tx: holds.pause(tx, 'operator', 'maintenance'))
        lab.run(30 * MINUTE)
        self.assertEqual(lab.keys(), {'pause'})
        self.assertEqual(lab.events('hold-long'), [])

    def test_a_failed_tick_does_not_clear_the_hold_watch(self) -> None:
        lab = self.lab(config(check='60s', sleep='lease_alert = "10m"'))
        lab.run(1)
        lab.tx(lambda tx: holds.acquire(tx, 'operator', 'maintenance', HOUR))
        lab.run(8 * MINUTE)
        self.assertEqual(lab.events('hold-long'), [])
        observe = lab.engine._observe

        def fail(op):
            raise OSError('a read failed')

        lab.engine._observe = fail
        lab.run(MINUTE + 1)
        self.assertEqual(len(lab.events('tick-failed')), 1)
        self.assertEqual(lab.events('hold-long'), [])
        lab.engine._observe = observe
        lab.run(4 * MINUTE)
        self.assertEqual(len(lab.events('hold-long')), 1)
        self.assertFalse(any(event.detail.get('key') == 'hold-long' for event in lab.events('fault-cleared')))

    def test_the_guest_of_a_claim_is_no_use_of_its_own(self) -> None:
        for claimed, told in ((4002, 1), (4001, 0)):
            with self.subTest(claimed):
                lab = self.lab(config(check='5m', sleep=SLOWLY))
                lab.run(5)
                lab.world.start_guest(lab.world.guests[4002], PERSON)
                lab.part.found = [Blocker(Kind.IN_USE, 'claim:c-1', 'ann has card0: a long job',
                                          {'guest': claimed})]
                lab.run(13 * HOUR)
                self.assertEqual(len(lab.events('hold-long')), told)

    def test_unknown_power_of_a_sleeping_host_is_reported_once(self) -> None:
        lab = self.asleep(config(check='5m', sleep=SLOWLY))
        lab.world.bmc.reachable = False
        lab.run(10 * HOUR)
        alerts = [event for event in lab.events() if event.severity == 'alert']
        self.assertEqual([event.cause for event in alerts], ['fault-tolerated'])
        self.assertEqual(lab.phase, Phase.ASLEEP)


class Snapshots(EngineTest):
    def test_the_snapshot_says_what_happens_and_when(self) -> None:
        lab = self.lab()
        first = lab.start(lab.simulation.ports(), lab.controller.life).engine.snapshot
        self.assertEqual((first.phase, first.busy), (Phase.UNKNOWN, True))
        lab.run(3 * MINUTE)
        seen = lab.engine.snapshot
        self.assertEqual((seen.phase, seen.mode), (Phase.AWAKE, Mode.ARMED))
        self.assertEqual((seen.ready, seen.busy), (True, False))
        self.assertAlmostEqual(seen.sleeps_at - seen.at, IDLE_S - seen.idle_s, delta=1)
        self.assertEqual({(one.vmid, one.name, one.status) for one in seen.guests},
                         {(4001, 'media', 'running'), (4002, 'desktop', 'stopped'), (4101, 'nas', 'running')})
        lab.until(Phase.DRAINING)
        lab.run(5)
        self.assertEqual(lab.engine.snapshot.step, 'Waiting for media (4001) to shut down.')
        self.assertTrue(lab.engine.snapshot.busy)
        lab.until(Phase.ASLEEP)
        self.assertEqual((lab.engine.snapshot.sleeps_today, lab.engine.snapshot.last_asleep is not None),
                         (1, True))

    def test_successive_asleep_ticks_refresh_the_heartbeat_time(self) -> None:
        lab = self.asleep()
        before = lab.engine.snapshot
        lab.run(2 * MINUTE)
        after = lab.engine.snapshot
        self.assertEqual(after.phase, Phase.ASLEEP)
        self.assertGreater(after.at, before.at)
        self.assertGreater(after.looked_at, before.looked_at)
        self.assertEqual(self.asked(lab, 'host.on'), [])

    def test_every_step_has_words(self) -> None:
        lab = self.lab()
        said = set()
        lab.part.on_blockers = lambda: said.add((lab.phase, lab.engine.snapshot.step))
        lab.world.guests[4001].onboot = False
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertGreaterEqual({phase for phase, _ in said}, set(Phase) - {Phase.UNKNOWN, Phase.RESTORING})
        self.assertTrue(all(words.endswith('.') or phase is Phase.UNKNOWN for phase, words in said), said)

    def test_it_knows_when_a_look_last_succeeded(self) -> None:
        lab = self.lab()
        first = lab.start(lab.simulation.ports(), lab.controller.life).engine
        self.assertIsNone(first.snapshot.looked_at)
        lab.run(MINUTE)
        good = lab.engine.snapshot
        self.assertAlmostEqual(good.looked_at, good.at, delta=5)
        lab.engine._pve.view = lambda: 1 / 0    # type: ignore[assignment,method-assign,return-value]
        lab.run(10 * MINUTE)
        self.assertEqual(lab.engine.snapshot.looked_at, good.looked_at)
        self.assertGreater(lab.engine.snapshot.at, good.at + 9 * MINUTE)

    def test_a_nudge_ends_the_pause(self) -> None:
        lab = self.lab()
        lab.run(5)
        lab.engine.nudge()
        lab.engine.wait(60)     # returns at once, or this test would take a minute


class SleepNow(EngineTest):
    def test_it_skips_the_idle_time_and_nothing_else(self) -> None:
        lab = self.lab()
        lab.run(2 * MINUTE)
        lab.engine.sleep_now('me')
        lab.until(Phase.ASLEEP, 4 * MINUTE)
        self.assertEqual(lab.engine.snapshot.sleep_request.state, 'done')
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.run(2 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE, 'acted on once')

    def test_use_refuses_it_for_good(self) -> None:
        lab = self.lab()
        lab.world.person_arrives(4001)
        lab.run(2 * MINUTE)
        lab.engine.sleep_now('me')
        lab.run(MINUTE)
        request = lab.engine.snapshot.sleep_request
        self.assertEqual((request.state, 'media' in request.note), ('refused', True))
        lab.world.person_leaves(4001)
        lab.run(3 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)

    def test_danger_refuses_it_for_good(self) -> None:
        lab = self.lab()
        lab.run(2 * MINUTE)
        lab.part.found = [Blocker(Kind.UNSAFE, 'odd', 'Something is not safe.')]
        lab.engine.sleep_now('me')
        lab.run(MINUTE)
        request = lab.engine.snapshot.sleep_request
        self.assertEqual((request.state, request.note), ('refused', 'Something is not safe.'))
        lab.part.found = []
        lab.run(3 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE, 'it does not come true once the danger is over')

    def test_a_job_makes_it_wait_and_then_expire(self) -> None:
        lab = self.lab()
        lab.run(2 * MINUTE)
        lab.part.found = [Blocker(Kind.JOB, 'job', 'A job runs.')]
        lab.engine.sleep_now('me')
        lab.run(5 * MINUTE)
        self.assertEqual(lab.engine.snapshot.sleep_request.state, 'waiting')
        lab.run(15 * MINUTE)
        self.assertEqual(lab.engine.snapshot.sleep_request.state, 'expired')

    def test_a_cancelled_drain_ends_it(self) -> None:
        lab = self.lab()
        lab.run(2 * MINUTE)
        lab.engine.sleep_now('me')
        lab.until(Phase.DRAINING)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertEqual(lab.engine.snapshot.sleep_request.state, 'cancelled')

    def test_it_needs_an_armed_hostnap_and_an_awake_host(self) -> None:
        lab = self.lab(armed=False)
        lab.run(MINUTE)
        with self.assertRaisesRegex(Refused, 'only observes'):
            lab.engine.sleep_now('me')
        lab = self.asleep()
        with self.assertRaisesRegex(Refused, 'not awake'):
            lab.engine.sleep_now('me')


class Hooks(EngineTest):
    """The owner's own programs at the four moments, as the engine meets them in a whole sleep."""

    def hook(self, moment, name='gate', *, guest=None, command='/usr/local/bin/my-hook'):
        lines = ['[[host.hook]]', f'moment = "{moment}"', f'name = "{name}"', f'command = ["{command}"]']
        if guest is not None:
            lines.append(f'guest = {guest}')
        return '\n'.join(lines) + '\n'

    def program(self, code=0, *, lab=None, what=None):
        """A hook program. When ``what`` is given it writes one line of the world's ledger, so a test
        can put the run of the program beside what the engine asked of the host."""
        def run(argv, stdin, env):
            if lab is not None and what is not None:
                lab.world.note(Actor.CONTROLLER, what, env.get('HOSTNAP_GUEST', ''))
            return Finished(code, '', '')
        return run

    def runs(self, lab):
        return [one for one in lab.simulation.runner.started if one.argv[0].endswith('my-hook')]

    def ledger_index(self, lab, what, subject=None):
        for number, entry in enumerate(lab.world.ledger):
            if entry.what == what and subject in (None, entry.subject):
                return number
        return -1

    def test_a_host_with_a_hook_that_passes_goes_on_to_sleep(self) -> None:
        lab = self.lab(config(more=self.hook('before-drain')))
        lab.simulation.runner.programs['my-hook'] = self.program(0)
        lab.until(Phase.ASLEEP)
        self.assertEqual(len(self.runs(lab)), 1)
        self.assertIn('HOSTNAP_MOMENT', self.runs(lab)[0].env)

    def test_a_before_drain_hook_that_fails_keeps_the_host_awake(self) -> None:
        lab = self.lab(config(more=self.hook('before-drain')))
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.run(IDLE_S + 2 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertIn('hook-failed', lab.causes())
        self.assertEqual(len(self.runs(lab)), 1, 'the failed verdict stands until the next drain')

    def test_a_failing_before_drain_hook_is_tolerated_after_the_pause(self) -> None:
        lab = self.lab(config(more=self.hook('before-drain'), sleep='fault_tolerance = "10m"'))
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.until(Phase.DRAINING)
        self.assertIn('fault-tolerated', lab.causes())
        # Once the fault is tolerated, the next drain is a new attempt, and the hook runs again
        # before the drain begins. Its failure no longer keeps the host awake a second time.
        self.assertEqual(len(self.runs(lab)), 2)

    def test_a_before_stop_hook_runs_before_the_guest_is_asked_to_stop(self) -> None:
        lab = self.lab(config(more=self.hook('before-stop', guest=4001)))
        lab.simulation.runner.programs['my-hook'] = self.program(0, lab=lab, what='hook.ran')
        lab.until(Phase.ASLEEP)
        self.assertLess(self.ledger_index(lab, 'hook.ran', '4001'),
                        self.ledger_index(lab, 'guest.shutdown', 'guest:4001'))

    def test_a_before_stop_hook_that_fails_cancels_the_drain_and_the_guest_is_not_stopped(self) -> None:
        lab = self.lab(config(more=self.hook('before-stop', guest=4001)))
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.run(IDLE_S + 4 * MINUTE)
        self.assertIn('hook-failed', lab.causes())
        self.assertEqual(self.ledger_index(lab, 'guest.shutdown', 'guest:4001'), -1,
                         'the guest was never asked to stop')

    def test_work_that_begins_while_the_before_stop_hook_runs_saves_its_guest(self) -> None:
        """The program may take minutes. The guest is asked to stop only after another look."""
        checks = '[[host.check]]\nname = "writer"\ncommand = ["/opt/writer"]\nkind = "job"\n'
        lab = self.lab(config(more=self.hook('before-stop', guest=4101) + checks))
        busy = False

        def program(argv, stdin, env):
            nonlocal busy
            busy = True
            return Finished(0, '', '')

        lab.simulation.runner.programs.update({
            'my-hook': program, 'writer': lambda *_: Finished(0, f'{{"busy": {str(busy).lower()}}}', '')})
        self.assertTrue(lab.run(15 * MINUTE, until=lambda: busy))
        lab.run(5 * MINUTE)
        self.assertEqual((lab.phase, lab.keys() - {'drain-backoff'}), (Phase.AWAKE, {'check:writer'}))
        self.assertEqual([one.subject for one in self.asked(lab, 'guest.shutdown')], ['guest:4001'])
        self.assertEqual(self.asked(lab, 'host.shutdown'), [])
        lab.settled()

    def test_a_before_stop_hook_without_a_guest_runs_for_every_guest(self) -> None:
        lab = self.lab(config(more=self.hook('before-stop')))
        lab.simulation.runner.programs['my-hook'] = self.program(0, lab=lab, what='hook.ran')
        lab.until(Phase.ASLEEP)
        told = {entry.subject for entry in lab.world.entries('hook.ran')}
        self.assertEqual(told, {'4001', '4101'})

    def test_a_before_start_hook_runs_before_the_guest_is_started(self) -> None:
        lab = self.lab(config(more=self.hook('before-start', guest=4001)))
        lab.world.guests[4001].onboot = False      # Proxmox leaves it to hostnap to start it
        lab.simulation.runner.programs['my-hook'] = self.program(0, lab=lab, what='hook.ran')
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.settled()
        self.assertLess(self.ledger_index(lab, 'hook.ran', '4001'),
                        self.ledger_index(lab, 'guest.start', 'guest:4001'))

    def test_a_before_start_hook_that_fails_refuses_the_start(self) -> None:
        lab = self.lab(config(more=self.hook('before-start', guest=4001)))
        lab.world.guests[4001].onboot = False
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertIn('hook-failed', lab.causes())
        self.assertEqual(self.ledger_index(lab, 'guest.start', 'guest:4001'), -1,
                         'the guest was never started')

    def test_an_after_wake_hook_that_fails_does_not_undo_the_wake(self) -> None:
        lab = self.lab(config(more=self.hook('after-wake')))
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.run(MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertIn('hook-failed', lab.causes())
        lab.settled()

    def test_an_after_wake_hook_runs_once_per_wake(self) -> None:
        lab = self.lab(config(more=self.hook('after-wake')))
        lab.simulation.runner.programs['my-hook'] = self.program(0)
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        lab.run(2 * MINUTE)
        self.assertEqual(len(self.runs(lab)), 1)

    def test_a_failed_before_start_hook_is_pending_across_a_restart(self) -> None:
        lab = self.lab(config(more=self.hook('before-start', guest=4001)))
        lab.world.guests[4001].onboot = False
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.run(10 * MINUTE, until=lambda: len(self.runs(lab)) >= 1)
        before = len(self.runs(lab))
        self.assertGreaterEqual(before, 1)
        lab.restart()
        lab.run(5 * MINUTE)
        self.assertEqual(len(self.runs(lab)), before, 'the failed verdict stands, it is not run again')

    def test_a_guest_whose_before_start_hook_failed_starts_after_a_restart_once_it_passes(self) -> None:
        lab = self.lab(config(more=self.hook('before-start', guest=4001)))
        lab.world.guests[4001].onboot = False
        lab.simulation.runner.programs['my-hook'] = self.program(1)
        lab.until(Phase.ASLEEP)
        lab.demand()
        self.assertTrue(lab.run(10 * MINUTE, until=lambda: bool(self.runs(lab))))
        self.assertEqual(lab.world.entries('guest.start', 'guest:4001'), [])
        lab.restart()
        lab.simulation.runner.programs['my-hook'] = self.program(0)
        self.assertTrue(lab.run(30 * MINUTE, until=lambda: lab.world.guests[4001].running), lab.story())
        self.assertEqual(len(self.runs(lab)), 2)
        lab.until(Phase.AWAKE)
        lab.run(MINUTE)
        self.assertNotIn(4001, lab.op.guests, 'nothing is left to be started')

    def test_a_demand_that_arrives_while_the_hook_runs_delays_the_drain(self) -> None:
        lab = self.lab(config(more=self.hook('before-drain')))

        def program(argv, stdin, env):
            lab.demand()                       # somebody wants the host while the program runs
            return Finished(0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.run(IDLE_S + 2 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertEqual(len(self.runs(lab)), 1)
        self.assertNotIn('drain-started', lab.causes())

    def test_a_failing_before_start_hook_does_not_hold_up_the_other_guests(self) -> None:
        """Two guests that Proxmox leaves to hostnap. The hook of the first one to start fails: the
        other is started at once, and the first waits for the next round, not for the end of this
        one. Its intent is saved with the time of the refusal, so it is passed over for a while."""
        lab = self.lab(config(more=self.hook('before-start', guest=4101)))
        lab.world.guests[4001].onboot = False
        lab.world.guests[4101].onboot = False
        lab.simulation.runner.programs['my-hook'] = self.program(1, lab=lab, what='hook.ran')
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.run(10 * MINUTE, until=lambda: bool(lab.world.entries('guest.start', 'guest:4001')))
        told = lab.world.entries('hook.ran')
        starts = lab.world.entries('guest.start', 'guest:4001')
        self.assertTrue(told, 'the hook never ran')
        self.assertTrue(starts, 'the other guest was never started')
        self.assertLessEqual(starts[0].at - told[0].at, MINUTE,
                             'the other guest waited for the hook of the first one')
        self.assertEqual(lab.world.entries('guest.start', 'guest:4101'), [],
                         'the guest whose hook failed was started anyway')

    def test_a_new_drain_after_a_demand_runs_the_before_drain_hook_again(self) -> None:
        """The verdict of a hook stands for one attempt only. A demand ends the first drain before
        it began; when the host goes to sleep again, that is a new attempt, and the program runs
        once more before the drain begins."""
        lab = self.lab(config(more=self.hook('before-drain')))
        once: list[bool] = []

        def program(argv, stdin, env):
            if not once:
                once.append(True)
                lab.tx(lambda tx: holds.demand(tx, 'cli', 'while the hook runs', explicit=True,
                                               ttl_s=2 * MINUTE))
            return Finished(0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.run(20 * MINUTE, until=lambda: lab.phase is Phase.ASLEEP)
        self.assertEqual(len(self.runs(lab)), 2, 'the hook did not run again for the second drain')

    def test_a_before_start_hook_that_fails_one_round_passes_the_next(self) -> None:
        """The failed verdict stands for the round that gave it. In the next round the attempt is
        another one, the hook runs again, and this time it passes: the guest is started."""
        lab = self.lab(config(more=self.hook('before-start', guest=4001)))
        lab.world.guests[4001].onboot = False
        calls: list[str] = []

        def program(argv, stdin, env):
            calls.append(env.get('HOSTNAP_GUEST', ''))
            return Finished(1 if len(calls) == 1 else 0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.run(30 * MINUTE, until=lambda: bool(lab.world.entries('guest.start', 'guest:4001')))
        self.assertTrue(lab.world.entries('guest.start', 'guest:4001'), 'the guest was never started')
        self.assertEqual(calls, ['4001', '4001'], 'the hook did not run once in each round')

    def test_a_tolerated_before_drain_fault_stays_tolerated_across_a_sleep(self) -> None:
        """A fault that was tolerated is not repaired: it stays on the ledger, still tolerated,
        through a whole sleep and wake, and the next sleep begins without waiting for it again.
        Only when the hook passes again is the end told, once, by the engine's ledger."""
        lab = self.lab(config(more=self.hook('before-drain'), sleep='fault_tolerance = "10m"',
                              wake='linger = "1m"'))
        passing: list[bool] = []
        leased: list[bool] = []

        def program(argv, stdin, env):
            if passing:
                if not leased:
                    leased.append(True)
                    # A lease keeps the host on, so the end of the fault can be told while it is awake.
                    lab.tx(lambda tx: holds.acquire(tx, 'me', 'the check waits for the end', 3600))
                return Finished(0, '', '')
            return Finished(1, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.until(Phase.ASLEEP)
        self.assertEqual(len(self.runs(lab)), 2, 'the hook did not run again for the drain that began')
        self.assertEqual(lab.causes().count('fault-tolerated'), 1)
        self.assertNotIn('fault-cleared', lab.causes())
        lab.demand()
        lab.until(Phase.AWAKE)
        at = lab.world.now
        lab.run(10 * MINUTE, until=lambda: lab.phase is Phase.DRAINING)
        self.assertLess(lab.world.now - at, 7 * MINUTE, 'the next sleep waited for the tolerance again')
        self.assertEqual(lab.causes().count('fault-tolerated'), 1, 'the fault was told of as new again')
        self.assertNotIn('fault-cleared', lab.causes())
        with lab.store.read() as tx:
            fault = next((one for one in tx.faults() if one.key == 'hook-failed:gate'), None)
        self.assertIsNotNone(fault, 'the fault left the ledger')
        self.assertIsNotNone(fault.tolerated_at, 'the fault is no longer tolerated')
        passing.append(True)
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertTrue(lab.run(30 * MINUTE, until=lambda: 'fault-cleared' in lab.causes()),
                        'the end of the fault was never told')
        [end] = lab.events('fault-cleared')
        self.assertEqual(end.detail['key'], 'hook-failed:gate')

    def test_a_person_arriving_while_the_before_stop_hook_runs_is_seen_before_the_request(self) -> None:
        """The tick that ran the program looks again before it acts. A person arrived while it ran:
        the guest is not asked to stop, and the drain is given up."""
        lab = self.lab(config(more=self.hook('before-stop', guest=4001)))

        def program(argv, stdin, env):
            lab.world.person_arrives(4001)
            return Finished(0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.until(Phase.DRAINING)
        lab.run(5 * MINUTE)
        self.assertEqual(self.ledger_index(lab, 'guest.shutdown', 'guest:4001'), -1,
                         'the guest was asked to stop although a person had arrived')
        self.assertIn('drain-cancelled', lab.causes())
        self.assertNotIn('asleep', lab.causes())

    def test_a_demand_from_inside_the_before_stop_program_is_seen_before_the_request(self) -> None:
        """The tick that ran the program looks again before it acts. Somebody asked for the host
        while the program ran: the guest is not asked to stop."""
        lab = self.lab(config(more=self.hook('before-stop', guest=4001)))

        def program(argv, stdin, env):
            lab.demand()
            return Finished(0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.until(Phase.DRAINING)
        lab.run(3 * MINUTE)
        self.assertEqual(self.ledger_index(lab, 'guest.shutdown', 'guest:4001'), -1,
                         'the guest was asked to stop although the host was asked for')
        self.assertIn('drain-cancelled', lab.causes())

    def test_a_repeated_stop_request_does_not_run_the_hook_again(self) -> None:
        """The first request may never have arrived, and the engine asks again after a pause. The
        verdict of the hook stands for the drain: the program runs once for the guest."""
        lab = self.lab(config(more=self.hook('before-stop', guest=4001)))
        lab.world.faults.add('pve POST */qemu/4001/status/shutdown', 'drop', times=2)
        lab.simulation.runner.programs['my-hook'] = self.program(0)
        lab.until(Phase.DRAINING)
        lab.run(8 * MINUTE)
        self.assertEqual(len(self.runs(lab)), 1, 'the hook ran again for a repeated request')
        self.assertEqual([entry.subject for entry in self.asked(lab, 'guest.shutdown')],
                         ['guest:4001', 'guest:4101'], 'the requests did not go as expected')

    def test_a_hook_that_passes_runs_before_every_sleep_and_is_never_given_up(self) -> None:
        """A verdict of an earlier attempt is no lost result: five sleeps are five runs."""
        lab = self.lab(config(more=self.hook('before-drain'), wake='linger = "1m"'))
        lab.simulation.runner.programs['my-hook'] = self.program(0)
        for _ in range(5):
            lab.until(Phase.ASLEEP)
            lab.demand()
            lab.until(Phase.AWAKE)
        self.assertEqual(len(self.runs(lab)), 5)
        self.assertNotIn('hook-failed', lab.causes())

    def test_three_before_drain_hooks_run_in_three_ticks_and_the_host_sleeps(self) -> None:
        more = ''.join(self.hook('before-drain', name) for name in ('one', 'two', 'three'))
        lab = self.lab(config(more=more))
        ran: list[str] = []

        def program(argv, stdin, env):
            ran.append(env['HOSTNAP_HOOK'])
            return Finished(0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.run(IDLE_S + 10 * MINUTE, until=lambda: lab.phase is Phase.ASLEEP)
        self.assertEqual(lab.phase, Phase.ASLEEP)
        self.assertEqual(ran, ['one', 'two', 'three'])

    def test_a_tolerated_fault_of_the_second_hook_stays_while_the_first_runs_again(self) -> None:
        """The first hook passes and the second keeps failing. In the next attempt the first runs
        again in one tick and the second in the next: between them the fault is still on the ledger."""
        more = self.hook('before-drain', 'first') + self.hook('before-drain', 'second')
        lab = self.lab(config(more=more, sleep='fault_tolerance = "10m"', wake='linger = "1m"'))
        lab.simulation.runner.programs['my-hook'] = (
            lambda argv, stdin, env: Finished(1 if env['HOSTNAP_HOOK'] == 'second' else 0, '', ''))
        lab.until(Phase.ASLEEP)
        lab.demand()
        lab.until(Phase.AWAKE)
        at = lab.world.now
        lab.run(10 * MINUTE, until=lambda: lab.phase is Phase.DRAINING)
        self.assertLess(lab.world.now - at, 7 * MINUTE, 'the next sleep waited for the tolerance again')
        self.assertEqual(lab.causes().count('fault-tolerated'), 1)
        self.assertNotIn('fault-cleared', lab.causes())
        self.assertEqual(lab.causes().count('hook-failed'), 1)

    def test_a_part_hook_keeps_the_engine_hook_for_the_next_tick(self) -> None:
        """One hook program runs in one tick, in the whole of hostnap. A part asked the runner in
        the tick that would begin the drain: the engine's before-drain program does not run in
        that tick. It runs in the next one, and then the drain begins."""
        lab = self.lab(config(more=self.hook('before-drain', 'drain-gate')
                              + self.hook('before-stop', 'part-gate', guest=4001)))
        first: dict[str, int] = {}

        def program(argv, stdin, env):
            first.setdefault(env['HOSTNAP_MOMENT'], lab.engine._tick_no)
            return Finished(0, '', '')

        lab.simulation.runner.programs['my-hook'] = program
        lab.run(MINUTE)                       # the process runs; the drain is not due yet
        done = lab.before_commit(
            Phase.AWAKE, lambda: lab.engine._hooks.step(HookMoment.BEFORE_STOP, 4001, 'o-a-part'))
        lab.until(Phase.DRAINING)
        self.assertTrue(done, 'the drain never began')
        self.assertEqual(first['before-drain'], first['before-stop'] + 1,
                         'the before-drain program did not run in the tick after the part hook')


class OutsideTheRules(EngineTest):
    def test_the_host_state_is_asked_of_the_world_at_the_end(self) -> None:
        """A whole day with a person in the evening and one night: nothing is broken, checked by the
        invariants after every tick."""
        lab = self.lab(config(check='2m', wake='[[host.wake.schedule]]\nname = "morning"\nat = "06:00"',
                              sleep=SLOWLY))
        lab.world.after(10 * HOUR, lambda: lab.demand(source='front:media'))
        lab.world.after(10.2 * HOUR, lambda: lab.world.person_arrives(4001))
        lab.world.after(13 * HOUR, lambda: lab.world.person_leaves(4001))
        lab.run(DAY_S + 2 * HOUR)
        self.assertEqual((lab.boots(), lab.world.host.state), (3, HostState.OFF))
        self.assertEqual(lab.causes().count('asleep'), 3)


if __name__ == '__main__':
    unittest.main()
