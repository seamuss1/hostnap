"""hostnap's real clients against the simulator. Both sides were written from the same
documentation by different hands, so a disagreement here is a mistake in one of them."""
import tempfile
import unittest
from pathlib import Path

from hostnap.model import Mode, Power, Unavailable
from hostnap.power.ipmi import IpmiDriver
from hostnap.power.meter import ShellyMeter
from hostnap.power.redfish import RedfishDriver
from hostnap.power.wol import WakeOnLan
from hostnap.pve import Endpoint, PveClient
from hostnap.remote import Handle, RemoteHost, RunState, SshTarget, unit_name
from hostnap.sim.controller import simulate
from hostnap.sim.crash import ControllerDied, Cut, Lifeline, When, guard_store
from hostnap.sim.invariants import check
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.servers import SimulatedLab
from hostnap.sim.systemd import Program
from hostnap.sim.tools import install_tools
from hostnap.store import Store
from hostnap.system import HttpsTransport, ProcessRunner

NAS = SshTarget('nas', '192.0.2.51', 'hostnap', '/etc/hostnap/id_ed25519', '/etc/hostnap/known_hosts')
LIMITS = {'max_runtime_s': 3600, 'stop_timeout_s': 60}
SAVE = ['/usr/local/bin/save-photos']


class InProcess(unittest.TestCase):
    def setUp(self):
        self.use(small_lab())

    def use(self, world):
        self.simulation = simulate(world)
        self.world = world
        self.ports = self.simulation.ports()
        token = self.simulation.pve.tokens[0]
        self.pve = PveClient('titan', [Endpoint('atlas', self.ports.pve)],
                             f'{token.user}!{token.tokenid}={token.secret}', self.ports.clock)
        self.nas = RemoteHost(self.ports.runner, NAS)

    def drivers(self):
        world, ports = self.world, self.ports
        login = {'address': world.bmc.address, 'user': world.bmc.user, 'password': world.bmc.password}
        return [IpmiDriver(runner=ports.runner, network=ports.network, clock=ports.clock, **login),
                RedfishDriver(transport=ports.redfish, clock=ports.clock, **login),
                ShellyMeter(transport=ports.plug, clock=ports.clock, mac=world.plug.mac,
                            password=world.plug.password)]

    def test_a_drain_a_sleep_and_a_wake(self):
        for lab in (small_lab, standalone_lab):
            with self.subTest(lab.__name__):
                self.use(lab())
                self.assertEqual(self.pve.missing_privileges(storages=['backup1']), ())
                view = self.pve.view(configs=True)
                self.assertEqual((view.api, view.errors), (True, ()))
                self.assertEqual(view.booted_at, self.world.host.booted_at)
                for guest in view.guests:
                    if guest.running:
                        self.pve.shutdown_guest(guest.vmid, guest.type, 180)
                self.world.advance(20)
                self.assertFalse(any(guest.running for guest in self.pve.view().guests))
                self.pve.shutdown_host()
                self.world.advance(60)
                self.assertEqual([driver.read().power for driver in self.drivers()], [Power.OFF] * 3)
                self.assertFalse(self.pve.view().api)
                WakeOnLan(network=self.ports.network, clock=self.ports.clock, mac=self.world.host.mac,
                          broadcast='192.0.2.255').turn_on()
                self.world.advance(120)
                self.assertEqual([driver.read().power for driver in self.drivers()], [Power.ON] * 3)
                self.assertGreater(self.pve.view().booted_at, view.booted_at + 30)
                check(self.world)

    def test_a_guest_backup_with_its_volume(self):
        begun = self.world.now
        upid = self.pve.vzdump(4001, 'backup1')
        self.assertEqual(self.pve.find_task('vzdump', 4001, begun - 5).upid, upid)
        self.world.advance(301)
        self.assertTrue(self.pve.task(upid).ok)
        self.assertEqual([volume.vmid for volume in self.pve.volumes('backup1', 4001)], [4001])
        self.assertTrue(self.world.runs[upid].ok)

    def test_a_command_over_ssh_from_start_to_clean_up(self):
        handle = self.nas.start_command('photos-1', SAVE, **LIMITS)
        self.assertEqual(self.nas.look(handle).state, RunState.RUNNING)
        self.world.advance(601)
        self.assertTrue(self.nas.look(handle).ok)
        self.nas.clean_up(handle)
        self.assertEqual(self.nas.look(handle).state, RunState.ABSENT)
        check(self.world)

    def test_a_service_whose_condition_fails_is_not_a_success(self):
        for condition, ok in ((True, True), (False, False)):
            with self.subTest(condition=condition):
                self.use(small_lab())
                self.world.machines['nas'].services['save-database.service'].condition = condition
                handle = self.nas.start_service('database-1', 'save-database.service', **LIMITS)
                self.world.advance(305)
                self.assertIs(self.nas.look(handle).ok, ok)

    def test_a_lost_answer_is_settled_by_looking(self):
        self.world.faults.add('ssh nas *systemd-run*', 'lose_reply')
        with self.assertRaises(Unavailable):
            self.nas.start_command('photos-1', SAVE, **LIMITS)
        self.assertEqual(self.nas.look(Handle(unit_name('photos-1'))).state, RunState.RUNNING)
        self.assertEqual(len(self.world.entries('run.start')), 1)

    def test_a_restart_of_the_machine_and_a_command_that_ignores_its_stop(self):
        handle = self.nas.start_command('photos-1', SAVE, **LIMITS)
        self.world.machines['nas'].reboot()
        self.assertEqual(self.nas.look(handle).state, RunState.REBOOTED)
        self.world.machines['nas'].programs[SAVE[0]] = Program(3000, ignores_term=True)
        handle = self.nas.start_command('photos-2', SAVE, **LIMITS)
        self.nas.stop(handle)
        self.world.advance(300)
        self.assertEqual(self.nas.look(handle).state, RunState.RUNNING)
        self.world.advance(3000)
        self.assertFalse(self.nas.look(handle).ok)

    def test_the_real_store_keeps_its_promise_at_every_cut(self):
        for when, kept in ((When.BEFORE, Mode.OBSERVE), (When.MIDDLE, Mode.OBSERVE),
                           (When.AFTER, Mode.ARMED)):
            with self.subTest(when), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'hostnap.sqlite3'
                store = guard_store(Store(path, self.simulation.clock), Lifeline(self.world, Cut(1, when)))
                with self.assertRaises(ControllerDied), store.tx() as tx:
                    tx.set_mode(Mode.ARMED)
                store.close()
                again = Store(path, self.simulation.clock)
                with again.read() as tx:
                    self.assertEqual(tx.mode(), kept)
                again.close()


class OverSockets(unittest.TestCase):
    def setUp(self):
        self.lab = SimulatedLab(small_lab(), prefix='127.0.55', port_shift=20000, manual=True)
        self.lab.start()
        self.addCleanup(self.lab.stop)
        self.endpoints = self.lab.endpoints()

    def client(self, pin):
        transport = HttpsTransport('https://' + self.endpoints['listeners']['pve'], pins=[pin])
        self.addCleanup(transport.close)
        token = self.endpoints['token']
        return PveClient('titan', [Endpoint('atlas', transport)], f'{token["id"]}={token["secret"]}',
                         self.lab.simulation.clock)

    def test_the_api_with_the_printed_pin_and_no_credential_with_a_wrong_one(self):
        self.assertEqual(self.client(self.endpoints['fingerprint']).view().errors, ())
        seen = len(self.lab.requests)
        with self.assertRaises(Unavailable) as caught:
            self.client('00' * 32).cluster()
        self.assertEqual((caught.exception.sent, caught.exception.code), (False, 'pin_mismatch'))
        self.assertEqual(len(self.lab.requests), seen)

    def test_the_ipmi_driver_with_the_executable(self):
        bmc = self.endpoints['bmc']
        with tempfile.TemporaryDirectory() as folder:
            program, *_ = install_tools(Path(folder), self.lab.control_address)
            driver = IpmiDriver(runner=ProcessRunner(), network=self.lab.simulation.network,
                                clock=self.lab.simulation.clock, program=str(program), **bmc)
            self.assertEqual(driver.read().power, Power.ON)
        self.assertEqual(self.lab.world.violations, [])


if __name__ == '__main__':
    unittest.main()
