"""On-demand guests that have fallen idle are asked to shut down: once per idle run, by ACPI and
never by force, and never while somebody or something still wants them."""
from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from hostnap import claims, holds, idle_stop
from hostnap.config import HookConfig, HostConfig, parse
from hostnap.fronts.service import guest_key
from hostnap.hooks import HookRunner
from hostnap.idle_stop import IdleStops
from hostnap.model import HookMoment, Mode, Phase
from hostnap.parts import Look
from hostnap.ports import Finished
from hostnap.probes import CONSOLES
from hostnap.pve import Endpoint, PveClient
from hostnap.sim import invariants
from hostnap.sim.controller import SimPorts, simulate
from hostnap.sim.labs import small_lab
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, Guest
from hostnap.store import Operation, Store

MEDIA, DESKTOP, NAS, LAB = 4001, 4002, 4101, 4201
CONFIG = parse(f'''
[controller]
time_zone = "UTC"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.10:8006"]
token_file = "/etc/hostnap/token"
fingerprints = ["{'00112233445566778899aabbccddeeff' * 2}"]
[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/ipmi"
[[host.guest]]
vmid = {MEDIA}
[[host.guest]]
vmid = {DESKTOP}
name = "desktop"
role = "on_demand"
idle_stop = "10m"
stop_timeout = "1m"
[[host.guest]]
vmid = {NAS}
[[host.guest]]
vmid = {LAB}
role = "on_demand"
[[backup.target]]
name = "desktop-backup"
guest = {DESKTOP}
address = "192.0.2.61"
user = "jobs"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
[[backup.window]]
name = "nightly"
at = "02:30"
[[backup.window.job]]
name = "save-desktop"
kind = "command"
target = "desktop-backup"
command = ["save-desktop"]
max_runtime = "1h"
''')
IN_MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None   # every commit syncs the disk

# The same host with the owner's program before an idle on-demand guest is stopped.
HOOKED = replace(CONFIG.host, hooks=(
    HookConfig(moment=HookMoment.BEFORE_STOP, name='idle-gate', command=('/usr/local/bin/hook',)),
))


class Process:
    """As much of the daemon as the idle policy needs: the host is on, and the part does its step."""

    def __init__(self, ports: SimPorts, path: Path, token: Any, mode: Mode,
                 host: HostConfig = CONFIG.host, *, with_hooks: bool = False) -> None:
        self.clock, self.mode = ports.clock, mode
        self.store = Store(path, ports.clock)
        self.pve = PveClient('titan', [Endpoint('atlas', ports.pve)],
                             f'{token.user}!{token.tokenid}={token.secret}', ports.clock)
        self.hooks = HookRunner(host, ports.runner, self.store) if with_hooks else None
        self.part = IdleStops(self.store, self.pve, host, CONFIG.backup, hooks=self.hooks)
        self.soon = False

    def look(self) -> Look:
        return Look(self.pve.view(), Phase.AWAKE, self.clock.now(), self.clock.monotonic(), self.mode)

    def tick(self) -> float:
        if self.hooks is not None:
            self.hooks.begin_tick()        # as the engine does at the start of every tick
        look = self.look()
        self.part.blockers(look)        # the engine asks for them in every tick, whatever the phase
        self.soon = self.part.step(look)
        return 10.0 if self.soon else 60.0


class IdleCase(unittest.TestCase):
    mode = Mode.ARMED

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'hostnap.sqlite3'
        self.world = small_lab(awake=True)
        self.world.add_guest(Guest(LAB, 'lab', onboot=False))
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.world.advance(60)
        self.start()
        self.addCleanup(lambda: self.process.store.close())
        self.set_phase()

    def start(self) -> None:
        self.simulation = simulate(self.world)
        self.process = Process(self.simulation.ports(), self.path,
                               self.simulation.pve.tokens[0], self.mode)

    def restart(self) -> None:
        """hostnap ends and begins again. Only the disk remembers."""
        self.process.store.close()
        self.start()

    def set_phase(self) -> None:
        with self.process.store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.AWAKE))

    def run_for(self, seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
        end = self.world.now + seconds
        while self.world.now < end:
            delay_s = self.process.tick()
            invariants.check(self.world)
            if until():
                return True
            self.world.advance(min(delay_s, end - self.world.now))
        return until()

    def do(self, function: Callable[..., Any], *args: Any, **options: Any) -> Any:
        with self.process.store.tx() as tx:
            return function(tx, *args, **options)

    def asked(self, what: str) -> list[int]:
        """The guests of which hostnap asked this, by the controller."""
        return [int(entry.subject.partition(':')[2])
                for entry in self.world.entries(f'guest.{what}', actor=Actor.CONTROLLER)]

    def intents(self) -> list[int]:
        """The guests hostnap has asked and has not learned the end of yet."""
        with self.process.store.read() as tx:
            return sorted(int(row['key'].partition(':')[2])
                          for row in tx.query("SELECT key FROM meta WHERE key LIKE 'idle-stop:%'"))

    def events(self, cause: str) -> list[str]:
        with self.process.store.read() as tx:
            return [event.text for event in reversed(tx.latest_events(500, cause))]

    def details(self, cause: str, name: str) -> list[Any]:
        with self.process.store.read() as tx:
            return [event.detail.get(name) for event in reversed(tx.latest_events(500, cause))]

    def keys(self, cause: str) -> list[Any]:
        return self.details(cause, 'key')

    def claim_names(self, vmid: int) -> str:
        """A claim that names the guest, as if it had been granted a moment ago."""
        with self.process.store.tx() as tx:
            tx.execute(
                """INSERT INTO claims (id, op_id, gpus, owner, reason, priority, guest, wake, created,
                                       expires, ttl, state)
                   VALUES ('c-idle', NULL, '[]', 'ann', 'render', 0, ?, 1, ?, ?, ?, 'granted')""",
                vmid, tx.now, tx.now + 3600, 3600)
        return 'c-idle'

    def wish(self, vmid: int) -> str:
        """What a front leaves while a client of it still waits for the guest."""
        with self.process.store.tx() as tx:
            state = holds.demand(tx, 'front:desk', 'a client waits', explicit=True)
            tx.put(guest_key(vmid), {'demand': state.demand.id})
            return state.demand.id

    def why(self) -> str:
        return self.process.part.idle[0].why


class ThePolicy(IdleCase):
    def test_a_guest_that_stays_quiet_is_asked_to_shut_down(self) -> None:
        self.assertTrue(self.run_for(900, lambda: not self.world.guests[DESKTOP].running))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])       # and only once, though it keeps ticking
        self.assertEqual(self.intents(), [])                      # the end is learned from the guest
        self.assertEqual(self.events('guest-stop-failed'), [])
        self.assertEqual(self.world.entries('guest.killed'), [])

    def test_the_request_is_the_shutdown_of_the_guest_and_never_a_force(self) -> None:
        with unittest.mock.patch.object(self.process.pve, 'shutdown_guest',
                                        wraps=self.process.pve.shutdown_guest) as shutdown:
            self.assertTrue(self.run_for(900, lambda: not self.world.guests[DESKTOP].running))
        shutdown.assert_called_once_with(DESKTOP, 'qemu', 60)
        tasks = [task for task in self.world.tasks if task.id == str(DESKTOP)]
        self.assertEqual([task.type for task in tasks], ['qmstart', 'qmshutdown'])
        self.assertEqual(tasks[-1].exitstatus, 'OK')
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_traffic_above_the_limit_is_use(self) -> None:
        self.world.person_arrives(DESKTOP)
        self.run_for(650)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('says that it is in use', self.why())
        self.world.person_leaves(DESKTOP)
        self.run_for(700, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_an_open_console_counts_as_use(self) -> None:
        task = self.world.person_works('vncproxy', str(DESKTOP), 100_000)
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('console or a Proxmox task', self.why())
        self.world.finish_task(task, 'OK')
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_a_console_on_another_guest_does_not_keep_this_guest_running(self) -> None:
        self.world.person_works('vncproxy', str(MEDIA), 3600)
        self.assertTrue(self.run_for(900, lambda: self.asked('shutdown')))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_unreadable_tasks_keep_the_guest_running(self) -> None:
        fault = self.world.faults.add('pve GET /nodes/titan/tasks', 'status', status=403, times=None)
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('tasks of the host cannot be read', self.why())
        self.world.faults.remove(fault)
        self.assertTrue(self.run_for(120, lambda: self.asked('shutdown')))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_every_kind_of_console_counts_as_use(self) -> None:
        guest = self.world.guests[DESKTOP]
        for kind in sorted(CONSOLES):
            with self.subTest(kind):
                self.world.shutdown_guest(guest, PERSON, 60)
                self.world.advance(120)
                self.world.start_guest(guest, PERSON)
                self.world.advance(60)
                before = len(self.asked('shutdown'))
                task = self.world.person_works(kind, str(DESKTOP), 100_000)
                self.run_for(700)
                self.assertEqual(len(self.asked('shutdown')), before, kind)
                self.world.finish_task(task, 'OK')
                self.run_for(120, lambda before=before: len(self.asked('shutdown')) > before)
                self.assertEqual(len(self.asked('shutdown')), before + 1, kind)

    def test_a_live_claim_is_left_to_the_claim(self) -> None:
        self.claim_names(DESKTOP)
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('a claim names it', self.why())
        self.do(claims.release, 'c-idle')
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_a_front_that_still_waits_for_the_guest_keeps_it_running(self) -> None:
        demand = self.wish(DESKTOP)
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('a client of a front still waits for it', self.why())
        self.do(holds.withdraw, demand)
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_an_open_connection_through_a_front_counts_as_use(self) -> None:
        visitors = {DESKTOP}
        self.process.part = IdleStops(self.process.store, self.process.pve, CONFIG.host, CONFIG.backup,
                                      visited=visitors.__contains__)
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('through a wake front', self.why())
        visitors.clear()
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_the_keep_awake_tag_counts_as_use(self) -> None:
        self.world.guests[DESKTOP].tags = ('keep-awake',)
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('the tag "keep-awake"', self.why())
        self.world.guests[DESKTOP].tags = ()
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_the_request_is_written_before_it_goes(self) -> None:
        real = self.process.pve.shutdown_guest

        def saved_then_asked(vmid: int, type: str, timeout_s: float) -> str | None:
            self.assertEqual(self.intents(), [DESKTOP])                # the intent is on the disk
            self.assertEqual(len(self.events('guest-idle-stop')), 1)   # and the telling of it
            return real(vmid, type, timeout_s)

        with unittest.mock.patch.object(self.process.pve, 'shutdown_guest', saved_then_asked):
            self.assertTrue(self.run_for(900, lambda: not self.world.guests[DESKTOP].running))
        self.assertEqual(self.events('guest-idle-stop'), [
            'Guest 4002 (desktop) has not been used for 10 minutes and is asked to shut down.'])
        self.assertEqual(self.details('guest-idle-stop', 'guest'), [DESKTOP])

    def test_a_claim_that_arrives_before_the_request_stops_it(self) -> None:
        """A claim can be granted while this very tick reads the claims. The request must not go."""
        part = self.process.part
        real = part._why_busy
        arrived = False

        def late(guest: Any, config: Any, tick: Any) -> str:
            nonlocal arrived
            why = real(guest, config, tick)
            quiet = next((one.idle_s for one in part.idle if one.vmid == guest.vmid), None)
            if not arrived and not why and quiet is not None and quiet >= config.idle_stop_s:
                arrived = True
                self.claim_names(DESKTOP)           # granted while this tick goes on
            return why

        with unittest.mock.patch.object(part, '_why_busy', late):
            self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertEqual(self.intents(), [], 'nothing was saved for a guest that is claimed')
        self.assertIn('a claim names it', self.why())
        self.do(claims.release, 'c-idle')
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_a_locked_guest_is_left_alone(self) -> None:
        self.world.guests[DESKTOP].lock = 'backup'
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('locked by Proxmox', self.why())
        self.world.guests[DESKTOP].lock = ''
        self.run_for(120, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_a_guest_under_a_backup_is_left_alone(self) -> None:
        def attempt(tx: Any, job: str) -> None:
            tx.execute("INSERT INTO windows VALUES (?, ?, 'd', ?, ?, ?, 'open', '')",
                       job, job, tx.now, tx.now + 3600, tx.now + 7200)
            tx.execute('INSERT INTO attempts (id, window_id, job, state, intent_at) '
                       "VALUES (?, ?, ?, 'running', ?)", job, job, job, tx.now)
        for job in ('save-desktop', 'a-job-that-was-renamed'):
            with self.subTest(job):
                before = len(self.asked('shutdown'))
                self.do(attempt, job)
                self.run_for(300)
                self.assertEqual(len(self.asked('shutdown')), before, job)
                self.assertIn('a backup job may be at work in it', self.why())
                self.do(lambda tx: tx.execute('UPDATE attempts SET ended_at = ?', tx.now))
                self.run_for(400, lambda before=before: len(self.asked('shutdown')) > before)
                self.assertEqual(len(self.asked('shutdown')), before + 1, job)
                self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
                self.world.advance(120)
                self.world.start_guest(self.world.guests[DESKTOP], PERSON)
                self.world.advance(60)

    def test_a_guest_without_traffic_figures_is_left_running(self) -> None:
        self.world.guests[DESKTOP].counters = False
        self.run_for(700)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('does not say how much network traffic it has', self.why())

    def test_only_the_guests_with_the_setting_are_touched(self) -> None:
        self.world.start_guest(self.world.guests[LAB], PERSON)    # media and nas run since the boot
        self.world.advance(60)
        self.run_for(900, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])
        self.assertTrue(all(self.world.guests[vmid].running for vmid in (MEDIA, NAS, LAB)))

    def test_a_stopped_guest_is_left_alone(self) -> None:
        self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
        self.world.advance(120)
        self.assertFalse(self.world.guests[DESKTOP].running)
        self.run_for(300)
        self.assertEqual((self.asked('shutdown'), self.intents(), self.process.part.idle), ([], [], ()))

    def test_what_is_measured_is_shown(self) -> None:
        self.process.tick()
        self.assertEqual([(one.vmid, one.state, one.why) for one in self.process.part.idle],
                         [(DESKTOP, 'busy', 'hostnap measures its network traffic first.')])
        self.assertIsNone(self.process.part.idle[0].rate)
        self.run_for(120)
        idle = self.process.part.idle[0]
        self.assertEqual((idle.vmid, idle.state, idle.why), (DESKTOP, 'idle', ''))
        self.assertAlmostEqual(idle.rate, 1000.0, delta=5.0)      # 500 bytes/s in and out
        self.assertGreater(idle.idle_s, 0)
        self.run_for(700, lambda: self.asked('shutdown'))
        self.process.tick()
        self.assertEqual(self.process.part.idle[0].state, 'asked')

    def test_a_request_through_a_front_keeps_the_guest_running(self) -> None:
        used_at: list[float] = []
        self.process.part = IdleStops(self.process.store, self.process.pve, CONFIG.host, CONFIG.backup,
                                      used_since=lambda vmid, moment: any(at >= moment for at in used_at))
        after = self.process.clock.monotonic() + 200

        def request_soon() -> bool:
            nonlocal after
            if self.process.clock.monotonic() >= after:
                used_at.append(self.process.clock.monotonic())
                after += 250
            return False

        self.run_for(1500, request_soon)      # a request every few minutes, and little traffic
        self.assertEqual(self.asked('shutdown'), [])
        self.assertTrue(self.world.guests[DESKTOP].running)
        used_at.clear()
        self.run_for(700, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_a_stop_of_the_owner_is_not_taken_for_a_stop_of_hostnap(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
        self.run_for(400)
        self.assertEqual(self.events('guest-stop-failed'), [])
        self.assertEqual(self.intents(), [])
        self.assertEqual(self.asked('shutdown'), [])
        self.assertTrue(self.world.guests[DESKTOP].running)

    def test_a_guest_the_owner_stopped_and_started_again_is_not_reported(self) -> None:
        self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
        self.run_for(60)                                 # hostnap looks while the stop task is open
        self.world.advance(60)
        self.assertFalse(self.world.guests[DESKTOP].running)
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.world.advance(60)
        self.run_for(300)
        self.assertEqual(self.events('guest-stop-failed'), [])
        self.assertEqual(self.intents(), [])

    def test_nothing_is_stopped_that_could_not_be_recorded(self) -> None:
        """A request whose intent could not be saved would be repeated after a crash."""
        self.run_for(300)
        with unittest.mock.patch.object(Store, 'durable', new=False):
            self.run_for(400)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertEqual(self.intents(), [])
        self.run_for(800, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])


class TheClock(IdleCase):
    def test_the_guest_gets_the_whole_idle_window(self) -> None:
        self.run_for(600)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertEqual(self.process.part.idle[0].state, 'idle')
        self.assertTrue(self.run_for(120, lambda: self.asked('shutdown')))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_traffic_between_two_quiet_spells_resets_the_idle_clock(self) -> None:
        self.run_for(420)
        self.world.person_arrives(DESKTOP)
        self.run_for(120)
        self.world.person_leaves(DESKTOP)
        self.run_for(420)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertTrue(self.run_for(300, lambda: self.asked('shutdown')))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_samples_at_the_same_time_give_no_rate(self) -> None:
        self.process.tick()
        self.world.advance(60)
        look = self.process.look()
        self.process.part.step(look)
        quiet = self.process.part.idle[0].idle_s
        self.assertGreater(quiet, 0)
        self.process.part.step(look)
        idle = self.process.part.idle[0]
        self.assertEqual((idle.rate, idle.idle_s), (None, quiet))

        assert look.view.guests is not None
        guest = next(one for one in look.view.guests if one.vmid == DESKTOP)
        assert guest.netin is not None
        changed = replace(guest, netin=guest.netin + 1)
        self.process.part.step(replace(look, view=replace(look.view, guests=(changed,))))
        idle = self.process.part.idle[0]
        self.assertEqual((idle.rate, idle.idle_s), (None, None))

    def test_a_drop_in_either_counter_leaves_the_rate_unknown(self) -> None:
        look = self.process.look()
        assert look.view.guests is not None
        guest = next(one for one in look.view.guests if one.vmid == DESKTOP)
        baseline = replace(guest, netin=1000, netout=1000)
        for netin, netout in ((999, 2000), (2000, 999), (10, 20)):
            with self.subTest(netin=netin, netout=netout):
                self.process.part.step(replace(look, view=replace(look.view, guests=(baseline,))))
                sample = replace(guest, netin=netin, netout=netout)
                self.process.part.step(replace(look, mono=look.mono + 60,
                                               view=replace(look.view, guests=(sample,))))
                idle = self.process.part.idle[0]
                self.assertEqual((idle.rate, idle.idle_s), (None, None))
                look = replace(look, mono=look.mono + 120)

    def test_a_guest_that_was_started_anew_resets_the_clock(self) -> None:
        self.run_for(300)
        guest = self.world.guests[DESKTOP]
        self.world.shutdown_guest(guest, PERSON, 60)     # somebody stops it...
        self.world.advance(120)
        self.world.start_guest(guest, PERSON)            # ...and starts it anew
        self.world.advance(60)
        self.process.tick()
        self.assertIsNone(self.process.part.idle[0].rate)
        self.assertIn('says nothing, so it may be in use', self.why())
        self.run_for(350)
        self.assertEqual(self.asked('shutdown'), [])
        self.run_for(500, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])

    def test_a_gap_between_the_readings_resets_the_clock(self) -> None:
        self.run_for(300)
        self.world.advance(3600)      # hostnap was not looking; the readings are too old to compare
        self.process.tick()
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('says nothing, so it may be in use', self.why())
        self.run_for(700, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])


class WhenTheGuestWillNotGo(IdleCase):
    def test_a_denied_shutdown_records_its_reason_and_leaves_the_guest_running(self) -> None:
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/shutdown', 'status', status=403)
        self.assertTrue(self.run_for(900, lambda: bool(self.events('guest-stop-failed'))))
        [event] = self.events('guest-stop-failed')
        self.assertIn('403', event)
        self.assertEqual(self.details('guest-stop-failed', 'guest'), [DESKTOP])
        self.assertEqual(self.asked('shutdown'), [])
        self.assertTrue(self.world.guests[DESKTOP].running)

    def test_a_guest_that_ignores_the_request_is_never_forced(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        self.run_for(700, lambda: self.asked('shutdown'))
        self.assertEqual(self.asked('shutdown'), [DESKTOP])
        self.run_for(150, lambda: len(self.events('guest-stop-failed')) == 1)
        self.assertEqual(self.events('guest-stop-failed'), [
            'Guest 4002 (desktop) was asked to, but did not shut down. hostnap tries again later.'])
        self.assertEqual(self.details('guest-stop-failed', 'final'), [False])
        self.assertEqual(self.details('guest-stop-failed', 'key'), ['guest-stop:4002'])
        self.world.guests[DESKTOP].ignores_shutdown = False
        self.run_for(300, lambda: not self.world.guests[DESKTOP].running)
        self.assertEqual(self.world.entries('guest.killed'), [])
        self.assertEqual(self.intents(), [])
        self.assertEqual(self.keys('fault-cleared'), self.details('guest-stop-failed', 'key'),
                         'or the alert stays open')

    def test_a_guest_that_never_goes_is_left_to_the_owner_in_the_end(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        with unittest.mock.patch.object(idle_stop, 'RETRY_S', (60.0,)):
            self.run_for(1200, lambda: len(self.events('guest-stop-failed')) == 2)
        self.assertIn('leaves it to you', self.events('guest-stop-failed')[-1])
        self.assertEqual(self.details('guest-stop-failed', 'final'), [False, True])
        asks = len(self.asked('shutdown'))
        self.run_for(900)
        self.assertEqual(len(self.asked('shutdown')), asks, 'it is not asked again')
        self.assertTrue(self.world.guests[DESKTOP].running)
        self.world.guests[DESKTOP].ignores_shutdown = False    # its owner asks it themselves now
        self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
        self.world.advance(120)
        self.run_for(120)
        self.assertEqual(self.intents(), [], 'the end is learned from the guest all the same')

    def test_a_request_that_never_left_is_tried_again(self) -> None:
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/shutdown', 'refuse')
        self.run_for(900, lambda: not self.world.guests[DESKTOP].running)
        self.assertEqual(self.asked('shutdown'), [DESKTOP])       # the one that did leave
        self.assertEqual(self.events('guest-stop-failed'), [], 'a request that never left is no trouble')
        self.assertEqual(self.intents(), [])

    def test_a_lost_answer_does_not_make_a_second_request(self) -> None:
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/shutdown', 'lose_reply')
        # the guest stops while the answer is being lost; the next look learns of it
        self.run_for(900, lambda: not self.world.guests[DESKTOP].running and not self.intents())
        self.assertEqual(self.asked('shutdown'), [DESKTOP])       # the guest did get the request
        self.assertEqual(self.events('guest-stop-failed'), [])
        self.assertEqual(self.intents(), [])

    def test_a_new_run_gets_a_full_set_of_tries(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        with unittest.mock.patch.object(idle_stop, 'RETRY_S', (60.0,)):
            self.run_for(900, lambda: len(self.events('guest-stop-failed')) == 1)
            self.world.guests[DESKTOP].ignores_shutdown = False    # its owner may stop it now
            self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
            self.world.advance(120)
            self.assertFalse(self.world.guests[DESKTOP].running)
            self.world.guests[DESKTOP].ignores_shutdown = True
            self.world.start_guest(self.world.guests[DESKTOP], PERSON)
            self.world.advance(60)
            self.run_for(1200, lambda: len(self.events('guest-stop-failed')) == 3)
        self.assertEqual(self.details('guest-stop-failed', 'final'), [False, False, True])
        self.assertTrue(self.world.guests[DESKTOP].running)
        self.assertEqual(self.intents(), [DESKTOP], 'the new run gave up on its own')

    def test_a_guest_that_is_used_again_loses_its_intent(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        self.run_for(700, lambda: self.asked('shutdown'))
        self.assertEqual(self.intents(), [DESKTOP])
        self.claim_names(DESKTOP)                       # the guest is claimed while it was asked
        self.run_for(200, lambda: self.intents() == [])
        self.assertEqual(self.intents(), [], 'the use ended the idle run')
        self.assertEqual(self.events('fault-cleared'), [
            'This is over: Guest 4002 (desktop) is in use again.'])

    def test_a_given_up_guest_gets_a_new_run_when_it_is_used_again(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        with unittest.mock.patch.object(idle_stop, 'RETRY_S', (60.0,)):
            self.run_for(1200, lambda: len(self.events('guest-stop-failed')) == 2)
        self.assertEqual(self.details('guest-stop-failed', 'final'), [False, True])
        self.assertEqual(self.intents(), [DESKTOP])
        self.assertTrue(self.world.guests[DESKTOP].running)
        self.claim_names(DESKTOP)                       # a sign of use ends the giving up
        self.run_for(120, lambda: self.intents() == [])
        self.assertEqual(self.intents(), [])
        self.do(claims.release, 'c-idle')
        asks = len(self.asked('shutdown'))
        self.run_for(900, lambda: len(self.asked('shutdown')) > asks)
        self.assertEqual(len(self.asked('shutdown')), asks + 1, 'the new run asks again')


class TheOwnersProgram(IdleCase):
    """An on-demand guest that has fallen idle, with the owner's program before the stop."""

    verdict = 0       # the exit code of the program: 0 is "done", anything else the failure

    def start(self) -> None:
        self.simulation = simulate(self.world)

        def program(argv, stdin, env):
            self.world.note(Actor.CONTROLLER, 'hook.ran', env.get('HOSTNAP_GUEST', ''))
            return Finished(self.verdict, '', '')

        self.simulation.runner.programs['hook'] = program
        self.process = Process(self.simulation.ports(), self.path, self.simulation.pve.tokens[0],
                               self.mode, HOOKED, with_hooks=True)

    def hook_rows(self) -> list[str]:
        with self.process.store.read() as tx:
            return sorted(row['key'] for row in tx.query("SELECT key FROM meta WHERE key LIKE 'hook:%'"))

    def test_the_hook_runs_before_the_intent_is_saved(self) -> None:
        """Until the program has passed, nothing is saved and nobody is told of an ask. The ask is
        in the next tick, which looks at the host again before it acts."""
        self.assertTrue(self.run_for(900, lambda: bool(self.world.entries('hook.ran'))))
        self.assertEqual(self.intents(), [])
        self.assertEqual(self.asked('shutdown'), [])
        self.assertEqual(self.events('guest-idle-stop'), [])
        self.assertTrue(self.run_for(120, lambda: self.asked('shutdown')))
        order = [one.what for one in self.world.ledger]
        self.assertLess(order.index('hook.ran'), order.index('guest.shutdown'))

    def test_a_failing_hook_leaves_the_guest_running(self) -> None:
        """As a request that was refused: the guest is not stopped, nothing is told of an ask, and
        the trouble is on the failed-ask path."""
        self.verdict = 1
        self.assertTrue(self.run_for(900, lambda: bool(self.events('guest-stop-failed'))))
        self.assertEqual(self.asked('shutdown'), [])
        self.assertEqual(self.events('guest-idle-stop'), [])
        self.assertEqual(self.intents(), [DESKTOP], 'the intent remembers the failed ask')
        self.assertTrue(self.world.guests[DESKTOP].running)
        self.assertIn('Your hook "idle-gate"', self.events('guest-stop-failed')[0])

    def test_a_person_who_arrives_while_the_hook_runs_is_seen_before_the_request(self) -> None:
        """The tick after the program looks again: the guest is in use, and is not asked."""
        def program(argv, stdin, env):
            self.world.person_arrives(DESKTOP)
            return Finished(0, '', '')

        self.simulation.runner.programs['hook'] = program
        self.assertTrue(self.run_for(900, lambda: bool(self.world.entries('person.arrives'))))
        self.world.advance(60)                      # the next look is a minute later
        self.run_for(600)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertIn('in use', self.why())

    def test_a_verdict_is_for_one_idle_run_only(self) -> None:
        """The program passed, and then a person used the guest, so it was not asked. When the guest
        falls idle again, the program runs again before it is asked."""
        def program(argv, stdin, env):
            self.world.note(Actor.CONTROLLER, 'hook.ran', env.get('HOSTNAP_GUEST', ''))
            if len(self.world.entries('hook.ran')) == 1:
                self.world.person_arrives(DESKTOP)
            return Finished(0, '', '')

        self.simulation.runner.programs['hook'] = program
        self.assertTrue(self.run_for(900, lambda: bool(self.world.entries('person.arrives'))))
        self.world.advance(60)
        self.run_for(300)
        self.assertEqual(self.asked('shutdown'), [])
        self.world.person_leaves(DESKTOP)
        self.assertTrue(self.run_for(3600, lambda: bool(self.asked('shutdown'))))
        self.assertEqual(len(self.world.entries('hook.ran')), 2, 'the old verdict was used for a new run')

    def test_the_records_go_when_the_stop_is_settled(self) -> None:
        self.assertTrue(self.run_for(900, lambda: bool(self.asked('shutdown'))))
        self.assertTrue(self.hook_rows(), 'the record of the ask stands while the guest goes')
        self.run_for(600, lambda: self.intents() == [])
        self.assertEqual(self.intents(), [])
        self.assertEqual(self.hook_rows(), [])


class Restarts(IdleCase):
    def test_a_restart_does_not_ask_a_guest_twice(self) -> None:
        self.run_for(700, lambda: self.asked('shutdown'))
        self.restart()
        self.world.advance(10)          # the request is on its way; the guest has not stopped yet
        self.run_for(120)
        self.assertEqual(self.asked('shutdown'), [DESKTOP])
        self.assertFalse(self.world.guests[DESKTOP].running)
        self.assertEqual(self.intents(), [])

    def test_a_restart_gives_a_new_window_before_asking_again(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        self.run_for(700, lambda: self.asked('shutdown'))
        self.run_for(150, lambda: len(self.events('guest-stop-failed')) == 1)
        self.restart()
        self.run_for(800, lambda: len(self.asked('shutdown')) >= 2)
        self.assertEqual(len(self.events('guest-stop-failed')), 1, 'it was told once already')
        self.assertTrue(self.world.guests[DESKTOP].running)

    def test_a_restart_after_giving_up_leaves_the_guest_to_the_owner(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        with unittest.mock.patch.object(idle_stop, 'RETRY_S', (60.0,)):
            self.run_for(1200, lambda: len(self.events('guest-stop-failed')) == 2)
        asks, events = len(self.asked('shutdown')), len(self.events('guest-stop-failed'))
        self.restart()
        self.run_for(900)
        self.assertEqual((len(self.asked('shutdown')), len(self.events('guest-stop-failed'))),
                         (asks, events))
        self.assertTrue(self.world.guests[DESKTOP].running)


class ObserveAndRecord(IdleCase):
    mode = Mode.OBSERVE

    def test_observe_mode_records_what_it_would_do_and_sends_nothing(self) -> None:
        self.run_for(900)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertEqual(self.intents(), [])
        self.assertTrue(self.world.guests[DESKTOP].running)
        self.assertEqual([(one.vmid, one.state) for one in self.process.part.idle], [(DESKTOP, 'idle')])

    def test_observe_mode_tells_once_per_idle_run_what_it_would_have_done(self) -> None:
        self.run_for(900)
        self.assertEqual(self.events('would-idle-stop'), [
            'Guest 4002 (desktop) would have been asked to shut down now: it has not been '
            'used for 10 minutes. hostnap only observes.'])
        self.assertEqual(self.details('would-idle-stop', 'guest'), [DESKTOP])
        self.run_for(900)
        self.assertEqual(len(self.events('would-idle-stop')), 1, 'once per idle run')
        self.world.person_arrives(DESKTOP)               # use ends what hostnap told
        self.run_for(120)
        self.world.person_leaves(DESKTOP)
        self.run_for(900)
        self.assertEqual(len(self.events('would-idle-stop')), 2, 'the new idle run tells again')
        self.assertEqual(self.asked('shutdown'), [])


if __name__ == '__main__':
    unittest.main()
