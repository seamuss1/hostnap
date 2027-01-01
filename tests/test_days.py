"""Whole days of a whole hostnap: the daemon's own wiring, engine and parts against a simulated host.

The other tests look at one part; here they have to get along. After every tick ``Lab`` compares what
hostnap believes with the truth and raises if a promise is broken, so each day below only adds what is
special about it: how long things may take, what the owner is told, and that the night after the trouble
is an ordinary one again.
"""
from __future__ import annotations

import logging
import unittest
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from hostnap import holds
from hostnap.claims import ClaimRequest, release
from hostnap.config import Config, parse
from hostnap.engine import VIRTUAL_STATE, DayHours, day_hours, report
from hostnap.model import Mode, Phase, Refused
from hostnap.sim.invariants import Broken
from hostnap.sim.lab import Lab
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, START, Guest, HostState, World
from hostnap.wiring import App

logging.getLogger('hostnap').addHandler(logging.NullHandler())      # its warnings are expected here

MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0
MEDIA, DESKTOP, NAS, MODELS = 4001, 4002, 4101, 4201
DRAIN_S = 5 * MINUTE            # from the end of the idle time until the host is off
BOOT_S = 4 * MINUTE             # from a wish until everything runs
WINDOW_S = 75 * MINUTE          # all backups of a night, with the wake before them

IPMI = """
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/bmc"
"""
PLUG = """
[host.power.meter]
url = "http://192.0.2.22"
mac = "00:00:5E:00:53:02"
password_file = "/etc/hostnap/plug"
"""
WOL = """
driver = "wol"
mac = "00:00:5E:00:53:01"
"""
PRESUMED = WOL + 'presumed_off = true\n'
SETTINGS = """
[controller]
time_zone = "{zone}"
check_every = "{check}"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.10:8006"]
token_file = "/etc/hostnap/token"
system_trust = true
[host.power]
{power}
[host.sleep]
idle = "{idle}"
sample_max_age = "10m"
{sleep}
[host.wake]
{wake}
[[host.guest]]
vmid = 4001
name = "media"
stop_order = 20
[[host.guest]]
vmid = 4002
name = "desktop"
role = "on_demand"
[[host.guest]]
vmid = 4101
name = "nas"
stop_order = 10
[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
guests = [4002]
[[backup.target]]
name = "nas"
guest = 4101
address = "192.0.2.51"
user = "jobs"
key_file = "/etc/hostnap/ssh-key"
known_hosts_file = "/etc/hostnap/known_hosts"
[[front]]
kind = "http"
name = "media"
listen = "127.0.0.1:18096"
target = "192.0.2.41:8096"
allow = ["192.0.2.0/24"]
guest = 4001
[[front]]
kind = "tcp"
name = "desktop"
listen = "127.0.0.1:13389"
target = "192.0.2.42:3389"
allow = ["192.0.2.0/24"]
guest = 4002
wake_on = "rdp"
{more}
"""
NIGHTLY = """
[[backup.window]]
name = "nightly"
at = "02:30"
[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [4001, 4101]
storage = "backup1"
max_runtime = "1h"
[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
max_runtime = "1h"
[[backup.window.job]]
name = "database"
kind = "unit"
target = "nas"
unit = "save-database.service"
max_runtime = "1h"
"""
EVENING = """
[[host.wake.schedule]]
name = "evening"
at = "18:00"
until = "20:00"
"""


def settings(*, idle: str = '30m', check: str = '3m', power: str = IPMI, sleep: str = '', wake: str = '',
             more: str = NIGHTLY, zone: str = 'UTC') -> Config:
    """For days on which little happens the host is looked at every three minutes, and otherwise every
    minute, as is usual."""
    return parse(SETTINGS.format(idle=idle, check=check, power=power, sleep=sleep, wake=wake, more=more,
                                 zone=zone))


def brisk(**changes: str) -> Config:
    return settings(**{'idle': '5m', 'check': '1m', 'more': '', **changes})


class Days(unittest.TestCase):
    maxDiff = None

    def lab(self, config: Config | None = None, world: World | None = None, *, armed: bool = True) -> Lab:
        lab = Lab(config or settings(), world or small_lab())
        self.addCleanup(lab.close)
        if armed:
            lab.arm()
        return lab

    def at(self, hour: float, day: int = 0) -> float:
        """A time of the simulation, which begins on day 0 at 07:00 UTC."""
        return START + day * DAY + (hour - 7) * HOUR

    def assert_asleep(self, lab: Lab) -> None:
        self.assertIs(lab.world.host.state, HostState.OFF, lab.describe())
        self.assertIs(lab.phase, Phase.ASLEEP)

    def falls_asleep(self, lab: Lab, within_s: float | None = None) -> None:
        """From now, when the last use has just ended."""
        sleep = lab.config.host.sleep
        lab.until(Phase.ASLEEP, within_s or sleep.idle_s + DRAIN_S + 3 * lab.config.controller.check_every_s)
        self.assert_asleep(lab)

    def ordinary_night(self, lab: Lab, day: int) -> None:
        """Asleep before the window, everything saved, and asleep soon after it."""
        lab.run_to(self.at(2.4, day))
        self.assert_asleep(lab)
        alerts = len(lab.alerts())
        lab.run_to(self.at(2.5, day) + WINDOW_S + lab.config.host.sleep.idle_s + HOUR / 4)
        self.assert_asleep(lab)
        window = lab.app.backup.history(1)[0]
        self.assertEqual(window.result, 'ok', lab.describe())
        self.assertEqual(len(window.attempts), 4)
        self.assertGreaterEqual(window.opened, self.at(2.5, day))
        self.assertEqual(lab.alerts()[alerts:], [])


class Ordinary(Days):
    def test_an_ordinary_backup_window_over_an_hour_does_not_raise_awake_long(self) -> None:
        world = small_lab()
        world.guests[4001].backup_s = 65 * MINUTE
        more = NIGHTLY.replace('max_runtime = "1h"', 'max_runtime = "90m"', 1)
        lab = self.lab(settings(more=more, sleep='awake_alert = "1h"'), world)
        lab.run_to(self.at(2.5, 1) + HOUR + 10 * MINUTE)
        self.assertTrue(lab.app.backup.current())
        self.assertEqual(lab.phase, Phase.AWAKE)
        self.assertNotIn('awake-long', lab.alerts())
        self.falls_asleep(lab, 2 * HOUR)
        self.assertEqual(lab.app.backup.history(1)[0].result, 'ok')
        self.assertNotIn('awake-long', lab.alerts())

    def test_a_backup_window_does_not_suppress_awake_long_while_another_blocker_stands(self) -> None:
        world = small_lab()
        world.guests[4001].backup_s = 80 * MINUTE
        more = NIGHTLY.replace('max_runtime = "1h"', 'max_runtime = "90m"', 1)
        lab = self.lab(settings(more=more, sleep='awake_alert = "1h"'), world)
        lab.run_to(self.at(2.5, 1) + 5 * MINUTE)
        self.assertTrue(lab.app.backup.current())
        world.guests[4001].paused = True
        lab.run_to(self.at(2.5, 1) + HOUR + 20 * MINUTE)
        self.assertTrue(lab.app.backup.current())
        self.assertIn('awake-long', lab.alerts(), lab.describe())

    def test_three_days_with_backups_a_film_in_the_evening_and_a_visitor_at_noon(self) -> None:
        lab = self.lab(settings(more=NIGHTLY + EVENING, power=IPMI + PLUG))
        world = lab.world
        for day in range(3):
            with self.subTest(day=day):
                lab.run_to(self.at(12, day))
                self.assert_asleep(lab)

                boots, asked = world.host.boots, world.now
                lab.knock('media', 'somebody opens media')
                lab.until(lambda: world.guests[MEDIA].ready, BOOT_S)
                self.assertLess(world.now - asked, BOOT_S)
                world.person_arrives(MEDIA)
                lab.run(1.5 * HOUR)
                self.assertIs(lab.phase, Phase.AWAKE, 'nobody is interrupted')
                self.assertIn(f'traffic:{MEDIA}', [one.key for one in lab.snapshot.reasons])
                world.person_leaves(MEDIA)
                self.falls_asleep(lab)
                self.assertEqual(world.host.boots, boots + 1)

                lab.run_to(self.at(18, day) + BOOT_S)
                self.assertIs(lab.phase, Phase.AWAKE)
                lab.run_to(self.at(20, day) - MINUTE)
                self.assertIs(lab.phase, Phase.AWAKE, 'the schedule keeps it on until its end')
                self.falls_asleep(lab, 45 * MINUTE)
                self.ordinary_night(lab, day + 1)
        self.assertEqual(lab.alerts(), [])
        self.assertEqual([window.result for window in lab.app.backup.history()], ['ok'] * 3)
        self.assertEqual(world.host.boots, 1 + 1 + 3 * 3, 'the drill, and three wakes a day')

    def test_a_single_host_without_a_cluster(self) -> None:
        lab = self.lab(world=standalone_lab())
        self.ordinary_night(lab, 1)
        self.ordinary_night(lab, 2)
        self.assertEqual(lab.alerts(), [])

    def test_new_backup_work_interrupts_the_drain_after_a_window(self) -> None:
        lab = self.lab()
        lab.run_to(self.at(2.5, 1))
        lab.until(lambda: any(one.result == 'ok' for one in lab.app.backup.history()), WINDOW_S)
        lab.until(Phase.DRAINING, HOUR)
        shutdowns = lab.asked('host.shutdown')
        task = lab.world.start_backup((MEDIA,), 'backup1', PERSON)
        lab.until(Phase.RESTORING, MINUTE)
        self.assertIn('backup', lab.events('drain-cancelled')[-1].text)
        self.assertEqual(lab.asked('host.shutdown'), shutdowns)
        lab.until(lambda: not task.running, 20 * MINUTE)
        self.falls_asleep(lab, HOUR)
        self.assertEqual(lab.asked('host.shutdown'), shutdowns + 1)

    def test_background_traffic_that_never_ends_is_shown_with_a_limit_that_fits(self) -> None:
        lab = self.lab(armed=False)
        lab.world.set_traffic(MEDIA, 50_000)        # in each direction, all day long
        lab.run(3 * HOUR)
        reason = next(one for one in lab.snapshot.reasons if one.key == f'traffic:{MEDIA}')
        suggested = reason.detail['suggested_limit']
        self.assertGreater(suggested, 100_000)
        host = lab.config.host
        lab.config = replace(lab.config, host=replace(host, guests=tuple(
            replace(one, traffic_limit=suggested) if one.vmid == MEDIA else one for one in host.guests)))
        lab.down(5)
        lab.arm()
        self.falls_asleep(lab)


class DemandInEveryPhase(Days):
    """Whoever asks gets the host, whatever it is doing, without asking twice."""

    def lab_in(self, phase: Phase) -> tuple[Lab, int]:
        """A lab in this phase, and how often the host had been started before."""
        # Without a power sensor nobody can tell what became of a host that somebody else switches off.
        blind = phase is Phase.UNKNOWN
        lab = self.lab(brisk(power=PRESUMED), standalone_lab()) if blind else self.lab(brisk())
        if phase is Phase.WAKING:
            lab.until(Phase.ASLEEP, HOUR)
        boots = lab.world.host.boots
        if phase is Phase.WAKING:
            lab.wake(source='cli:ann')
        elif phase is Phase.UNKNOWN:
            lab.world.request_shutdown(Actor.OUTSIDER, 'power button')
        elif phase is Phase.RESTORING:
            lab.until(Phase.DRAINING, HOUR)
            lab.until(lambda: not lab.world.guests[NAS].running, HOUR)
            lab.do(lambda app: app.engine.disarm('ann'))
        lab.until(phase, HOUR)
        return lab, boots

    def test_it(self) -> None:
        for phase, starts, within_s in (
                (Phase.AWAKE, 0, 1), (Phase.DRAINING, 0, 6 * MINUTE), (Phase.POWERING_OFF, 1, 6 * MINUTE),
                (Phase.ASLEEP, 1, BOOT_S), (Phase.WAKING, 1, BOOT_S), (Phase.RESTORING, 0, 6 * MINUTE),
                (Phase.UNKNOWN, 1, BOOT_S)):
            with self.subTest(phase=phase):
                lab, boots = self.lab_in(phase)
                asked = lab.world.now
                demand = lab.wake()
                lab.until(lambda lab=lab: lab.phase is Phase.AWAKE and lab.world.host_ready
                          and all(lab.world.guests[vmid].running for vmid in (MEDIA, NAS)), within_s + MINUTE)
                self.assertLessEqual(lab.world.now - asked, within_s + 5)
                self.assertEqual(lab.world.host.boots - boots, starts)
                with lab.app.store.read() as tx:
                    self.assertEqual(holds.find_demand(tx, demand).state, 'met')
                ready = lab.world.now
                lab.run(14 * MINUTE)
                self.assertIs(lab.phase, Phase.AWAKE, 'the host is there for a while')
                if lab.snapshot.mode is Mode.OBSERVE:
                    lab.do(lambda app: app.engine.arm('ann'))
                lab.until(Phase.ASLEEP, HOUR)
                self.assertLess(lab.world.now - ready, 15 * MINUTE + 5 * MINUTE + DRAIN_S + 2 * MINUTE)
                self.assertEqual(lab.alerts(), [])

    def test_a_client_at_a_front_gets_a_guest_that_nobody_else_starts(self) -> None:
        lab = self.lab(brisk())
        lab.until(Phase.ASLEEP, HOUR)
        lab.knock('desktop', 'a remote desktop connects')
        desktop = lab.world.guests[DESKTOP]
        lab.until(lambda: desktop.ready, BOOT_S + MINUTE)
        self.assertEqual(len(lab.world.entries('guest.start', desktop.place)), 1)
        lab.run(2 * HOUR)
        self.assertIs(lab.phase, Phase.AWAKE, 'an on-demand guest is in use for as long as it runs')
        lab.world.shutdown_guest(desktop, PERSON, 180)
        self.falls_asleep(lab)
        self.assertEqual(lab.alerts(), [])


class Cards(Days):
    def request(self, owner: str = 'cleo', **changes: object) -> ClaimRequest:
        return replace(ClaimRequest(('card0',), owner, 'render a film', 2 * HOUR, op_id=f'job-{owner}'),
                       **changes)

    def holder(self, lab: Lab) -> set[int]:
        """The guests that really have the card."""
        return {vmid for vmid, guest in lab.world.guests.items() if guest.held_gpus}

    def test_a_card_for_two_in_turn_from_a_host_that_sleeps(self) -> None:
        lab = self.lab(brisk())
        lab.until(Phase.ASLEEP, HOUR)
        first = lab.claim(self.request(guest=DESKTOP))
        second = lab.claim(self.request('dora', wait_s=4 * HOUR))
        lab.until(lambda: lab.claim_state(first) == 'granted', BOOT_S + 2 * MINUTE)
        self.assertEqual((self.holder(lab), lab.claim_state(second)), ({DESKTOP}, 'queued'))

        lab.run(HOUR)
        self.release(lab, first)
        lab.until(lambda: lab.claim_state(second) == 'granted', 15 * MINUTE)
        self.assertEqual(self.holder(lab), set(), 'the guest of the first claim has gone')
        # Nobody gives the second one back. It costs its time and nothing more.
        lab.run(2 * HOUR - MINUTE)
        self.assertEqual((lab.claim_state(second), lab.phase), ('granted', Phase.AWAKE))
        self.falls_asleep(lab)
        self.assertEqual(lab.claim_state(second), 'expired')
        self.assertEqual(lab.alerts(), [])

    def test_a_guest_that_lends_its_card_gets_it_back(self) -> None:
        world = small_lab()
        world.add_guest(Guest(MODELS, 'models', order=3, gpus=('0000:03:00,pcie=1',)), running=True)
        more = NIGHTLY + '[[host.guest]]\nvmid = 4201\nname = "models"\nreclaimable = true\n'
        lab = self.lab(settings(more=more), world)
        claim = lab.claim(self.request(guest=DESKTOP))
        lab.until(lambda: lab.claim_state(claim) == 'granted', 20 * MINUTE)
        self.assertEqual(self.holder(lab), {DESKTOP})
        lab.run(HOUR)
        self.release(lab, claim)
        lab.until(lambda: self.holder(lab) == {MODELS}, 30 * MINUTE)
        self.falls_asleep(lab)
        self.ordinary_night(lab, 1)
        self.assertEqual(lab.alerts(), [])

    def release(self, lab: Lab, claim: str) -> None:
        def give_back(app: App) -> None:
            with app.store.tx() as tx:
                release(tx, claim)
        lab.do(give_back)


class Operator(Days):
    def pause(self, lab: Lab, ttl_s: float | None) -> None:
        def ask(app: App) -> None:
            with app.store.tx() as tx:
                self.assertFalse(holds.pause(tx, 'ann', 'a new disk', ttl_s).too_late)
        lab.do(ask)

    def test_a_pause_holds_until_its_end_and_an_endless_one_until_it_is_lifted(self) -> None:
        lab = self.lab(brisk(check='3m'))
        self.pause(lab, 2 * HOUR)
        lab.run(2 * HOUR - MINUTE)
        self.assertIs(lab.phase, Phase.AWAKE)
        self.assertIn('pause', [one.key for one in lab.snapshot.reasons])
        self.falls_asleep(lab, 20 * MINUTE)

        lab.wake()
        lab.until(Phase.AWAKE, BOOT_S)
        self.pause(lab, None)
        lab.run(2.5 * DAY)
        self.assertIs(lab.phase, Phase.AWAKE)
        self.assertEqual(lab.alerts().count('pause-reminder'), 2, lab.alerts())

        def resume(app: App) -> None:
            with app.store.tx() as tx:
                self.assertTrue(holds.resume(tx))
        lab.do(resume)
        self.falls_asleep(lab)

    def test_observing_changes_nothing_and_its_report_is_true(self) -> None:
        lab = self.lab(armed=False)
        with self.assertRaisesRegex(Refused, 'only after a drill'):
            lab.do(lambda app: app.engine.arm('ann'))
        world = lab.world
        used_s = 0.0
        for day in range(2):
            lab.run_to(self.at(20, day))
            world.person_arrives(MEDIA)
            lab.run(2 * HOUR)
            world.person_leaves(MEDIA)
            used_s += 2 * HOUR
        lab.run_to(self.at(7, 2))
        for what in ('host.shutdown', 'host.on', 'guest.shutdown', 'guest.start'):
            self.assertEqual(lab.asked(what), 0, what)
        self.assertEqual(world.host.boots, 1)
        self.assertEqual([one.result for one in lab.app.backup.history()], ['ok', 'ok'],
                         'backups are made in this mode as well')
        with lab.app.store.read() as tx:
            found = report(tx, START)
        # Awake for the film, and for the idle time after it and after the start of hostnap. The backups
        # do not end a sleep that is only imagined, but the wish of their window for the host does.
        asleep_s = found.seconds[VIRTUAL_STATE]
        self.assertGreater(asleep_s, 2 * DAY - used_s - 5 * (HOUR / 2) - 2 * WINDOW_S)
        self.assertLess(asleep_s, 2 * DAY - used_s - 3 * (HOUR / 2))
        self.assertAlmostEqual(found.awake_for[f'traffic:{MEDIA}'], used_s, delta=30 * MINUTE)
        self.assertEqual(found.sleeps, 0)
        self.assertEqual(lab.alerts(), [])

    def test_a_drill_that_fails_does_not_arm_and_a_new_power_configuration_needs_another(self) -> None:
        lab = self.lab(brisk(), armed=False)
        bmc = lab.world.bmc
        assert bmc is not None
        lab.until(lambda: lab.snapshot.virtual_sleep is not None, HOUR)
        bmc.ignores = ('on',)
        with self.assertRaisesRegex(AssertionError, 'drill did not pass'):
            lab.drill()
        self.assertEqual(lab.alerts().count('drill-failed'), 1, lab.alerts())
        self.assertIn('wake-failed', lab.alerts())
        with self.assertRaisesRegex(Refused, 'drill'):
            lab.do(lambda app: app.engine.arm('ann'))
        # The owner walks to the machine and presses the button, then repairs the BMC.
        lab.world.power_on(Actor.OUTSIDER, 'power button')
        bmc.ignores = ()
        lab.until(lambda: lab.phase is Phase.AWAKE and lab.world.guests[MEDIA].running, HOUR)
        lab.drill()
        lab.do(lambda app: app.engine.arm('ann'))
        self.falls_asleep(lab)

        lab.wake()
        lab.until(Phase.AWAKE, BOOT_S)
        plug = brisk(power=IPMI.replace('user = "hostnap"', 'user = "keeper"'))
        bmc.user = 'keeper'
        lab.config = plug
        lab.down(5)
        lab.run(3 * HOUR)
        self.assertIs(lab.phase, Phase.AWAKE)
        self.assertIn('wake-unproven', [one.key for one in lab.snapshot.reasons])
        lab.drill()
        self.falls_asleep(lab)


class Watched(Days):
    def test_the_lab_notices_an_event_that_gives_a_hold_away(self) -> None:
        """Everybody may read the events, and whoever knows the id of a hold can end it."""
        lab = self.lab(brisk(), armed=False)
        demand = lab.wake()

        def tells(app: App) -> None:
            with app.store.tx() as tx:
                tx.event('demand', f'Somebody made {demand}.')
        with self.assertRaisesRegex(Broken, 'id of a hold'):
            lab.do(tells)


class Trouble(Days):
    """Something breaks. hostnap keeps its promises, the owner hears of it once, and when it has been
    repaired everything goes on without a word to hostnap."""

    def test_a_guest_that_refuses_to_stop(self) -> None:
        lab = self.lab(settings(more=''))
        nas = lab.world.guests[NAS]
        nas.ignores_shutdown = True
        lab.run(1.5 * DAY)
        self.assertIsNot(lab.world.host.state, HostState.OFF)
        self.assertTrue(lab.world.guests[MEDIA].running and nas.running)
        self.assertEqual(lab.asked('host.shutdown'), 1, 'only that of the drill')
        # Pauses of 5, 15 and 60 minutes and then 4 hours between the attempts.
        self.assertLess(len(lab.events('drain-started')), 14)
        # Told at once and reminded after a day.
        self.assertEqual(lab.alerts(), ['drain-failed'] * 2)
        self.assertIn('nas', lab.simulation.notifier.sent[0][1])
        nas.ignores_shutdown = False
        self.falls_asleep(lab, 4 * HOUR + HOUR)
        self.assertEqual(lab.alerts('clear'), ['asleep'])

    def restarted_in_a_drain(self, begin: str, silent_s: float) -> Lab:
        """hostnapd begins again while the first guest shuts down, and has read no power source yet."""
        lab = self.lab(brisk())
        lab.do(lambda app: app.engine.start_drill('ann') if begin == 'drill' else app.engine.sleep_now('ann'))
        lab.until(lambda: lab.snapshot.step.startswith('Waiting for'), 10 * MINUTE)
        bmc = lab.world.bmc
        assert bmc is not None
        bmc.reachable = silent_s == 0
        lab.world.after(silent_s, lambda: setattr(bmc, 'reachable', True))
        lab.down(5, reboots=False)
        return lab

    def test_a_restart_in_the_middle_of_a_drain_changes_nothing(self) -> None:
        for begin in ('sleep', 'drill'):
            for silent_s in (0, 15):
                with self.subTest(begin, silent_s=silent_s):
                    lab = self.restarted_in_a_drain(begin, silent_s)
                    cancelled = len(lab.events('drain-cancelled', 'drain-failed'))
                    lab.until(Phase.ASLEEP, 10 * MINUTE)
                    self.assertEqual(len(lab.events('drain-cancelled', 'drain-failed')), cancelled)
                    if begin == 'sleep':
                        assert lab.snapshot.sleep_request is not None
                        self.assertEqual(lab.snapshot.sleep_request.state, 'done')
                        continue
                    lab.until(Phase.AWAKE, 10 * MINUTE)
                    assert lab.snapshot.drill is not None
                    self.assertEqual(lab.snapshot.drill.state, 'passed')

    def test_a_bmc_that_stays_silent_after_a_restart_ends_the_drain_in_time(self) -> None:
        lab = self.restarted_in_a_drain('sleep', DAY)
        shutdowns = lab.asked('host.shutdown')
        lab.until(Phase.RESTORING, 10 * MINUTE)
        lab.until(Phase.AWAKE, 10 * MINUTE)
        lab.check_settled()
        self.assertEqual(lab.asked('host.shutdown'), shutdowns)

    def test_a_bmc_that_says_off_while_the_host_is_on(self) -> None:
        lab = self.lab()
        bmc = lab.world.bmc
        assert bmc is not None
        lab.wake()
        bmc.says = 'off'
        lab.run(6 * HOUR)
        self.assertIsNot(lab.world.host.state, HostState.OFF, 'nobody could see it go off')
        self.assertIn('awake-long', lab.alerts())
        bmc.says = ''
        lab.run(2 * HOUR)
        self.assertIsNot(lab.world.host.state, HostState.OFF, 'a source that lied needs a new drill')
        lab.drill()
        self.falls_asleep(lab)
        self.ordinary_night(lab, 1)

    def test_a_bmc_that_says_on_while_the_host_is_off(self) -> None:
        lab = self.lab()
        bmc = lab.world.bmc
        assert bmc is not None
        bmc.says = 'on'
        lab.run(8 * HOUR)
        self.assertIs(lab.world.host.state, HostState.OFF)
        self.assertIsNot(lab.phase, Phase.ASLEEP)
        self.assertEqual(lab.alerts(), ['power-off-slow'])
        # The night's window needs the host, and the BMC says it is on already.
        lab.run_to(self.at(2.5, 1) + HOUR)
        bmc.says = ''
        lab.settle(3 * HOUR)
        self.ordinary_night(lab, 2)

    def test_a_dump_does_not_keep_proxmox_from_starting_the_guest(self) -> None:
        """After a shutdown by hand hostnap does not know which guests ran, so it leaves them to the autostart
        of Proxmox. That begins some seconds after a single host answers, and cannot start a guest that is
        being saved by then."""
        lab = self.lab(world=standalone_lab())
        lab.world.request_shutdown(Actor.OUTSIDER, 'power button')
        self.falls_asleep(lab, 10 * MINUTE)
        lab.run_to(self.at(2.5, 1) + 10 * MINUTE)
        self.assertTrue(lab.world.guests[MEDIA].running and lab.world.guests[NAS].running)
        self.assertEqual(lab.world.guests[MEDIA].started_at, lab.world.guests[NAS].started_at + 1)
        self.ordinary_night(lab, 2)
        self.assertEqual([window.result for window in lab.app.backup.history()], ['ok', 'ok'])

    def test_a_token_that_stops_working(self) -> None:
        for name, breaks in (
                ('revoked', lambda token: setattr(token, 'secret', '00000000-0000-4000-8000-000000000000')),
                ('may not shut the host down', lambda token: token.acl['/nodes/titan'].pop('Sys.PowerMgmt')),
                ('may not stop guests', lambda token: token.acl['/vms'].pop('VM.PowerMgmt')),
                ('may not see a guest', lambda token: token.acl.update({f'/vms/{MEDIA}': {}})),
                ('sees nothing', lambda token: token.acl.clear())):
            with self.subTest(name):
                lab = self.lab(brisk(check='3m', more=NIGHTLY))
                token = lab.simulation.pve.tokens[0]
                before = token.secret, {path: dict(rights) for path, rights in token.acl.items()}
                breaks(token)
                lab.run(12 * HOUR)
                self.assertIsNot(lab.world.host.state, HostState.OFF, lab.describe())
                self.assertNotEqual(lab.alerts(), [])
                self.assertLess(len(lab.alerts()), 6, lab.alerts())
                self.assertTrue(lab.world.guests[MEDIA].running)
                token.secret = before[0]
                token.acl.clear()
                token.acl.update(before[1])
                self.falls_asleep(lab, 5 * HOUR)
                self.ordinary_night(lab, 1)

    def test_a_refused_login_leaves_no_secret_in_the_files_of_the_database(self) -> None:
        lab = self.lab(brisk(check='3m'))
        token = lab.simulation.pve.tokens[0]
        secret, token.secret = token.secret, '00000000-0000-4000-8000-000000000000'
        lab.run(6 * HOUR)
        kept = b''.join(path.read_bytes() for path in lab.app.store._path.parent.iterdir() if path.is_file())
        self.assertIn(b'answered 401', kept)            # the refusal is on record, and only the refusal
        self.assertNotIn(secret.encode(), kept)

    def test_a_cluster_that_needs_the_vote_of_the_host(self) -> None:
        lab = self.lab()
        lab.world.qdevice_up = False
        lab.run(6 * HOUR)
        self.assertIsNot(lab.world.host.state, HostState.OFF)
        self.assertIn('cluster-quorum', [one.key for one in lab.snapshot.reasons])
        self.assertEqual(lab.alerts(), ['awake-long'])
        lab.world.qdevice_up = True
        self.falls_asleep(lab)
        self.ordinary_night(lab, 1)

    def test_a_host_that_does_not_find_its_cluster_after_the_wake(self) -> None:
        lab = self.lab()
        lab.run_to(self.at(12))
        lab.world.host.out_of_cluster = True
        lab.run_to(self.at(6, 1))
        self.assertIn('not-joined', lab.alerts())
        lab.world.host.out_of_cluster = False
        lab.settle(HOUR)
        self.ordinary_night(lab, 2)

    def test_a_backup_that_leaves_nothing_behind_is_no_success(self) -> None:
        lab = self.lab()
        lab.world.guests[MEDIA].backup_fault = 'no_volume'
        lab.run_to(self.at(6, 1))
        self.assertEqual(lab.app.backup.history(1)[0].result, 'partial')
        self.assertEqual(lab.alerts(), ['window-partial'])
        self.assert_asleep(lab)
        lab.world.guests[MEDIA].backup_fault = ''
        self.ordinary_night(lab, 2)


class WakeOnLan(Days):
    """The cheapest setup: nothing can measure whether the host is on."""

    def test_days_with_wake_on_lan_only(self) -> None:
        for name, world in (('single', standalone_lab()), ('cluster', small_lab())):
            with self.subTest(name):
                lab = self.lab(settings(power=PRESUMED), world)
                self.assertEqual(world.host.boots, 3, 'its drill has two rounds')
                self.ordinary_night(lab, 1)
                self.assertTrue(lab.events('asleep')[-1].detail['presumed'])
                self.assertEqual(lab.alerts(), [])

    def test_a_plug_that_measures_makes_the_sleep_certain(self) -> None:
        lab = self.lab(settings(power=WOL + PLUG))
        self.ordinary_night(lab, 1)
        self.assertFalse(lab.events('asleep')[-1].detail['presumed'])

    def test_a_power_cut_in_the_middle_of_the_backups(self) -> None:
        """Nobody can see that the host stays off afterwards, and the other backups still need it."""
        for name, power in (('measured', IPMI), ('not measured', PRESUMED)):
            with self.subTest(name):
                world = standalone_lab()
                world.host.after_mains = 'off'
                lab = self.lab(settings(power=power), world)
                lab.run_to(self.at(2.5, 1) + 5 * MINUTE)
                lab.down(MINUTE, host_too=True)
                lab.run_to(self.at(6, 1))
                window = lab.app.backup.history(1)[0]
                self.assertEqual([one.outcome for one in window.attempts].count('ok'), 3, lab.describe())
                self.assertEqual(window.result, 'partial')
                self.assert_asleep(lab)
                self.ordinary_night(lab, 2)

    def test_a_network_card_that_forgets_to_listen_after_a_power_cut(self) -> None:
        world = standalone_lab()
        lab = self.lab(settings(power=PRESUMED), world)
        lab.run_to(self.at(12))
        self.assert_asleep(lab)
        world.host.wol_after_mains = False
        lab.down(20 * MINUTE, host_too=True)
        lab.run_to(self.at(6, 1))
        self.assertIn('wake-failed', lab.alerts())
        world.power_on(Actor.OUTSIDER, 'power button')
        world.host.wol_after_mains = True
        lab.settle(3 * HOUR)
        self.ordinary_night(lab, 2)


class Clocks(Days):
    def windows(self, zone: str, begin: datetime, at: str, nights: int) -> list[tuple[str, str]]:
        start = begin.timestamp()
        window = NIGHTLY.replace('"02:30"', f'"{at}"')
        lab = self.lab(settings(zone=zone, more=window), small_lab(start=start))
        lab.run_to(start + nights * DAY)
        self.assertEqual(lab.alerts(), [])
        self.assert_asleep(lab)
        found = lab.app.backup.history()[::-1]
        self.assertEqual({one.result for one in found}, {'ok'})
        return [(one.local_date, datetime.fromtimestamp(one.opened, ZoneInfo(zone)).strftime('%H:%M %Z'))
                for one in found]

    def test_the_night_without_the_hour_of_the_backup(self) -> None:
        zone = 'America/New_York'
        self.assertEqual(self.windows(zone, datetime(2026, 3, 7, 12, tzinfo=ZoneInfo(zone)), '02:30', 3), [
            ('2026-03-08', '03:30 EDT'), ('2026-03-09', '02:30 EDT'), ('2026-03-10', '02:30 EDT')])

    def test_the_night_with_the_hour_of_the_backup_twice(self) -> None:
        zone = 'Europe/Berlin'
        self.assertEqual(self.windows(zone, datetime(2026, 10, 24, 12, tzinfo=ZoneInfo(zone)), '02:30', 3), [
            ('2026-10-25', '02:30 CEST'), ('2026-10-26', '02:30 CET'), ('2026-10-27', '02:30 CET')])

    def test_a_controller_that_starts_with_a_wrong_date(self) -> None:
        """A small computer without a battery comes up with an old date until it has asked for the time."""
        lab = self.lab()
        lab.run_to(self.at(1, 1))
        clock = lab.simulation.clock
        clock.in_sync = False
        clock.jump(-300 * DAY)
        lab.down(10 * MINUTE)
        lab.run_to(self.at(3.5, 1))
        self.assert_asleep(lab)
        self.assertEqual(lab.app.backup.history(), [], 'nobody knows that it is time')
        clock.jump(300 * DAY)
        clock.in_sync = True
        lab.run_to(self.at(6, 1))
        self.assertEqual([(one.local_date, one.result) for one in lab.app.backup.history()],
                         [('2026-03-03', 'ok')], 'once, and an hour late')
        self.assertEqual(lab.alerts(), ['clock-waits'], 'the owner hears that the backup waits for the clock')
        self.ordinary_night(lab, 2)


class Reports(Days):
    """The day report reads the runs and the samples: only the time inside a run counts as a state,
    a sample speaks until the next one comes, and a silence between two runs is unlogged."""

    def hours(self, lab: Lab, since: float) -> tuple[DayHours, ...]:
        with lab.app.store.read() as tx:
            return day_hours(tx, since, lab.config.controller.time_zone)

    def test_the_days_split_at_local_midnight(self) -> None:
        """Berlin is one hour ahead of UTC on 2 March 2026, so its days hold 16, 24 and 8 of the 48
        hours of the window — not 17, 24 and 7 as a split at the UTC midnight would give."""
        lab = self.lab(settings(zone='Europe/Berlin', more=''))
        lab.run_to(START + 2 * DAY)
        hours = self.hours(lab, START)
        self.assertEqual([one.day for one in hours], ['2026-03-02', '2026-03-03', '2026-03-04'])
        self.assertEqual([round(one.off_s + one.on_s + one.unlogged_s) for one in hours],
                         [16 * HOUR, 24 * HOUR, 8 * HOUR],
                         'the split is at the local midnight, not at the UTC one')
        self.assertEqual([(one.off_s, one.on_s, one.unlogged_s) for one in hours[1:]],
                         [(24 * HOUR, 0, 0), (8 * HOUR, 0, 0)])

    def test_a_day_across_a_dst_change_keeps_its_real_length(self) -> None:
        """Berlin falls back one hour on 25 October 2026: that day has 25 of them, and the report
        counts all of it, whatever the clocks did inside."""
        zone = ZoneInfo('Europe/Berlin')
        begin = datetime(2026, 10, 24, 12, tzinfo=zone).timestamp()
        end = datetime(2026, 10, 26, 12, tzinfo=zone).timestamp()     # two of its own days, not of UTC's
        lab = self.lab(settings(zone='Europe/Berlin', more=''), small_lab(start=begin))
        lab.run_to(end)
        hours = self.hours(lab, begin)
        self.assertEqual([(one.day, round(one.off_s + one.on_s + one.unlogged_s)) for one in hours],
                         [('2026-10-24', 12 * HOUR), ('2026-10-25', 25 * HOUR), ('2026-10-26', 12 * HOUR)])
        self.assertEqual((hours[1].off_s, hours[1].on_s, hours[1].unlogged_s), (25 * HOUR, 0, 0))

    def test_a_silence_is_unlogged_not_guessed(self) -> None:
        """hostnapd that did not run leaves the time it missed unlogged: it is not counted as off
        just because the host happened to be off then, nor as on, however the world looked."""
        lab = self.lab(brisk())
        lab.run(HOUR)
        quiet = sum(one.unlogged_s for one in self.hours(lab, START))
        lab.down(10 * MINUTE)
        lab.run(HOUR)
        found = self.hours(lab, START)
        gap = sum(one.unlogged_s for one in found) - quiet
        self.assertGreaterEqual(gap, 10 * MINUTE - 1, 'the whole silence is unlogged, to the second')
        self.assertLess(gap, 12 * MINUTE, 'and only the silence: the ticks around it are logged')
        with lab.app.store.read() as tx:
            summary = report(tx, START)
        self.assertAlmostEqual(summary.until - summary.since - sum(summary.seconds.values()),
                               sum(one.unlogged_s for one in found)
                               - summary.seconds.get(Phase.UNKNOWN, 0.0), delta=0.05)
        self.assertAlmostEqual(sum(one.off_s + one.on_s + one.unlogged_s for one in found),
                               lab.world.now - START, delta=0.05,
                               msg='the days still tile the whole window')

    def test_hostnap_that_ran_the_whole_time_has_nothing_unlogged(self) -> None:
        """The newest note of a run is up to a minute old. That minute is not a silence."""
        lab = self.lab(brisk())
        lab.run(HOUR + 40)
        self.assertEqual([one.unlogged_s for one in self.hours(lab, START + MINUTE)], [0.0])

    def test_time_in_which_the_power_state_was_not_known_is_unlogged(self) -> None:
        """hostnap ran, and could not tell whether the host was on. That is not counted as on."""
        lab = self.lab(brisk())
        lab.run(HOUR)

        def forget(app: App) -> None:
            with app.store.tx() as tx:
                tx.execute("UPDATE samples SET state = 'unknown'")
        lab.do(forget)
        one, = self.hours(lab, START)
        self.assertEqual((one.off_s, one.on_s, dict(one.reasons)), (0.0, 0.0, {}))
        self.assertAlmostEqual(one.unlogged_s, lab.world.now - START, delta=0.05)

    def test_each_sample_counts_until_the_next(self) -> None:
        """Every stretch of a day belongs to exactly one sample, and every on hour carries exactly
        the reason of the sample in force: the days and the whole report read the same samples."""
        lab = self.lab(brisk())
        self.falls_asleep(lab)                       # the drill left the host awake
        lab.knock('media', 'somebody opens media')
        lab.until(lambda: lab.world.guests[MEDIA].ready, BOOT_S)
        lab.world.person_arrives(MEDIA)
        lab.run(2 * HOUR)
        self.assertIs(lab.phase, Phase.AWAKE)
        lab.world.person_leaves(MEDIA)
        self.falls_asleep(lab)
        with lab.app.store.read() as tx:
            found = day_hours(tx, START, lab.config.controller.time_zone)
            made = report(tx, START)
        self.assertEqual([one.day for one in found], ['2026-03-02'], 'the window is within one day')
        one = found[0]
        self.assertAlmostEqual(one.off_s + one.on_s + one.unlogged_s, lab.world.now - START, delta=0.05,
                               msg='the samples tile the window, each stretch counted once')
        self.assertAlmostEqual(one.unlogged_s, made.seconds.get(Phase.UNKNOWN, 0.0), delta=0.05,
                               msg='hostnap ran the whole time; only its first look knew nothing')
        self.assertAlmostEqual(sum(one.reasons.values()), one.on_s, delta=0.05,
                               msg='every on hour has exactly one reason')
        awake_s = sum(seconds for state, seconds in made.seconds.items()
                      if state not in (Phase.ASLEEP, Phase.UNKNOWN))
        self.assertAlmostEqual(one.on_s, awake_s, delta=0.1,
                               msg='the days and the report read the same samples')
        self.assertGreater(one.reasons[f'traffic:{MEDIA}'], 1.5 * HOUR,
                           'the two hours of the visitor are there under their own reason')

    def test_days_never_delete_the_record(self) -> None:
        """However often the days are asked for, and however far back the window reaches, reading
        them changes nothing: the runs, the samples and the events stay as they were."""
        lab = self.lab(brisk())
        lab.run(HOUR)

        def counts() -> list[int]:
            with lab.app.store.read() as tx:
                return [int(tx.query(f'SELECT count(*) FROM {name}')[0][0])
                        for name in ('runs', 'samples', 'events')]

        before = counts()
        for _ in range(3):
            self.hours(lab, START)
        self.assertEqual(counts(), before, 'reading the days deletes nothing')
        found = self.hours(lab, START - DAY)         # a window older than anything in the store
        self.assertAlmostEqual(sum(one.off_s + one.on_s + one.unlogged_s for one in found),
                               lab.world.now - START + DAY, delta=0.05)

    def test_a_broken_row_does_not_break_the_days(self) -> None:
        """A runs row that says the impossible — a began after its own last, a run in the future —
        is no proof of anything: the days still come, and the time such rows cover is unlogged."""
        lab = self.lab(brisk())
        lab.run(HOUR)

        def spoil(app: App) -> None:
            with app.store.tx() as tx:
                tx.execute('UPDATE runs SET began = last + 8640000 '
                           'WHERE rowid = (SELECT max(rowid) FROM runs)')
                tx.execute('INSERT INTO runs (began, last) VALUES (?, ?)',
                           lab.world.now + DAY, lab.world.now + DAY)
        lab.do(spoil)
        found = self.hours(lab, START)
        self.assertGreaterEqual(len(found), 1)
        self.assertAlmostEqual(sum(one.off_s + one.on_s + one.unlogged_s for one in found),
                               lab.world.now - START, delta=0.05,
                               msg='the days still tile the window')
        self.assertGreater(sum(one.unlogged_s for one in found), 0.0,
                           'the time the broken rows claim has no proof, and is unlogged')


if __name__ == '__main__':
    unittest.main()
