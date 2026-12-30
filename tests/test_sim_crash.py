"""Cutting a process off at every side effect. A small but correct controller must survive every
cut, and careless ones must be caught; otherwise the harness would prove nothing."""
import json
import sqlite3
import unittest
from contextlib import contextmanager, suppress
from dataclasses import replace

from hostnap.model import Phase, Unavailable
from hostnap.sim.controller import simulate
from hostnap.sim.crash import (
    Controller,
    ControllerDied,
    Cut,
    Lifeline,
    Outage,
    When,
    every_cut,
    guard_opening,
    guard_store,
)
from hostnap.sim.invariants import Broken, Hold, Recorded, Report, check, check_settled
from hostnap.sim.labs import small_lab
from hostnap.sim.truth import Actor
from hostnap.sim.world import START, HostState

API = '/api2/json/nodes/titan'
HEADERS = {'Authorization': 'PVEAPIToken=hostnap@pve!controller=5f1c1a52-0000-4000-8000-3d9c0c0a7e11'}


class ToyStore:
    """One JSON document in SQLite, changed only inside ``tx()`` like the real store. The database
    lives in memory for as long as somebody holds it open, which plays the part of the disk."""

    def __init__(self, name):
        self.db = sqlite3.connect(f'file:{name}?mode=memory&cache=shared', uri=True, isolation_level=None)
        self.db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, body TEXT)')

    @contextmanager
    def tx(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield self.db
            self._commit(self.db)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise

    def _commit(self, db):
        db.execute('COMMIT')

    def load(self):
        row = self.db.execute('SELECT body FROM state WHERE id = 1').fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, **changes):
        with self.tx() as db:
            db.execute('INSERT OR REPLACE INTO state VALUES (1, ?)', (json.dumps(self.load() | changes),))


class Toy:
    """Backs up one guest, puts the host to sleep once and wakes it five minutes later. Somebody
    always asks for the host just after the power-off was decided, which is too late. Like a real
    journal it knows the time of that decision only until the host is off."""

    looks_up_a_lost_start = True

    def __init__(self, ports, life, name):
        self.ports = ports
        self.store = guard_store(ToyStore(name), life)

    def ask(self, method, path, params=None):
        try:
            answer = self.ports.pve.request(method, API + path, params, headers=HEADERS, timeout_s=35)
        except Unavailable:
            return None
        return answer.body['data'] if answer.status == 200 else None

    def power(self, verb):
        result = self.ports.runner.run(
            ['ipmitool', '-I', 'lanplus', '-H', '192.0.2.21', '-U', 'hostnap', '-L', 'OPERATOR', '-E',
             'chassis', 'power', verb], env={'IPMITOOL_PASSWORD': 'bmc-example-password'})
        return {'Chassis Power is on\n': 'on', 'Chassis Power is off\n': 'off'}.get(result.out)

    def booted_at(self):
        status = self.ask('GET', '/status')
        return None if status is None else self.ports.clock.now() - status['uptime']

    def report(self):
        state = self.store.load()
        done, late = state.get('backup_done'), state.get('late')
        phase = Phase(state.get('phase', 'awake'))
        return Report(phase, state.get('deadline', 0.0),
                      attempts=(Recorded(state['backup'], done == 'ok'),) if done else (),
                      holds=(Hold('a late demand', late, late + 3 * 3600),) if late else (),
                      power_off_decided=state['requested'] if phase is Phase.POWERING_OFF else None)

    def tick(self):
        state = self.store.load()
        getattr(self, state.get('phase', 'awake'))(state, self.ports.clock.now())
        return 5.0

    def awake(self, state, now):
        if 'backup_done' not in state:
            self.back_up(state, now)
        elif 'slept' not in state and (booted_at := self.booted_at()) is not None:
            self.store.save(phase='draining', booted_at=booted_at, deadline=now + 600)

    def back_up(self, state, now):
        if 'intent' not in state:
            self.store.save(intent=now)
            self.start_backup()
        elif 'backup' not in state:
            if not self.looks_up_a_lost_start:
                self.start_backup()
                return
            found = self.ask('GET', '/tasks', {'source': 'all', 'typefilter': 'vzdump',
                                               'since': int(state['intent']) - 60})
            if found:
                self.store.save(backup=found[0]['upid'])
            elif found is not None and now - state['intent'] > 60:
                self.store.save(backup='none', backup_done='never started')
        else:
            task = self.ask('GET', f'/tasks/{state["backup"]}/status')
            if task is not None and task['status'] == 'stopped':
                self.store.save(backup_done='ok' if task['exitstatus'] == 'OK' else 'failed')

    def start_backup(self):
        upid = self.ask('POST', '/vzdump', {'vmid': '4001', 'storage': 'backup1'})
        if upid:
            self.store.save(backup=upid)

    def draining(self, state, now):
        for kind, vmid in (('qemu', 4001), ('lxc', 4101)):
            guest = self.ask('GET', f'/{kind}/{vmid}/status/current')
            if guest is None:
                if self.power('status') == 'off':
                    self.store.save(phase='asleep', wake_at=now + 300, slept=True)
                return
            if guest['status'] != 'stopped':
                self.ask('POST', f'/{kind}/{vmid}/status/shutdown', {'timeout': 180})
                return
        self.store.save(phase='powering_off', requested=now, sent=False, deadline=now + 600)

    def powering_off(self, state, now):
        if 'late' not in state:
            self.store.save(late=now)
        if self.power('status') == 'off':
            self.store.save(phase='asleep', wake_at=now + 300, slept=True)
            return
        booted_at = self.booted_at()
        if booted_at is not None and booted_at > state['booted_at'] + 30:
            self.store.save(phase='restoring', slept=True, deadline=now + 600)
        elif not state['sent']:
            self.ask('POST', '/status', {'command': 'shutdown'})
            self.store.save(sent=True)

    def asleep(self, state, now):
        if now >= state['wake_at'] or self.power('status') == 'on':
            self.store.save(phase='waking', deadline=now + 600)

    def waking(self, state, now):
        if self.power('status') == 'off':
            self.power('on')
        elif self.booted_at() is not None:
            self.store.save(phase='restoring', deadline=now + 600)

    def restoring(self, state, now):
        for kind, vmid in (('qemu', 4001), ('lxc', 4101)):
            guest = self.ask('GET', f'/{kind}/{vmid}/status/current')
            if guest is None:
                return
            if guest['status'] != 'running':
                self.ask('POST', f'/{kind}/{vmid}/status/start')
                return
        self.store.save(phase='awake')


class ForgetfulToy(Toy):
    """Starts the backup again when it does not know whether the first start arrived."""
    looks_up_a_lost_start = False


class HastyToy(Toy):
    """Switches the host off without looking at its guests or its jobs."""

    def awake(self, state, now):
        if 'slept' not in state:
            if 'intent' not in state:
                self.store.save(intent=now)
                self.start_backup()
            self.store.save(phase='powering_off', requested=now, sent=False, booted_at=self.booted_at() or 0,
                            deadline=now + 600)


class SelfishToy(Toy):
    """Does not care that somebody holds the host."""

    def report(self):
        lease = Hold('a lease', START, START + 24 * 3600)
        return replace(super().report(), holds=(lease,))


class Sweep(unittest.TestCase):
    def run_day(self, toy, *outages):
        simulation = simulate(small_lab())
        world = simulation.world
        disk = ToyStore('day')
        opened = [disk.db]

        def start(ports, life):
            process = toy(ports, life, 'day')
            opened.append(process.store.db)
            return process
        controller = Controller(simulation, start, Toy.tick, outages=outages,
                                watch=lambda process: check(world, process.report()))
        try:
            finished = controller.run(3 * 3600, until=lambda: (
                disk.load().get('phase') == 'awake' and disk.load().get('slept', False)
                and world.host_ready and all(world.guests[vmid].running for vmid in (4001, 4101))))
            disk_phase = disk.load()['phase']
        finally:
            for db in opened:
                db.close()
        self.assertTrue(finished, 'the day never came to an end')
        check_settled(world, [4001, 4101], Report(Phase(disk_phase)))
        return controller

    def test_an_undisturbed_day(self):
        controller = self.run_day(Toy)
        world = controller.simulation.world
        self.assertEqual(world.host.boots, 2)
        self.assertEqual(len(world.storages['backup1'].volumes), 1)
        self.assertGreater(len(controller.life.effects), 12)

    def test_every_cut_of_the_controller_and_of_both_ends_well(self):
        effects = len(self.run_day(Toy).life.effects)
        # One second is shorter than a request is on its way, so the new process meets it.
        for outage in ({'down_s': 1.0, 'reboots': False}, {'down_s': 30.0}, {'host_too': True}):
            for cut in every_cut(effects):
                with self.subTest(cut=cut, **outage):
                    controller = self.run_day(Toy, Outage(cut, **outage))
                    self.assertEqual((controller.deaths, controller.starts), (1, 2))

    def test_a_second_cut_soon_after_the_first(self):
        for first, second in ((2, 1), (6, 2), (13, 1), (17, 1)):
            for when in When:
                with self.subTest(first=first, second=second, when=when):
                    controller = self.run_day(Toy, Outage(Cut(first, when), host_too=True),
                                              Outage(Cut(second, when)))
                    self.assertEqual(controller.deaths, 2)

    def test_a_second_start_after_a_lost_answer_is_caught(self):
        effects = len(self.run_day(ForgetfulToy).life.effects)
        caught = []
        for cut in every_cut(effects):
            try:
                self.run_day(ForgetfulToy, Outage(cut))
            except Broken as problem:
                self.assertIn('started_twice', str(problem))
                caught.append(cut)
        self.assertIn(Cut(2, When.MIDDLE), caught, 'the start was on its way')
        self.assertIn(Cut(2, When.AFTER), caught)
        self.assertNotIn(Cut(2, When.BEFORE), caught)

    def test_switching_off_over_a_lease_is_caught(self):
        with self.assertRaisesRegex(Broken, 'hold_ignored.*a lease'):
            self.run_day(SelfishToy)

    def test_switching_off_over_a_running_backup_is_caught(self):
        with self.assertRaisesRegex(Broken, 'run_cut'):
            self.run_day(HastyToy)


class BetweenTwoProcesses(unittest.TestCase):
    def test_the_outage_lasts_as_long_as_asked_and_only_a_reboot_is_a_new_boot(self):
        for down_s in (1.0, 600.0):
            for reboots in (False, True):
                with self.subTest(down_s=down_s, reboots=reboots):
                    simulation = simulate(small_lab())
                    world, clock = simulation.world, simulation.clock
                    boot = clock.boot_id()
                    started, runs = [], []

                    def start(ports, life):
                        started.append(world.now)   # noqa: B023
                        return ports

                    def tick(ports):
                        ports.notifier.send('', '', {})
                        return 5.0
                    world.after(0.5, lambda: runs.append(world.controller_runs))    # noqa: B023
                    controller = Controller(simulation, start, tick, outages=[
                        Outage(Cut(1, When.BEFORE), down_s=down_s, reboots=reboots)])
                    controller.run(down_s + 60)
                    self.assertEqual(started[1] - started[0], down_s)
                    self.assertEqual(clock.boot_id() != boot, reboots)
                    self.assertEqual((runs, world.controller_runs), ([False], True))

    def test_a_power_cut_takes_the_host_with_it_if_asked(self):
        for host_too, state in ((True, HostState.OFF), (False, HostState.ON)):
            with self.subTest(host_too=host_too):
                simulation = simulate(small_lab())
                world = simulation.world
                seen = []
                controller = Controller(simulation, lambda ports, life: ports,
                                        lambda ports: ports.notifier.send('', '', {}) or 5.0,
                                        outages=[Outage(Cut(1, When.AFTER), host_too=host_too)])
                world.after(10, lambda: seen.append(world.host.state))      # noqa: B023
                controller.run(300)
                self.assertEqual(seen, [state])
                self.assertEqual((world.mains, world.host.state), (True, HostState.ON))

    def test_a_cut_that_takes_only_the_host_leaves_hostnap_running(self):
        for when, seen_by_the_request in ((When.BEFORE, HostState.OFF), (When.MIDDLE, HostState.ON),
                                          (When.AFTER, HostState.ON)):
            with self.subTest(when=when):
                simulation = simulate(small_lab())
                world, met, later = simulation.world, [], []

                def tick(ports):
                    ports.notifier.send('', '', {})
                    return 5.0
                simulation.notifier.send = lambda *message: met.append(world.host.state)    # noqa: B023
                world.after(4.0, lambda: later.append((world.host.state, world.mains)))     # noqa: B023
                controller = Controller(simulation, lambda ports, life: ports, tick, outages=[
                    Outage(Cut(1, when), down_s=60, host_only=True)])
                controller.run(300)
                self.assertIs(met[0], seen_by_the_request)
                self.assertEqual(later, [(HostState.OFF, False)])
                self.assertEqual((controller.cuts, controller.deaths, controller.starts), (1, 0, 1))
                self.assertEqual((world.mains, world.host.state, len(met)), (True, HostState.ON, 60))
                self.assertAlmostEqual(controller.power_is_back, START + 60, delta=2.1)

    def test_an_outage_after_one_that_only_the_host_has_felt_counts_from_there(self):
        simulation = simulate(small_lab())
        controller = Controller(simulation, lambda ports, life: ports,
                                lambda ports: ports.notifier.send('', '', {}) or 5.0, outages=[
                                    Outage(Cut(3, When.BEFORE), host_only=True), Outage(Cut(4, When.AFTER)),
                                    Outage(Cut(2, When.AFTER)), Outage(Cut(100, When.AFTER))])
        controller.run(200)
        # 7 messages of the first process, 2 of the second, and the rest from the third.
        self.assertEqual((controller.cuts, controller.deaths, controller.starts), (3, 2, 3))
        self.assertEqual(len(simulation.notifier.sent) - len(controller.life.effects), 7 + 2)
        controller.no_more_outages()
        controller.run(600)
        self.assertEqual(controller.cuts, 3)

    def test_an_outage_that_is_called_off_does_not_come_later(self):
        simulation = simulate(small_lab())
        controller = Controller(simulation, lambda ports, life: ports,
                                lambda ports: ports.notifier.send('', '', {}) or 1.0,
                                outages=[Outage(Cut(1, When.MIDDLE), host_only=True)])
        controller.run(1)
        controller.no_more_outages()
        controller.run(60)
        self.assertEqual((controller.cuts, simulation.world.host.state), (0, HostState.ON))

    def test_a_correct_controller_may_find_out_after_a_long_outage(self):
        simulation = simulate(small_lab())
        world = simulation.world
        looks = []

        def tick(ports):
            if world.now > START + 100:
                ports.notifier.send('', '', {})
            result = ports.runner.run(
                ['ipmitool', '-I', 'lanplus', '-H', '192.0.2.21', '-U', 'hostnap', '-L', 'OPERATOR', '-E',
                 'chassis', 'power', 'status'], env={'IPMITOOL_PASSWORD': 'bmc-example-password'})
            looks.append('off' in result.out)
            return 11.0

        def phase():
            return Phase.ASLEEP if looks[-2:] == [True, True] else Phase.AWAKE
        world.after(130, lambda: world.request_shutdown(Actor.OUTSIDER, 'button'))
        controller = Controller(simulation, lambda ports, life: ports, tick,
                                watch=lambda ports: check(world, Report(phase())),
                                outages=[Outage(Cut(1, When.AFTER), down_s=600)])
        controller.run(3600)
        self.assertEqual((controller.starts, phase()), (2, Phase.ASLEEP))


class OneCut(unittest.TestCase):
    def setUp(self):
        self.simulation = simulate(small_lab(awake=False))
        self.world = self.simulation.world

    def ports(self, cut):
        self.life = Lifeline(self.world, cut)
        return self.life.guard(self.simulation.ports())

    def wake(self, ports):
        ports.pve.request('POST', API + '/wakeonlan', headers=HEADERS)

    def test_before_nothing_happens_middle_it_lands_later_after_it_has_happened(self):
        for when, at_once, later in ((When.BEFORE, HostState.OFF, HostState.OFF),
                                     (When.MIDDLE, HostState.OFF, HostState.POST),
                                     (When.AFTER, HostState.POST, HostState.POST)):
            with self.subTest(when):
                self.setUp()
                with self.assertRaises(ControllerDied):
                    self.wake(self.ports(Cut(1, when)))
                self.assertEqual(self.world.host.state, at_once)
                self.world.advance(3)
                self.assertEqual(self.world.host.state, later)

    def test_a_dead_process_can_do_nothing_more(self):
        ports = self.ports(Cut(1, When.BEFORE))
        with self.assertRaises(ControllerDied):
            self.wake(ports)
        for call in (lambda: self.wake(ports), ports.clock.now, lambda: ports.network.ping('192.0.2.10'),
                     lambda: ports.network.send_udp(b'', '192.0.2.255', 9),
                     lambda: ports.runner.run(['ipmitool', 'power', 'on']),
                     lambda: ports.notifier.send('', '', {})):
            with self.assertRaises(ControllerDied):
                call()
        self.world.advance(10)
        self.assertEqual(self.world.host.state, HostState.OFF)
        self.assertEqual(self.simulation.notifier.sent, [])

    def test_no_error_handler_survives_the_death(self):
        self.assertFalse(issubclass(ControllerDied, Exception))

    def test_questions_are_not_counted(self):
        ports = self.ports(None)
        ports.pve.request('GET', '/api2/json/version', headers=HEADERS)
        ports.plug.request('POST', '/rpc', {'id': 1, 'method': 'Shelly.GetDeviceInfo'},
                           headers={'Content-Type': 'application/json'})
        ports.network.ping('192.0.2.10')
        ports.clock.now()
        self.assertEqual(self.life.effects, [])

    def test_a_transaction_is_rolled_back_in_the_middle_and_kept_after(self):
        for when, kept in ((When.BEFORE, {}), (When.MIDDLE, {}), (When.AFTER, {'a': 1})):
            with self.subTest(when):
                disk, inner = ToyStore(when), ToyStore(when)
                store = guard_store(inner, Lifeline(self.world, Cut(1, when)))
                with self.assertRaises(ControllerDied):
                    store.save(a=1)
                self.assertEqual(disk.load(), kept)
                disk.db.close()
                inner.db.close()

    def test_what_a_store_saves_while_it_is_opened_is_cut_off_too(self):
        opened = []

        class Opening(ToyStore):
            def __init__(self, name):
                super().__init__(name)
                opened.append(self.db)
                self.save(a=1)
                self.save(b=2)
        disk, life = ToyStore('opening'), Lifeline(self.world, Cut(2, When.BEFORE))
        commit = ToyStore._commit
        with self.assertRaises(ControllerDied), guard_opening(ToyStore, life):
            Opening('opening')
        self.assertIs(ToyStore._commit, commit)
        self.assertEqual((disk.load(), life.effects), ({'a': 1}, ['store', 'store']))
        for db in (disk.db, *opened):
            db.close()

    def test_a_process_that_dies_inside_a_transaction_does_not_commit_it(self):
        disk, inner = ToyStore('inside'), ToyStore('inside')
        life = Lifeline(self.world, Cut(2, When.BEFORE))
        store, ports = guard_store(inner, life), life.guard(self.simulation.ports())
        with self.assertRaises(ControllerDied), store.tx() as db:
            db.execute("INSERT INTO state VALUES (1, '{}')")
            with suppress(BaseException):   # the worst code there could be
                ports.notifier.send('', '', {})
        self.assertIsNone(disk.db.execute('SELECT * FROM state').fetchone())
        disk.db.close()
        inner.db.close()

    def test_an_ssh_command_in_flight_still_runs(self):
        self.world.power_on(Actor.OUTSIDER, 'button')
        self.world.advance(300)
        ports = self.ports(Cut(1, When.MIDDLE))
        with self.assertRaises(ControllerDied):
            ports.runner.run(['ssh', 'hostnap@192.0.2.51',
                              'systemd-run --unit=a -r /usr/local/bin/save-photos'])
        self.assertEqual(self.world.runs, {})
        self.world.advance(3)
        self.assertTrue(self.world.runs['nas:a.service'].active)


if __name__ == '__main__':
    unittest.main()
