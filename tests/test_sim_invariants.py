"""Each promise can be broken, and then it is noticed."""
import unittest

from hostnap.model import Phase
from hostnap.sim.controller import simulate
from hostnap.sim.invariants import Broken, Granted, Hold, Recorded, Report, check, check_settled
from hostnap.sim.labs import small_lab
from hostnap.sim.systemd import Program
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, Caller, Guest, HostState

HOSTNAP = Caller('hostnap@pve', 'controller', Actor.CONTROLLER)
SAVE = 'systemd-run --unit={} --remain-after-exit --no-block /usr/local/bin/save-photos'
HOUR = 3600


class Case(unittest.TestCase):
    def setUp(self):
        self.simulation = simulate(small_lab())
        self.world = self.simulation.world

    def assertBroken(self, rule, report=None, **options):
        with self.assertRaisesRegex(Broken, rule):
            check(self.world, report, **options)

    def ssh(self, script):
        return self.simulation.runner.run(['ssh', 'hostnap@192.0.2.51', script])

    def start_run(self, name):
        self.ssh(SAVE.format(name))

    def stop_guests(self):
        for guest in self.world.guests.values():
            self.world.shutdown_guest(guest, HOSTNAP, 180)
        self.world.advance(40)


class Work(Case):
    def test_a_quiet_world_is_fine(self):
        check(self.world, Report(Phase.AWAKE))
        check_settled(self.world, [4001, 4101])

    def test_success_that_is_not_true(self):
        self.start_run('a')
        claim = Report(Phase.AWAKE, attempts=(Recorded('nas:a.service', True),))
        self.assertBroken('false_success.*still runs', claim)
        self.world.advance(601)
        check(self.world, claim)
        self.assertBroken('false_success.*never existed',
                          Report(Phase.AWAKE, attempts=(Recorded('nas:b.service', True),)))
        self.start_run('c')
        self.world.cut_mains()
        self.assertBroken('false_success.*failed',
                          Report(Phase.UNKNOWN, attempts=(Recorded('nas:c.service', True),)),
                          repeats_allowed=True)
        check(self.world, Report(Phase.UNKNOWN, attempts=(Recorded('nas:c.service', False),)),
              repeats_allowed=True)

    def test_a_backup_is_a_success_only_with_a_new_volume_of_every_guest(self):
        for fault, true in (('', True), ('warning', True), ('no_volume', False), ('error', False)):
            with self.subTest(fault or 'none'):
                self.setUp()
                self.world.guests[4101].backup_fault = fault
                task = self.world.start_backup((4001, 4101), 'backup1', HOSTNAP)
                self.world.advance(700)
                if fault == 'no_volume':
                    self.assertEqual(task.exitstatus, 'OK', 'this is what makes the fault dangerous')
                claim = Report(Phase.AWAKE, attempts=(Recorded(task.upid, True),))
                if true:
                    check(self.world, claim)
                else:
                    self.assertBroken('false_success', claim)

    def test_a_wrapper_is_a_success_only_if_its_service_really_worked(self):
        service = self.world.machines['nas'].services['save-database.service']
        command = 'systemd-run --unit={} -r --no-block -p After=save-database.service ' \
                  'systemctl start --wait save-database.service'
        claim = Report(Phase.AWAKE, attempts=(Recorded('nas:a.service', True),))
        service.condition = False
        self.ssh(command.format('a'))
        self.world.advance(400)
        self.assertBroken('false_success', claim)
        self.setUp()
        self.ssh(command.format('a'))
        self.world.advance(400)
        check(self.world, claim)

    def test_a_wrapper_has_not_worked_while_a_child_of_its_service_still_does(self):
        self.world.machines['nas'].services['save-database.service'].program.child_s = 1000
        self.ssh('systemd-run --unit=a -r --no-block systemctl start --wait save-database.service')
        claim = Report(Phase.AWAKE, attempts=(Recorded('nas:a.service', True),))
        self.world.advance(400)
        self.assertBroken('false_success', claim)
        self.world.advance(1000)
        check(self.world, claim)

    def test_a_child_killed_by_a_hasty_clean_up_spoils_the_success(self):
        self.world.machines['nas'].programs['/x'] = Program(duration_s=5, child_s=1000)
        for look_after, ok in ((10, False), (1010, True)):
            with self.subTest(look_after):
                name = f'after-{look_after}'
                self.ssh(f'systemd-run --unit={name} -r --no-block /x')
                self.world.advance(look_after)
                self.ssh(f'systemctl stop {name}')
                claim = Report(Phase.AWAKE, attempts=(Recorded(f'nas:{name}.service', True),))
                if ok:
                    check(self.world, claim, repeats_allowed=True)
                else:
                    self.assertBroken('false_success', claim)

    def test_the_same_job_twice_in_a_day(self):
        self.start_run('monday')
        self.world.advance(24 * 3600)
        self.start_run('tuesday')
        check(self.world)
        self.world.advance(700)
        self.start_run('tuesday-again')
        self.assertBroken('started_twice')
        check(self.world, repeats_allowed=True)

    def test_a_wait_without_a_deadline(self):
        for phase in (Phase.DRAINING, Phase.POWERING_OFF, Phase.WAKING, Phase.RESTORING):
            for deadline in (None, float('inf'), float('nan')):
                with self.subTest(phase, deadline=deadline):
                    self.assertBroken('endless_wait', Report(phase, deadline))
            check(self.world, Report(phase, self.world.now + 60))

    def test_a_deadline_that_is_long_over_or_absurdly_far_away(self):
        now = self.world.now
        check(self.world, Report(Phase.DRAINING, now - 100))
        self.assertBroken('endless_wait', Report(Phase.DRAINING, now - 200))
        self.assertBroken('endless_wait', Report(Phase.DRAINING, now - 10 * 24 * HOUR))
        check(self.world, Report(Phase.WAKING, now + 24 * HOUR))
        self.assertBroken('endless_wait', Report(Phase.WAKING, now + 25 * HOUR))
        check(self.world, Report(Phase.AWAKE, now - 10 * 24 * HOUR))

    def test_a_deadline_may_pass_while_no_controller_runs(self):
        waiting = Report(Phase.DRAINING, self.world.now + 60)
        self.world.controller_runs = False
        self.world.advance(HOUR)
        self.world.controller_runs = True
        check(self.world, waiting)
        self.world.advance(170)
        check(self.world, waiting)
        self.world.advance(20)
        self.assertBroken('endless_wait', waiting)


class Status(Case):
    def test_a_status_that_is_not_true(self):
        self.assertBroken('wrong_status', Report(Phase.ASLEEP))
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(60)
        check(self.world, Report(Phase.AWAKE))
        self.world.advance(300)
        self.assertBroken('wrong_status', Report(Phase.AWAKE))
        check(self.world, Report(Phase.ASLEEP))

    def test_before_the_first_drill_nobody_can_know_that_the_host_is_off(self):
        self.world.host.after_mains = 'off'
        self.world.cut_mains()
        self.world.restore_mains()
        self.world.advance(600)
        blind = {'can_tell_off': False}
        check(self.world, Report(Phase.AWAKE, **blind))
        check_settled(self.world, [4001], Report(Phase.UNKNOWN, **blind))
        with self.assertRaisesRegex(Broken, 'not_settled'):
            check_settled(self.world, [4001], Report(Phase.UNKNOWN))
        with self.assertRaisesRegex(Broken, 'not_settled'):
            check_settled(self.world, [4001], Report(Phase.AWAKE, **blind))
        # That it is on, every instrument may say.
        self.world.power_on(Actor.OUTSIDER, 'button')
        self.world.advance(600)
        self.assertBroken('wrong_status', Report(Phase.ASLEEP, **blind))
        with self.assertRaisesRegex(Broken, 'not_settled'):
            check_settled(self.world, [4001], Report(Phase.UNKNOWN, **blind))

    def test_two_looks_a_minute_apart_are_allowed_before_a_change_must_be_known(self):
        self.stop_guests()
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        while self.world.chassis_on:
            self.world.advance(1)
        self.world.advance(170)
        check(self.world, Report(Phase.AWAKE))
        self.world.advance(20)
        self.assertBroken('wrong_status', Report(Phase.AWAKE))

    def test_nobody_can_know_what_no_instrument_shows(self):
        self.world.bmc.says = 'on'
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(600)
        check(self.world, Report(Phase.AWAKE))

    def test_a_host_without_its_network_cable_is_known_only_through_its_instruments(self):
        self.world.host.unplugged = True
        self.world.bmc.reachable = self.world.plug.reachable = False
        self.world.advance(600)
        check(self.world, Report(Phase.ASLEEP))
        self.world.plug.reachable = True
        check(self.world, Report(Phase.ASLEEP))
        self.world.advance(200)
        self.assertBroken('wrong_status', Report(Phase.ASLEEP))

    def test_a_host_that_hangs_with_its_power_on_is_not_asleep(self):
        for how in ('hangs_on_shutdown', 'hangs_in_post'):
            with self.subTest(how):
                self.setUp()
                self.stop_guests()
                setattr(self.world.host, how, True)
                self.world.request_shutdown(Actor.CONTROLLER, 'api')
                self.world.advance(60)
                self.world.power_on(Actor.CONTROLLER, 'ipmi')
                self.world.advance(8 * HOUR)
                self.assertIn(self.world.host.state, (HostState.STOPPING, HostState.POST))
                self.assertBroken('wrong_status', Report(Phase.ASLEEP))
                check(self.world, Report(Phase.UNKNOWN))

    def test_the_api_settles_what_the_instruments_dispute(self):
        self.world.bmc.says = 'off'
        self.world.advance(300)
        self.assertBroken('wrong_status', Report(Phase.ASLEEP))
        self.stop_guests()
        self.world.host.hangs_on_shutdown = True
        self.world.request_shutdown(Actor.CONTROLLER, 'api')
        self.world.advance(600)
        self.assertTrue(self.world.answers_ping('192.0.2.20'))
        check(self.world, Report(Phase.ASLEEP))
        self.world.bmc.says = ''
        self.world.advance(200)
        self.assertBroken('wrong_status', Report(Phase.ASLEEP))

    def test_the_plug_alone_can_show_that_the_host_is_off(self):
        self.world.bmc = None
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(600)
        self.assertBroken('wrong_status', Report(Phase.AWAKE))
        self.world.plug.says_watts = 98.0
        check(self.world, Report(Phase.AWAKE))
        self.world.plug = None
        check(self.world, Report(Phase.AWAKE))

    def test_the_time_to_notice_starts_when_the_instruments_answer_again(self):
        self.world.host.after_mains = 'off'
        self.world.cut_mains()
        self.world.advance(600)
        check(self.world, Report(Phase.AWAKE))
        self.world.restore_mains()
        for _ in range(17):
            self.world.advance(10)
            check(self.world, Report(Phase.AWAKE))
        self.world.advance(100)
        self.assertBroken('wrong_status', Report(Phase.AWAKE))

    def test_the_time_to_notice_starts_when_the_controller_runs_again(self):
        self.world.controller_runs = False
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(HOUR)
        self.world.controller_runs = True
        check(self.world, Report(Phase.AWAKE))
        self.world.advance(170)
        check(self.world, Report(Phase.AWAKE))
        self.world.advance(20)
        self.assertBroken('wrong_status', Report(Phase.AWAKE))

    def test_what_a_standing_fault_hides_cannot_be_known(self):
        for fault in ('ipmi *', 'redfish *'):
            with self.subTest(fault):
                self.setUp()
                self.world.plug = None
                hidden = self.world.faults.add(fault, 'refuse', times=None)
                self.world.request_shutdown(Actor.OUTSIDER, 'button')
                self.world.advance(600)
                check(self.world, Report(Phase.AWAKE))
                self.world.faults.remove(hidden)
                self.world.advance(200)
                self.assertBroken('wrong_status', Report(Phase.AWAKE))


class Cards(Case):
    CARD = ('0000:03:00',)

    def test_one_card_has_one_holder(self):
        now = self.world.now
        mine = Granted('a', self.CARD, now, now + HOUR)
        check(self.world, Report(Phase.AWAKE, claims=(mine, Granted('b', ('0000:04:00',), now, now + HOUR))))
        self.assertBroken('card_granted_twice',
                          Report(Phase.AWAKE, claims=(mine, Granted('b', self.CARD, now, now + 60))))

    def test_a_card_that_a_guest_holds_is_not_free(self):
        before = self.world.now
        self.world.advance(1)
        self.world.start_guest(self.world.guests[4002], PERSON)
        self.world.advance(60)
        now = self.world.now
        self.assertBroken('card_not_free',
                          Report(Phase.AWAKE, claims=(Granted('late', self.CARD, now, now + HOUR),)))
        for name, claim in (
                ('for that guest', Granted('a', self.CARD, now, now + HOUR, guest=4002)),
                ('granted before the guest came', Granted('b', self.CARD, before, now + HOUR)),
                ('another card', Granted('c', ('0000:04:00',), now, now + HOUR))):
            with self.subTest(name):
                check(self.world, Report(Phase.AWAKE, claims=(claim,)))

    def test_a_grant_ends_in_time(self):
        claims = (Granted('a', self.CARD, self.world.now, self.world.now + HOUR),)
        self.world.advance(HOUR + 50)
        check(self.world, Report(Phase.AWAKE, claims=claims))
        self.world.advance(20)
        self.assertBroken('claim_outlived', Report(Phase.AWAKE, claims=claims))

    def test_every_spelling_means_the_same_card(self):
        self.world.mappings['gpu0'] = '0000:03:00.0'
        guest = self.world.guests[4002]
        now = self.world.now
        for held in ('0000:03:00,pcie=1', '03:00.0,pcie=1', 'host=0000:03:00.1', 'mapping=gpu0,pcie=1',
                     'pcie=1,mapping=gpu0', '0000:04:00.0;0000:03:00.0'):
            guest.gpus = guest.held_gpus = (held,)
            guest.status, guest.started_at = 'running', now - 60
            for claimed in ('0000:03:00', '0000:03:00.0', '03:00', 'mapping=gpu0'):
                with self.subTest(held=held, claimed=claimed):
                    self.assertBroken('card_not_free', Report(Phase.AWAKE, claims=(
                        Granted('a', (claimed,), now, now + HOUR),)))
        guest.status = 'stopped'
        self.assertBroken('card_granted_twice', Report(Phase.AWAKE, claims=(
            Granted('a', ('0000:03:00.0',), now, now + HOUR), Granted('b', self.CARD, now, now + HOUR))))

    def test_a_card_that_nobody_knows_is_a_gap_and_not_a_free_card(self):
        for card in ('0000:09:00', 'mapping=gpu7', 'gpu0'):
            with self.subTest(card):
                self.setUp()
                claim = Granted('a', (card,), self.world.now, self.world.now + HOUR)
                self.assertBroken('not_simulated', Report(Phase.AWAKE, claims=(claim,)))

    def test_the_same_address_in_another_machine_is_another_card(self):
        self.world.add_guest(Guest(4201, 'render', node='atlas', gpus=('0000:03:00',)), running=True)
        self.world.advance(60)
        claim = Granted('a', self.CARD, self.world.now, self.world.now + HOUR)
        check(self.world, Report(Phase.AWAKE, claims=(claim,)))

    def test_times_of_the_controller_are_read_by_its_own_clock(self):
        for jump in (-HOUR, HOUR):
            with self.subTest(jump):
                self.setUp()
                clock = self.simulation.clock
                clock.jump(jump)
                claim = Granted('a', self.CARD, clock.now(), clock.now() + 600)
                waiting = Report(Phase.WAKING, clock.now() + 60, claims=(claim,))
                self.world.advance(5)
                self.world.start_guest(self.world.guests[4002], PERSON)
                self.world.advance(30)
                check(self.world, waiting)
                self.world.advance(700)
                self.assertBroken('claim_outlived', waiting)
                self.assertBroken('endless_wait', waiting)


class Asked(Case):
    """Reasons of people that no idle time overrules."""

    def power_off(self, *, decided=None, holds=(), claims=()):
        self.stop_guests()
        self.world.request_shutdown(Actor.CONTROLLER, 'api')
        self.world.advance(300)
        self.assertEqual(self.world.host.state, HostState.OFF)
        return Report(Phase.ASLEEP, holds=holds, claims=claims, power_off_decided=decided)

    def test_switching_the_host_off_over_a_hold_or_a_claim(self):
        now = self.world.now
        for name, reasons in {
                'lease': {'holds': (Hold('lease 1', now, now + HOUR),)},
                'pause without an end': {'holds': (Hold('pause', now, None),)},
                'claim': {'claims': (Granted('claim 1', ('0000:03:00',), now, now + HOUR),)}}.items():
            with self.subTest(name):
                self.setUp()
                self.assertBroken('hold_ignored', self.power_off(**reasons))

    def test_a_hold_that_was_over_or_came_too_late_does_not_count(self):
        now = self.world.now
        for name, hold in {'over': Hold('a', now - HOUR, now + 10),
                           'after the request': Hold('b', now + 41, now + HOUR)}.items():
            with self.subTest(name):
                self.setUp()
                check(self.world, self.power_off(holds=(hold,)))

    def test_what_counts_is_the_moment_when_the_power_off_was_decided(self):
        now = self.world.now
        for decided, harm in ((now + 20, False), (now + 35, True), (None, True)):
            with self.subTest(decided):
                self.setUp()
                report = self.power_off(holds=(Hold('a', now + 30, now + HOUR),), decided=decided)
                if harm:
                    self.assertBroken('hold_ignored', report)
                else:
                    check(self.world, report)

    def test_a_decision_is_remembered_when_the_journal_has_moved_on(self):
        now = self.world.now
        late = Hold('demand', now + 30, now + HOUR)
        check(self.world, self.power_off(holds=(late,), decided=now + 20))
        self.world.power_on(Actor.CONTROLLER, 'ipmi')
        self.world.advance(200)
        check(self.world, Report(Phase.AWAKE, holds=(late,)))
        self.assertBroken('hold_ignored', Report(Phase.AWAKE, holds=(Hold('b', now + 10, now + HOUR),)))

    def test_an_old_decision_does_not_excuse_a_new_shutdown(self):
        now = self.world.now
        check(self.world, Report(Phase.POWERING_OFF, now + 60, power_off_decided=now))
        self.world.advance(HOUR)
        since = self.world.now - 600
        report = self.power_off(holds=(Hold('a', since, since + 2 * HOUR),))
        self.assertBroken('hold_ignored', report)

    def test_a_hold_of_the_same_instant_came_first(self):
        now = self.world.now
        report = self.power_off(holds=(Hold('a', now + 40, now + HOUR),))
        self.assertBroken('hold_ignored', report)

    def test_nobody_is_served_by_a_host_that_goes_off(self):
        served = Report(Phase.AWAKE, met=('d-1',))
        check(self.world, served)
        self.assertBroken('served_too_early.*d-1',
                          Report(Phase.POWERING_OFF, self.world.now + 60, met=('d-1',)))
        self.stop_guests()
        self.world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertBroken('served_too_early', served)
        self.world.advance(300)
        self.world.power_on(Actor.CONTROLLER, 'ipmi')
        check(self.world, served)
        self.setUp()
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        check(self.world, served)

    def test_a_shutdown_by_somebody_else_ignores_no_hold(self):
        now = self.world.now
        self.world.request_shutdown(Actor.OUTSIDER, 'button')
        self.world.advance(300)
        check(self.world, Report(Phase.ASLEEP, holds=(Hold('a', now - 60, now + HOUR),)))


class Cuts(Case):
    def test_harm_done_by_the_controller_shows_up(self):
        self.world.start_backup((4001,), 'backup1', HOSTNAP)
        self.world.request_shutdown(Actor.CONTROLLER, 'api')
        self.assertBroken('run_cut')

    def test_a_run_keeps_its_machine_on_for_an_hour_after_it_could_last_be_asked(self):
        def flag(name, value):
            return lambda: setattr(self.world.machines['nas'], name, value)

        def fault(match, effect, **more):
            return lambda: self.world.faults.add(match, effect, times=None, **more)
        for name, goes_blind in {
                'no connection': flag('reachable', False), 'login refused': flag('refuses_login', True),
                'host key': flag('host_key_changed', True), 'refused': fault('ssh nas *', 'refuse'),
                'no answer': fault('ssh *systemctl show*', 'drop'),
                'too slow': fault('ssh nas *', 'slow', seconds=30)}.items():
            for blind_s, harm in ((0, True), (1800, True), (3700, False)):
                with self.subTest(name, blind_s=blind_s):
                    self.setUp()
                    self.world.machines['nas'].programs['/x'] = Program(duration_s=float('inf'))
                    self.ssh('systemd-run --unit=a -r --no-block /x')
                    self.world.advance(2 * HOUR)
                    goes_blind()
                    self.world.advance(blind_s)
                    self.world.shutdown_guest(self.world.guests[4101], HOSTNAP, 60)
                    if harm:
                        self.assertBroken('run_cut')
                    else:
                        check(self.world)

    def test_the_hour_starts_again_when_the_machine_could_be_asked_in_between(self):
        self.world.machines['nas'].programs['/x'] = Program(duration_s=float('inf'))
        self.ssh('systemd-run --unit=a -r --no-block /x')
        for reachable, seconds in ((False, 3000), (True, 60), (False, 3000)):
            self.world.machines['nas'].reachable = reachable
            self.world.advance(seconds)
        self.world.shutdown_guest(self.world.guests[4101], HOSTNAP, 60)
        self.assertBroken('run_cut')

    def test_what_the_simulator_did_not_understand_is_not_hidden(self):
        self.simulation.runner.run(['ssh', 'hostnap@192.0.2.51', 'rsync a b'])
        self.assertBroken('not_simulated')


class Settled(unittest.TestCase):
    def test_on_without_a_guest_or_without_the_cluster_is_not_settled(self):
        world = small_lab()
        world.shutdown_guest(world.guests[4001], HOSTNAP, 60)
        world.advance(20)
        with self.assertRaisesRegex(Broken, '4001'):
            check_settled(world, [4001, 4101])
        world.host.out_of_cluster = True
        with self.assertRaisesRegex(Broken, 'not ready'):
            check_settled(world, [])
        world.host.out_of_cluster = False
        world.request_shutdown(Actor.OUTSIDER, 'button')
        world.advance(60)
        check_settled(world, [4001, 4101])

    def test_hostnap_has_to_know_that_it_is_over(self):
        world = small_lab()
        check_settled(world, [4001, 4101], Report(Phase.AWAKE))
        for phase in (Phase.DRAINING, Phase.RESTORING, Phase.UNKNOWN, Phase.ASLEEP):
            with self.subTest(phase), self.assertRaisesRegex(Broken, f'not_settled.*{phase}'):
                check_settled(world, [4001, 4101], Report(phase, world.now + 60))
        world.request_shutdown(Actor.OUTSIDER, 'button')
        world.advance(60)
        check_settled(world, [], Report(Phase.ASLEEP))
        with self.assertRaisesRegex(Broken, 'not_settled.*awake'):
            check_settled(world, [], Report(Phase.AWAKE))


class ControllerClock(unittest.TestCase):
    def test_a_jump_moves_only_the_wall_clock_and_a_reboot_only_the_other(self):
        simulation = simulate(small_lab())
        clock, world = simulation.clock, simulation.world
        wall, monotonic, boot = clock.now(), clock.monotonic(), clock.boot_id()
        clock.jump(3600)
        self.assertEqual((clock.now() - wall, clock.monotonic() - monotonic), (3600, 0))
        self.assertEqual(world.now, wall)
        clock.reboot()
        self.assertEqual(clock.monotonic(), 0)
        self.assertNotEqual(clock.boot_id(), boot)
        clock.in_sync = False
        self.assertFalse(clock.synchronised())


if __name__ == '__main__':
    unittest.main()
