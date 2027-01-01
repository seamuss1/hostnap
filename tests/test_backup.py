"""The backup window with the real store, clients and configuration against the simulator.

``Night`` is a hostnap process with a small stand-in for the engine: it wakes the host for a
demand, asks the backup part for its reasons, lets it take its step, and shuts the host down once
nothing speaks against it. After every tick the simulator compares what is recorded with what is
true, and it notices by itself when a shutdown cuts a run off.
"""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, suppress
from dataclasses import asdict, replace
from itertools import pairwise
from pathlib import Path
from unittest import mock

from hostnap import api, backup, holds
from hostnap.backup import BackupWindow, State
from hostnap.config import parse
from hostnap.model import Kind, Mode, Phase, Refused, Unavailable
from hostnap.parts import Look
from hostnap.pve import Endpoint, PveClient, Rejected
from hostnap.sim.controller import simulate
from hostnap.sim.crash import Controller, guard_store
from hostnap.sim.invariants import Recorded, Report, check, check_settled
from hostnap.sim.labs import small_lab
from hostnap.sim.systemd import Program, Service
from hostnap.sim.truth import Actor
from hostnap.sim.world import PROXMOX, START, Caller, HostState
from hostnap.store import Store

MINUTE, HOUR = 60.0, 3600.0
OPENS = START + 30 * MINUTE         # 07:30 UTC, half an hour after a simulation begins
DAY = 24 * HOUR
IDLE_S = 10 * MINUTE
MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None     # a disk without waiting
TOLERANCE_S = HOUR
GUESTS = (4001, 4101)               # those that start with the host

BASE = """
[controller]
time_zone = "UTC"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.10:8006"]
token_file = "/etc/hostnap/token"
fingerprints = ["%s"]
[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/bmc"
[[host.guest]]
vmid = 4001
name = "media"
[[host.guest]]
vmid = 4101
name = "nas"
[[backup.target]]
name = "nas"
guest = 4101
address = "192.0.2.51"
user = "root"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
[[backup.target]]
name = "vault"
address = "192.0.2.61"
user = "root"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
""" % ('ab' * 32)
WINDOW = """
[[backup.window]]
name = "nightly"
at = "07:30"
"""
GUEST = """
[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [4001]
storage = "backup1"
max_runtime = "30m"
"""
PHOTOS = """
[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
max_runtime = "30m"
"""
DATABASE = """
[[backup.window.job]]
name = "database"
kind = "unit"
target = "nas"
unit = "save-database.service"
max_runtime = "30m"
"""
VAULT = """
[[backup.window.job]]
name = "vault"
kind = "command"
target = "vault"
command = ["/usr/local/bin/save-vault"]
max_runtime = "30m"
"""
ALL = WINDOW + GUEST + PHOTOS + DATABASE


def config(window=ALL):
    return parse(BASE + window)


class Process:
    """One hostnap process: the real store, clients and backup part, and a very small engine. What
    the small engine saves is not counted as an effect of the backup part."""

    def __init__(self, night, ports, life):
        self.night, self.world, self.clock = night, night.world, ports.clock
        store = Store(night.path, ports.clock)
        night.opened.append(store)
        self.own_tx = store.tx
        self.store = guard_store(store, life)
        token = night.simulation.pve.tokens[0]
        self.pve = PveClient('titan', [Endpoint('atlas', ports.pve)],
                             f'{token.user}!{token.tokenid}={token.secret}', ports.clock)
        self.part = BackupWindow(night.config.backup, self.store, ports.clock, self.pve, ports.runner)
        self.idle_since = None
        self.found = []
        self.phase = Phase.UNKNOWN

    def observe(self, view):
        with self.store.read() as tx:
            phase = tx.operation().phase
        if self.world.host.state is HostState.OFF:
            return Phase.ASLEEP
        if phase in (Phase.DRAINING, Phase.POWERING_OFF) and view.api:
            return phase
        return Phase.AWAKE if view.api and view.quorate else Phase.WAKING

    def save(self, phase):
        self.phase = phase
        with self.own_tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=phase))
            holds.tidy(tx)
            if phase is Phase.AWAKE:
                holds.met(tx)
            return bool(holds.waiting(tx))

    def tick(self):
        view = self.pve.view()
        phase = self.observe(view)
        wanted = self.save(phase)
        look = Look(view, phase, self.clock.now(), self.clock.monotonic(), Mode.ARMED)
        self.found = self.part.blockers(look)
        hurry = self.part.step(look) if phase is Phase.AWAKE else False
        if phase is Phase.ASLEEP and wanted:
            self.world.power_on(Actor.CONTROLLER, 'test')
            return 5.0
        if phase in (Phase.AWAKE, Phase.DRAINING):
            self.consider_sleep(phase, view, look)
        if phase is Phase.ASLEEP and not self.found:
            return max(1.0, min(HOUR, self.part.next_opening(look.now) - look.now))
        if phase is Phase.WAKING:
            return 45.0
        return 5.0 if hurry or phase not in (Phase.AWAKE, Phase.ASLEEP) else self.night.pace_s

    def reasons(self):
        """Faults count for an hour; background work delays without starting the idle time again."""
        counting = []
        with self.own_tx() as tx:
            for one in (*self.found, *holds.blockers(tx)):
                if one.kind is not Kind.FAULT \
                        or tx.now - tx.fault_seen(one.key, one.reason).first_seen < TOLERANCE_S:
                    counting.append(one)
            tx.settle_faults([one.key for one in self.found])
        return counting

    def consider_sleep(self, phase, view, look):
        reasons = self.reasons()
        if phase is Phase.DRAINING:
            self.drain(view, reasons)
        elif self.idle_since is None or any(one.kind is not Kind.JOB for one in reasons):
            self.idle_since = look.mono
        elif not reasons and look.mono - self.idle_since >= self.night.idle_s:
            self.save(Phase.DRAINING)

    def drain(self, view, reasons):
        running = [guest for guest in view.guests or () if guest.running]
        if reasons:
            for vmid in GUESTS:
                if not self.world.guests[vmid].running:
                    self.world.start_guest(self.world.guests[vmid], Caller(actor=Actor.CONTROLLER))
            self.save(Phase.AWAKE)
            self.idle_since = None
        elif running:
            self.pve.shutdown_guest(running[0].vmid, running[0].type, 180)
        else:
            self.save(Phase.POWERING_OFF)
            self.pve.shutdown_host()


class Night:
    """A simulated host with backups, and hostnap beside it."""

    def __init__(self, test, window=ALL, *, awake=False, outages=(), idle_s=IDLE_S, start=START, pace_s=60.0,
                 prepare=lambda world: None):
        self.test, self.idle_s, self.pace_s = test, idle_s, pace_s
        self.config = config(window)
        self.simulation = simulate(small_lab(awake=awake, start=start))
        self.world = world = self.simulation.world
        vault = world.add_machine('vault', address='192.0.2.61')
        vault.programs['/usr/local/bin/save-vault'] = Program(duration_s=300.0)
        prepare(world)
        self.folder = tempfile.TemporaryDirectory(dir=MEMORY)
        self.path = Path(self.folder.name) / 'hostnap.sqlite3'
        self.opened = []
        test.addCleanup(self.close)
        self.repeats_allowed = False
        self.controller = Controller(self.simulation, lambda ports, life: Process(self, ports, life),
                                     Process.tick, watch=self.watch, outages=outages)

    def close(self):
        """Gives the space back; may be repeated."""
        for store in self.opened:
            store.close()
        self.folder.cleanup()

    def watch(self, process):
        """After every tick: nothing is recorded as good that is not, nothing ran twice, nobody was
        cut off, and every run of ours is known for as long as it lasts."""
        with process.store.read() as tx:
            phase = tx.operation().phase
            attempts = backup._attempts(tx, '')
        report = Report(phase if phase in (Phase.AWAKE, Phase.ASLEEP) else Phase.UNKNOWN,
                        attempts=tuple(Recorded(one.run_key, one.state is State.OK)
                                       for one in attempts if one.ended_at and one.run_key))
        check(self.world, report, repeats_allowed=self.repeats_allowed)
        live = [one for one in attempts if one.ended_at is None]
        for run in self.world.runs.values():
            if run.active and run.actor is Actor.CONTROLLER and not any(
                    run.key == one.run_key or one.id in run.key or one.plan.service in run.key
                    or one.state is State.STARTING for one in live):
                self.test.fail(f'{run.key} runs and nobody watches it')

    # --- letting time pass

    @property
    def process(self):
        return self.controller.process

    @property
    def store(self):
        return self.process.store

    def run(self, seconds, until=lambda: False):
        return self.controller.run(seconds, until=until)

    def run_to(self, when):
        self.run(when - self.world.now)

    def run_until(self, what, within=6 * HOUR):
        self.test.assertTrue(self.run(within, until=what), self.describe())

    def run_until_closed(self):
        self.run_until(lambda: self.process.part.history() and self.window().result != '')

    def run_until_is(self, job, state):
        self.run_until(lambda: self.process.part.history() and self.attempt(job).state is state)

    def down(self, seconds, *, reboots=True):
        """hostnap does not run for a while."""
        self.controller.process = None
        self.world.controller_runs = False
        self.world.advance(seconds)
        if reboots:
            self.simulation.clock.reboot()

    def asleep_and_done(self):
        """No window is open, nothing is watched any more, and the host has gone off again."""
        return (self.world.now > OPENS + MINUTE and self.world.host.state is HostState.OFF
                and not self.process.part.current())

    def finish(self, within=12 * HOUR):
        """To the end of the night. Returns the latest window."""
        self.run_until(self.asleep_and_done, within)
        check_settled(self.world, GUESTS)
        return next(iter(self.process.part.history(1)), None)

    # --- what came out

    def window(self):
        return self.process.part.history(1)[0]

    def attempt(self, job, window=None):
        return next(one for one in (window or self.window()).attempts if one.job == job)

    def outcomes(self, window=None):
        return {one.job: (str(one.state), one.outcome) for one in (window or self.window()).attempts}

    def events(self, *causes):
        with self.store.read() as tx:
            return [event for event in tx.events_after(0, 10_000) if not causes or event.cause in causes]

    def describe(self):
        return '\n'.join(f'{event.at - START:.0f} {event.cause}: {event.text}' for event in self.events())

    def starts(self, job):
        """How often hostnap really started something."""
        return len([entry for entry in self.world.entries('run.start', actor=Actor.CONTROLLER)
                    if job in entry.subject])


NAS = 'nas'
SAVE_PHOTOS = '/usr/local/bin/save-photos'
START_OF = {'guests': 'pve POST */vzdump', 'photos': 'ssh nas *systemd-run*',
            'database': 'ssh nas *systemd-run*'}
RUN_OF = {'guests': 'vzdump:4001', 'photos': 'save-photos', 'database': 'nas:save-database.service'}
VERIFY = 'verify = ["/usr/local/bin/verify-photos"]\n'
ONE = {'guests': WINDOW + GUEST, 'photos': WINDOW + PHOTOS, 'database': WINDOW + DATABASE}


def photos(**program):
    """Another behaviour of the photo job."""
    def prepare(world):
        world.machines[NAS].programs[SAVE_PHOTOS] = Program(**program)
    return prepare


def stops_asked(night, unit):
    """How many times hostnap asked this unit to stop over SSH."""
    return len([entry for entry in night.simulation.runner.started
                if entry.argv[0] == 'ssh' and 'systemctl stop --no-block' in entry.argv[-1]
                and unit in entry.argv[-1]])


class OrdinaryNights(unittest.TestCase):
    def test_all_three_kinds_run_one_after_another_and_the_host_sleeps_again(self):
        night = Night(self)
        window = night.finish()
        self.assertEqual(window.result, 'ok', night.describe())
        self.assertEqual([(one.job, one.proof) for one in window.attempts],
                         [('guests', 'verified'), ('photos', 'exit-code-only'),
                          ('database', 'exit-code-only')])
        runs = [run for run in night.world.runs.values() if run.key.startswith(('UPID', 'nas:hostnap'))]
        self.assertEqual(len(runs), 3)
        self.assertTrue(all(later.started >= earlier.ended for earlier, later in pairwise(runs)))
        self.assertLess(night.world.now, OPENS + 45 * MINUTE)
        self.assertEqual(night.world.host.boots, 1)
        self.assertEqual(night.world.machines[NAS].units, {}, 'nothing is left behind')

    def test_the_jobs_also_run_when_the_host_is_on_already(self):
        night = Night(self, awake=True, idle_s=5 * HOUR)
        night.run_until(lambda: night.events('window-closed'))
        self.assertEqual(night.window().result, 'ok')
        self.assertEqual(night.world.entries('host.on'), [])

    def test_nothing_keeps_the_host_on_once_the_window_is_over(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=60.0))
        night.run_until_closed()
        with night.store.read() as tx:
            self.assertEqual(holds.live_demands(tx), ())
        self.assertEqual(night.process.part.current(), [])

    def test_every_day_has_its_own_window(self):
        night = Night(self, ONE['photos'], idle_s=MINUTE)
        night.finish()
        night.run_to(OPENS + DAY + MINUTE)
        night.finish()
        self.assertEqual([(window.local_date, window.result) for window in night.process.part.history()],
                         [('2026-03-03', 'ok'), ('2026-03-02', 'ok')])
        self.assertEqual(night.starts('save-photos'), 2)

    def test_the_time_of_the_next_window(self):
        night = Night(self)
        night.run(MINUTE)
        self.assertEqual(night.process.part.next_opening(START), OPENS)
        self.assertEqual(night.process.part.next_opening(OPENS), OPENS + DAY)
        self.assertIsNone(BackupWindow(config('').backup, night.store, night.simulation.clock,
                                       night.process.pve, night.simulation.runner).next_opening(START))


class Opening(unittest.TestCase):
    def test_a_job_that_is_disabled_is_left_out(self):
        night = Night(self, WINDOW + PHOTOS + 'enabled = false\n' + DATABASE)
        night.finish()
        self.assertEqual(night.outcomes(), {'database': ('ok', 'ok')})

    def test_a_window_is_made_up_for_once_after_an_outage(self):
        night = Night(self, ONE['photos'])
        night.run(10 * MINUTE)
        night.down(90 * MINUTE)
        self.assertEqual(night.finish().result, 'ok')
        night.down(MINUTE)
        night.run(2 * HOUR)
        self.assertEqual(night.starts('save-photos'), 1)

    def test_a_closed_scheduled_window_cannot_wake_again_on_the_same_date(self):
        night = Night(self, ONE['photos'])
        finished = night.finish()
        self.assertEqual(finished.result, 'ok')
        self.assertIs(night.world.host.state, HostState.OFF)
        boots = night.world.host.boots
        night.config = config(ONE['photos'].replace('07:30', '12:00'))
        night.down(MINUTE)
        night.run_to(START + 6 * HOUR)
        self.assertEqual([one.id for one in night.process.part.history()], [finished.id])
        self.assertEqual(night.world.host.boots, boots)
        self.assertEqual(night.starts('save-photos'), 1)

    def test_without_catch_up_it_still_opens_at_its_time(self):
        """A tick never comes at the very second. What is off is making up for an outage."""
        window = WINDOW + 'catch_up = "0s"\n' + PHOTOS
        self.assertEqual(Night(self, window).finish().result, 'ok')
        night = Night(self, window)
        night.run(10 * MINUTE)
        night.down(HOUR)
        night.run(5 * MINUTE)
        self.assertEqual(night.window().result, 'missed')

    def test_after_a_longer_outage_it_is_reported_once_and_not_opened(self):
        night = Night(self, ONE['photos'])
        night.run(10 * MINUTE)
        night.down(4 * HOUR)
        night.run(HOUR)
        self.assertEqual(len(night.events('window-missed')), 1)
        self.assertEqual(night.window().result, 'missed')
        self.assertEqual((night.world.host.boots, night.starts('save')), (0, 0))

    def test_without_a_past_todays_jobs_are_not_started(self):
        """The database may have been lost while they were running."""
        night = Night(self, ONE['photos'], start=OPENS + 20 * MINUTE)
        night.run(HOUR)
        self.assertEqual((len(night.events('window-missed')), night.world.host.boots), (1, 0))
        self.assertEqual(night.process.part.history(), [])
        night.run_to(OPENS + DAY + MINUTE)
        self.assertEqual(night.finish().result, 'ok')

    def test_a_window_that_did_not_open_may_be_moved_to_later_on_the_same_day(self):
        """Somebody tries out a new window whose time has passed, so he sets it to the next few minutes."""
        def moved(at):
            night.config = config(ONE['photos'].replace('07:30', at))
            night.down(MINUTE)

        def days():
            return [(window.local_date, window.result) for window in night.process.part.history()]
        for first_look, note in ((OPENS + 20 * MINUTE, []), (START, [('2026-03-02', 'missed')])):
            with self.subTest(note):
                night = Night(self, ONE['photos'], start=first_look)
                night.run(10 * MINUTE)
                if note:
                    night.down(4 * HOUR)
                    night.run(10 * MINUTE)
                self.assertEqual((days(), night.starts('save-photos')), (note, 0))
                moved('12:00')
                night.run_until(lambda: days() == [('2026-03-02', 'ok')])
                moved('16:00')
                night.run(9 * HOUR)
                self.assertEqual((days(), night.starts('save-photos')), ([('2026-03-02', 'ok')], 1),
                                 'there is one a day')
                self.assertEqual(len(night.events('window-missed')), 1, 'no other day was missed')

    def test_a_new_installation_reports_nothing(self):
        night = Night(self, ONE['photos'])
        night.run(20 * MINUTE)
        self.assertEqual([event.cause for event in night.events()], ['store-created'])

    def test_it_waits_for_a_clock_that_can_be_trusted(self):
        night = Night(self, ONE['photos'])
        night.run(MINUTE)
        night.simulation.clock.in_sync = False
        night.run(HOUR)
        self.assertEqual(night.process.part.history(), [])
        night.simulation.clock.in_sync = True
        self.assertEqual(night.finish().result, 'ok')

    def test_nothing_begins_that_could_not_be_remembered(self):
        night = Night(self, ONE['photos'], awake=True)
        night.run_until(lambda: night.process.part.history() != [])
        with mock.patch.object(Store, '_open_disk', side_effect=OSError('no space')):
            night.store._leave_disk(sqlite3.OperationalError('disk full'))
            night.run(10 * MINUTE)
            self.assertFalse(night.store.durable)
            self.assertEqual(night.starts('save'), 0)
            with self.assertRaises(Refused):
                night.process.part.run_now('nightly')
        self.assertEqual(night.finish().result, 'ok')
        self.assertEqual(night.starts('save-photos'), 1)

    def test_nothing_is_started_if_the_disk_fails_just_before_the_start(self):
        """Then only the memory knows of the start, and after a restart it would be made again."""
        night = Night(self, ONE['guests'])
        night.run(MINUTE)
        look_around = backup.GuestBackups.prepare

        def disk_fails(worker, one):
            found = look_around(worker, one)
            night.store._leave_disk(sqlite3.OperationalError('disk full'))
            return found
        with mock.patch.object(Store, '_open_disk', side_effect=OSError('no space')), \
                mock.patch.object(backup.GuestBackups, 'prepare', disk_fails):
            night.run_until(lambda: not night.store.durable)
            night.run(MINUTE)
            self.assertEqual(night.starts('vzdump'), 0)
            self.assertIs(night.attempt('guests').state, State.WAITING)
        night.down(20 * MINUTE)
        self.assertEqual(night.finish().result, 'ok', night.describe())
        self.assertEqual(night.starts('vzdump'), 1)

    def test_a_result_that_cannot_be_saved_is_read_again_later(self):
        """Until the disk works again the file says that the run is under way, and its result stays where
        it ran. So a restart in between loses nothing and makes nothing up."""
        night = Night(self, ONE['photos'], prepare=photos(duration_s=10 * MINUTE))
        night.run_until_is('photos', State.RUNNING)
        nas = night.world.machines[NAS]
        with mock.patch.object(Store, '_open_disk', side_effect=OSError('no space')):
            night.store._leave_disk(sqlite3.OperationalError('disk full'))
            night.run(20 * MINUTE)
            self.assertIs(night.attempt('photos').state, State.OK, 'the memory knows it')
            with closing(sqlite3.connect(night.path)) as db:
                self.assertEqual(db.execute('SELECT state, ended_at FROM attempts').fetchall(),
                                 [('running', None)])
            self.assertEqual(len(nas.units), 1, 'the result is still there')
        night.down(MINUTE)
        self.assertEqual(night.finish().result, 'ok', night.describe())
        self.assertEqual((night.starts('save-photos'), nas.units), (1, {}))

    def test_a_job_whose_time_to_start_passed_during_an_outage_is_not_started(self):
        night = Night(self, WINDOW + VAULT, awake=True, prepare=lambda world: setattr(
            world.machines['vault'], 'reachable', False))
        night.run_to(OPENS + 5 * MINUTE)
        self.assertIs(night.attempt('vault').state, State.WAITING)
        night.world.machines['vault'].reachable = True
        night.down(2.5 * HOUR)
        night.run_until_closed()
        self.assertEqual(night.outcomes()['vault'], ('failed', 'not_started'))
        self.assertEqual(night.starts('save-vault'), 0)

    def test_without_a_disk_no_window_opens(self):
        night = Night(self, ONE['photos'])
        night.run(MINUTE)
        with mock.patch.object(Store, '_open_disk', side_effect=OSError('no space')):
            night.store._leave_disk(sqlite3.OperationalError('disk full'))
            night.run_to(OPENS + 20 * MINUTE)
            self.assertEqual((night.process.part.history(), night.world.host.boots), ([], 0))
        self.assertEqual(night.finish().result, 'ok')

    def test_the_next_day_window_opens_after_an_abandoned_run(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=20 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        previous = night.window()
        night.world.machines[NAS].reachable = False
        with night.store.tx() as tx:
            tx.execute('UPDATE windows SET lease_until = ? WHERE id = ?', tx.now - 1, previous.id)
        night.run_until_closed()
        self.assertEqual(night.window().result, 'abandoned')
        night.world.machines[NAS].reachable = True
        night.run(DAY + MINUTE, lambda: night.window().id != previous.id)
        following = night.window()
        self.assertNotEqual(following.id, previous.id)
        self.assertNotEqual(following.local_date, previous.local_date)
        self.assertEqual([event.cause for event in night.events('window-opened', 'window-abandoned')],
                         ['window-opened', 'window-abandoned', 'window-opened'])

    def test_the_window_of_the_next_day_starts_nothing_beside_an_unfinished_run(self):
        """Both windows are open. The second waits for the run of the first, and then has its turn."""
        night = Night(self, ONE['photos'].replace('30m', '30h'), pace_s=300.0,
                      prepare=photos(duration_s=25 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        first = night.window()
        self.assertEqual(first.result, '')
        night.run_until(lambda: night.window().id != first.id, 25 * HOUR)
        night.run(30 * MINUTE)
        self.assertEqual([one.result for one in night.process.part.history()], ['', ''])
        self.assertIs(night.attempt('photos').state, State.WAITING)
        self.assertIn('earlier run', night.attempt('photos').note)
        self.assertEqual(night.starts('save-photos'), 1)
        night.run_until_is('photos', State.RUNNING)
        self.assertEqual(night.process.part.history()[1].result, 'ok')
        self.assertEqual(night.starts('save-photos'), 2)

    def test_a_host_that_cannot_be_woken_ends_the_window_at_the_start_deadline(self):
        night = Night(self, prepare=lambda world: setattr(world.host, 'hangs_in_post', True))
        night.run_until(lambda: night.process.part.history() != [])
        night.run_until(lambda: night.events('window-failed'), 3 * HOUR)
        self.assertAlmostEqual(night.world.now, OPENS + 2.5 * HOUR, delta=5 * MINUTE)
        self.assertEqual(set(night.outcomes().values()), {('failed', 'not_started')})
        self.assertIn('host was not ready', night.attempt('photos').note)

    def test_a_window_that_ends_leaves_the_wake_to_the_other_one_of_its_name(self):
        """One by hand gives up while the one of the schedule still waits for the same host."""
        night = Night(self, WINDOW + 'start_deadline = "10m"\n' + PHOTOS,
                      prepare=lambda world: setattr(world.host, 'post_s', 14 * MINUTE))
        night.run(22 * MINUTE)
        night.process.part.run_now('nightly')
        night.run_until(lambda: night.events('window-failed'))
        self.assertEqual(night.window().result, '')
        with night.store.read() as tx:
            self.assertEqual([demand.source for demand in holds.live_demands(tx)], ['backup:nightly'])
        self.assertEqual(night.finish().result, 'ok', night.describe())

    def test_a_slow_wake_costs_nothing(self):
        """Longer than the lease: while the host is being woken, nothing can move."""
        night = Night(self, ONE['photos'], prepare=lambda world: setattr(world.host, 'post_s', 80 * MINUTE))
        self.assertEqual(night.finish().result, 'ok')

    def test_a_host_that_goes_off_in_the_window_is_woken_once_more_but_not_for_ever(self):
        def cut():
            night.world.cut_mains()
            night.world.restore_mains()
        night = Night(self, prepare=lambda world: setattr(world.host, 'after_mains', 'off'))
        night.run_until_is('guests', State.RUNNING)
        cut()
        night.run_until_is('photos', State.RUNNING)
        self.assertEqual(night.attempt('guests').outcome, 'cut_off')
        cut()
        night.run_until_closed()
        self.assertEqual(night.world.host.boots, 2)
        self.assertEqual(night.window().result, 'abandoned')
        self.assertEqual(night.outcomes()['database'], ('failed', 'not_started'))


class NeverTwice(unittest.TestCase):
    def test_a_lost_answer_to_the_start_is_looked_up(self):
        for job, window in ONE.items():
            with self.subTest(job):
                night = Night(self, window, prepare=lambda world, job=job: world.faults.add(
                    START_OF[job], 'lose_reply'))
                self.assertEqual(night.finish().result, 'ok', night.describe())
                self.assertEqual(night.starts(RUN_OF[job]), 1)

    def test_a_start_that_never_arrived_is_not_repeated(self):
        broken = Unavailable('The connection broke.')
        for job, window in ONE.items():
            with self.subTest(job), mock.patch.object(backup.RemoteHost, '_start', side_effect=broken):
                night = Night(self, window, prepare=lambda world, job=job: world.faults.add(
                    START_OF[job], 'drop'))
                window = night.finish()
                self.assertEqual(night.outcomes()[job], ('failed', 'never_started'))
                self.assertEqual((window.result, night.starts(RUN_OF[job])), ('failed', 0))

    def test_absence_is_believed_only_after_a_minute(self):
        night = Night(self, ONE['guests'], prepare=lambda world: world.faults.add(START_OF['guests'], 'drop'))
        night.run_until_is('guests', State.STARTING)
        intent = night.attempt('guests').intent_at
        night.run_until_is('guests', State.FAILED)
        self.assertGreater(night.attempt('guests').ended_at - intent, 60)

    def test_absence_has_to_last_a_minute_without_a_break(self):
        """A silence in between says nothing about the run, so the minute begins anew. A clock that is
        set back does not shorten it either."""
        for back_s in (0.0, 30.0):
            with self.subTest(back_s=back_s), mock.patch.object(
                    backup.RemoteHost, '_start', side_effect=Unavailable('The connection broke.')):
                night = Night(self, ONE['photos'])
                night.run_until(lambda night=night: night.process.part.history()
                                and night.attempt('photos').seen == 'absent')
                night.run(40)
                nas = night.world.machines[NAS]
                nas.reachable = False
                night.run_until(lambda night=night: night.attempt('photos').seen == 'silent', MINUTE)
                nas.reachable = True
                night.run_until(lambda night=night: night.attempt('photos').seen == 'absent', 2 * MINUTE)
                again = night.world.now
                night.run(10)
                night.simulation.clock.jump(-back_s)
                night.run(40)
                self.assertIs(night.attempt('photos').state, State.STARTING)
                night.run_until_is('photos', State.FAILED)
                self.assertGreaterEqual(night.world.now - again, 55)

    def test_a_request_that_certainly_never_left_is_made_again(self):
        for job, window in ONE.items():
            with self.subTest(job):
                night = Night(self, window, prepare=lambda world, job=job: world.faults.add(
                    START_OF[job], 'refuse', times=2))
                self.assertEqual(night.finish().result, 'ok', night.describe())

    def test_an_earlier_task_for_the_same_guest_is_not_taken_for_the_lost_one(self):
        """One that ended a moment ago; and after a restart of the host one of its last boot, which
        began at an uptime that suits the lost request as well."""
        for later_s, host_restarts in ((0.0, False), (HOUR, True)):
            with self.subTest(later_s=later_s, host_restarts=host_restarts):
                night = Night(self, ONE['guests'], idle_s=DAY, prepare=lambda world: setattr(
                    world.guests[4001], 'backup_s', 5.0))
                night.repeats_allowed = True
                night.run_until_closed()
                night.run(later_s)
                night.process.part.run_now('nightly')
                night.world.faults.add(START_OF['guests'], 'drop')
                night.run_until_is('guests', State.STARTING)
                if host_restarts:
                    night.world.cut_mains()
                    night.world.restore_mains()
                night.run_until_closed()
                self.assertEqual(night.outcomes()['guests'], ('failed', 'never_started'))

    def test_a_job_whose_earlier_run_still_works_is_left_out_and_the_others_are_not(self):
        window = WINDOW + PHOTOS + DATABASE
        night = Night(self, window, pace_s=600.0, prepare=photos(duration_s=28 * HOUR, ignores_term=True))
        night.run_until(lambda: night.events('window-partial'))
        self.assertEqual(night.outcomes(), {'photos': ('lost', ''), 'database': ('ok', 'ok')})
        night.run_to(OPENS + DAY + MINUTE)
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'photos': ('failed', 'not_started'), 'database': ('ok', 'ok')})
        self.assertIn('earlier run', night.attempt('photos').note)
        self.assertEqual(night.starts('save-photos'), 1)
        night.finish(DAY)

    def test_a_service_that_its_own_timer_started_is_waited_for_and_not_claimed(self):
        def with_timer(world):
            nas = world.machines[NAS]
            nas.services['save-database.service'] = Service(Program(duration_s=300.0), timer=True)

            def fires():
                if nas.is_up():
                    nas.start_service('save-database.service')
                else:
                    world.after(1.0, fires)
            fires()
        night = Night(self, ONE['database'], prepare=with_timer)
        self.assertEqual(night.finish().result, 'ok', night.describe())
        by_timer, wrapper, ours = [run for run in night.world.runs.values()]
        self.assertEqual([by_timer.actor, ours.actor], [Actor.OUTSIDER, Actor.CONTROLLER])
        self.assertGreaterEqual(wrapper.started, by_timer.ended)

    def test_a_later_run_of_the_service_by_a_person_is_neither_ours_nor_stopped(self):
        """The service failed while its machine could not be asked, and somebody started it again."""
        def fails(world):
            world.machines[NAS].services['save-database.service'] = Service(Program(300.0, exit_code=1))
        night = Night(self, ONE['database'], prepare=fails)
        night.run_until_is('database', State.RUNNING)
        nas = night.world.machines[NAS]
        with night.store.tx() as tx:
            holds.acquire(tx, 'ann', 'repairs the backup', 2 * HOUR)
        nas.reachable = False
        night.run(20 * MINUTE)
        nas.services['save-database.service'] = Service(Program(20 * MINUTE))
        theirs = nas.start_service('save-database.service').run
        night.run(8 * MINUTE)
        nas.reachable = True
        night.run_until_closed()
        self.assertEqual(night.attempt('database').state, State.FAILED)
        night.run(40 * MINUTE)
        self.assertTrue(theirs.ok, 'it worked on beyond the limit of our job')

    def test_a_later_run_of_the_service_does_not_keep_ours_from_ending(self):
        night = Night(self, ONE['database'])
        night.run_until_is('database', State.RUNNING)
        nas = night.world.machines[NAS]
        ours = nas.units['save-database.service']
        length_s = ours.program.duration_s

        def again():
            nas.services['save-database.service'] = Service(Program(2 * HOUR))
            nas.start_service('save-database.service')
        night.world.after(ours.started + length_s + 1 - night.world.now, again)
        night.run(length_s + 5 * MINUTE)
        self.assertEqual((night.outcomes()['database'], night.window().result), (('ok', 'ok'), 'ok'))
        self.assertTrue(nas.units['save-database.service'].run.active)

    def test_another_backup_on_the_host_is_waited_for(self):
        night = Night(self, ONE['guests'], awake=True, prepare=lambda world: world.after(
            29 * MINUTE, lambda: world.start_backup((4101,), 'backup1', Caller())))
        self.assertEqual(night.finish().result, 'ok')
        foreign, ours = [run for run in night.world.runs.values() if run.key.startswith('UPID')]
        self.assertGreaterEqual(ours.started, foreign.ended)


    def test_no_backup_begins_while_proxmox_cannot_say_what_it_does(self):
        whole = PveClient.view
        with mock.patch.object(PveClient, 'view', lambda pve: replace(whole(pve), tasks=None)):
            night = Night(self, ONE['guests'], awake=True)
            night.run_to(OPENS + 10 * MINUTE)
            self.assertEqual(night.starts('vzdump'), 0)
            self.assertIn('could not say', night.attempt('guests').note)
        self.assertEqual(night.finish().result, 'ok')

class OnlyOnEvidence(unittest.TestCase):
    def failure(self, window, prepare, *, starts=1):
        night = Night(self, window, prepare=prepare)
        self.assertEqual(night.finish().result, 'failed', night.describe())
        attempt = night.window().attempts[0]
        self.assertEqual(attempt.proof, '')
        self.assertEqual(len(night.events('window-failed')), 1)
        return attempt.outcome

    def test_a_command_that_failed(self):
        self.assertEqual(self.failure(ONE['photos'], photos(exit_code=3)), 'exit_code')

    def test_a_service_that_failed_or_was_skipped(self):
        def broken(**changes):
            def prepare(world):
                service = world.machines[NAS].services['save-database.service']
                for name, value in changes.items():
                    setattr(service, name, value)
            return prepare
        self.assertEqual(self.failure(ONE['database'], broken(program=Program(exit_code=1))), 'exit_code')
        self.assertEqual(self.failure(ONE['database'], broken(condition=False)), 'condition_not_met')

    def test_a_backup_of_a_guest_that_failed_or_left_nothing(self):
        for fault, outcome in (('error', 'task_failed'), ('no_volume', 'no_volume')):
            with self.subTest(fault):
                self.assertEqual(outcome, self.failure(ONE['guests'], lambda world, fault=fault: setattr(
                    world.guests[4001], 'backup_fault', fault)))

    def test_warnings_are_a_success_with_a_note(self):
        night = Night(self, ONE['guests'], prepare=lambda world: setattr(
            world.guests[4001], 'backup_fault', 'warning'))
        self.assertEqual(night.finish().result, 'ok')
        self.assertIn('warnings', night.attempt('guests').note)

    def test_an_empty_file_is_no_proof(self):
        listed = PveClient.volumes
        with mock.patch.object(PveClient, 'volumes', lambda *asked: tuple(
                replace(volume, size=0) for volume in listed(*asked))):
            self.assertEqual(self.failure(ONE['guests'], lambda world: None), 'no_volume')

    def test_yesterdays_backup_is_no_proof(self):
        night = Night(self, ONE['guests'], idle_s=MINUTE)
        night.finish()
        night.run_to(OPENS + DAY - 5 * MINUTE)
        night.world.guests[4001].backup_fault = 'no_volume'
        night.run_to(OPENS + DAY + MINUTE)
        night.finish()
        self.assertEqual(night.outcomes()['guests'], ('failed', 'no_volume'))

    def test_a_storage_that_cannot_be_asked_for_a_moment(self):
        night = Night(self, ONE['guests'])
        night.run_until_is('guests', State.RUNNING)
        slow = night.world.faults.add('pve GET */storage/*', 'status', times=None)
        night.run(8 * MINUTE)
        self.assertEqual(night.attempt('guests').seen, 'unproven')
        night.world.faults.remove(slow)
        self.assertEqual(night.finish().result, 'ok')

    def test_a_dump_that_has_ended_is_not_judged_by_its_limit_while_the_storage_is_slow(self):
        """It ends shortly before its limit; or it ended long ago, while hostnap was not running."""
        for takes_s, down_s in ((28 * MINUTE, 0.0), (10 * MINUTE, 50 * MINUTE), (10 * MINUTE, 2 * HOUR)):
            with self.subTest(takes_s=takes_s, down_s=down_s):
                night = Night(self, ONE['guests'], prepare=lambda world, takes_s=takes_s: setattr(
                    world.guests[4001], 'backup_s', takes_s))
                night.run_until_is('guests', State.RUNNING)
                slow = night.world.faults.add('pve GET */storage/*', 'status', times=None)
                if down_s:
                    night.down(down_s)
                night.run_until(lambda night=night: night.attempt('guests').seen == 'unproven')
                night.run(8 * MINUTE)
                night.world.faults.remove(slow)
                self.assertEqual(night.finish().result, 'ok', night.describe())
                self.assertEqual(night.events('job-stopping', 'job-lost'), [])

    def test_a_storage_that_is_not_there_yet_after_the_wake_is_waited_for(self):
        night = Night(self, ONE['guests'], prepare=lambda world: setattr(
            world.storages['backup1'], 'available', False))
        night.run_to(OPENS + 15 * MINUTE)
        self.assertIs(night.attempt('guests').state, State.WAITING)
        self.assertIn('backup1', night.attempt('guests').note)
        night.world.storages['backup1'].available = True
        self.assertEqual(night.finish().result, 'ok')

    def test_a_restart_of_the_target_ends_its_job_as_failed(self):
        for job in ('photos', 'database'):
            with self.subTest(job):
                night = Night(self, ONE[job] + 'retries = 1\n')
                night.run_until_is(job, State.RUNNING)
                original = night.attempt(job)
                guest = night.world.machines[NAS]
                self.assertEqual(guest.boot_id.replace('-', ''), original.run['boot_id'])
                guest.reboot()
                self.assertNotEqual(guest.boot_id.replace('-', ''), original.run['boot_id'])
                self.assertNotIn(original.run['unit'], guest.units)
                self.assertTrue(night.world.guests[4101].running, 'the guest rebooted inside Proxmox')
                window = night.finish()
                self.assertEqual(night.outcomes()[job], ('failed', 'target_rebooted'))
                self.assertEqual([one.id for one in window.attempts], [original.id])

    def test_a_restart_of_the_target_while_the_answer_to_the_start_is_lost(self):
        night = Night(self, ONE['photos'], prepare=lambda world: world.faults.add(START_OF['photos'],
                                                                                  'lose_reply'))
        night.run_until(lambda: night.starts('save-photos') == 1)
        night.world.machines[NAS].reboot()
        night.finish()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'target_rebooted'))

    def test_a_guest_that_stops_under_its_job(self):
        night = Night(self, ONE['photos'], awake=True)
        night.run_until_is('photos', State.RUNNING)
        night.world.shutdown_guest(night.world.guests[4101], Caller(), 180)
        begun = night.world.now
        night.run_until_closed()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'target_stopped'))
        self.assertLess(night.world.now - begun, 3 * MINUTE)

    def test_a_run_that_somebody_removed_has_no_known_outcome(self):
        night = Night(self, ONE['photos'])
        night.run_until_is('photos', State.RUNNING)
        nas = night.world.machines[NAS]
        nas._terminate(next(iter(nas.units.values())), timed_out=False)
        night.finish()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'outcome_unknown'))

    def test_a_service_that_somebody_stopped_is_no_backup(self):
        """systemd itself calls that a success if the service is not a oneshot."""
        night = Night(self, ONE['database'], prepare=lambda world: setattr(
            world.machines[NAS].services['save-database.service'], 'kind', 'exec'))
        night.run_until_is('database', State.RUNNING)
        nas = night.world.machines[NAS]
        nas._terminate(nas.units['save-database.service'], timed_out=False)
        night.finish()
        self.assertEqual(night.outcomes()['database'], ('failed', 'killed'))
        self.assertIn('save-database.service was stopped before it was done', night.attempt('database').note)

    def test_a_job_runs_for_as_long_as_a_child_of_it_works(self):
        for job in ('photos', 'database'):
            with self.subTest(job):
                night = Night(self, ONE[job])
                nas = night.world.machines[NAS]
                program = Program(duration_s=60.0, child_s=900.0)
                nas.programs[SAVE_PHOTOS] = program
                nas.services['save-database.service'].program = program
                window = night.finish()
                self.assertEqual(window.result, 'ok', night.describe())
                self.assertGreater(window.attempts[0].ended_at - window.attempts[0].started_at, 900)


class Verifying(unittest.TestCase):
    def night(self, *, retries=0, **program):
        def prepare(world):
            world.machines[NAS].programs['/usr/local/bin/verify-photos'] = Program(**program)
        return Night(self, ONE['photos'] + VERIFY + f'retries = {retries}\n', prepare=prepare)

    def test_a_good_check_makes_it_verified(self):
        night = self.night(duration_s=120.0)
        self.assertEqual(night.finish().result, 'ok')
        self.assertEqual(night.attempt('photos').proof, 'verified')
        self.assertEqual(night.world.machines[NAS].units, {})

    def test_a_bad_check_makes_it_failed(self):
        night = self.night(exit_code=1)
        self.assertEqual(night.finish().result, 'failed')
        self.assertEqual(night.outcomes()['photos'], ('failed', 'verify_failed'))

    def test_a_failed_verification_is_never_retried(self):
        night = self.night(retries=1, exit_code=1)
        night.repeats_allowed = True
        window = night.finish()
        self.assertEqual([(one.state, one.outcome) for one in window.attempts],
                         [(State.FAILED, 'verify_failed')])
        self.assertEqual(night.starts('save-photos'), 1)

    def test_database_success_requires_the_configured_backend_check(self):
        backend = 'database-backend.service'
        check = f'test "$(/bin/systemctl show --property=ActiveState --value {backend})" = inactive'
        verify = f'verify = {json.dumps(["/bin/sh", "-c", check])}\n'
        for job in ('photos', 'database'):
            for still_running in (True, False):
                with self.subTest(job=job, still_running=still_running):
                    def prepare(world):
                        guest = world.machines[NAS]
                        guest.services[backend] = Service(Program(duration_s=20 * MINUTE), kind='simple')

                    night = Night(self, ONE[job] + verify, prepare=prepare)
                    night.run_until_is(job, State.RUNNING)
                    guest = night.world.machines[NAS]
                    if still_running:
                        guest.start_service(backend)
                    night.run_until(lambda night=night: night.starts('/bin/sh') == 1)
                    self.assertIs(night.attempt(job).state, State.RUNNING)
                    night.run_until_closed()
                    self.assertEqual(night.outcomes()[job],
                                     ('failed', 'verify_failed') if still_running else ('ok', 'ok'))
                    self.assertEqual(night.attempt(job).proof, '' if still_running else 'verified')

    def test_a_check_is_bounded_too(self):
        night = self.night(duration_s=5 * HOUR)
        night.finish()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'verify_failed'))
        self.assertLess(night.world.now, OPENS + HOUR + 20 * MINUTE)

    def test_a_lost_answer_does_not_matter(self):
        night = self.night(duration_s=120.0)
        night.run_until_is('photos', State.RUNNING)
        night.world.faults.add('ssh nas *systemd-run*', 'lose_reply')
        self.assertEqual(night.finish().result, 'ok')
        self.assertEqual(night.starts('verify-photos'), 1)

    def test_a_check_is_not_started_twice_when_the_target_restarts(self):
        night = self.night(duration_s=600.0)
        night.run_until_is('photos', State.RUNNING)
        night.world.faults.add('ssh nas *systemd-run*', 'lose_reply')
        night.run_until(lambda: night.starts('verify-photos') == 1)
        night.world.machines[NAS].reboot()
        self.assertEqual(night.finish().result, 'failed')
        self.assertEqual(night.outcomes()['photos'], ('failed', 'not_verified'))
        self.assertEqual(night.starts('verify-photos'), 1)

    def test_a_check_that_could_never_be_started_does_not_keep_the_host_on(self):
        night = self.night()
        night.run_until_is('photos', State.RUNNING)
        night.world.faults.add('ssh nas *systemd-run*', 'refuse', times=None)
        night.run_until_closed()
        self.assertEqual(night.window().result, 'failed')
        night.run(3 * MINUTE)
        self.assertEqual(night.outcomes()['photos'], ('lost', 'not_verified'))
        self.assertEqual(night.process.part.current(), [])

    def test_without_a_check_the_exit_status_is_all_there_is(self):
        night = Night(self, ONE['photos'])
        night.finish()
        self.assertEqual(night.attempt('photos').proof, 'exit-code-only')


class NeverCutOff(unittest.TestCase):
    """The simulator raises by itself when a shutdown ends a run; see ``Night.watch``."""

    def test_a_job_that_ignores_its_stop_is_lost_and_keeps_the_host_on_until_it_ends(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_closed()
        self.assertEqual((night.window().result, night.outcomes()['photos']), ('failed', ('lost', '')))
        self.assertEqual(len(night.events('job-lost')), 1)
        self.assertEqual([(one.kind, one.key.partition(':')[0]) for one in night.process.found],
                         [(Kind.JOB, 'backup')])
        night.finish()
        self.assertGreater(night.world.now, OPENS + 3 * HOUR)
        self.assertEqual(len(night.events('job-settled')), 1)
        self.assertEqual(night.window().result, 'failed', 'what came late does not change the result')

    def test_a_lost_job_that_ended_well_after_all_is_noted_but_not_counted(self):
        night = Night(self, ONE['photos'])
        night.run_until_is('photos', State.RUNNING)
        nas = night.world.machines[NAS]
        nas.reachable = False
        night.run(50 * MINUTE)
        self.assertEqual((night.window().result, night.outcomes()['photos']), ('failed', ('lost', '')))
        nas.reachable = True
        night.finish()
        self.assertEqual(night.outcomes()['photos'], ('lost', 'ok'))
        self.assertEqual(night.window().result, 'failed')

    def test_an_overdue_window_waits_for_an_interrupted_drain_to_recover(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=20 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        night.run(6 * MINUTE)
        process, window = night.process, night.window()
        night.world.machines[NAS].reachable = False
        with night.store.tx() as tx:
            tx.execute('UPDATE windows SET lease_until = ? WHERE id = ?', tx.now - 1, window.id)
        view = process.pve.view()
        clock = process.clock
        look = Look(view, Phase.RESTORING, clock.now(), clock.monotonic(), Mode.ARMED)
        process.part.blockers(look)
        self.assertNotEqual(night.window().state, backup.WindowState.CLOSED)
        self.assertEqual(night.events('window-abandoned'), [])
        night.run_until_closed()
        self.assertEqual(night.window().result, 'abandoned')

    def test_a_live_window_releases_its_hold_at_the_limit_but_active_work_still_blocks(self):
        def prepare(world):
            world.machines[NAS].programs.update({SAVE_PHOTOS: Program(74 * MINUTE),
                                                 '/usr/local/bin/verify-photos': Program(25 * MINUTE,
                                                                                         ignores_term=True)})

        plan = (WINDOW + 'start_deadline = "10m"\nhard_stop = "90m"\n'
                + PHOTOS.replace('30m', '75m') + VERIFY)
        night = Night(self, plan, prepare=prepare)
        night.run_until_is('photos', State.RUNNING)
        night.run(OPENS + 89 * MINUTE - night.world.now)
        self.assertIn('backup-window', {one.key.partition(':')[0] for one in night.process.found})
        self.assertEqual(night.world.entries('host.shutdown'), [])
        night.run_until_closed()
        self.assertEqual(night.window().result, 'abandoned')
        self.assertNotIn('backup-window', {one.key.partition(':')[0] for one in night.process.found})
        self.assertIn('backup', {one.key.partition(':')[0] for one in night.process.found})
        self.assertEqual(night.world.entries('host.shutdown'), [])
        night.finish()

    def test_the_hard_stop_ends_the_window_and_not_the_run(self):
        """The check of the backup is what can still run then: the jobs themselves have to fit. The
        window has asked it to stop by now, and a run that refuses stays on."""
        def prepare(world):
            world.machines[NAS].programs.update({SAVE_PHOTOS: Program(74 * MINUTE),
                                                 '/usr/local/bin/verify-photos': Program(25 * MINUTE,
                                                                                         ignores_term=True)})
        window = (WINDOW + 'start_deadline = "10m"\nhard_stop = "90m"\n' + PHOTOS.replace('30m', '75m')
                  + VERIFY)
        night = Night(self, window, prepare=prepare)
        night.run_until_closed()
        self.assertAlmostEqual(night.world.now, OPENS + 90 * MINUTE, delta=MINUTE + 5)
        self.assertEqual((night.window().result, night.outcomes()['photos'][0]), ('abandoned', 'lost'))
        night.finish()
        self.assertGreater(night.world.now, OPENS + 100 * MINUTE)

    def test_a_run_that_falls_silent_is_not_let_go_of_like_a_job_that_never_began(self):
        night = Night(self, WINDOW + PHOTOS.replace('30m', '5h'), prepare=photos(duration_s=4 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        night.world.machines[NAS].reachable = False
        for _ in range(5):
            night.run(10 * MINUTE)
            self.assertEqual((night.attempt('photos').state, night.window().result), (State.RUNNING, ''))
            self.assertEqual({one.key.partition(':')[0] for one in night.process.found},
                             {'backup-silent', 'backup-window'})
        night.run_until_closed()
        self.assertIs(night.attempt('photos').state, State.LOST)
        self.assertEqual(len(night.process.part.current()), 1, 'it stays watched')

    def test_a_silent_target_counts_as_a_fault_of_one_hour(self):
        night = Night(self, WINDOW + PHOTOS.replace('30m', '5h') + GUEST, prepare=photos(duration_s=4 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        night.world.machines[NAS].reachable = False
        night.run(5 * MINUTE)
        silent = [one for one in night.process.found if one.kind is Kind.FAULT]
        self.assertEqual(len(silent), 1)
        night.run(20 * MINUTE)
        self.assertEqual([one.key for one in night.process.found if one.kind is Kind.FAULT], [silent[0].key])
        gone = night.world.now
        night.run_until(lambda: night.world.host.state is HostState.OFF)
        self.assertLess(night.world.now - gone, 2 * HOUR)

    def test_every_silence_has_an_hour_of_its_own(self):
        """The target may have been working in between."""
        night = Night(self, WINDOW + PHOTOS.replace('30m', '5h'), prepare=photos(duration_s=4 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        keys = set()
        for _ in range(2):
            night.world.machines[NAS].reachable = False
            night.run(5 * MINUTE)
            keys |= {one.key for one in night.process.found if one.kind is Kind.FAULT}
            night.world.machines[NAS].reachable = True
            night.run(5 * MINUTE)
        self.assertEqual(len(keys), 2)

    def test_a_target_that_answers_again_during_the_drain_stops_the_drain(self):
        night = Night(self, WINDOW + PHOTOS.replace('30m', '5h'),
                      prepare=photos(duration_s=4 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.RUNNING)
        nas = night.world.machines[NAS]
        nas.reachable = False
        night.run_until(lambda: night.process.phase is Phase.DRAINING)
        nas.reachable = True
        night.run(5 * MINUTE)
        self.assertIs(night.process.phase, Phase.AWAKE)
        night.finish()
        self.assertGreater(night.world.now, OPENS + 4 * HOUR)

    def test_a_reboot_of_the_controller_does_not_disturb_a_dump(self):
        night = Night(self, ONE['guests'])
        night.run_until_is('guests', State.RUNNING)
        night.down(2 * MINUTE)
        self.assertEqual(night.finish().result, 'ok')
        self.assertEqual(night.starts('vzdump'), 1)

    def test_results_of_a_long_outage_are_read_before_anything_is_given_up(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE)
        night.run_until_is('photos', State.RUNNING)
        night.down(2 * HOUR)
        night.world.faults.add('ssh nas *', 'refuse', times=3)
        window = night.finish()
        self.assertEqual(window.result, 'ok', night.describe())
        self.assertEqual(night.events('job-stopping', 'job-lost'), [])

    def test_a_clock_that_is_set_changes_nothing(self):
        for seconds in (HOUR, -HOUR, 20 * HOUR):
            with self.subTest(seconds=seconds):
                night = Night(self, WINDOW + PHOTOS + DATABASE)
                night.run_until_is('photos', State.RUNNING)
                night.simulation.clock.jump(seconds)
                self.assertEqual(night.finish().result, 'ok', night.describe())
                self.assertEqual((night.starts('save-photos'), night.starts('nas:save-database')), (1, 1))

    def test_a_controller_that_boots_with_an_early_clock_gives_nothing_up(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE)
        night.run_until_is('photos', State.RUNNING)
        night.down(2 * MINUTE)
        night.simulation.clock.in_sync = False
        night.simulation.clock.jump(-30 * DAY)
        night.run(5 * MINUTE)
        night.simulation.clock.jump(30 * DAY)
        night.simulation.clock.in_sync = True
        self.assertEqual(night.finish().result, 'ok', night.describe())


class NeverDispatchedRelease(unittest.TestCase):
    """A job whose target gives no answer is let go of after a while, so that it does not hold the
    window to its lease; a silence shorter than that costs the job nothing."""

    def test_a_job_that_could_never_start_does_not_hold_the_window_to_its_lease(self):
        night = Night(self, WINDOW + VAULT,
                      prepare=lambda world: setattr(world.machines['vault'], 'reachable', False))
        window = night.finish()
        self.assertEqual(night.outcomes(), {'vault': ('failed', 'not_started')})
        self.assertEqual(window.result, 'failed')
        self.assertIn('vault', night.attempt('vault').note)
        self.assertLess(night.world.now, OPENS + 30 * MINUTE)     # the lease is an hour
        self.assertIsNone(night.attempt('vault').started_at)
        self.assertEqual(night.attempt('vault').run, {})
        self.assertEqual(night.starts('save-vault'), 0)
        self.assertEqual(stops_asked(night, f'hostnap-{night.attempt("vault").id}.service'), 0)

    def test_a_brief_outage_at_the_start_does_not_cost_the_job(self):
        night = Night(self, WINDOW + VAULT,
                      prepare=lambda world: setattr(world.machines['vault'], 'reachable', False))
        night.run_to(OPENS + 7 * MINUTE)         # shorter than the release
        night.world.machines['vault'].reachable = True
        self.assertEqual(night.finish().result, 'ok', night.describe())
        self.assertEqual(night.outcomes(), {'vault': ('ok', 'ok')})


    def test_a_job_whose_turn_has_not_come_is_not_released_for_its_silent_target(self):
        """It waits for another job. By the time that one has ended, the target may answer again."""
        first = VAULT + 'slot = "vault"\n'
        late = first.replace('name = "vault"', 'name = "vault-late"') + 'needs = ["photos"]\n'

        def prepare(world):
            photos(duration_s=25 * MINUTE)(world)
            world.machines['vault'].reachable = False

        night = Night(self, WINDOW + first + PHOTOS + late, prepare=prepare)
        night.run_to(OPENS + 20 * MINUTE)
        self.assertEqual(night.outcomes()['vault'], ('failed', 'not_started'))
        self.assertEqual(str(night.attempt('vault-late').state), 'waiting', night.describe())
        night.world.machines['vault'].reachable = True
        night.finish()
        self.assertEqual(night.outcomes()['vault-late'], ('ok', 'ok'), night.describe())

    def test_a_silence_nobody_listened_to_does_not_count(self):
        """The vault gave no answer when its first job was due, and that job was let go. Nobody
        asked the vault after that, until a second job there had its turn. One unanswered try then
        is the beginning of a silence, and not the end of a long one."""
        first = VAULT + 'slot = "vault"\n'        # beside the photos, so that it is tried all the time
        late = first.replace('name = "vault"', 'name = "vault-late"') + 'needs = ["photos"]\n'

        def prepare(world):
            photos(duration_s=25 * MINUTE)(world)
            world.machines['vault'].reachable = False

        night = Night(self, WINDOW + first + PHOTOS + late, prepare=prepare)
        night.run_to(OPENS + 15 * MINUTE)
        self.assertEqual(night.outcomes()['vault'], ('failed', 'not_started'))
        night.world.machines['vault'].reachable = True      # and nobody asks it
        night.run_to(OPENS + 24 * MINUTE)
        night.world.machines['vault'].reachable = False     # when the second job is due
        night.run_to(OPENS + 31 * MINUTE)
        self.assertEqual(str(night.attempt('vault-late').state), 'waiting', night.describe())
        night.world.machines['vault'].reachable = True
        night.finish()
        self.assertEqual(night.outcomes()['vault-late'], ('ok', 'ok'), night.describe())


class AskAgainAfterGivingUp(unittest.TestCase):
    """A run the window has given up is asked to stop again and again while it is seen running, and
    not at all while its target is silent."""

    def test_a_run_that_ignored_its_stop_is_asked_again_while_it_is_seen_running(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.LOST)
        unit = f'hostnap-{night.attempt("photos").id}.service'
        before = stops_asked(night, unit)
        night.run(5 * MINUTE)
        self.assertGreaterEqual(stops_asked(night, unit) - before, 4)     # about once a minute
        night.finish()
        self.assertGreater(night.world.now, OPENS + 3 * HOUR)

    def test_a_given_up_run_on_a_silent_target_is_not_asked_forever(self):
        night = Night(self, ONE['photos'].replace('30m', '5h'), prepare=photos(duration_s=3 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        night.world.machines[NAS].reachable = False
        night.run_until_is('photos', State.LOST)
        unit = f'hostnap-{night.attempt("photos").id}.service'
        before = stops_asked(night, unit)
        night.run(5 * MINUTE)
        self.assertEqual(stops_asked(night, unit), before)
        night.finish()
        self.assertEqual(night.outcomes()['photos'], ('lost', 'target_stopped'))

    def test_a_late_boot_identity_keeps_the_original_attempt_and_retries_its_stop(self):
        def prepare(world):
            photos(duration_s=3 * HOUR, ignores_term=True)(world)
            world.faults.add(START_OF['photos'], 'lose_reply')

        night = Night(self, ONE['photos'].replace('30m', '10m'), prepare=prepare)
        night.run_until(lambda: night.starts('save-photos') == 1)
        original = night.attempt('photos')
        self.assertIs(original.state, State.STARTING)
        self.assertNotIn('boot_id', original.run)
        nas = night.world.machines[NAS]
        nas.reachable = False
        night.run_until_is('photos', State.LOST)
        self.assertEqual(night.attempt('photos').intent_at, original.intent_at)
        nas.reachable = True
        night.run(4 * MINUTE)
        current = night.attempt('photos')
        self.assertEqual((current.id, current.intent_at, current.run['unit']),
                         (original.id, original.intent_at, original.run['unit']))
        self.assertEqual(current.run['boot_id'], nas.boot_id.replace('-', ''))
        self.assertIs(current.state, State.LOST)
        self.assertIsNone(current.ended_at)
        self.assertGreaterEqual(stops_asked(night, original.run['unit']), 2)
        self.assertIs(night.world.host.state, HostState.ON)
        self.assertEqual(night.starts('save-photos'), 1)

    def test_a_reboot_keeps_the_stop_intent_for_a_run_whose_result_is_unavailable(self):
        night = Night(self, ONE['photos'].replace('30m', '10m'),
                      prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.STOPPING)
        original = night.attempt('photos')
        nas = night.world.machines[NAS]
        nas.reachable = False
        night.down(MINUTE)
        stop = backup.RemoteRuns.stop
        with mock.patch.object(backup.RemoteRuns, 'stop', autospec=True, side_effect=stop) as requested:
            night.run(2 * MINUTE)
        self.assertGreaterEqual(requested.call_count, 1)
        current = night.attempt('photos')
        self.assertEqual((current.id, current.run, current.intent_at, current.started_at),
                         (original.id, original.run, original.intent_at, original.started_at))
        self.assertIsNone(current.ended_at)
        before = stops_asked(night, original.run['unit'])
        nas.reachable = True
        night.run(3 * MINUTE)
        self.assertGreater(stops_asked(night, original.run['unit']), before)
        self.assertIs(night.world.host.state, HostState.ON)
        self.assertEqual(night.starts('save-photos'), 1)


class Retries(unittest.TestCase):
    """A job that ended badly for a reason that may pass runs again, if its owner allows it. The
    first failure stays on record, the retry gets a name of its own, and the tries are frozen into
    the plan when the window opens."""

    def test_a_busy_job_runs_again_after_the_wait(self):
        def busy_once(world):
            world.machines[NAS].services['save-database.service'] = Service(Program(6 * MINUTE))
            world.after(30 * MINUTE, lambda: world.machines[NAS].start_service('save-database.service'))
        night = Night(self, WINDOW + DATABASE + 'retries = 1\nretry_backoff = "5m"\n', prepare=busy_once)
        night.repeats_allowed = True
        with mock.patch.object(backup.RemoteHost, 'service_busy', return_value=False):
            self.assertEqual(night.finish().result, 'ok', night.describe())
        self.assertEqual([(str(one.state), one.outcome) for one in night.window().attempts],
                         [('failed', 'busy'), ('ok', 'ok')])

    def test_a_job_that_exits_badly_runs_again(self):
        night = Night(self, WINDOW + PHOTOS + 'retries = 1\n',
                      prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        night.repeats_allowed = True
        night.run_until(lambda: night.process.part.history()
                        and night.window().attempts[0].ended_at is not None)
        night.world.machines[NAS].programs[SAVE_PHOTOS] = Program(2 * MINUTE)     # the program is fixed
        self.assertEqual(night.finish().result, 'ok', night.describe())
        attempts = night.window().attempts
        self.assertEqual([(str(one.state), one.outcome) for one in attempts],
                         [('failed', 'exit_code'), ('ok', 'ok')])
        first, second = attempts
        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.run.get('unit'), second.run.get('unit'))
        self.assertEqual(night.starts('save-photos'), 2)

    def test_a_job_that_needs_one_that_runs_again_waits_for_it(self):
        window = WINDOW + PHOTOS + 'retries = 1\n' + DATABASE + 'needs = ["photos"]\n'
        night = Night(self, window, prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        night.repeats_allowed = True
        night.run_until(lambda: night.process.part.history()
                        and night.window().attempts[0].ended_at is not None)
        night.world.machines[NAS].programs[SAVE_PHOTOS] = Program(2 * MINUTE)     # the program is fixed
        self.assertEqual(night.finish().result, 'ok', night.describe())
        self.assertEqual([(one.job, str(one.state)) for one in night.window().attempts],
                         [('photos', 'failed'), ('database', 'ok'), ('photos', 'ok')])

    def test_a_job_whose_need_failed_every_try_is_skipped(self):
        window = WINDOW + PHOTOS + 'retries = 1\n' + DATABASE + 'needs = ["photos"]\n'
        night = Night(self, window, prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        night.repeats_allowed = True
        self.assertEqual(night.finish().result, 'failed', night.describe())
        self.assertEqual([(one.job, str(one.state), one.outcome) for one in night.window().attempts],
                         [('photos', 'failed', 'exit_code'), ('database', 'skipped', 'need_failed'),
                          ('photos', 'failed', 'exit_code')])

    def test_a_window_counts_a_backup_that_ran_twice_once(self):
        night = Night(self, WINDOW + PHOTOS + 'retries = 1\n',
                      prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        night.repeats_allowed = True
        night.run_until(lambda: night.process.part.history() and len(night.window().attempts) == 2)
        with night.process.store.read() as tx:
            texts = [blocker.reason for blocker in backup._window_blockers(tx)]
        self.assertEqual(texts, ['The backup window "nightly" is open: 1 of 1 backups are not finished yet.'])
        night.finish()

    def test_every_retry_waits_twice_as_long_as_the_last(self):
        night = Night(self, WINDOW + PHOTOS + 'retries = 2\nretry_backoff = "10m"\n',
                      prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        night.repeats_allowed = True
        self.assertEqual(night.finish().result, 'failed', night.describe())
        attempts = night.window().attempts
        self.assertEqual(len(attempts), 3)
        first, second, third = attempts
        wait_first = second.started_at - first.ended_at
        wait_second = third.started_at - second.ended_at
        self.assertGreaterEqual(wait_first, 10 * MINUTE)
        self.assertGreater(wait_second, 1.5 * wait_first)

    def test_a_retry_does_not_start_after_the_start_deadline(self):
        window = WINDOW + 'start_deadline = "10m"\n' + PHOTOS + 'retries = 1\nretry_backoff = "30m"\n'
        night = Night(self, window, prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        self.assertEqual(night.finish().result, 'failed', night.describe())
        self.assertEqual(len(night.window().attempts), 1)
        self.assertEqual(night.outcomes()['photos'], ('failed', 'exit_code'))
        self.assertEqual(night.starts('save-photos'), 1)

    def test_a_failure_that_would_only_repeat_itself_is_not_retried(self):
        def dump(fault):
            return lambda world: setattr(world.guests[4001], 'backup_fault', fault)

        def skipped(world):
            world.machines[NAS].services['save-database.service'].condition = False

        for job, outcome, prepare in (('guests', 'task_failed', dump('error')),
                                      ('guests', 'no_volume', dump('no_volume')),
                                      ('database', 'condition_not_met', skipped)):
            with self.subTest(outcome):
                night = Night(self, ONE[job] + 'retries = 3\nretry_backoff = "1m"\n', prepare=prepare)
                window = night.finish()
                self.assertEqual([(one.state, one.outcome) for one in window.attempts],
                                 [(State.FAILED, outcome)])

    def test_a_job_that_somebody_ended_is_not_retried(self):
        night = Night(self, ONE['database'] + 'retries = 3\nretry_backoff = "1m"\n')
        night.run_until_is('database', State.RUNNING)
        nas = night.world.machines[NAS]
        nas._terminate(nas.units['save-database.service'], timed_out=False)
        self.assertEqual([one.outcome for one in night.finish().attempts], ['killed'])

    def test_a_stopped_job_is_not_retried(self):
        """A stop, a timeout, a failed proof, a reboot or a cut-off is not a reason to run again."""
        night = Night(self, WINDOW + PHOTOS.replace('30m', '5m') + 'retries = 3\n',
                      prepare=photos(duration_s=float('inf')))
        self.assertEqual(night.finish().result, 'failed', night.describe())
        self.assertEqual(night.outcomes()['photos'], ('failed', 'time_limit'))
        self.assertEqual(len(night.window().attempts), 1)
        self.assertEqual(night.starts('save-photos'), 1)

    def test_the_number_of_tries_is_frozen_when_the_window_opens(self):
        night = Night(self, WINDOW + PHOTOS + 'retries = 1\n',
                      prepare=photos(duration_s=2 * MINUTE, exit_code=1))
        night.repeats_allowed = True
        night.run_until(lambda: night.process.part.history()
                        and night.window().attempts[0].ended_at is not None)
        night.down(2 * MINUTE)                    # the configuration changes while hostnap is down
        night.config = config(WINDOW + PHOTOS + 'retries = 2\n')
        night.run(10 * MINUTE)
        attempts = night.window().attempts
        self.assertEqual(len(attempts), 2)        # the frozen plan allows one retry, not two
        self.assertEqual([one.outcome for one in attempts], ['exit_code', 'exit_code'])


class IsolationAndBounds(unittest.TestCase):
    def test_a_guest_that_proxmox_may_still_start_is_not_dumped_yet(self):
        """Its autostart cannot start a guest that is being saved, and does not try again."""
        for name, grace_s, starts_in_s in (('it starts late', 180, 100), ('it does not start', 180, None)):
            with self.subTest(name):
                night = Night(self, ONE['guests'])
                media = night.world.guests[4001]
                media.onboot = False
                night.run_to(OPENS)
                night.run_until(lambda night=night: night.world.host_ready)
                booted = night.world.host.booted_at
                if starts_in_s is not None:
                    night.world.after(starts_in_s, lambda night=night, media=media: night.world.start_guest(
                        media, PROXMOX))
                night.run_until_closed()
                self.assertEqual(night.window().result, 'ok', night.describe())
                began = night.world.entries('run.start')[0].at
                self.assertEqual(media.running, starts_in_s is not None)
                if starts_in_s is not None:
                    self.assertGreater(began, media.started_at)
                    self.assertLess(began, booted + grace_s)
                else:
                    self.assertGreaterEqual(began, booted + grace_s)
                night.close()

    def test_a_job_over_its_limit_is_stopped(self):
        def hang(world):
            world.guests[4001].backup_fault = 'hang'
            world.machines[NAS].programs[SAVE_PHOTOS] = Program(duration_s=float('inf'))
            world.machines[NAS].services['save-database.service'].program = Program(duration_s=float('inf'))
        night = Night(self, prepare=hang)
        night.finish()
        self.assertEqual(set(night.outcomes().values()), {('failed', 'time_limit')}, night.describe())
        self.assertLess(night.world.now, OPENS + 100 * MINUTE + 15 * MINUTE)
        self.assertEqual(night.world.guests[4001].lock, '')

    def test_a_job_that_ends_badly_after_it_was_asked_to_stop_was_too_slow(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=32 * MINUTE, exit_code=1,
                                                          ignores_term=True))
        night.finish()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'time_limit'))

    def test_a_lost_request_to_stop_is_repeated(self):
        night = Night(self, ONE['guests'], prepare=lambda world: setattr(
            world.guests[4001], 'backup_fault', 'hang'))
        night.run_until_is('guests', State.RUNNING)
        night.world.faults.add('pve DELETE *', 'drop', times=2)
        night.finish()
        self.assertEqual(night.outcomes()['guests'], ('failed', 'time_limit'))

    def test_an_unavailable_result_still_reaches_its_execution_deadline(self):
        night = Night(self, ONE['photos'].replace('30m', '10m'),
                      prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.RUNNING)
        start = night.attempt('photos')
        night.run_to(start.started_at + 7 * MINUTE)
        night.world.machines[NAS].reachable = False
        stop = backup.RemoteRuns.stop
        with mock.patch.object(backup.RemoteRuns, 'stop', autospec=True, side_effect=stop) as requested:
            night.run_to(start.started_at + 10 * MINUTE + 90)
        self.assertGreaterEqual(requested.call_count, 1)
        current = night.attempt('photos')
        self.assertIs(current.state, State.STOPPING)
        self.assertEqual((current.id, current.run, current.started_at),
                         (start.id, start.run, start.started_at))
        self.assertAlmostEqual(current.intent_at, start.started_at + 10 * MINUTE, delta=90)
        self.assertIsNone(current.ended_at)
        self.assertIs(night.world.host.state, HostState.ON)

    def test_a_prepare_failure_cannot_delay_a_due_stop(self):
        other = WINDOW.replace('nightly', 'other').replace('07:30', '20:00') + VAULT + 'slot = "vault"\n'
        night = Night(self, ONE['photos'].replace('30m', '10m') + other,
                      prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.RUNNING)
        start = night.attempt('photos')
        night.world.advance(start.started_at + 10 * MINUTE - night.world.now)
        night.process.part.run_now('other')
        actions = []
        stop = backup.RemoteRuns.stop

        def stop_first(worker, attempt):
            actions.append(('stop', attempt.job))
            stop(worker, attempt)

        def prepare_other(worker, attempt):
            actions.append(('prepare', attempt.job))
            raise Unavailable('Target unavailable.', sent=False)

        with mock.patch.object(backup.RemoteRuns, 'stop', stop_first), \
                mock.patch.object(backup.RemoteRuns, 'prepare', prepare_other):
            night.run(3 * MINUTE)
        self.assertIn(('prepare', 'vault'), actions)
        self.assertEqual(actions[0], ('stop', 'photos'))
        self.assertGreaterEqual(actions.count(('stop', 'photos')), 2)
        self.assertIs(night.world.host.state, HostState.ON)

    def test_a_short_loss_of_job_evidence_keeps_the_window_hold(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=15 * MINUTE))
        night.run_until_is('photos', State.RUNNING)
        original = night.window()
        nas = night.world.machines[NAS]
        nas.reachable = False
        night.run(3 * MINUTE)
        self.assertEqual(night.window().lease_until, original.lease_until)
        self.assertEqual(night.window().result, '')
        self.assertIn(f'backup-window:{original.id}', [one.key for one in night.process.found])
        self.assertIsNone(night.attempt('photos').ended_at)
        nas.reachable = True
        self.assertEqual(night.finish().result, 'ok')

    def test_a_hung_job_frees_its_slot_after_its_limits(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE,
                      prepare=photos(duration_s=80 * MINUTE, ignores_term=True))
        night.run_until_is('database', State.RUNNING)
        begun = night.attempt('photos').started_at
        self.assertAlmostEqual(night.world.now - begun, 35 * MINUTE, delta=3 * MINUTE)
        night.finish()

    def test_a_run_that_falls_silent_costs_only_its_own_job(self):
        """Its limit is far away. The others get its slot after an hour of silence."""
        def prepare(world):
            world.machines['vault'].programs['/usr/local/bin/save-vault'] = Program(2.5 * HOUR)
        night = Night(self, WINDOW + VAULT.replace('30m', '3h') + PHOTOS + GUEST, prepare=prepare)
        night.run_until_is('vault', State.RUNNING)
        night.world.machines['vault'].reachable = False
        silent = night.world.now
        night.run_until_is('photos', State.RUNNING)
        self.assertAlmostEqual(night.world.now - silent, HOUR, delta=5 * MINUTE)
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'vault': ('lost', ''), 'photos': ('ok', 'ok'),
                                            'guests': ('ok', 'ok')}, night.describe())
        self.assertEqual(night.window().result, 'partial')
        self.assertIn('only for a limited time', night.events('job-lost')[0].text)

    def test_a_silent_run_is_given_up_after_an_hour_whatever_else_goes_on(self):
        def prepare(world):
            world.machines['vault'].programs['/usr/local/bin/save-vault'] = Program(2.5 * HOUR)
            world.machines[NAS].programs[SAVE_PHOTOS] = Program(2 * HOUR)
        night = Night(self, WINDOW + VAULT.replace('30m', '3h') + GUEST + PHOTOS.replace('30m', '3h')
                      + 'slot = "second"\n', prepare=prepare)
        night.run_until_is('vault', State.RUNNING)
        night.world.machines['vault'].reachable = False
        silent = night.world.now
        night.run_until_is('guests', State.RUNNING)
        self.assertAlmostEqual(night.world.now - silent, HOUR, delta=5 * MINUTE)
        night.run_until_closed()
        self.assertEqual(night.window().result, 'partial')

    def test_a_start_that_nobody_can_ask_about_frees_its_slot_after_its_limits(self):
        night = Night(self, WINDOW + PHOTOS + VAULT, awake=True, idle_s=HOUR,
                      prepare=lambda world: world.faults.add(START_OF['photos'], 'lose_reply'))
        night.run_until(lambda: night.starts('save-photos') == 1)
        night.world.machines[NAS].reachable = False
        begun = night.world.now
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'photos': ('lost', ''), 'vault': ('ok', 'ok')})
        self.assertAlmostEqual(night.attempt('vault').started_at - begun, 35 * MINUTE, delta=3 * MINUTE)

    def test_a_window_waits_for_a_long_job_of_another_one(self):
        second = WINDOW.replace('nightly', 'second').replace('07:30', '07:31')
        night = Night(self, WINDOW + PHOTOS.replace('30m', '3h') + second + DATABASE,
                      prepare=photos(duration_s=2 * HOUR))
        night.finish()
        self.assertEqual([(window.name, window.result) for window in night.process.part.history()],
                         [('second', 'ok'), ('nightly', 'ok')], night.describe())

    def test_a_window_waits_for_a_long_backup_that_somebody_else_makes(self):
        def prepare(world):
            world.guests[4101].backup_s = 90 * MINUTE
            world.after(29 * MINUTE, lambda: world.start_backup((4101,), 'backup1', Caller()))
        night = Night(self, ONE['guests'], awake=True, prepare=prepare)
        self.assertEqual(night.finish().result, 'ok', night.describe())

    def test_jobs_in_other_slots_run_beside_each_other(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE + 'slot = "second"\n')
        night.run_until_is('photos', State.RUNNING)
        night.run_until_is('database', State.RUNNING)
        self.assertIs(night.attempt('photos').state, State.RUNNING)
        self.assertEqual(night.finish().result, 'ok')

    def test_a_target_that_never_answers_costs_only_its_own_job(self):
        night = Night(self, WINDOW + VAULT + PHOTOS + GUEST,
                      prepare=lambda world: setattr(world.machines['vault'], 'reachable', False))
        window = night.finish()
        self.assertEqual(night.outcomes(), {'vault': ('failed', 'not_started'), 'photos': ('ok', 'ok'),
                                            'guests': ('ok', 'ok')})
        self.assertEqual(window.result, 'partial')
        self.assertIn('vault', night.attempt('vault').note)
        work_s = 25 * MINUTE
        self.assertLess(night.world.now, OPENS + work_s + 30 * MINUTE)

    def test_what_concerns_the_whole_window_stops_every_job_and_a_silent_target_only_its_own(self):
        night = Night(self, WINDOW + VAULT + PHOTOS + GUEST)
        night.run_until(lambda: night.process.part.history() != [])
        night.world.machines['vault'].reachable = False
        with mock.patch.object(Store, 'durable', new=False):
            night.run(15 * MINUTE)
            self.assertIs(night.process.phase, Phase.AWAKE)
            self.assertEqual({one.state for one in night.window().attempts}, {State.WAITING})
            self.assertEqual(night.world.entries('run.start', actor=Actor.CONTROLLER), [])
        night.run(3 * MINUTE)
        self.assertEqual([night.attempt(job).state for job in ('vault', 'photos')],
                         [State.WAITING, State.RUNNING], night.describe())

    def test_a_guest_that_is_off_costs_its_job_only_after_the_whole_quarter_of_an_hour(self):
        night = Night(self, ONE['photos'], prepare=lambda world: setattr(world.guests[4101], 'onboot', False))
        night.run_until(lambda: night.process.part.history()
                        and 'not running' in night.attempt('photos').note)
        since = night.world.now
        night.run(14 * MINUTE)
        self.assertIs(night.attempt('photos').state, State.WAITING)
        night.run_until_is('photos', State.FAILED)
        self.assertEqual(night.attempt('photos').outcome, 'target_stopped')
        self.assertGreaterEqual(night.world.now - since, 15 * MINUTE)
        self.assertLess(night.world.now, OPENS + night.attempt('photos').plan.start_deadline_s)

    def test_a_guest_that_was_seen_running_has_its_quarter_of_an_hour_again(self):
        night = Night(self, ONE['photos'], prepare=lambda world: setattr(world.guests[4101], 'onboot', False))
        guest, nas = night.world.guests[4101], night.world.machines[NAS]
        nas.reachable = False       # so that the job does not begin in the short time in which it runs
        night.run_until(lambda: night.process.part.history()
                        and 'not running' in night.attempt('photos').note)
        night.run(10 * MINUTE)
        night.world.start_guest(guest, Caller())
        night.run_until(lambda: 'not running' not in night.attempt('photos').note, 5 * MINUTE)
        night.world.stop_guest(guest, Caller())
        since = night.world.now
        night.run(13 * MINUTE)
        self.assertIs(night.attempt('photos').state, State.WAITING, night.describe())
        night.run_until_is('photos', State.FAILED)
        self.assertGreaterEqual(night.world.now - since, 15 * MINUTE)

    def test_a_guest_that_runs_but_gives_no_answer_costs_its_job_at_a_limit_of_its_own(self):
        """It is not called stopped, and it does not hold the window for ever."""
        night = Night(self, WINDOW + PHOTOS + GUEST,
                      prepare=lambda world: setattr(world.machines[NAS], 'reachable', False))
        night.run_until(lambda: night.process.part.history() and night.process.phase is Phase.AWAKE)
        since = night.world.now
        night.run(9 * MINUTE)
        self.assertIs(night.attempt('photos').state, State.WAITING)
        night.run_until_closed()
        self.assertTrue(night.world.guests[4101].running)
        self.assertEqual(night.outcomes(), {'photos': ('failed', 'not_started'), 'guests': ('ok', 'ok')})
        self.assertLess(night.attempt('photos').ended_at - since, 20 * MINUTE)

    def test_a_job_in_a_guest_that_stays_off_fails_after_a_quarter_of_an_hour(self):
        night = Night(self, WINDOW + PHOTOS + GUEST, prepare=lambda world: setattr(
            world.guests[4101], 'onboot', False))
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'photos': ('failed', 'target_stopped'), 'guests': ('ok', 'ok')})
        self.assertLess(night.world.now, OPENS + 25 * MINUTE)

    def test_a_guest_that_is_down_for_its_own_backup_is_waited_for(self):
        """Mode "stop" holds a container down for as long as its backup takes. Its own job waits, in
        the same slot or in another one, and has its quarter of an hour afterwards."""
        for slot in ('', 'slot = "second"\n'):
            with self.subTest(slot):
                night = Night(self, WINDOW + GUEST.replace('4001', '4101') + PHOTOS + slot, awake=True,
                              prepare=lambda world: setattr(world.guests[4101], 'backup_s', 25 * MINUTE))
                nas = night.world.guests[4101]
                night.world.faults.add('ssh nas *', 'refuse', times=2)
                night.run_until(lambda night=night: night.starts('vzdump') == 1)
                night.world.stop_guest(nas, Caller())
                night.run(10 * MINUTE)
                self.assertIn('4101', night.attempt('photos').note)
                night.run_until_is('guests', State.OK)
                night.run(3 * MINUTE)
                self.assertEqual(night.attempt('photos').note, 'Guest 4101 is not running.')
                night.world.start_guest(nas, Caller())
                night.run_until_closed()
                self.assertEqual(night.window().result, 'ok', night.describe())

    def test_the_reason_names_the_guest_that_stayed_off(self):
        """A lock that some backup left behind does not mean that it is being backed up."""
        def prepare(world):
            world.guests[4101].onboot, world.guests[4101].lock = False, 'backup'
        night = Night(self, WINDOW + VAULT + PHOTOS, prepare=prepare)
        night.run_until_closed()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'target_stopped'))
        self.assertIn('4101', night.attempt('photos').note)

    def test_the_time_before_the_host_went_off_does_not_count_for_a_guest_that_stays_off(self):
        """After the next boot the guest gets its quarter of an hour again."""
        def prepare(world):
            world.host.after_mains, world.guests[4101].onboot = 'last', False
        night = Night(self, ONE['photos'], prepare=prepare)
        night.run_until(lambda: 'not running' in night.attempt('photos').note if night.process.part.history()
                        else False)
        night.run(10 * MINUTE)
        night.world.cut_mains()
        night.world.restore_mains()
        night.run(12 * MINUTE)
        self.assertIn('not running', night.attempt('photos').note)
        night.world.start_guest(night.world.guests[4101], Caller())
        self.assertEqual(night.finish().result, 'ok', night.describe())

    def test_a_guest_that_is_off_can_be_backed_up(self):
        night = Night(self, ONE['guests'], prepare=lambda world: setattr(world.guests[4001], 'onboot', False))
        night.run_until(lambda: night.events('window-closed'))
        self.assertEqual(night.outcomes()['guests'], ('ok', 'ok'))

    def test_only_a_job_that_succeeded_lets_others_follow(self):
        window = WINDOW + PHOTOS + DATABASE + 'needs = ["photos"]\n' + GUEST
        night = Night(self, window, prepare=photos(exit_code=1))
        self.assertEqual(night.finish().result, 'partial')
        self.assertEqual(night.outcomes(), {'photos': ('failed', 'exit_code'), 'guests': ('ok', 'ok'),
                                            'database': ('skipped', 'need_failed')})
        self.assertIn('"photos"', night.attempt('database').note)

    def test_a_job_that_was_given_up_lets_nobody_follow(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE + 'needs = ["photos"]\n',
                      prepare=photos(duration_s=50 * MINUTE, ignores_term=True))
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'photos': ('lost', ''), 'database': ('skipped', 'need_failed')})

    def test_a_job_waits_for_the_one_it_needs_also_from_another_slot(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE + 'slot = "second"\nneeds = ["photos"]\n')
        self.assertEqual(night.finish().result, 'ok')
        self.assertGreaterEqual(night.attempt('database').started_at, night.attempt('photos').ended_at)

    def test_every_guest_of_a_job_is_an_attempt_of_its_own(self):
        window = WINDOW + GUEST.replace('[4001]', '[4001, 4101]') + PHOTOS + 'needs = ["guests"]\n'
        night = Night(self, window, prepare=lambda world: setattr(
            world.guests[4001], 'backup_fault', 'error'))
        self.assertEqual(night.finish().result, 'partial')
        self.assertEqual([(one.job, one.plan.guest, str(one.state)) for one in night.window().attempts],
                         [('guests', 4001, 'failed'), ('guests', 4101, 'ok'), ('photos', None, 'skipped')])

    def test_a_refusal_fails_at_once(self):
        night = Night(self, WINDOW + GUEST + PHOTOS, prepare=lambda world: world.faults.add(
            START_OF['guests'], 'status', status=403))
        self.assertEqual(night.finish().result, 'partial')
        self.assertEqual(night.outcomes()['guests'], ('failed', 'start_refused'))

    def test_a_passing_error_before_the_start_is_not_a_refusal(self):
        for read in ('find_task', 'volumes'):
            with self.subTest(read):
                night = Night(self, ONE['guests'], awake=True)
                night.run_until(lambda night=night: night.process.part.history() != [])
                failure = Rejected('atlas answered 500.', status=500, code='server_error')
                with mock.patch.object(PveClient, read, side_effect=failure) as asked:
                    night.run_until(lambda asked=asked: asked.called)
                self.assertIs(night.attempt('guests').state, State.WAITING)
                self.assertEqual(night.finish().result, 'ok', night.describe())

    def test_a_mistake_about_one_run_does_not_hide_the_others(self):
        night = Night(self, WINDOW + PHOTOS + GUEST + 'slot = "second"\n')
        night.run_until_is('photos', State.RUNNING)
        with mock.patch.object(backup.RemoteRuns, 'look', side_effect=KeyError('a bug')):
            night.run_until_is('guests', State.OK)
            self.assertIn(Kind.FAULT, [one.kind for one in night.process.found])
        self.assertEqual(night.finish().result, 'ok')

    def test_a_damaged_record_ends_like_a_silent_target(self):
        night = Night(self, WINDOW + PHOTOS + GUEST)
        night.run_until_is('photos', State.RUNNING)
        with night.store.tx() as tx:
            tx.execute("UPDATE attempts SET handle = '{' WHERE job = 'photos'")
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'photos': ('lost', ''), 'guests': ('ok', 'ok')}, night.describe())
        night.run_until(lambda: night.world.host.state is HostState.OFF)

    def test_a_target_that_is_never_heard_of_again_is_forgotten_after_a_week(self):
        night = Night(self, WINDOW + VAULT, awake=True, idle_s=DAY)
        night.run_until_is('vault', State.RUNNING)
        night.world.machines['vault'].reachable = False
        night.run(HOUR)
        for days, still_watched in ((6, 1), (2, 0)):
            with night.store.tx() as tx:
                tx.execute('UPDATE attempts SET seen_at = seen_at - ?', days * DAY)
            night.run(3 * MINUTE)
            self.assertEqual(len(night.process.part.current()), still_watched)
        self.assertEqual(night.outcomes()['vault'], ('lost', 'never_answered'))

    def test_the_hold_ends_by_time_even_if_nothing_works_any_more(self):
        night = Night(self, ONE['photos'], awake=True)
        night.run_until(lambda: night.process.part.history() != [])
        with night.store.read() as tx:
            held = backup._window_blockers(tx)
        self.assertEqual(len(held), 1)
        self.assertLessEqual(held[0].until, OPENS + HOUR + 2 * MINUTE)
        night.down(61 * MINUTE)
        store = Store(night.path, night.simulation.clock)
        night.opened.append(store)
        with store.read() as tx:
            self.assertEqual(backup._window_blockers(tx), [])

    def test_nothing_is_started_for_a_window_that_was_just_given_up(self):
        night = Night(self, WINDOW + VAULT, awake=True, prepare=lambda world: setattr(
            world.machines['vault'], 'reachable', False))
        night.run_to(OPENS + 8 * MINUTE)     # after the settle, before a never-dispatched job is released
        with night.store.tx() as tx:
            tx.execute('UPDATE windows SET lease_until = ?', tx.now - 1)
        night.world.machines['vault'].reachable = True
        night.world.advance(40.0)       # it is time to try again
        night.run(5 * MINUTE)
        self.assertEqual((night.window().result, night.outcomes()['vault']),
                         ('abandoned', ('failed', 'not_started')))
        self.assertEqual(night.starts('save-vault'), 0)

    def test_a_store_that_cannot_be_used_is_a_fault(self):
        night = Night(self)
        night.run(MINUTE)
        with mock.patch.object(night.store, 'read', side_effect=backup.StoreError('busy')):
            found = night.process.part.blockers(Look(night.process.pve.view(), Phase.ASLEEP, START, 0.0,
                                                     Mode.ARMED))
        self.assertEqual([one.kind for one in found], [Kind.FAULT])

    def test_the_narrow_limit_acts_first(self):
        window = config().backup.windows[0]
        self.assertLess(40.0, backup.LOOK_AGAIN_S)      # longer than a request can be on its way
        self.assertLess(backup.LOOK_AGAIN_S, backup.SETTLE_S)
        self.assertLess(backup.SETTLE_S, backup.PROOF_S)
        self.assertLess(backup.PROOF_S, backup.TARGET_DOWN_S)
        self.assertLess(backup.TARGET_DOWN_S, backup.VERIFY_S)
        self.assertLess(backup.VERIFY_S, window.lease_s)
        self.assertLess(window.lease_s, window.hard_stop_s)


class ByHand(unittest.TestCase):
    def test_it_wakes_the_host_and_leaves_the_schedule_alone(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE, idle_s=MINUTE)
        night.run(MINUTE)
        night.repeats_allowed = True
        window_id = night.process.part.run_now('nightly', ['database'])
        night.run_until(lambda: night.events('window-closed'), 25 * MINUTE)
        first = night.window()
        self.assertEqual((first.id, first.local_date, night.outcomes()),
                         (window_id, '2026-03-02+1', {'database': ('ok', 'ok')}))
        night.finish()
        self.assertEqual(night.window().local_date, '2026-03-02')
        night.process.part.run_now('nightly', who='ann')
        self.assertEqual(night.window().local_date, '2026-03-02+2')
        self.assertEqual([event.detail.get('by') for event in night.events('window-opened')],
                         [None, None, 'ann'])
        self.assertEqual(night.events('window-opened')[-1].text,
                         'ann has opened the backup window "nightly" with 2 backups to make.')

    def test_one_by_hand_is_not_taken_for_a_past_with_the_schedule(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE, start=OPENS + 10 * MINUTE)
        night.run(MINUTE)
        with night.store.tx() as tx:
            tx.execute('DELETE FROM windows')       # as if the database had been lost just now
        night.process.part.run_now('nightly', ['database'])
        night.run(2 * HOUR)
        self.assertEqual([window.local_date for window in night.process.part.history()], ['2026-03-02+1'])
        self.assertEqual(night.starts('save-photos'), 0)

    def test_one_by_hand_at_the_very_moment_does_not_take_the_place_of_the_scheduled_one(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE)
        night.run_to(OPENS - 5)
        night.world.advance(10)
        night.process.part.run_now('nightly', ['database'])
        night.repeats_allowed = True
        night.run(2 * HOUR)
        self.assertEqual({window.local_date for window in night.process.part.history()},
                         {'2026-03-02', '2026-03-02+1'})

    def test_a_repeated_request_changes_nothing_about_the_open_window(self):
        """Also not after a restart of the controller, and not with another configuration."""
        night = Night(self, WINDOW + PHOTOS + DATABASE)
        night.run(MINUTE)
        window_id = night.process.part.run_now('nightly')
        night.run_until_is('photos', State.RUNNING)
        before = [(one.id, one.plan) for one in night.window().attempts]
        for restart in (False, True):
            with self.subTest(restart=restart):
                if restart:
                    night.config = config(WINDOW + PHOTOS.replace('30m', '20m') + VAULT)
                    night.down(2 * MINUTE)
                    night.run(MINUTE)
                with self.assertRaisesRegex(Refused, 'open already'):
                    night.process.part.run_now('nightly')
                self.assertEqual([one.id for one in night.process.part.history()], [window_id])
                self.assertEqual([(one.id, one.plan) for one in night.window().attempts], before)
        night.run_until(lambda: night.events('window-closed'), 25 * MINUTE)
        self.assertEqual(night.outcomes(), {'photos': ('ok', 'ok'), 'database': ('ok', 'ok')})
        self.assertEqual([night.starts(name) for name in ('save-photos', 'nas:save-database', 'save-vault')],
                         [1, 1, 0])

    def test_repeated_requests_give_a_job_no_more_time(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=5 * HOUR))
        night.run_until_is('photos', State.RUNNING)
        begun, hard_stop = night.attempt('photos').started_at, night.window().hard_stop
        while night.attempt('photos').state is State.RUNNING and night.world.now < OPENS + 3 * HOUR:
            with suppress(Refused):
                night.process.part.run_now('nightly')
            night.run(5 * MINUTE)
        night.run_until_closed()
        self.assertEqual(night.outcomes()['photos'], ('failed', 'time_limit'))
        self.assertEqual((len(night.process.part.history()), night.window().hard_stop), (1, hard_stop))
        self.assertLess(night.attempt('photos').ended_at - begun, 40 * MINUTE)

    def test_a_request_after_a_reboot_of_the_controller_waits_for_the_scheduled_window(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE)
        night.run_until_is('photos', State.RUNNING)
        scheduled = night.window()
        night.down(2 * MINUTE)
        night.run(MINUTE)
        with self.assertRaisesRegex(Refused, 'open already'):
            night.process.part.run_now('nightly', ['database'])
        self.assertEqual(night.starts('nas:save-database'), 0)
        night.run_until_closed()
        self.assertEqual((night.window().id, night.window().result), (scheduled.id, 'ok'))
        self.assertEqual(night.starts('nas:save-database'), 1)
        night.repeats_allowed = True
        self.assertNotEqual(night.process.part.run_now('nightly', ['database']), scheduled.id)

    def test_what_is_not_possible(self):
        night = Night(self, WINDOW + PHOTOS)
        night.run(MINUTE)
        for call in (('weekly',), ('nightly', ['movies'])):
            with self.assertRaisesRegex(Refused, 'no (backup window|job)|There is no|has no job'):
                night.process.part.run_now(*call)
        night.process.part.run_now('nightly')
        with self.assertRaisesRegex(Refused, 'open already'):
            night.process.part.run_now('nightly')

    def test_a_job_that_is_disabled_or_needs_another_runs_when_it_is_named(self):
        window = WINDOW + PHOTOS + DATABASE + 'needs = ["photos"]\n' + VAULT + 'enabled = false\n'
        night = Night(self, window)
        night.run(MINUTE)
        night.process.part.run_now('nightly', ['database', 'vault'])
        night.run_until(lambda: night.events('window-closed'), 28 * MINUTE)
        self.assertEqual(night.outcomes(), {'database': ('ok', 'ok'), 'vault': ('ok', 'ok')})


class Records(unittest.TestCase):
    def test_a_changed_configuration_counts_for_the_next_window(self):
        night = Night(self, WINDOW + PHOTOS + DATABASE, idle_s=MINUTE)
        night.run_until_is('photos', State.RUNNING)
        night.config = config(WINDOW + VAULT)
        night.down(MINUTE)
        night.finish()
        self.assertEqual(night.outcomes(), {'photos': ('ok', 'ok'), 'database': ('ok', 'ok')})
        night.run_to(OPENS + DAY + MINUTE)
        night.finish()
        self.assertEqual(night.outcomes(), {'vault': ('ok', 'ok')})

    def test_a_target_that_left_the_configuration_ends_in_time(self):
        night = Night(self, ONE['photos'])
        night.run_until_is('photos', State.RUNNING)
        night.config = config('')
        night.config = replace(night.config, backup=replace(night.config.backup, targets=()))
        night.down(MINUTE)
        night.run_until(lambda: night.world.host.state is HostState.OFF)
        self.assertEqual(night.outcomes()['photos'][0], 'lost')

    def test_command_lines_are_gone_when_the_jobs_are_over(self):
        window = ONE['photos'].replace('save-photos"', 'save-photos", "--all-of-them"') + VERIFY
        night = Night(self, window, prepare=lambda world: world.machines[NAS].programs.update(
            {'/usr/local/bin/verify-photos': Program(10.0)}))
        night.run_until_is('photos', State.RUNNING)
        self.assertNotIn('--all-of-them', repr(night.window()))
        night.finish()
        with night.store.read() as tx:
            kept = json.dumps([list(row) for row in tx.query('SELECT * FROM attempts')])
            kept += json.dumps([[event.text, event.detail] for event in tx.events_after(0)])
        self.assertNotIn('save-photos', kept)
        self.assertNotIn('--all-of-them', kept)
        self.assertNotIn('verify-photos', kept)

    def test_command_lines_are_gone_when_a_job_is_given_up_or_never_ran(self):
        window = WINDOW + PHOTOS + VERIFY + VAULT + VERIFY

        def prepare(world):
            photos(duration_s=2 * HOUR, ignores_term=True)(world)
            world.machines['vault'].reachable = False
        night = Night(self, window, prepare=prepare)
        night.run_until_closed()
        self.assertEqual(night.outcomes(), {'photos': ('lost', ''), 'vault': ('failed', 'not_started')})
        with night.store.read() as tx:
            kept = json.dumps([list(row) for row in tx.query('SELECT * FROM attempts')])
        for word in ('save-photos', 'save-vault', 'verify-photos'):
            self.assertNotIn(word, kept)

    def test_reading_the_records_changes_nothing_and_tells_no_command(self):
        window = ONE['photos'].replace('save-photos"', 'save-photos", "--for=hunter2"') + VERIFY
        night = Night(self, window, prepare=photos(exit_code=3))

        def exported():
            windows = [asdict(api._window(one)) for one in night.process.part.history()]
            return json.dumps({'windows': windows, 'events': [asdict(one) for one in night.events()],
                               'reasons': [asdict(one) for one in night.process.found]})

        night.run_until_is('photos', State.RUNNING)
        for ended in (False, True):
            with self.subTest(ended=ended):
                if ended:
                    night.run_until_closed()
                before = {path: path.read_bytes() for path in night.path.parent.iterdir()
                          if not path.name.endswith('-shm')}
                told = exported()
                self.assertEqual(told, exported())
                self.assertEqual(before, {path: path.read_bytes() for path in before})
                self.assertNotIn('hunter2', told)
                self.assertNotIn('verify-photos', told)
                self.assertIn(night.attempt('photos').run['unit'], told, 'its owner can find the run')

    def test_no_secret_stays_in_the_files_of_the_database(self):
        """Neither from a command line, nor from what a program says, nor from a login that fails. Read as
        bytes, so that no table and no journal is forgotten."""
        window = ONE['photos'].replace('save-photos"', 'save-photos", "--for=hunter2"')
        night = Night(self, window, prepare=photos(exit_code=3, output='the password is hunter2'))
        token = night.simulation.pve.tokens[0]
        secret = token.secret

        def files():
            return b''.join(path.read_bytes() for path in night.path.parent.iterdir() if path.is_file())

        night.run_until_is('photos', State.RUNNING)
        token.secret = '00000000-0000-4000-8000-000000000000'
        night.run(5 * MINUTE)
        token.secret = secret
        self.assertNotIn(secret.encode(), files())
        night.run_until_closed()
        night.finish()
        self.assertEqual(night.outcomes()['photos'][0], 'failed')
        for store in night.opened:
            store.close()
        kept = files()
        self.assertIn(b'photos', kept)
        for word in (secret, 'hunter2'):
            self.assertNotIn(word.encode(), kept)

    def test_people_are_told_what_went_wrong(self):
        night = Night(self, WINDOW + PHOTOS + GUEST, prepare=photos(exit_code=3))
        night.finish()
        alert, = night.events('window-partial')
        self.assertEqual(alert.severity, 'alert')
        self.assertIn('"photos"', alert.text)
        self.assertNotIn('4001', alert.text)

    def test_every_run_can_be_found_again_by_its_owner(self):
        night = Night(self)
        window = night.finish()
        for one in window.attempts:
            self.assertIn(one.run_key, night.world.runs)


if __name__ == '__main__':
    unittest.main()
