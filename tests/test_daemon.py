"""hostnapd: its threads, its end, and what systemd and the log get to hear.

``Site`` is a simulated world that runs fast in real time, so that a night takes a second and the
threads of the daemon really run side by side.
"""
from __future__ import annotations

import errno
import fcntl
import io
import json
import logging
import os
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import fields, replace
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest import mock

from hostnap import daemon as daemon_module
from hostnap import holds
from hostnap.client import Client
from hostnap.config import Config, ControllerConfig, parse
from hostnap.daemon import (
    DONE,
    FAILED,
    NOTICE,
    REFUSED,
    Daemon,
    EventLog,
    LineFormatter,
    NoRepeats,
    Pulse,
    StateLock,
    Systemd,
    find_state_dir,
    main,
    set_up_logging,
    state_dir_problem,
    status_line,
    write_heartbeat,
)
from hostnap.engine import Drill, NextWake, Reason, Snapshot
from hostnap.model import BadConfig, HostnapError, Kind, Mode, Phase, Power, Refused
from hostnap.sim.controller import SimPorts, simulate
from hostnap.sim.crash import ControllerDied, Cut, Lifeline, When, guard_store
from hostnap.sim.invariants import check, check_settled
from hostnap.sim.labs import small_lab
from hostnap.sim.world import World
from hostnap.store import Store, StoreBusy, Tx
from hostnap.wiring import App, assemble, simulated_ports
from tests.test_engine_support import BASE, GUESTS, IPMI, config

SPEED = 400.0
PATIENCE_S = 15.0
MEMORY = Path('/dev/shm')       # a disk that needs no time to sync, where there is one


def until(condition: Callable[[], object], what: str, within_s: float = PATIENCE_S) -> None:
    end = time.monotonic() + within_s
    while not condition():
        if time.monotonic() > end:
            raise AssertionError(f'{what}: not within {within_s:.0f} s')
        time.sleep(0.003)


class NoServer:
    """In the place of the API."""

    def __init__(self, app: App) -> None:
        self.calls: list[str] = []

    def start(self) -> None:
        self.calls.append('start')

    def stop(self) -> None:
        self.calls.append('stop')


class InTurn:
    """Lets the threads into the world one after another, and brings it up to the present first."""

    def __init__(self, inner: object, site: Site) -> None:
        self._inner, self._site = inner, site

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._inner, name)
        if not callable(found):
            return found

        def call(*args: Any, **options: Any) -> Any:
            with self._site.present():
                return found(*args, **options)
        return call


class Fate(Lifeline):
    """Dies at the first effect with this word in its name. Counting effects would not do: with real
    threads their order differs from run to run."""

    def __init__(self, world: World, word: str = '', when: When = When.BEFORE) -> None:
        super().__init__(world)
        self._word, self._when = word, when

    def count(self, name: str) -> When | None:
        if self.cut is None and self._word and self._word in name and not self.dead:
            self.cut = Cut(len(self.effects) + 1, self._when)
        return super().count(name)


class Site:
    """A host that sleeps and wakes, and the disk of its controller."""

    def __init__(self, folder: Path, settings: Config | None = None, *, awake: bool = True,
                 speed: float = SPEED) -> None:
        self.config = settings or config(idle='5m', wake='linger = "1m"')
        self.folder = folder
        self.speed = speed
        self.world = small_lab(awake=awake)
        self.world.plug = None
        self.simulation = simulate(self.world)
        self.life = Fate(self.world)
        self._lock = threading.RLock()
        self._began = time.monotonic()
        self._start = self.world.now

    @contextmanager
    def present(self) -> Iterator[None]:
        with self._lock:
            if not self.world.inside_event:     # as a request that lands after its process has died
                self.world.advance_to(max(self.world.now,
                                          self._start + (time.monotonic() - self._began) * self.speed))
            yield

    def prove(self) -> None:
        """As if a drill had passed and the owner had armed hostnap."""
        app = assemble(self.config, simulated_ports(self.simulation, self.config), state_dir=self.folder)
        with app.store.tx() as tx:
            tx.put('drill', {'state': 'passed', 'at': tx.now, 'who': 'test',
                             'fingerprint': app.panel.fingerprint})
            tx.put('countdown', tx.now)
            tx.put('power_proofs', {'bmc': {'identity': app.panel.driver.identity, 'on': tx.now,
                                            'off': tx.now}})
            tx.set_mode(Mode.ARMED)
        app.close()

    def daemon(self, fate: tuple[str, When] = ('', When.BEFORE), **options: Any) -> Daemon:
        self.life = Fate(self.world, *fate)
        shared = self.simulation.ports()
        ports = SimPorts(**{one.name: InTurn(getattr(shared, one.name), self) for one in fields(SimPorts)})
        found = Daemon(self.config, simulated_ports(self.simulation, self.config, self.life.guard(ports)),
                       **{'state_dir': self.folder, 'make_server': NoServer, 'speed': self.speed, **options})
        guard_store(found.app.store, self.life)
        self.world.controller_runs = True
        return found


class Running:
    """A daemon whose main thread is a thread of the test."""

    def __init__(self, daemon: Daemon) -> None:
        self.daemon = daemon
        self.code: int | None = None
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name='main')
        self._thread.start()

    def _run(self) -> None:
        try:
            self.code = self.daemon.run()
        except BaseException as error:
            self.error = error

    @property
    def phase(self) -> Phase:
        return self.daemon.app.engine.snapshot.phase

    @property
    def is_over(self) -> bool:
        return not self._thread.is_alive()

    def demand(self) -> None:
        with self.daemon.app.store.tx() as tx:
            holds.demand(tx, 'cli', 'a test', explicit=True, person=True)
        self.daemon.app.engine.nudge()

    def causes(self) -> list[str]:
        with self.daemon.app.store.read() as tx:
            return [event.cause for event in tx.latest_events(1000)][::-1]

    def wait(self) -> int | None:
        self._thread.join(PATIENCE_S)
        if not self.is_over:
            raise AssertionError('the daemon has not ended')
        return self.code

    def stop(self) -> int | None:
        self.daemon.stop()
        return self.wait()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = self.temporary_folder()
        # Every record is formatted, as in the real log.
        self.lines = io.StringIO()
        handler = logging.StreamHandler(self.lines)
        handler.setFormatter(LineFormatter(journal=False))
        root = logging.getLogger()
        before, level = root.handlers[:], root.level
        root.handlers[:] = [handler]
        root.setLevel(logging.INFO)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.handlers.__setitem__, slice(None), before)

    def temporary_folder(self) -> Path:
        folder = tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None)
        self.addCleanup(folder.cleanup)
        return Path(folder.name)

    def run_daemon(self, daemon: Daemon) -> Running:
        running = Running(daemon)
        self.addCleanup(lambda: running.is_over or running.stop())
        return running

    @property
    def log(self) -> str:
        return self.lines.getvalue()


class FakeSystemd:
    """The socket that systemd listens on. The kernel keeps only a few messages, so it is read all the
    time."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / 'notify'
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.bind(str(self.path))
        self.heard: list[str] = []
        self._thread = threading.Thread(target=self._listen)
        self._thread.start()

    def _listen(self) -> None:
        while (message := self._sock.recv(65536)) != b'the end':
            self.heard += message.decode().split('\n')

    def close(self) -> None:
        Systemd(str(self.path)).tell('the end')
        self._thread.join()
        self._sock.close()


# --- whole nights -------------------------------------------------------------------------------

class Nights(Case):
    def test_the_host_sleeps_and_wakes_through_the_real_threads(self) -> None:
        site = Site(self.folder)
        site.prove()
        running = self.run_daemon(site.daemon())
        until(lambda: running.phase is Phase.ASLEEP, 'asleep')
        with site.present():
            self.assertFalse(site.world.chassis_on)
        running.demand()
        until(lambda: running.phase is Phase.AWAKE and running.daemon.app.engine.snapshot.ready, 'awake')
        until(lambda: 'would' not in running.causes() and self.settled(site), 'the guests are back')
        with site.present():
            check(site.world)
        causes = running.causes()
        self.assertEqual(running.stop(), DONE)
        self.assertLess(causes.index('controller-started'), causes.index('drain-started'))
        self.assertLess(causes.index('drain-started'), causes.index('asleep'))
        for line in ('info: controller-started: hostnapd', 'info: asleep: ', 'info: controller-stopped: '):
            self.assertEqual(self.log.count(line), 1, line)
        self.assertNotIn('error', self.log)

    def settled(self, site: Site) -> bool:
        with site.present():
            try:
                check_settled(site.world, GUESTS)
            except AssertionError:
                return False
        return True

    def test_a_kill_at_any_moment_needs_nobody_afterwards(self) -> None:
        """At the moments that matter most. The sweep over every single effect is in
        test_engine_crash; here the threads are real."""
        fates = [('qemu/4001/status/shutdown', When.MIDDLE), ('lxc/4101/status/shutdown', When.AFTER),
                 ('nodes/titan/status', When.BEFORE), ('nodes/titan/status', When.MIDDLE),
                 ('nodes/titan/status', When.AFTER), ('ipmitool', When.BEFORE), ('ipmitool', When.MIDDLE),
                 ('store', When.AFTER)]
        folders = [self.temporary_folder() for _ in fates]
        with ThreadPoolExecutor(8) as pool:
            for fate, kills in zip(fates, pool.map(self.night_with_a_kill, fates, folders), strict=True):
                with self.subTest(fate=fate):
                    self.assertEqual(kills, 1)

    def night_with_a_kill(self, fate: tuple[str, When], folder: Path) -> int:
        site = Site(folder, speed=200.0)
        site.prove()
        running = [Running(site.daemon(fate))]
        kills = 0

        def alive() -> Running:
            nonlocal kills
            if site.life.dead:
                kills += 1
                running[-1].wait()
                # A dead process has no locks and no open files.
                running[-1].daemon._lock.release()
                Store.close(running[-1].daemon.app.store)
                running.append(Running(site.daemon()))
            return running[-1]

        def reaches(phase: Phase) -> bool:
            with suppress(ControllerDied):
                return alive().phase is phase
            return False

        def asks() -> bool:
            with suppress(ControllerDied):
                alive().demand()
                return True
            return False
        try:
            until(lambda: reaches(Phase.ASLEEP), f'asleep after {fate}', 40)
            until(asks, 'asked')
            until(lambda: reaches(Phase.AWAKE) and self.settled(site), f'awake after {fate}', 40)
            with site.present():
                check(site.world)
        finally:
            with suppress(ControllerDied):
                running[-1].stop()
        return kills

    def test_stopping_and_starting_changes_nothing_on_the_host(self) -> None:
        site = Site(self.folder)
        site.prove()
        for phase in (Phase.AWAKE, Phase.DRAINING, Phase.ASLEEP):
            running = self.run_daemon(site.daemon())
            until(lambda running=running, phase=phase: running.phase is phase, str(phase))
            effects = len([one for one in site.life.effects if one.startswith(('pve', 'run'))])
            began = time.monotonic()
            running.daemon.stop()
            self.assertEqual(running.wait(), DONE)
            self.assertLess(time.monotonic() - began, 3)
            later = [one for one in site.life.effects if one.startswith(('pve', 'run'))][effects:]
            # The tick it was in may have taken its one step.
            self.assertLessEqual(len(later), 1, later)
            self.assertFalse([one for one in threading.enumerate()
                              if one.name in ('engine', 'alerts') or one.name.startswith('power-')])
        with site.present():
            check(site.world)
            self.assertFalse(site.world.chassis_on)


# --- systemd ------------------------------------------------------------------------------------

class Notifying(Case):
    def test_ready_comes_after_the_first_tick_and_stopping_at_the_end(self) -> None:
        systemd = FakeSystemd(self.folder)
        self.addCleanup(systemd.close)
        site = Site(self.folder)
        first_tick = threading.Event()
        daemon = site.daemon(systemd=Systemd(str(systemd.path), 0.06))
        tick = daemon.app.engine.tick

        def slow_tick() -> float:
            first_tick.wait(PATIENCE_S)
            return tick()
        daemon.app.engine.tick = slow_tick
        running = self.run_daemon(daemon)
        # Nothing but the time itself asks for these: the engine has not come back even once.
        until(lambda: systemd.heard.count('WATCHDOG=1') > 5, 'signs of life')
        self.assertNotIn('READY=1', systemd.heard)
        self.assertIn('EXTEND_TIMEOUT_USEC=30000000', systemd.heard)
        first_tick.set()
        until(lambda: 'READY=1' in systemd.heard, 'ready')
        until(lambda: any('titan is awake' in one for one in systemd.heard), 'a status')
        seen = systemd.heard.count('WATCHDOG=1')
        until(lambda: systemd.heard.count('WATCHDOG=1') > seen + 5, 'more signs of life')
        running.stop()
        until(lambda: 'STOPPING=1' in systemd.heard, 'the end')
        heard = systemd.heard
        self.assertEqual(heard.count('READY=1'), 1)
        self.assertGreater(heard.index('STOPPING=1'), heard.index('READY=1'))
        self.assertNotIn('READY=1', heard[heard.index('STOPPING=1'):])
        self.assertNotIn('WATCHDOG=1', heard[heard.index('STOPPING=1'):])

    def test_an_engine_that_hangs_gets_no_watchdog_message_and_ends_the_daemon(self) -> None:
        systemd = FakeSystemd(self.folder)
        self.addCleanup(systemd.close)
        site = Site(self.folder)
        daemon = site.daemon(systemd=Systemd(str(systemd.path), 0.03))
        daemon.app = replace(daemon.app, tick_limit_s=0.3)
        let_go = threading.Event()
        self.addCleanup(let_go.set)
        daemon.app.engine.tick = lambda: let_go.wait(PATIENCE_S) and 0.0
        with mock.patch.object(daemon_module, 'STOP_WAIT_S', 0.2):
            running = self.run_daemon(daemon)
            self.assertEqual(running.wait(), FAILED)
        self.assertFalse(daemon.is_over)        # main ends the process without waiting for it
        self.addCleanup(daemon.app.store.close)
        self.assertIn('The engine has not come back for 0 s', self.log)
        until(lambda: 'STOPPING=1' in systemd.heard, 'the end')
        heard = systemd.heard
        self.assertNotIn('READY=1', heard)
        self.assertNotIn('WATCHDOG=1', heard[heard.index('STOPPING=1'):])

    def test_a_slow_tick_and_a_long_pause_have_their_time(self) -> None:
        """A tick may take as long as the configuration allows, however long the engine has worked well.
        A pause may take a little longer than planned, but not for ever."""
        daemon = Site(self.folder).daemon()
        promised: list[float] = []
        daemon._pulse.expect_within = promised.append
        ticks, pauses = [], []

        def tick() -> float:
            ticks.append(promised[-1])
            return 5.0 * daemon._speed

        def wait(seconds: float) -> None:
            pauses.append((seconds, promised[-1]))
            time.sleep(0.003)
        daemon.app.engine.tick, daemon.app.engine.wait = tick, wait
        running = self.run_daemon(daemon)
        until(lambda: len(pauses) > 2, 'some ticks')
        running.stop()
        self.assertEqual(set(ticks), {daemon.app.tick_limit_s})
        self.assertEqual(set(pauses), {(5.0, 5.0 + daemon_module.LATE_S)})

    def test_what_systemd_could_not_take_is_said_again_until_it_has(self) -> None:
        """Without READY it would end a daemon that works, and it is busy when the machine starts."""
        said: list[tuple[str, ...]] = []

        def tell(*messages: str) -> bool:
            said.append(messages)
            return sum('READY=1' in one for one in said) > 2
        running = self.run_daemon(Site(self.folder).daemon(systemd=mock.Mock(watchdog_s=0.03, tell=tell)))
        until(lambda: sum('READY=1' in one for one in said) == 3, 'three attempts')
        until(lambda: said.count(('WATCHDOG=1',)) > 20, 'more reports')
        running.stop()
        self.assertEqual(sum('READY=1' in one for one in said), 3)

    def test_without_a_watchdog_nobody_is_told_of_one(self) -> None:
        systemd = FakeSystemd(self.folder)
        self.addCleanup(systemd.close)
        running = self.run_daemon(Site(self.folder).daemon(systemd=Systemd(str(systemd.path))))
        until(lambda: 'READY=1' in systemd.heard, 'ready')
        running.stop()
        until(lambda: 'STOPPING=1' in systemd.heard, 'the end')
        self.assertNotIn('WATCHDOG=1', systemd.heard)

    def test_the_pulse_ends_when_the_engine_is_overdue(self) -> None:
        now = 0.0
        pulse = Pulse(lambda: now)
        self.assertTrue(pulse.beats)
        pulse.expect_within(10)
        now = 10.0
        self.assertTrue(pulse.beats)
        now = 10.1
        self.assertFalse(pulse.beats)
        pulse.expect_within(1)
        self.assertTrue(pulse.beats)

    def test_the_environment_is_read_once_and_not_left_for_children(self) -> None:
        environ = {'NOTIFY_SOCKET': '@hostnap-test', 'WATCHDOG_USEC': '30000000',
                   'WATCHDOG_PID': str(os.getpid()), 'PATH': '/bin'}
        found = Systemd.from_environment(environ)
        self.assertEqual(found.watchdog_s, 30)
        self.assertEqual(environ, {'PATH': '/bin'})
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.bind('\0hostnap-test')
            sock.settimeout(1)
            found.tell('READY=1', 'STATUS=fine')
            self.assertEqual(sock.recv(100), b'READY=1\nSTATUS=fine')
        found.tell('nobody listens any more')

    def test_without_systemd_nothing_is_sent(self) -> None:
        with mock.patch.object(socket, 'socket', side_effect=AssertionError('a socket was opened')):
            self.assertTrue(Systemd.from_environment({}).tell('WATCHDOG=1'))     # nothing to repeat

    def test_the_watchdog_of_another_process_or_none_is_not_ours(self) -> None:
        for environ in ({'WATCHDOG_USEC': '1000', 'WATCHDOG_PID': str(os.getpid() + 1)},
                        {'WATCHDOG_USEC': '0'}, {'WATCHDOG_USEC': 'soon'}, {}):
            self.assertIsNone(Systemd.from_environment(dict(environ)).watchdog_s)


class StatusLine(unittest.TestCase):
    def snapshot(self, phase: Phase, **changes: Any) -> Snapshot:
        return replace(Snapshot(0.0, 'titan', Mode.ARMED, phase, '', '', 0.0, None, False, False, Power.ON,
                                'Nothing can tell.', ''), **{'looked_at': 0.0, **changes})

    def reason(self, text: str, counts: bool = True) -> Reason:
        return Reason(Kind.IN_USE, 'key', text, 0.0, counts, None)

    def test_every_phase_has_a_sentence(self) -> None:
        for phase in Phase:
            self.assertIn('titan', status_line(self.snapshot(phase)))
            self.assertTrue(status_line(self.snapshot(phase)).endswith('.'))

    def test_a_drill_is_not_called_observing(self) -> None:
        drill = Drill('running', 1.0, 'ada', 'x')
        wake = NextWake(time.time() + 3600, 'schedule:evening')
        self.assertEqual(
            status_line(self.snapshot(Phase.ASLEEP, mode=Mode.OBSERVE, drill=drill, next_wake=wake)),
            'titan is off for a drill, which wakes it again in a moment.')
        self.assertEqual(
            status_line(self.snapshot(Phase.DRAINING, mode=Mode.OBSERVE, drill=drill, step='Waiting.')),
            'titan is going down for a drill, which wakes it again. Waiting.')
        self.assertEqual(
            status_line(self.snapshot(Phase.POWERING_OFF, mode=Mode.OBSERVE, drill=drill, step='Waiting.',
                                      last_failure='atlas refused it.')),
            'titan is switching off for a drill, which wakes it again. Waiting.')

    def test_a_look_that_failed_is_not_sold_as_news(self) -> None:
        line = status_line(self.snapshot(Phase.AWAKE, looked_at=-900.0, problem='The look failed.'))
        self.assertEqual(line, 'hostnap cannot check titan at the moment. Trouble: The look failed.')

    def test_it_says_how_far_a_sleep_or_wake_is(self) -> None:
        line = status_line(self.snapshot(Phase.DRAINING, step='Waiting for media (4001) to shut down.'))
        self.assertEqual(line, 'titan is going to sleep. Waiting for media (4001) to shut down.')

    def test_it_says_why_the_host_is_awake(self) -> None:
        self.assertEqual(status_line(self.snapshot(Phase.AWAKE, reasons=(
            self.reason('Somebody\nworks.'), self.reason('Tolerated.', counts=False)))),
            'titan is awake. Somebody works.')
        self.assertEqual(status_line(self.snapshot(Phase.AWAKE, reasons=(self.reason('One.'),) * 2)),
                         'titan is awake. One. There is one more reason.')
        self.assertEqual(status_line(self.snapshot(Phase.AWAKE, reasons=(self.reason('One.'),) * 4)),
                         'titan is awake. One. There are 3 more reasons.')
        self.assertRegex(status_line(self.snapshot(Phase.AWAKE, sleeps_at=time.time() + 60)),
                         r'^titan is awake and not used\. It may sleep at \d\d:\d\d\.$')

    def test_observing_comes_first_and_trouble_is_not_hidden(self) -> None:
        line = status_line(self.snapshot(Phase.AWAKE, mode=Mode.OBSERVE, virtual_sleep=1.0,
                                         problem='The disk is full.'))
        self.assertEqual(line, 'Only observing. titan is not used and would be asleep now. '
                               'Trouble: The disk is full.')

    def test_a_sleeping_host_names_its_next_wake(self) -> None:
        wake = NextWake(time.time() + 3 * 86400, 'schedule:evening')
        self.assertRegex(status_line(self.snapshot(Phase.ASLEEP, next_wake=wake)),
                         r'^titan is asleep\. It is to wake on \w+ at \d\d:\d\d\.$')


# --- trouble ------------------------------------------------------------------------------------

class Trouble(Case):
    def test_a_thread_that_dies_ends_the_daemon_with_an_error(self) -> None:
        for name in ('engine', 'alerts', 'power-bmc'):
            with self.subTest(thread=name):
                folder = self.temporary_folder()
                daemon = Site(folder).daemon()
                secret = SystemExit('the password is hunter2')
                refresh = daemon.app.panel.refresh
                if name == 'engine':
                    daemon.app.engine.tick = mock.Mock(side_effect=secret)
                elif name == 'alerts':
                    daemon.app.alerts.deliver = mock.Mock(side_effect=secret)
                else:
                    daemon.app.panel.refresh = partial(self.fails_for_the_bmc, refresh, secret)
                running = self.run_daemon(daemon)
                self.assertEqual(running.wait(), FAILED)
                self.assertIn(f'critical: hostnapd ends because of a mistake. The thread "{name}" has failed',
                              self.log)
                self.assertNotIn('hunter2', self.log)
                with self.reopened(folder) as store, store.read() as tx:
                    told = tx.latest_events(1, 'tick-failed')
                    self.assertIn(f'The thread "{name}" has failed', told[0].text)

    @staticmethod
    def fails_for_the_bmc(refresh: Callable[[str], None], error: BaseException, name: str) -> None:
        if name == 'bmc':
            raise error
        refresh(name)

    @contextmanager
    def reopened(self, folder: Path) -> Iterator[Store]:
        store = Store(folder / 'hostnap.sqlite3', Site(folder).simulation.clock)
        yield store
        store.close()

    def test_a_daemon_that_fails_again_and_again_alerts_once(self) -> None:
        site = Site(self.folder, awake=False)       # its end must be noticed while the host sleeps, too
        site.prove()
        for _ in range(3):
            daemon = site.daemon()
            daemon.app.engine.tick = mock.Mock(side_effect=SystemExit)
            self.assertEqual(self.run_daemon(daemon).wait(), FAILED)
        running = self.run_daemon(site.daemon())
        self.assertEqual(running.causes().count('tick-failed'), 1)
        self.assertNotIn('fault-cleared', running.causes())
        until(lambda: 'fault-cleared' in running.causes(), 'the end of the trouble')

    def test_a_damaged_record_does_not_keep_hostnap_from_waking_the_host(self) -> None:
        """Every start finds it again, so a daemon that ends over it would never wake the host."""
        def bad_event(tx: Tx) -> None:
            tx.event('demand', 'A power cut has damaged this one.')
            tx.execute("UPDATE events SET detail = '{'")

        def alerts_of_a_later_version(tx: Tx) -> None:
            tx.put('alerts', {'seq': 0, 'open': {}, 'said': {}, 'unheard_of': 1})
        for damage in (bad_event, alerts_of_a_later_version):
            with self.subTest(damage=damage.__name__):
                folder = self.temporary_folder()
                site = Site(folder, awake=False)
                site.prove()
                store = Store(folder / 'hostnap.sqlite3', site.simulation.clock)
                with store.tx() as tx:
                    damage(tx)
                store.close()
                for _ in range(2):
                    running = self.run_daemon(site.daemon())
                    running.demand()
                    until(lambda running=running: running.phase is Phase.AWAKE, 'awake')
                    self.assertEqual(running.stop(), DONE)

    def test_what_fails_around_the_ticks_is_told_once_and_ends_nothing(self) -> None:
        daemon = Site(self.folder).daemon()
        broken = {name: mock.Mock(side_effect=ValueError('hunter2')) for name in ('deliver', 'open', 'write')}
        daemon.app.alerts.deliver, daemon.app.alerts.open = broken['deliver'], broken['open']
        daemon._events.write = broken['write']
        running = self.run_daemon(daemon)
        until(lambda: all(one.call_count > 3 for one in broken.values()), 'more attempts')
        self.assertEqual(running.causes().count('tick-failed'), 3)
        self.assertEqual(running.stop(), DONE)
        for work in ('deliver alerts', 'write all events to this log', f'write {self.folder}/hostnap.prom'):
            self.assertIn(f'error: hostnapd could not {work}', self.log)
        self.assertNotIn('hunter2', self.log)
        # Its absence is the sign for a monitor, now that no alert gets out.
        self.assertFalse((self.folder / 'hostnap.prom').exists())

    def test_a_broken_log_during_cancellation_does_not_stop_guest_recovery(self) -> None:
        site = Site(self.folder)
        site.prove()
        daemon = site.daemon()
        site.world.guests[4101].shutdown_s = 150.0
        write_events = daemon._events.write
        broken = threading.Event()

        def write() -> None:
            if daemon.app.engine.snapshot.phase is Phase.RESTORING:
                broken.set()
                raise BrokenPipeError('the log stream closed')
            write_events()

        with mock.patch.object(daemon._events, 'write', side_effect=write):
            running = self.run_daemon(daemon)
            until(lambda: not site.world.guests[4001].running, 'the first guest stopped')
            running.demand()
            until(broken.is_set, 'the broken log was used during recovery')
            until(lambda: 'restored' in running.causes(), 'restored despite the broken log')
            self.assertTrue(all(site.world.guests[vmid].running for vmid in GUESTS))
            self.assertEqual(site.world.entries('host.shutdown'), [])
            self.assertEqual(running.stop(), DONE)

    def test_a_file_for_the_monitor_that_cannot_be_written_is_no_mistake_of_hostnap(self) -> None:
        running = self.run_daemon(Site(self.folder).daemon(heartbeat_dir=self.folder / 'missing'))
        until(lambda: 'for your monitoring' in self.log, 'the warning')
        self.assertEqual(running.stop(), DONE)
        self.assertIn('warning: hostnapd could not write', self.log)
        self.assertIn('for your monitoring: No such file or directory', self.log)
        self.assertNotIn('tick-failed', self.log)       # nobody gets an alert for it

    def test_a_part_that_does_not_end_properly_does_not_disturb_the_others(self) -> None:
        class Stubborn(NoServer):
            def stop(self) -> None:
                raise ValueError('hunter2')
        site = Site(self.folder)
        running = self.run_daemon(site.daemon(make_server=Stubborn))
        self.assertEqual(running.stop(), DONE)
        self.assertIn('warning: The API did not end properly (ValueError at', self.log)
        self.assertNotIn('hunter2', self.log)
        self.assertEqual(self.run_daemon(site.daemon()).stop(), DONE)

    def test_the_first_failure_is_the_one_that_is_told(self) -> None:
        daemon = Site(self.folder).daemon()
        daemon._fail('The cause.')
        daemon._fail('What followed.')
        self.assertEqual(self.run_daemon(daemon).wait(), FAILED)
        self.assertIn('critical: hostnapd ends because of a mistake. The cause.', self.log)
        self.assertNotIn('What followed.', self.log)

    def test_a_stop_waits_for_the_tick_that_is_under_way(self) -> None:
        daemon = Site(self.folder).daemon()
        begun, tick, ended = threading.Event(), daemon.app.engine.tick, []

        def slow_tick() -> float:
            begun.set()
            time.sleep(0.2)
            ended.append(tick())
            return ended[-1]
        daemon.app.engine.tick = slow_tick
        running = self.run_daemon(daemon)
        begun.wait(PATIENCE_S)
        self.assertEqual(running.stop(), DONE)
        self.assertTrue(ended)
        self.assertTrue(daemon.is_over)
        self.assertNotIn('A step still waits', self.log)

    def test_the_end_of_the_thread_of_the_api_ends_the_daemon(self) -> None:
        running = self.run_daemon(Site(self.folder).daemon())
        until(lambda: 'controller-started' in self.log, 'started')
        threading.Thread(target=lambda: 1 // 0, name='api').start()
        self.assertEqual(running.wait(), FAILED)
        self.assertIn('The thread "api" has failed (ZeroDivisionError at', self.log)

    ANSWER = ('[answer]\ninterface = "answer0"\nmanagement = "vmbr0"\nlan_cidr = "192.0.2.0/24"\n'
              '[[answer.address]]\naddress = "192.0.2.20"\n'
              '[[front]]\nkind = "tcp"\nname = "proxmox"\nlisten = "127.0.0.1:18017"\n'
              'target = "192.0.2.20:8006"\nallow = ["192.0.2.0/24"]\n')

    def answering(self, systemd: FakeSystemd) -> Daemon:
        """At the pace of real time, because the answerer ticks by the real clock."""
        self.addCleanup(systemd.close)
        return Site(self.folder, config(more=self.ANSWER), speed=1.0).daemon(
            systemd=Systemd(str(systemd.path), 0.06))

    def test_the_end_of_the_capture_ends_the_daemon_and_the_signs_of_life(self) -> None:
        dying = threading.Event()

        class Net:
            """The claim interface, until its socket dies."""
            def __init__(self, inner: Any) -> None:
                self.inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self.inner, name)

            def recv(self, timeout_s: float = 1.0) -> bytes | None:
                if dying.wait(0.02):
                    raise HostnapError('the capture socket died')
                return None

        systemd = FakeSystemd(self.folder)
        daemon = self.answering(systemd)
        daemon.app.answer._net = Net(daemon.app.answer._net)
        running = self.run_daemon(daemon)
        ticks = daemon.app.answer
        until(lambda: ticks._last_tick is not None and 'READY=1' in systemd.heard, 'the answerer at work')
        seen = systemd.heard.count('WATCHDOG=1')
        until(lambda: systemd.heard.count('WATCHDOG=1') > seen + 5, 'signs of life while it captures')
        dying.set()
        self.assertEqual(running.wait(), FAILED)
        self.assertIn('The thread "answer-capture" has failed', self.log)
        until(lambda: 'STOPPING=1' in systemd.heard, 'the end')
        self.assertNotIn('WATCHDOG=1', systemd.heard[systemd.heard.index('STOPPING=1'):])

    def test_an_answerer_that_hangs_ends_the_daemon(self) -> None:
        daemon = self.answering(FakeSystemd(self.folder))
        daemon.app.answer._last_tick = float('-inf')
        daemon.app.answer.tick = lambda: None
        self.assertEqual(self.run_daemon(daemon).wait(), FAILED)
        self.assertIn('The answerer has not ticked for more than 10 s', self.log)

    def test_a_front_whose_thread_dies_is_noticed_but_one_client_is_not_enough(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(('', 0))
            port = sock.getsockname()[1]
        front = f'[[front]]\nkind = "wol"\nname = "desk"\nmacs = ["00:00:5E:00:53:42"]\nports = [{port}]\n' \
                'allow = ["192.0.2.0/24"]'
        running = self.run_daemon(Site(self.folder, config(more=front)).daemon())
        until(lambda: 'controller-started' in self.log, 'started')
        until(lambda: not running.daemon.app.fronts.listeners[0].problem, 'the front listens')

        def die() -> None:
            raise ValueError('hunter2')
        visit = threading.Thread(target=die, name='front-desk-visit')
        visit.start()
        visit.join()
        self.assertIn('error: The thread "front-desk-visit" has failed (ValueError at', self.log)
        self.assertFalse(running.is_over)
        listener = threading.Thread(target=die, name='front-desk')
        listener.start()
        self.assertEqual(running.wait(), FAILED)
        self.assertNotIn('hunter2', self.log)

    def test_a_power_source_that_cannot_be_read_costs_a_reading_and_not_the_daemon(self) -> None:
        daemon = Site(self.folder).daemon()
        daemon.app.panel.refresh = mock.Mock(side_effect=ValueError('hunter2'))
        running = self.run_daemon(daemon)
        until(lambda: daemon.app.panel.refresh.call_count > 6, 'more readings')
        self.assertEqual(running.stop(), DONE)
        self.assertIn('Reading the power source "bmc" failed (ValueError at', self.log)
        self.assertNotIn('hunter2', self.log)

    def test_an_api_that_cannot_start_ends_the_daemon_and_frees_everything(self) -> None:
        class Taken(NoServer):
            def start(self) -> None:
                raise OSError(98, 'Address already in use')
        site = Site(self.folder)
        running = self.run_daemon(site.daemon(make_server=Taken))
        running.wait()
        self.assertIsInstance(running.error, HostnapError)
        self.assertEqual(str(running.error), 'The API cannot be opened: Address already in use.')
        self.assertEqual(self.run_daemon(site.daemon()).stop(), DONE)

    def test_a_missing_disk_does_not_stop_hostnap_from_waking_the_host(self) -> None:
        site = Site(self.folder / 'missing-disk' / 'state', awake=False)
        running = self.run_daemon(site.daemon())
        # Which drill has passed is among the lost records, so "off" is not believed; it still wakes.
        until(lambda: 'Only observing. It is not certain' in status_line(running.daemon.app.engine.snapshot),
              'looked')
        running.demand()
        until(lambda: running.phase is Phase.AWAKE, 'awake')
        self.assertFalse(running.daemon.app.store.durable)
        self.assertEqual(running.stop(), DONE)
        self.assertIn('cannot be locked: No such file or directory.', self.log)
        self.assertIn(f'error: hostnap cannot write to {self.folder}/missing-disk/state/', self.log)
        self.assertFalse((self.folder / 'missing-disk').exists())


class PowerLooks(Case):
    def test_power_is_read_often_while_something_is_in_progress(self) -> None:
        """A controller step of 5 s and a check of 60 s: the pause between two looks shows which."""
        site = Site(self.folder, awake=False)
        site.prove()
        running = self.run_daemon(site.daemon())
        until(lambda: running.phase is Phase.ASLEEP and not running.daemon.app.engine.snapshot.busy, 'asleep')
        looks: list[tuple[float, bool]] = []
        refresh = running.daemon.app.panel.refresh

        def noted(name: str) -> None:
            if name == 'bmc':
                looks.append((time.monotonic() * site.speed, running.daemon.app.engine.snapshot.busy))
            refresh(name)
        running.daemon.app.panel.refresh = noted
        until(lambda: len(looks) > 5, 'quiet looks')
        quiet = [after[0] - before[0] for before, after in pairwise(looks[1:])]
        self.assertGreater(min(quiet), 50)
        looks.clear()
        running.demand()
        until(lambda: running.phase is Phase.AWAKE, 'awake')
        busy = [after[0] - before[0] for before, after in pairwise(looks)
                if before[1] and after[1]]
        self.assertGreater(len(busy), 5)
        self.assertLess(sorted(busy)[len(busy) // 2], 30)


    def looks_of(self, daemon: Daemon) -> list[float]:
        """When the BMC is read, in seconds of a real clock."""
        looks: list[float] = []
        refresh = daemon.app.panel.refresh

        def noted(name: str) -> None:
            looks.append(time.monotonic())
            refresh(name)
        daemon.app.panel.refresh = noted
        return looks

    def pausing(self, busy: bool, **options: Any) -> Daemon:
        """Its engine always says the same, and its pauses are as long as the configuration allows."""
        site = Site(self.folder, **options)
        site.config = replace(site.config, controller=replace(
            site.config.controller, check_every_s=300.0, step_every_s=60.0))
        daemon = site.daemon()
        daemon.app.engine.snapshot = replace(daemon.app.engine.snapshot, busy=busy)
        daemon.app.engine.tick = lambda: 300.0
        return daemon

    def test_a_reading_never_gets_too_old_to_count(self) -> None:
        """It counts for 150 s, and the owner may have the engine look only every 300 s."""
        daemon = self.pausing(busy=False)
        looks = self.looks_of(daemon)
        self.run_daemon(daemon)
        until(lambda: len(looks) > 6, 'looks')
        gaps = sorted(after - before for before, after in pairwise(looks))
        self.assertLess(gaps[len(gaps) // 2] * SPEED, 120)

    def test_power_is_read_at_once_when_something_begins(self) -> None:
        daemon = self.pausing(busy=False, speed=1.0)        # a pause takes a whole minute here
        looks = self.looks_of(daemon)
        self.run_daemon(daemon)
        until(lambda: daemon._ticked and looks, 'the first look')
        time.sleep(0.05)
        before = len(looks)
        daemon.app.engine.snapshot = replace(daemon.app.engine.snapshot, busy=True)
        daemon.app.engine.nudge()
        until(lambda: len(looks) > before, 'another look', 5)


# --- the lock and the files ---------------------------------------------------------------------

class Files(Case):
    def test_a_second_daemon_is_refused_with_a_clear_sentence(self) -> None:
        site = Site(self.folder)
        first = site.daemon()
        with self.assertRaises(Refused) as refusal:
            site.daemon()
        self.assertEqual(str(refusal.exception),
                         f'Another hostnapd (process {os.getpid()}) already works with {self.folder}.')
        self.run_daemon(first).stop()
        self.run_daemon(site.daemon()).stop()

    def test_a_full_disk_does_not_prevent_the_start(self) -> None:
        """The lock needs no room. Only the number of the process in it does."""
        with mock.patch.object(os, 'pwrite', side_effect=OSError(errno.ENOSPC, 'No space left on device')):
            daemon = Site(self.folder).daemon()
        with self.assertRaisesRegex(Refused, r'^Another hostnapd already works with'):
            StateLock(self.folder).keep()
        self.assertEqual(self.run_daemon(daemon).stop(), DONE)

    def test_a_lock_that_cannot_be_had_is_no_other_daemon_and_leaves_nothing_open(self) -> None:
        lock, before = StateLock(self.folder), len(os.listdir('/proc/self/fd'))
        with mock.patch.object(fcntl, 'flock', side_effect=OSError(errno.ENOLCK, 'No locks available')):
            lock.keep()
            self.assertFalse(lock.held)
            with self.assertRaisesRegex(HostnapError, 'hostnapd.lock cannot be used: No locks available'):
                lock.insist()
        self.assertEqual(len(os.listdir('/proc/self/fd')), before)
        lock.insist()       # does not wait as keep does
        self.assertTrue(lock.held)
        lock.release()

    def test_a_database_is_not_used_without_the_lock(self) -> None:
        """A file that hostnapd may not open would do the same, but these tests may run as root."""
        site = Site(self.folder)
        site.prove()
        victim = self.folder / 'victim'
        victim.write_text('untouched')
        (self.folder / 'hostnapd.lock').symlink_to(victim)
        with self.assertRaises(HostnapError) as refusal:
            site.daemon()
        self.assertIn(f'{self.folder}/hostnapd.lock cannot be used: ', str(refusal.exception))
        self.assertIn('delete this file', refusal.exception.hint)
        self.assertEqual(victim.read_text(), 'untouched')
        (self.folder / 'hostnapd.lock').unlink()
        self.assertEqual(self.run_daemon(site.daemon()).stop(), DONE)

    def test_a_disk_that_appears_later_is_not_used_without_the_lock(self) -> None:
        (self.folder / 'new' / 'state').mkdir(parents=True, mode=0o700)
        (self.folder / 'new' / 'state' / 'hostnapd.lock').symlink_to('nowhere')
        running = self.run_daemon(Site(self.folder / 'disk' / 'state').daemon())
        until(lambda: running.phase is Phase.AWAKE, 'awake')
        (self.folder / 'new').rename(self.folder / 'disk')
        self.assertEqual(running.wait(), FAILED)
        self.assertIn('hostnapd.lock cannot be used: ', self.log)

    def test_the_lock_is_taken_later_if_the_disk_was_missing(self) -> None:
        folder = self.folder / 'disk' / 'state'
        lock = StateLock(folder)
        lock.keep()
        self.assertFalse(lock.held)
        folder.parent.mkdir()
        lock.keep()
        self.assertFalse(lock.held)     # not at every tick
        with mock.patch.object(daemon_module, 'RELOCK_S', 0):
            lock.keep()
        self.assertTrue(lock.held)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        with self.assertRaises(Refused):
            StateLock(folder).keep()
        lock.release()

    def test_a_disk_that_appears_later_is_locked_and_used(self) -> None:
        disk = self.folder / 'disk'
        site = Site(disk / 'state')
        with mock.patch.object(daemon_module, 'RELOCK_S', 0):
            running = self.run_daemon(site.daemon())
            until(lambda: running.phase is Phase.AWAKE, 'awake')
            self.assertFalse(running.daemon.app.store.durable)
            disk.mkdir()
            until(lambda: running.daemon.app.store.durable, 'the return to the disk')
            with self.assertRaises(Refused):
                StateLock(disk / 'state').keep()
            self.assertEqual(running.stop(), DONE)

    def test_a_disk_that_another_daemon_uses_by_now_ends_this_one(self) -> None:
        disk = self.folder / 'disk'
        with mock.patch.object(daemon_module, 'RELOCK_S', 0):
            running = self.run_daemon(Site(disk / 'state').daemon())
            until(lambda: running.phase is Phase.AWAKE, 'awake')
            other = StateLock(self.folder / 'state')
            other.keep()
            self.addCleanup(other.release)
            disk.symlink_to(self.folder)
            self.assertEqual(running.wait(), FAILED)
        self.assertIn('already works with', self.log)

    def test_a_daemon_that_could_not_be_built_leaves_the_lock_free(self) -> None:
        site = Site(self.folder)
        with self.assertRaises(ZeroDivisionError):
            site.daemon(make_server=lambda app: 1 // 0)
        with mock.patch.object(daemon_module, 'assemble', side_effect=ZeroDivisionError), \
                self.assertRaises(ZeroDivisionError):
            site.daemon()
        self.assertEqual(self.run_daemon(site.daemon()).stop(), DONE)

    def test_a_state_directory_that_others_can_change_is_refused(self) -> None:
        self.folder.chmod(0o770)
        with self.assertRaisesRegex(BadConfig, 'can be changed by other users'):
            StateLock(self.folder).keep()

    def test_files_are_private_except_the_one_for_the_monitor(self) -> None:
        old = os.umask(0)       # the modes must not depend on it
        self.addCleanup(os.umask, old)
        running = self.run_daemon(Site(self.folder).daemon())
        until(lambda: (self.folder / 'hostnap.prom').exists(), 'the heartbeat')
        modes = {one.name: stat.S_IMODE(one.stat().st_mode) for one in self.folder.iterdir()
                 if not one.name.endswith('.new')}
        running.stop()
        self.assertEqual(modes.pop('hostnap.prom'), 0o644)
        self.assertGreaterEqual(set(modes), {'hostnap.sqlite3', 'hostnapd.lock'})
        self.assertEqual(set(modes.values()), {0o600})

    def test_the_public_heartbeat_contains_only_the_monitoring_fields(self) -> None:
        daemon = Site(self.folder).daemon()
        self.addCleanup(daemon.app.close)
        private = 'private reason, claim note and failure'
        snapshot = daemon.app.engine.snapshot
        daemon.app.engine.snapshot = replace(
            snapshot, cause=private, last_failure=private, power_text=private,
            reasons=(Reason(Kind.IN_USE, 'claim:example', private, snapshot.at, True, None,
                            {'note': private}),),
            next_wake=NextWake(snapshot.at + 3600, private))
        daemon._write_heartbeat()
        path = self.folder / 'hostnap.prom'
        pairs = [line.split() for line in path.read_text().splitlines() if not line.startswith('#')]
        self.assertEqual({key for key, _ in pairs}, {
            'hostnap_last_tick_timestamp_seconds', 'hostnap_asleep_on_purpose',
            'hostnap_open_alerts', 'hostnap_next_wake_timestamp_seconds'})
        self.assertNotIn(private, path.read_text())

    def test_the_heartbeat_is_replaced_as_a_whole_and_follows_no_link(self) -> None:
        path = self.folder / 'hostnap.prom'
        write_heartbeat(path, 'one\n')
        old = os.umask(0o077)       # that of the daemon
        self.addCleanup(os.umask, old)
        write_heartbeat(path, 'two\n')
        self.assertEqual(path.read_text(), 'two\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        victim = self.folder / 'victim'
        victim.write_text('untouched')
        path.with_name('hostnap.prom.new').symlink_to(victim)
        with self.assertRaises(OSError):
            write_heartbeat(path, 'three\n')
        self.assertEqual(victim.read_text(), 'untouched')

    def test_where_the_state_lives(self) -> None:
        text = BASE.format(idle='5m', check='60s', power=IPMI, sleep='', wake='', more='', role='service')
        written = parse(text.replace('[controller]', '[controller]\nstate_dir = "/srv/hostnap"'))
        systemd = {'STATE_DIRECTORY': '/var/lib/private/hostnap:/other'}
        self.assertEqual(find_state_dir(written, systemd), Path('/srv/hostnap'))
        self.assertEqual(find_state_dir(parse(text), systemd), Path('/var/lib/private/hostnap'))
        self.assertEqual(find_state_dir(parse(text), {}), Path('/var/lib/hostnap'))


# --- the log ------------------------------------------------------------------------------------

class Logging(Case):
    def record(self, text: str, level: int = logging.INFO, name: str = 'hostnap', **more: Any) -> Any:
        return logging.LogRecord(name, level, __file__, 1, text, None, more.get('exc_info'))

    def test_one_line_with_the_priority_of_the_journal(self) -> None:
        journal = LineFormatter(journal=True)
        for level, priority in ((logging.DEBUG, 7), (logging.INFO, 6), (NOTICE, 5), (logging.WARNING, 4),
                                (logging.ERROR, 3), (logging.CRITICAL, 2)):
            self.assertEqual(journal.format(self.record('a\n<0>b\x1b[2J', level)), f'<{priority}>a <0>b [2J')
        self.assertEqual(LineFormatter(journal=False).format(self.record('text')), 'info: text')

    def test_the_text_of_an_exception_stays_out(self) -> None:
        try:
            raise ValueError('hunter2')
        except ValueError:
            line = LineFormatter(journal=False).format(self.record('It failed', exc_info=sys.exc_info()))
        self.assertRegex(line, r'^info: It failed \(ValueError at test_daemon\.py:\d+\)$')

    def test_a_complaint_is_written_once_an_hour_and_every_event_is_written(self) -> None:
        now = 0.0
        once = NoRepeats(lambda: now)
        self.assertTrue(once.filter(self.record('broken')))
        now = 3599.0
        self.assertFalse(once.filter(self.record('broken')))
        self.assertTrue(once.filter(self.record('something else')))
        now = 3600.0
        self.assertTrue(once.filter(self.record('broken')))
        for _ in range(2):
            self.assertTrue(once.filter(self.record('asleep', name='hostnap.events')))

    def test_events_are_written_once_with_their_severity_and_without_details(self) -> None:
        store = Store(self.folder / 'hostnap.sqlite3', Site(self.folder).simulation.clock)
        self.addCleanup(store.close)
        with store.tx() as tx:
            tx.event('asleep', 'An old one.')
        events = EventLog(store, float('inf'))
        with store.tx() as tx:
            tx.event('lease-acquired', 'ann keeps the host on.', {'lease': 'secret-id'})
            tx.event('disarmed', 'ann disarmed hostnap.')
            tx.event('wake-failed', 'titan did not wake up.')
        events.write()
        events.write()
        self.assertEqual(self.log.splitlines(), [
            'info: lease-acquired: ann keeps the host on.', 'notice: disarmed: ann disarmed hostnap.',
            'warning: wake-failed: titan did not wake up.'])

    def test_no_id_that_entitles_reaches_the_journal_or_systemd(self) -> None:
        """Whoever knows the id of a claim can give it back, and more people read the journal than may do
        that. The name of whoever asked for the host is such an id if it was a claim."""
        claim, lease = 'c-0123456789abcdef01234567', 'l-0123456789abcdef01234567'
        store = Store(self.folder / 'hostnap.sqlite3', Site(self.folder).simulation.clock)
        self.addCleanup(store.close)
        events = EventLog(store, float('inf'))
        with store.tx() as tx:
            tx.event('demand', f'claim:{claim} asked for the host: training')
            tx.event('demand', f'ben asked for the host: as for {lease}')
        events.write()
        snapshot = StatusLine().snapshot(Phase.AWAKE, reasons=(
            StatusLine().reason(f'claim:{claim} asked for the host: training'),))
        for text in (self.log, status_line(snapshot)):
            self.assertIn('A claim on a graphics card asked for the host: training', text)
            self.assertNotIn(claim, text)
            self.assertNotIn(lease, text)

    def test_neither_a_busy_database_nor_damaged_details_cost_a_line(self) -> None:
        store = Store(self.folder / 'hostnap.sqlite3', Site(self.folder).simulation.clock)
        self.addCleanup(store.close)
        events = EventLog(store, float('inf'))
        with store.tx() as tx:
            tx.event('asleep', 'One.')
            tx.execute("UPDATE events SET detail = '{'")
        with mock.patch.object(Tx, 'events_after', side_effect=StoreBusy('Busy.')), \
                self.assertRaises(StoreBusy):
            events.write()
        events.write()
        self.assertEqual(self.log.splitlines()[0], 'info: asleep: One.')

    def test_a_new_database_with_lower_numbers_is_read_from_its_beginning(self) -> None:
        clock = Site(self.folder).simulation.clock
        old = Store(self.folder / 'old.sqlite3', clock)
        self.addCleanup(old.close)
        events = EventLog(old, float('inf'))
        clock.jump(-3600)       # the clock was wrong when the new one was made
        new = Store(self.folder / 'new.sqlite3', clock)
        self.addCleanup(new.close)
        events._store = new
        events.write()
        self.assertIn('store-created', self.log)

    def test_only_the_journal_gets_priorities_and_complaints_are_not_repeated(self) -> None:
        for own, line in ((True, '<4>Broken.\n'), (False, 'warning: Broken.\n')):
            with self.subTest(journal=own), (self.folder / f'errors-{own}').open('w+') as file, \
                    mock.patch.object(sys, 'stderr', file):
                found = os.fstat(file.fileno())
                # Children inherit the variable even if their output goes somewhere else.
                set_up_logging({'JOURNAL_STREAM': f'{found.st_dev}:{found.st_ino if own else 1}'})
                for _ in range(2):
                    logging.getLogger('hostnap').warning('Broken.')
                file.seek(0)
                self.assertEqual(file.read(), line)

    def test_the_opening_of_the_database_is_in_the_log(self) -> None:
        self.run_daemon(Site(self.folder).daemon()).stop()
        self.assertEqual(self.log.count('store-created'), 1)


# --- the command --------------------------------------------------------------------------------

class Command(Case):
    """``main`` in this process, as far as it gets before the daemon runs."""

    def setUp(self) -> None:
        super().setUp()
        # main sets up the log of a process of its own.
        patch = mock.patch.object(daemon_module, 'set_up_logging')
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(os.umask, os.umask(0o022))
        self.path = self.folder / 'hostnap.toml'
        self.token, self.password = self.folder / 'token', self.folder / 'bmc'
        self.secret(self.token, 'hostnap@pve!controller=00000000-0000-0000-0000-000000000000')
        self.secret(self.password, 'hunter2')

    def secret(self, path: Path, text: str, mode: int = 0o600) -> None:
        path.write_text(text + '\n')
        path.chmod(mode)

    def write(self, more: str = '') -> None:
        text = BASE.format(idle='5m', check='60s', power=IPMI, sleep='', wake='', more=more, role='service')
        self.path.write_text(text.replace('/etc/hostnap', str(self.folder)))
        self.path.chmod(0o644)

    def check(self) -> tuple[int, str]:
        with mock.patch('sys.stdout', new_callable=io.StringIO) as out, \
                mock.patch('socket.socket.connect', side_effect=AssertionError('nobody is asked')), \
                mock.patch('subprocess.Popen', side_effect=AssertionError('nothing is started')):
            code = main(['--config', str(self.path), '--check'])
        return code, out.getvalue()

    def test_check_accepts_a_good_configuration_and_leaves_no_trace(self) -> None:
        self.write()
        before = sorted(self.folder.iterdir())
        code, out = self.check()
        self.assertEqual((code, self.log), (DONE, ''))
        self.assertIn(f'{self.path} is fine.', out)
        self.assertRegex(out, r'Note: .*notify.* is not set up')
        self.assertEqual(os.umask(0o022), 0o077)
        self.assertEqual(sorted(self.folder.iterdir()), before)

    def test_a_missing_or_bad_configuration_ends_with_a_clear_message(self) -> None:
        self.assertEqual(self.check()[0], REFUSED)
        self.assertIn('hostnap.toml', self.log)
        self.write('[hostt]\n[api]\nlisten = "nowhere"')
        self.assertEqual(self.check()[0], REFUSED)
        self.assertIn('hostt', self.log)
        self.assertIn('api.listen', self.log)       # all problems, not only the first
        self.assertNotIn('Traceback', self.log)

    def test_check_finds_a_place_where_no_records_can_be_kept(self) -> None:
        """hostnapd would start all the same, and nobody would learn why the host never sleeps."""
        records = self.folder / 'records'
        self.write()
        text = self.path.read_text()
        self.path.write_text(text.replace('[controller]', f'[controller]\nstate_dir = "{records}/here"'))
        code, out = self.check()
        self.assertEqual((code, out), (REFUSED, ''))
        self.assertIn(f'controller.state_dir cannot be used: {records}/here does not exist.', self.log)
        self.assertIn('sudo install -d -o hostnap', self.log)
        records.mkdir()
        self.assertEqual(self.check()[0], DONE)     # hostnapd makes the last folder itself
        self.assertEqual(list(records.iterdir()), [])

    def test_what_is_wrong_with_a_state_directory(self) -> None:
        folder = self.folder / 'state'
        self.assertIsNone(state_dir_problem(ControllerConfig().state_dir))      # systemd makes this one
        folder.write_text('')
        self.assertIn('is not a folder', str(state_dir_problem(folder)))
        folder.unlink()
        folder.mkdir(mode=0o700)
        self.assertIsNone(state_dir_problem(folder))
        folder.chmod(0o777)
        self.assertIn('can be changed by other users', str(state_dir_problem(folder)))
        folder.chmod(0o700)
        database = folder / 'hostnap.sqlite3'
        database.touch()
        for closed in (folder, database):       # root may write everywhere, so the rights are played here
            with self.subTest(closed.name), \
                    mock.patch('os.access', lambda path, mode, closed=closed: Path(path) != closed):
                self.assertIn(f'because of the rights of {closed}', str(state_dir_problem(folder)))

    def test_a_mistake_in_hostnap_itself_does_not_print_what_it_was_about(self) -> None:
        self.write()
        with mock.patch.object(daemon_module, 'load', side_effect=ValueError('hunter2')):
            self.assertEqual(self.check()[0], FAILED)
        self.assertRegex(self.log, r'^critical: hostnapd ends because of a mistake \(ValueError at .+\)\.')
        self.assertNotIn('hunter2', self.log)

    def test_a_secret_that_others_can_read_or_that_is_no_token_is_refused(self) -> None:
        self.write()
        self.path.chmod(0o666)
        self.assertEqual(self.check()[0], REFUSED)
        self.assertIn('can be changed by other users', self.log)
        self.path.chmod(0o644)
        self.secret(self.password, 'hunter2', 0o644)
        self.assertEqual(self.check()[0], REFUSED)
        self.assertIn('can be used by other users', self.log)
        self.secret(self.password, 'hunter2')
        self.secret(self.token, 'my-secret-token')
        self.assertEqual(self.check()[0], REFUSED)
        self.assertIn('The Proxmox API token is not usable.', self.log)
        self.assertNotIn('my-secret-token', self.log)
        self.assertNotIn('hunter2', self.log)


    def serve(self, daemon: mock.Mock) -> tuple[int, dict[int, Callable[..., None]], list[int]]:
        """``main`` with this daemon: its result, the signal handlers and hard ends of the process."""
        self.write()
        with mock.patch.object(daemon_module, 'Daemon', return_value=daemon), \
                mock.patch.object(signal, 'signal') as handlers, \
                mock.patch.object(logging, 'shutdown'), mock.patch.object(os, '_exit') as ends:
            code = main(['--config', str(self.path)], make_server=NoServer)
        return code, {one.args[0]: one.args[1] for one in handlers.call_args_list}, \
            [one.args[0] for one in ends.call_args_list]

    def test_signals_stop_it_and_a_hang_up_does_not(self) -> None:
        daemon = mock.Mock(is_over=True, run=mock.Mock(return_value=DONE))
        code, handlers, ends = self.serve(daemon)
        self.assertEqual((code, ends), (DONE, []))
        handlers[signal.SIGHUP](signal.SIGHUP, None)
        daemon.reload.assert_called_once_with()
        daemon.stop.assert_not_called()
        for number in (signal.SIGTERM, signal.SIGINT):
            daemon.stop.reset_mock()
            handlers[number](number, None)
            daemon.stop.assert_called_once_with()

    def test_a_tick_that_still_hangs_cannot_hold_the_process(self) -> None:
        daemon = mock.Mock(is_over=False, run=mock.Mock(return_value=FAILED))
        self.assertEqual(self.serve(daemon)[2], [FAILED])

    def test_the_exit_code_says_whether_a_restart_may_help(self) -> None:
        for error, expected in ((HostnapError('It broke.', 'Mend it.'), FAILED),
                                (Refused('It broke.', 'Mend it.'), REFUSED),
                                (BadConfig('It broke.', 'Mend it.'), REFUSED)):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.serve(mock.Mock(run=mock.Mock(side_effect=error)))[0], expected)
        self.assertEqual(self.log, 'error: It broke. Mend it.\n' * 3)

    def test_the_owner_chooses_how_much_is_logged(self) -> None:
        self.write()
        text = self.path.read_text()
        self.path.write_text(text.replace('[controller]', '[controller]\nlog_level = "error"'))
        self.assertEqual(self.check()[0], DONE)
        self.assertEqual(logging.getLogger().level, logging.ERROR)


class Child:
    """``main`` in a process of its own. A fork, because importing everything again takes seconds."""

    def __init__(self, folder: Path, environ: Mapping[str, str], arguments: Sequence[str]) -> None:
        self._output = folder / f'output-{time.monotonic_ns()}'
        self.code: int | None = None
        self.pid = os.fork()
        if self.pid == 0:
            try:
                file = os.open(self._output, os.O_WRONLY | os.O_CREAT)
                os.dup2(file, 1)
                os.dup2(file, 2)
                sys.stdout, sys.stderr = (os.fdopen(number, 'w', closefd=False) for number in (1, 2))
                os.environ.update(environ)
                self.code = main(arguments)
                logging.shutdown()
            finally:
                os._exit(99 if self.code is None else self.code)

    def poll(self) -> int | None:
        if self.code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            self.code = os.waitstatus_to_exitcode(status) if pid else None
        return self.code

    def send(self, number: int) -> None:
        os.kill(self.pid, number)

    def wait(self) -> tuple[int | None, str]:
        until(lambda: self.poll() is not None, 'the end of the process')
        return self.code, self._output.read_text()

    def end(self) -> None:
        if self.poll() is None:
            self.send(signal.SIGKILL)
            self.wait()


class Process(Case):
    """The real program with real ports and the real API. Nobody answers at the addresses of the host
    and its cluster, which are all on loopback."""

    def setUp(self) -> None:
        super().setUp()
        self.state = self.folder / 'state'
        self.systemd = FakeSystemd(self.folder)
        self.addCleanup(self.systemd.close)
        settings = BASE.format(idle='5m', check='60s', power=IPMI, sleep='', wake='', more='', role='service')
        for old, new in (('192.0.2.20', '127.0.3.20'), ('192.0.2.21', '127.0.3.21'),
                         ('atlas.example.net:8006', '127.0.3.10:8006'), ('/etc/hostnap', str(self.folder))):
            settings = settings.replace(old, new)
        self.client = Client(self.folder / 'api.sock')
        self.path = self.folder / 'hostnap.toml'
        self.path.write_text(f'{settings}\n[api]\nsocket = "{self.folder}/api.sock"\n')
        self.path.chmod(0o644)
        for name, text in (('token', 'hostnap@pve!controller=00000000-0000-0000-0000-000000000000'),
                           ('bmc', 'hunter2')):
            (self.folder / name).write_text(text)
            (self.folder / name).chmod(0o600)

    def start(self) -> Child:
        child = Child(self.folder, {
            'STATE_DIRECTORY': str(self.state), 'RUNTIME_DIRECTORY': str(self.folder),
            'NOTIFY_SOCKET': str(self.systemd.path), 'WATCHDOG_USEC': '3000000'},
            ['--config', str(self.path)])
        self.addCleanup(child.end)
        return child

    def ready(self, times: int) -> None:
        until(lambda: self.systemd.heard.count('READY=1') == times, 'ready')

    def test_its_life_from_the_start_to_a_kill_and_an_orderly_end(self) -> None:
        first = self.start()
        self.ready(1)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertIn('hostnap_last_tick_timestamp_seconds', (self.folder / 'hostnap.prom').read_text())

        self.assertTrue(self.client.healthy())
        self.assertEqual(stat.S_IMODE((self.folder / 'api.sock').stat().st_mode), 0o660)

        code, complaint = self.start().wait()
        self.assertEqual(code, REFUSED)
        self.assertIn(f'error: Another hostnapd (process {first.pid}) already works with', complaint)

        first.send(signal.SIGKILL)
        self.assertEqual(first.wait()[0], -signal.SIGKILL)
        third = self.start()        # the lock died with the first one
        self.ready(2)
        self.assertTrue(self.client.healthy())
        third.send(signal.SIGHUP)
        time.sleep(0.1)
        self.assertIsNone(third.poll())
        began = time.monotonic()
        third.send(signal.SIGTERM)
        code, written = third.wait()
        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual(code, DONE)
        self.assertIn('STOPPING=1', self.systemd.heard)
        self.assertIn('hostnapd does not reload its configuration', written)
        self.assertIn('info: controller-stopped: ', written)
        for line in written.splitlines():
            self.assertRegex(line, r'^(debug|info|notice|warning|error): ')
        self.assertNotIn('hunter2', written + json.dumps(self.systemd.heard))


if __name__ == '__main__':
    unittest.main()
