"""The model itself: does the simulated machine behave as the real one is documented to?"""
import unittest

from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.systemd import Program, Service
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, Caller, Guest, HostState, Peer, World

HOSTNAP = Caller('hostnap@pve', 'controller', Actor.CONTROLLER)


def rules(world: World) -> list[str]:
    return [violation.rule for violation in world.violations]


def stop_all(world: World) -> None:
    """What a proper drain does before the host goes down."""
    for guest in world.guests.values():
        world.shutdown_guest(guest, HOSTNAP, 180)
    world.advance(20)


class BootAndShutdown(unittest.TestCase):
    def test_a_boot_goes_through_post_kernel_api_cluster_and_autostart(self):
        world = small_lab(awake=False)
        world.power_on(Actor.CONTROLLER, 'ipmi')
        self.assertEqual(world.host.state, HostState.POST)
        self.assertFalse(world.answers_ping('192.0.2.20'))
        world.advance(50)
        self.assertTrue(world.answers_ping('192.0.2.20'))
        self.assertFalse(world.accepts_tcp('192.0.2.20', 8006))
        world.advance(20)
        self.assertTrue(world.accepts_tcp('192.0.2.20', 8006))
        self.assertFalse(world.host_ready, 'the API answers before the cluster has the node')
        world.advance(10)
        self.assertTrue(world.host_ready)
        world.advance(60)
        self.assertEqual([guest.vmid for guest in world.guests.values() if guest.running], [4001, 4101])
        self.assertEqual(world.host.booted_at, world.host.since - 20)

    def test_an_orderly_shutdown_of_an_empty_host_forces_nothing(self):
        world = small_lab()
        stop_all(world)
        world.request_shutdown(Actor.CONTROLLER, 'api')
        world.advance(60)
        self.assertEqual(world.host.state, HostState.OFF)
        self.assertEqual(world.violations, [])

    def test_the_host_kills_a_guest_that_ignores_its_shutdown_after_180_seconds(self):
        world = small_lab()
        world.guests[4001].ignores_shutdown = True
        world.request_shutdown(Actor.CONTROLLER, 'api')
        world.advance(179)
        self.assertTrue(world.guests[4001].running)
        world.advance(60)
        self.assertEqual(world.host.state, HostState.OFF)
        self.assertEqual(rules(world), ['guest_not_stopped', 'guest_forced'])

    def test_a_shutdown_by_somebody_else_is_not_a_broken_promise(self):
        world = small_lab()
        world.guests[4001].ignores_shutdown = True
        world.person_arrives(4001)
        world.advance(600)
        world.request_shutdown(Actor.OUTSIDER, 'button')
        world.advance(300)
        self.assertEqual(world.host.state, HostState.OFF)
        self.assertEqual(world.violations, [])

    def test_a_wake_during_the_shutdown_is_lost(self):
        world = small_lab()
        world.request_shutdown(Actor.OUTSIDER, 'button')
        world.advance(5)
        world.power_on(Actor.CONTROLLER, 'ipmi')
        world.advance(3600)
        self.assertEqual(world.host.state, HostState.OFF)
        self.assertFalse(world.entries('host.on')[-1].detail['effective'])

    def test_a_host_that_hangs_while_going_down_stays_on(self):
        world = small_lab()
        world.host.hangs_on_shutdown = True
        world.request_shutdown(Actor.CONTROLLER, 'api')
        world.advance(3600)
        self.assertEqual(world.host.state, HostState.STOPPING)
        self.assertTrue(world.chassis_on)

    def test_a_soft_off_during_the_boot_is_not_overtaken_by_it(self):
        for settings, end in (({}, HostState.OFF), ({'shutdown_s': 60}, HostState.OFF),
                              ({'hangs_on_shutdown': True}, HostState.STOPPING)):
            for pressed_after in (51, 60, 69, 75, 81):
                with self.subTest(pressed_after=pressed_after, **settings):
                    world = small_lab(awake=False)
                    for name, value in settings.items():
                        setattr(world.host, name, value)
                    world.power_on(Actor.OUTSIDER, 'button')
                    world.advance(pressed_after)
                    world.request_shutdown(Actor.CONTROLLER, 'ipmi')
                    world.advance(3)
                    seen = set()
                    for _ in range(100):
                        seen.add(world.host.state)
                        self.assertFalse(world.host_ready)
                        world.advance(1)
                    self.assertLessEqual(seen, {HostState.STOPPING, HostState.OFF})
                    self.assertEqual(world.host.state, end)
                    self.assertFalse(world.quorate())

    def test_a_host_that_never_joined_was_never_seen_in_the_cluster(self):
        world = small_lab(awake=False)
        world.power_on(Actor.OUTSIDER, 'button')
        world.advance(60)
        world.request_shutdown(Actor.OUTSIDER, 'button')
        for _ in range(30):
            world.advance(1)
            self.assertFalse(world.host_seen_online())

    def test_a_hard_off_by_hostnap_is_a_broken_promise(self):
        world = small_lab()
        world.force_off(Actor.CONTROLLER, 'test')
        self.assertEqual(rules(world), ['host_forced'])


class Mains(unittest.TestCase):
    def test_a_cut_ends_everything_and_the_firmware_restores_the_last_state(self):
        world = small_lab()
        task = world.start_backup((4001,), 'backup1', HOSTNAP)
        world.advance(60)
        self.assertEqual(world.guests[4001].lock, 'backup')
        world.cut_mains()
        self.assertEqual(world.host.state, HostState.OFF)
        self.assertFalse(world.bmc_answers)
        self.assertEqual(world.watts, 0.0)
        self.assertEqual(task.exitstatus, 'unexpected status')
        self.assertFalse(world.runs[task.upid].ok)
        world.advance(30)
        world.restore_mains()
        world.advance(200)
        self.assertTrue(world.host_ready)
        self.assertEqual(world.guests[4001].lock, '')
        self.assertTrue(world.guests[4001].running)
        self.assertEqual(world.violations, [])

    def test_a_sleeping_host_stays_off_after_a_cut_unless_the_firmware_says_on(self):
        for setting, state in (('last', HostState.OFF), ('off', HostState.OFF), ('on', HostState.POST)):
            with self.subTest(setting):
                world = small_lab(awake=False)
                world.host.after_mains = setting
                world.cut_mains()
                world.restore_mains()
                self.assertEqual(world.host.state, state)

    def test_a_bmc_needs_a_minute_after_the_mains_are_back(self):
        world = small_lab()
        world.host.after_mains = 'off'
        world.cut_mains()
        world.advance(30)
        world.restore_mains()
        world.advance(59)
        self.assertFalse(world.bmc_answers)
        world.advance(1)
        self.assertTrue(world.bmc_answers)

    def test_switching_the_plug_off_cuts_the_host_and_its_bmc(self):
        world = small_lab()
        world.switch_plug(False, Actor.CONTROLLER)
        self.assertEqual(world.host.state, HostState.OFF)
        self.assertFalse(world.bmc_answers)
        self.assertEqual(rules(world), ['power_cut'])


class Guests(unittest.TestCase):
    def test_a_guest_that_is_late_stops_after_its_task_has_failed(self):
        world = small_lab()
        guest = world.guests[4001]
        guest.shutdown_s = 100
        task = world.shutdown_guest(guest, HOSTNAP, 60)
        world.advance(61)
        self.assertEqual(task.exitstatus, 'VM quit/powerdown failed - got timeout')
        self.assertTrue(guest.running)
        world.advance(40)
        self.assertFalse(guest.running)
        self.assertEqual(world.violations, [])

    def test_a_locked_guest_does_not_stop(self):
        world = small_lab()
        world.guests[4001].lock = 'migrate'
        task = world.shutdown_guest(world.guests[4001], HOSTNAP, 60)
        world.advance(61)
        self.assertEqual(task.exitstatus, 'VM is locked (migrate)')
        self.assertTrue(world.guests[4001].running)

    def test_asking_for_force_is_a_broken_promise_even_if_nobody_dies_of_it(self):
        world = small_lab()
        world.shutdown_guest(world.guests[4001], HOSTNAP, 60, force=True)
        world.advance(61)
        self.assertEqual(rules(world), ['guest_forced'])
        world = small_lab()
        world.shutdown_guest(world.guests[4001], PERSON, 60, force=True)
        world.advance(61)
        self.assertEqual(rules(world), [])

    def test_force_under_ha_kills_and_is_recorded(self):
        world = small_lab()
        guest = world.guests[4001]
        guest.ha = guest.ignores_shutdown = True
        world.shutdown_guest(guest, HOSTNAP, 60, force=True)
        self.assertEqual(rules(world), ['guest_forced'])
        world.advance(80)
        self.assertFalse(guest.running)
        self.assertEqual(rules(world), ['guest_forced'])

    def test_the_ha_manager_starts_a_guest_after_the_task_is_done(self):
        world = small_lab()
        guest = world.guests[4002]
        guest.ha = True
        task = world.start_guest(guest, HOSTNAP)
        self.assertEqual((task.type, task.exitstatus, guest.running), ('hastart', 'OK', False))
        world.advance(11)
        self.assertTrue(guest.running)

    def test_forcestop_kills_and_is_recorded(self):
        world = small_lab()
        world.guests[4001].ignores_shutdown = True
        world.shutdown_guest(world.guests[4001], HOSTNAP, 60, force=True)
        world.advance(61)
        self.assertFalse(world.guests[4001].running)
        self.assertEqual(rules(world), ['guest_forced'])

    def test_a_card_belongs_to_one_running_guest(self):
        world = small_lab()
        world.guests[4001].gpus = ('host=0000:03:00.0;0000:03:00.1',)
        world.start_guest(world.guests[4002], PERSON)
        world.shutdown_guest(world.guests[4001], PERSON, 60)
        world.advance(20)
        task = world.start_guest(world.guests[4001], PERSON)
        self.assertEqual(task.exitstatus, "PCI device '0000:03:00.0' already in use by VMID '4002'")

    def test_the_second_function_and_a_mapping_belong_to_the_same_card(self):
        for value in ('0000:04:00.0;0000:03:00.1', 'mapping=gpu0,pcie=1', '03:00'):
            with self.subTest(value):
                world = small_lab()
                world.mappings['gpu0'] = '0000:03:00.0'
                world.start_guest(world.guests[4002], PERSON)
                world.add_guest(Guest(4003, 'render', gpus=(value,)))
                task = world.start_guest(world.guests[4003], PERSON)
                self.assertIn("already in use by VMID '4002'", task.exitstatus)
                self.assertEqual(world.unsupported, [])

    def test_stopping_a_guest_somebody_uses_is_harm_after_the_notice_time(self):
        for present_s, expected in ((30, []), (300, ['person_cut'])):
            with self.subTest(present_s):
                world = small_lab()
                world.person_arrives(4001)
                world.advance(present_s)
                world.shutdown_guest(world.guests[4001], HOSTNAP, 60)
                self.assertEqual(rules(world), expected)

    def test_counters_grow_with_traffic_and_start_again_with_the_process(self):
        world = small_lab()
        guest = world.guests[4001]
        before = guest.transferred(world.now)
        world.set_traffic(4001, 1000)
        world.advance(60)
        self.assertEqual(guest.transferred(world.now) - before, 60000)
        world.shutdown_guest(guest, PERSON, 60)
        world.advance(20)
        world.start_guest(guest, PERSON)
        self.assertEqual(guest.transferred(world.now), 0)


class Quorum(unittest.TestCase):
    def test_two_nodes_without_a_third_vote_lose_quorum_when_the_host_sleeps(self):
        world = small_lab()
        world.qdevice_votes = 0
        self.assertTrue(world.quorate('atlas'))
        world.request_shutdown(Actor.OUTSIDER, 'button')
        world.advance(120)
        self.assertFalse(world.quorate('atlas'))
        world.qdevice_votes = 1
        self.assertTrue(world.quorate('atlas'))

    def test_costing_the_cluster_its_quorum_is_harm(self):
        for votes, up, expected in ((1, True, []), (1, False, ['quorum_lost']), (0, True, ['quorum_lost'])):
            with self.subTest(votes=votes, up=up):
                world = small_lab()
                stop_all(world)
                world.qdevice_votes, world.qdevice_up = votes, up
                world.advance(40)
                world.request_shutdown(Actor.CONTROLLER, 'api')
                self.assertEqual(rules(world), expected)
        world = small_lab()
        stop_all(world)
        world.qdevice_votes = 0
        world.host.out_of_cluster = True
        world.advance(40)
        world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertEqual(rules(world), [], 'the others lost it before and lose nothing now')

    def test_a_vote_lost_a_moment_ago_could_not_be_known(self):
        world = small_lab()
        stop_all(world)
        world.advance(600)
        world.qdevice_up = False
        world.advance(5)
        world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertEqual(rules(world), [])

    def test_switching_off_a_host_with_a_guest_under_ha_is_harm(self):
        world = small_lab()
        stop_all(world)
        world.guests[4001].ha = True
        world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertEqual(rules(world), ['ha_on_host'])

    def test_a_host_cut_off_from_the_cluster_runs_without_quorum_and_starts_no_guest(self):
        world = small_lab(awake=False)
        world.host.out_of_cluster = True
        world.power_on(Actor.CONTROLLER, 'ipmi')
        world.advance(600)
        self.assertEqual(world.host.state, HostState.ON)
        self.assertFalse(world.host_ready)
        self.assertTrue(world.answers_ping('192.0.2.20'))
        self.assertFalse(any(guest.running for guest in world.guests.values()))
        world.host.out_of_cluster = False
        world.advance(60)
        self.assertTrue(world.guests[4001].running)

    def test_a_third_member_that_is_down_costs_its_votes(self):
        world = small_lab()
        world.qdevice_votes = 0
        other = world.add_peer(Peer('hyperion', '192.0.2.11', nodeid=3))
        self.assertTrue(world.quorate())
        other.up = False
        self.assertTrue(world.quorate())
        world.request_shutdown(Actor.OUTSIDER, 'button')
        world.advance(120)
        self.assertFalse(world.quorate('atlas'))

    def test_a_standalone_host_is_always_quorate(self):
        self.assertTrue(standalone_lab().host_ready)


class Backups(unittest.TestCase):
    def test_a_backup_locks_its_guest_and_leaves_a_volume_dated_at_its_start(self):
        world = small_lab()
        begun = int(world.now)
        task = world.start_backup((4001, 4101), 'backup1', HOSTNAP)
        world.advance(601)
        self.assertEqual(task.exitstatus, 'OK')
        volumes = world.storages['backup1'].volumes
        self.assertEqual([(volume.vmid, volume.ctime) for volume in volumes],
                         [(4001, begun), (4101, begun + 300)])
        self.assertTrue(volumes[0].volid.startswith('backup1:backup/vzdump-qemu-4001-2026_03_02-07_00_00'))
        self.assertTrue(world.runs[task.upid].ok)

    def test_one_failing_guest_fails_the_job_and_the_log_names_it(self):
        world = small_lab()
        world.guests[4001].backup_fault = 'error'
        task = world.start_backup((4001, 4101), 'backup1', HOSTNAP)
        world.advance(700)
        self.assertEqual(task.exitstatus, 'job errors')
        self.assertTrue(any(line.startswith('ERROR: Backup of VM 4001 failed') for line in task.log))
        self.assertTrue(any(line.startswith('INFO: Finished Backup of VM 4101') for line in task.log))

    def test_the_second_job_waits_for_the_first_and_gives_up_at_its_limit(self):
        world = small_lab()
        world.start_backup((4001,), 'backup1', PERSON)
        second = world.start_backup((4101,), 'backup1', HOSTNAP, 60)
        world.advance(59)
        self.assertTrue(second.running)
        world.advance(10)
        self.assertEqual(second.exitstatus, 'unexpected status')
        self.assertFalse(world.runs[second.upid].ok)

    def test_shutting_the_host_down_during_a_backup_is_harm(self):
        world = small_lab()
        stop_all(world)
        world.start_backup((4001,), 'backup1', HOSTNAP)
        world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertEqual(rules(world), ['run_cut'])

    def test_a_backup_or_console_of_somebody_else_counts_after_the_notice_time(self):
        for age_s, expected in ((0, []), (130, ['run_cut', 'run_cut'])):
            with self.subTest(age_s):
                world = small_lab()
                stop_all(world)
                world.start_backup((4001,), 'backup1', PERSON)
                world.person_works('vncproxy', '4001', 3600)
                world.advance(age_s)
                world.request_shutdown(Actor.CONTROLLER, 'api')
                self.assertEqual(rules(world), expected)


class OtherNode(unittest.TestCase):
    def setUp(self):
        self.world = small_lab()
        self.mail = Guest(4201, 'mail', node='atlas', address='192.0.2.61')
        self.world.add_guest(self.mail, running=True)
        machine = self.world.add_machine('mail', vmid=4201)
        machine.services['save-mail.service'] = Service(Program(1e6))

    def test_people_and_work_there_do_not_keep_this_host_on(self):
        stop_all(self.world)
        self.world.start_guest(self.mail, PERSON)
        self.world.person_arrives(4201)
        self.world.machines['mail'].start_service('save-mail.service', Actor.CONTROLLER)
        task = self.world.start_backup((4201,), 'backup1', HOSTNAP)
        self.world.advance(200)
        self.world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertEqual(rules(self.world), [])
        self.world.advance(200)
        self.assertEqual(self.world.host.state, HostState.OFF)
        self.assertEqual((task.node, task.exitstatus), ('atlas', 'OK'))
        self.assertTrue(self.world.runs[task.upid].ok)

    def test_stopping_that_guest_itself_is_still_harm(self):
        self.world.person_arrives(4201)
        self.world.machines['mail'].start_service('save-mail.service', Actor.CONTROLLER)
        self.world.advance(200)
        self.world.shutdown_guest(self.mail, HOSTNAP, 60)
        self.assertEqual(sorted(rules(self.world)), ['person_cut', 'run_cut'])

    def test_each_node_has_its_own_queue_of_backups(self):
        for vmid in (4001, 4201):
            self.world.start_backup((vmid,), 'backup1', HOSTNAP)
        self.world.advance(301)
        self.assertEqual([volume.vmid for volume in self.world.storages['backup1'].volumes], [4001, 4201])


class Time(unittest.TestCase):
    def test_speed_shortens_the_machines_and_leaves_the_clock_alone(self):
        world = small_lab(speed=10, awake=False)
        begun = world.now
        world.power_on(Actor.CONTROLLER, 'ipmi')
        world.advance(9)
        self.assertTrue(world.host_ready)
        self.assertEqual(world.now - begun, 9)
        self.assertAlmostEqual(world.now - (world.host.booted_at or 0), 4)

    def test_time_without_an_end_is_refused(self):
        for seconds in (float('inf'), float('nan')):
            with self.subTest(seconds), self.assertRaisesRegex(ValueError, 'finite'):
                small_lab().advance(seconds)

    def test_nobody_waits_inside_an_event(self):
        world = small_lab()
        seen = []
        world.after(5, lambda: (world.wait(100), seen.append(world.now)))
        begun = world.now
        world.advance(10)
        self.assertEqual(seen, [begun + 5])
        with self.assertRaises(RuntimeError):
            world.after(1, lambda: world.advance(1))
            world.advance(2)


if __name__ == '__main__':
    unittest.main()
