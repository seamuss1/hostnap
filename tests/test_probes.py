"""What keeps the host awake, looked at with the real API client against the simulated host, and
with views made by hand where the simulator would have to be bent too far."""
from __future__ import annotations

import json
import threading
import unittest
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any
from unittest import mock

from hostnap import config
from hostnap.model import Blocker, GuestState, HostView, Kind, Mode, Phase, Power, Unavailable
from hostnap.parts import Look
from hostnap.ports import Finished, Reading
from hostnap.power import PowerPanel, PowerView, build_driver
from hostnap.probes import ERRORS_LIMIT, MEASURE_S, WAKE_UNPROVEN, GuestTraffic, Probes
from hostnap.pve import Cluster, Endpoint, Member, PveClient, PveView
from hostnap.sim.controller import simulate
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.world import PERSON, Caller, Guest, Peer, World
from tests import test_engine_support as engine

KIB, MIB = 1024, 1024 * 1024
TOKEN = 'hostnap@pve!controller'
IPMI = 'driver = "ipmi"\naddress = "192.0.2.30"\nuser = "hostnap"\npassword_file = "/etc/hostnap/ipmi"\n'
GUESTS = '''
[[host.guest]]
vmid = 4001
name = "media"
[[host.guest]]
vmid = 4002
role = "on_demand"
[[host.guest]]
vmid = 4101
'''
LOOKING = (Phase.AWAKE, Phase.DRAINING, Phase.RESTORING)
MINUTE, HOUR = 60.0, 3600.0


def host(extra: str = GUESTS, *, sleep: str = '', every: str = '60s') -> config.HostConfig:
    return config.parse(f'''
[controller]
check_every = "{every}"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.10:8006"]
token_file = "/etc/hostnap/token"
fingerprints = ["{'ab' * 32}"]
[host.power]
{IPMI}
[host.sleep]
{sleep}
{extra}''').host


def check(name: str, *more: str) -> str:
    return '\n'.join(('[[host.check]]', f'name = "{name}"', f'command = ["/opt/{name}"]', *more, ''))


class StubRunner:
    """Local programs by name: an answer, an exception, or a function that gives one."""

    def __init__(self, programs: Mapping[str, Any] | None = None) -> None:
        self.programs = dict(programs or {})
        self.limits: dict[str, float] = {}

    def run(self, argv: Sequence[str], *, stdin: str = '', env: Mapping[str, str] | None = None,
            timeout_s: float = 20.0) -> Finished:
        name = argv[0].rpartition('/')[2]
        self.limits[name] = timeout_s
        answer = self.programs[name]
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        return answer if isinstance(answer, Finished) else Finished(0, answer, '')


class StubPanel:
    """A panel that says what the test wants. By default all is well."""

    def __init__(self) -> None:
        self.driver = mock.Mock()
        self.driver.name = 'bmc'
        self.can_tell_off = True
        self.names = ('bmc', 'network')
        self.unread: tuple[str, ...] = ()
        self.power = Power.ON
        self.findings: tuple[Blocker, ...] = ()
        self.asked: list[Any] = []

    def read(self, api: Any = None) -> PowerView:
        self.asked.append(api)
        readings = tuple(Reading(name, Power.UNKNOWN, 0.0) for name in self.names if name not in self.unread)
        return PowerView(0.0, self.power, 'silent', 'The host is silent.', readings=readings,
                         findings=self.findings)


def view(*guests: GuestState, **more: Any) -> PveView:
    """A quiet host without a cluster."""
    ready: dict[str, Any] = {
        'at': 1000.0, 'power': Power.ON, 'api': True, 'booted_at': 0.0, 'guests': guests, 'tasks': (),
        'cluster': Cluster(False, None, (Member('titan', True),)), 'ha_guests': (), 'keeps_quorum': True}
    return PveView(**{**ready, **more})


def media(total: int | None = 0, **more: Any) -> GuestState:
    guest = GuestState(4001, 'qemu', 'media-vm', 'running', netin=total, netout=0, uptime_s=1000)
    return replace(guest, **more)


MEDIA = '[[host.guest]]\nvmid = 4001\nname = "media"\n'


def task(kind: str, id: str = '', user: str = 'root@pam') -> dict[str, Any]:
    return {'upid': f'UPID:{kind}', 'type': kind, 'id': id, 'user': user, 'starttime': 1.0}


class Bench:
    """Probes over views made by hand."""

    def __init__(self, extra: str = MEDIA, *, sleep: str = '', every: str = '60s',
                 programs: Mapping[str, Any] | None = None,
                 drilled: Callable[[], bool] = lambda: True) -> None:
        self.runner = StubRunner(programs)
        self.panel = StubPanel()
        self.probes = Probes(host(extra, sleep=sleep, every=every), runner=self.runner, panel=self.panel,
                             token_id=TOKEN, drilled=drilled)
        self.mono = 0.0

    def look(self, seen: HostView, *, phase: Phase = Phase.AWAKE, mode: Mode = Mode.ARMED,
             after: float = 60.0) -> dict[str, Blocker]:
        self.mono += after
        found = self.probes.blockers(Look(seen, phase, seen.at, self.mono, mode))
        keys = [blocker.key for blocker in found]
        assert len(keys) == len(set(keys)), keys
        return {blocker.key: blocker for blocker in found}


class Lab:
    """Probes with the real client and the real power panel, over the simulated host."""

    def __init__(self, world: World | None = None, extra: str = GUESTS) -> None:
        self.world = world or small_lab()
        simulation = simulate(self.world)
        self.simulation = simulation
        ports = simulation.ports()
        token = simulation.pve.tokens[0]
        self.pve = PveClient('titan', [Endpoint('atlas', ports.pve)],
                             f'{token.user}!{token.tokenid}={token.secret}', ports.clock)
        self.clock = ports.clock
        bmc = self.world.bmc
        driver = build_driver('ipmi', clock=ports.clock, runner=ports.runner, network=ports.network,
                              address=bmc.address, user=bmc.user, password=bmc.password)
        proofs = mock.Mock(load_proofs=dict)
        self.panel = PowerPanel(driver=driver, network=ports.network, clock=ports.clock, proofs=proofs,
                                address='192.0.2.20')
        self.probes = Probes(host(extra), runner=ports.runner, panel=self.panel,
                             token_id=self.pve.token_id, drilled=lambda: False)

    def look(self, *, phase: Phase = Phase.AWAKE, after: float = 60.0) -> dict[str, Blocker]:
        self.world.advance(after)
        self.panel.refresh()
        seen = self.pve.view()
        look = Look(seen, phase, self.clock.now(), self.clock.monotonic(), Mode.OBSERVE)
        return {blocker.key: blocker for blocker in self.probes.blockers(look)}

    def settled(self) -> Lab:
        self.look()
        assert self.look() == {}, self.look()
        return self


class SimulatedHostTest(unittest.TestCase):
    def assertFound(self, found: Mapping[str, Blocker], **expected: Kind) -> None:
        kinds = {key.replace(':', '_').replace('-', '_'): blocker.kind for key, blocker in found.items()}
        self.assertEqual(kinds, expected)

    def test_a_quiet_host_has_no_reason_after_the_first_measurement(self) -> None:
        for lab in (Lab(), Lab(standalone_lab())):
            self.assertFound(lab.look(), traffic_settling_4001=Kind.IN_USE, traffic_settling_4101=Kind.IN_USE)
            self.assertEqual([lab.look() for _ in range(30)], [{}] * 30)

    def test_a_person_shows_in_the_traffic_and_is_gone_after_leaving(self) -> None:
        lab = Lab().settled()
        lab.world.person_arrives(4101)
        found = lab.look()
        self.assertFound(found, traffic_4101=Kind.IN_USE)
        self.assertIn('nas (4101) is in use', found['traffic:4101'].reason)
        self.assertIn('its limit is 64 KiB/s', found['traffic:4101'].reason)
        lab.world.person_leaves(4101)
        self.assertEqual(lab.look(), {})

    def test_the_running_guest_decides_by_its_role(self) -> None:
        lab = Lab().settled()
        lab.world.add_guest(Guest(4003, 'test'))
        self.assertEqual(lab.look(), {}, 'a stopped guest never matters')
        for vmid in (4002, 4003):
            lab.world.start_guest(lab.world.guests[vmid], Caller('hostnap@pve', 'controller'))
        found = lab.look()
        self.assertFound(found, guest_on_demand_4002=Kind.IN_USE, guest_unlisted_4003=Kind.IN_USE)
        self.assertIn('desktop (4002)', found['guest-on-demand:4002'].reason)

    def test_an_ignored_guest_is_not_measured(self) -> None:
        lab = Lab(extra=GUESTS.replace('vmid = 4101', 'vmid = 4101\nrole = "ignore"')).settled()
        lab.world.person_arrives(4101)
        self.assertEqual(lab.look(), {})
        lab.world.guests[4101].tags = ('Keep-Awake',)
        self.assertFound(lab.look(), guest_tag_4101=Kind.IN_USE)

    def test_the_tag_counts_only_while_the_guest_runs(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4002].tags = ('gpu', 'keep-awake')
        self.assertEqual(lab.look(), {})
        lab.world.guests[4001].tags = ('keep-awake',)
        self.assertFound(lab.look(), guest_tag_4001=Kind.IN_USE)

    def test_missing_counters_are_a_fault_and_never_quiet(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4001].counters = False
        for _ in range(3):
            self.assertFound(lab.look(), traffic_unread_4001=Kind.FAULT)

    def test_a_restart_is_measured_anew(self) -> None:
        lab = Lab().settled()
        guest = lab.world.guests[4001]
        lab.world.stop_guest(guest, PERSON)
        lab.world.start_guest(guest, PERSON)
        found = lab.look()
        self.assertFound(found, traffic_settling_4001=Kind.IN_USE)
        self.assertIn('just been restarted', found['traffic-settling:4001'].reason)
        self.assertEqual(lab.look(), {})

    def test_a_backup_is_a_job_from_beginning_to_end(self) -> None:
        lab = Lab().settled()
        lab.world.start_backup((4001, 4101), 'backup1', PERSON)
        kinds = set()
        for _ in range(12):
            kinds |= {(key, blocker.kind) for key, blocker in lab.look().items()}
        self.assertEqual(kinds, {('task:vzdump', Kind.JOB)})
        self.assertEqual(lab.look(), {})

    def test_a_console_is_a_person_and_a_migration_is_a_job(self) -> None:
        lab = Lab().settled()
        for kind, target in (('vncproxy', '4001'), ('vncproxy', '4001'), ('vncshell', ''), ('termproxy', ''),
                             ('qmigrate', '4001'), ('zfscreate', 'tank')):
            lab.world.person_works(kind, target, 90)
        found = lab.look()
        self.assertFound(found, console_vncproxy_4001=Kind.IN_USE, console_vncshell=Kind.IN_USE,
                         console_termproxy=Kind.IN_USE, task_qmigrate_4001=Kind.JOB,
                         task_zfscreate_tank=Kind.JOB)
        self.assertIn('has a console of media (4001) open', found['console:vncproxy:4001'].reason)
        self.assertEqual(found['task:qmigrate:4001'].reason,
                         'titan is busy with a migration of media (4001).')

    def test_the_drain_does_not_stop_itself(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4101].shutdown_s = 100
        lab.pve.shutdown_guest(4101, 'lxc', 180)
        self.assertEqual(lab.look(phase=Phase.DRAINING), {})
        lab.world.guests[4001].shutdown_s = 100
        lab.world.shutdown_guest(lab.world.guests[4001], PERSON, 180)
        self.assertFound(lab.look(phase=Phase.DRAINING), task_qmshutdown_4001=Kind.JOB)

    def test_the_backup_of_a_stopped_vm_is_a_job_until_its_last_trace_has_gone(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4002].backup_s = 100
        lab.world.start_backup((4002,), 'backup1', PERSON)
        kinds = {(key, one.kind) for _ in range(60) for key, one in lab.look(after=5).items()}
        self.assertEqual(kinds, {('task:vzdump:4002', Kind.JOB)})

    def test_a_lock_without_a_task_is_a_fault_after_a_moment(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4001].lock = 'backup'
        self.assertFound(lab.look(), guest_lock_4001=Kind.JOB)
        found = lab.look()
        self.assertFound(found, guest_lock_4001=Kind.FAULT)
        self.assertIn('media (4001) is locked ("backup")', found['guest-lock:4001'].reason)
        lab.world.guests[4001].lock = ''
        self.assertEqual(lab.look(), {})

    def test_a_guest_that_has_gone_is_drift(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4002].node = 'atlas'
        self.assertFound(lab.look(), guest_missing_4002=Kind.FAULT)

    def test_high_availability_is_unsafe(self) -> None:
        lab = Lab().settled()
        lab.world.guests[4001].ha = True
        found = lab.look()
        self.assertFound(found, cluster_ha=Kind.UNSAFE)
        self.assertIn('4001', found['cluster-ha'].reason)

    def test_a_cluster_that_needs_the_host_keeps_it(self) -> None:
        lab = Lab().settled()
        lab.world.qdevice_up = False
        self.assertFound(lab.look(), cluster_quorum=Kind.UNSAFE)

    def test_a_host_outside_its_cluster_stays_on(self) -> None:
        """Its guests still run. After a sleep they could not be started until the cluster is whole again."""
        lab = Lab().settled()
        lab.world.host.out_of_cluster = True
        found = lab.look()
        self.assertEqual(found['cluster-not-joined'].kind, Kind.UNSAFE)
        self.assertNotIn(Kind.IN_USE, {blocker.kind for blocker in found.values()})

    def test_a_dead_api_is_one_fault_and_not_many(self) -> None:
        lab = Lab().settled()
        lab.world.faults.add('pve *', 'status', times=None, status=503)
        found = lab.look()
        self.assertFound(found, unread_api=Kind.FAULT)
        self.assertIn('The Proxmox API of titan gives no usable answer: ', found['unread:api'].reason)

    def test_a_token_that_sees_nothing_does_not_see_an_empty_host(self) -> None:
        lab = Lab().settled()
        lab.simulation.pve.tokens[0].acl['/vms'] = {}       # a role without rights replaces what "/" gives
        found = lab.look()
        self.assertEqual(found['unread:guests'].kind, Kind.FAULT)
        self.assertIn('VM.Audit', found['unread:guests'].reason)

    def test_a_sleeping_host_has_no_faults(self) -> None:
        lab = Lab(small_lab(awake=False))
        for phase in (Phase.ASLEEP, Phase.WAKING, Phase.POWERING_OFF):
            with self.subTest(phase):
                self.assertEqual(lab.look(phase=phase), {})


class TrafficTest(unittest.TestCase):
    """Limit 64 KiB/s for both directions together."""

    def setUp(self) -> None:
        self.bench = Bench()
        self.total = 0

    def look(self, rate: float = 100.0, *, after: float = 60.0, **more: Any) -> list[tuple[str, Kind]]:
        self.total += int(rate * after)
        found = self.bench.look(view(media(self.total, **more)), after=after)
        return [(blocker.key.partition(':')[0], blocker.kind) for blocker in found.values()]

    SETTLING = [('traffic-settling', Kind.IN_USE)]     # noqa: RUF012
    BUSY = [('traffic', Kind.IN_USE)]                  # noqa: RUF012
    UNMEASURED = [('traffic-unmeasured', Kind.FAULT)]  # noqa: RUF012

    def test_the_limit_is_for_both_directions_together(self) -> None:
        self.bench.look(view(media(0)))
        half = 40 * KIB * 60
        found = self.bench.look(view(media(half, netout=half)))
        self.assertEqual(list(found), ['traffic:4001'])
        self.assertEqual(found['traffic:4001'].detail['rate'], 80 * KIB)

    def test_one_direction_alone_does_not_prove_quiet(self) -> None:
        for half in ({'netin': None, 'netout': 5}, {'netin': 5, 'netout': None}):
            self.assertEqual(list(self.bench.look(view(media(**half)))), ['traffic-unread:4001'])

    def test_a_guest_has_its_own_limit(self) -> None:
        self.bench = Bench(MEDIA + 'traffic_limit = "1 MiB/s"\n')
        self.look()
        self.assertEqual(self.look(1000 * KIB), [])
        self.assertEqual(self.look(1100 * KIB), self.BUSY)

    def test_a_sample_that_is_too_old_does_not_prove_quiet(self) -> None:
        self.look()
        self.assertEqual(self.look(after=180), [])
        self.assertEqual(self.look(after=181), self.SETTLING)
        self.assertEqual(self.look(), [])

    def test_a_lot_of_traffic_shows_even_in_an_old_sample(self) -> None:
        self.look()
        self.assertEqual(self.look(MIB, after=600), self.BUSY)

    def test_a_counter_that_fell_does_not_prove_quiet(self) -> None:
        self.look()
        self.total = -6000
        self.assertEqual(self.look(100), self.SETTLING)
        self.assertEqual(self.look(100), [])

    def test_a_restart_shows_in_the_uptime_when_the_counter_has_overtaken(self) -> None:
        self.look()
        self.assertEqual(self.look(100, uptime_s=30), self.SETTLING)

    def test_a_lot_of_traffic_shows_even_right_after_a_restart(self) -> None:
        self.look(100 * MIB)
        self.total = 0
        self.assertEqual(self.look(MIB, uptime_s=30), self.BUSY)

    def test_fast_looks_do_not_turn_a_burst_into_use(self) -> None:
        self.look()
        self.look()
        self.assertEqual(self.look(200 * KIB, after=5), [])     # 1 MB, a sixth of what a minute allows
        for _ in range(11):
            self.assertEqual(self.look(0, after=5), [])

    def test_fast_looks_see_use_at_once_and_until_it_ends(self) -> None:
        self.look()
        self.look()
        self.assertEqual(self.look(10 * MIB, after=5), self.BUSY)
        while self.look(0, after=5) == self.BUSY:
            self.assertLess(self.bench.mono, 120 + 2 * MEASURE_S + 10)
        self.assertEqual(self.look(0, after=5), [])

    def test_two_looks_at_the_same_moment_agree(self) -> None:
        self.assertEqual(self.look(), self.SETTLING)
        self.assertEqual(self.look(after=0), self.SETTLING)
        self.look()
        self.assertEqual(self.look(after=0), [])

    def test_slow_use_adds_up_over_fast_looks(self) -> None:
        self.look()
        seen = [self.look(70 * KIB, after=5) for _ in range(20)]
        self.assertEqual(seen[-1], self.BUSY)

    def test_a_guest_that_is_never_measured_becomes_a_fault(self) -> None:
        for restarting in (True, False):
            with self.subTest(restarting=restarting):
                self.setUp()
                seen = []
                for _ in range(8):
                    if restarting:
                        self.total = 0
                        seen.append(self.look(0, uptime_s=10) + self.look(uptime_s=5))
                    else:
                        seen.append(self.look(after=200))
                self.assertEqual(seen[-1][-1:], self.UNMEASURED)
                self.assertNotIn(self.SETTLING[0], seen[-1])
                self.assertEqual(self.look(MIB, after=200), self.UNMEASURED + self.BUSY, 'use stays use')

    def restart(self, minutes: int, *, down: int = 0) -> list[list[tuple[str, Kind]]]:
        """The guest runs for so long, is seen stopped for a while, and is started again."""
        seen = [self.look() for _ in range(minutes - 1 - down)]
        seen += [self.look(0, status='stopped') for _ in range(down)]
        self.total = 0
        return [*seen, self.look(0, uptime_s=10)]

    def test_a_restart_in_every_idle_interval_is_a_fault_in_every_look(self) -> None:
        """The host would never sleep. A fault that is only seen now and then never gets old, and one
        that is mixed with use never lets go."""
        for minutes, down in ((2, 0), (11, 0), (25, 0), (25, 12), (31, 0)):
            with self.subTest(minutes=minutes, down=down):
                self.setUp()
                self.assertEqual(self.look(), self.SETTLING)
                for _ in range(2):
                    self.assertEqual(self.restart(minutes, down=down),
                                     [[]] * (minutes - 1) + [self.SETTLING], 'a few are no defect')
                self.restart(minutes, down=down)
                for _ in range(6):
                    self.assertEqual(self.restart(minutes, down=down), [self.UNMEASURED] * minutes)

    def test_no_period_escapes_when_hostnap_looks_often(self) -> None:
        """Either an idle interval fits between two restarts, or they are a fault."""
        for period in range(300, 440, 10):
            self.bench = Bench(sleep='idle = "5m"\nsample_max_age = "20s"', every='10s')
            slept, quiet_since = False, None
            for second in range(0, 6 * period, 10):
                if second % period == 0:
                    self.total = 0
                seen = self.look(0 if second % period == 0 else 100, after=10, uptime_s=second % period)
                quiet_since = None if seen else quiet_since or self.bench.mono
                slept = slept or bool(quiet_since and self.bench.mono - quiet_since >= 300)
            self.assertTrue(slept or seen == self.UNMEASURED, period)

    def test_the_fault_ends_after_an_idle_interval_without_a_restart(self) -> None:
        for _ in range(5):
            self.restart(20)
        self.assertEqual([self.look() for _ in range(30)], [self.UNMEASURED] * 30)
        self.assertEqual([self.look() for _ in range(30)][5:], [[]] * 25)
        self.assertEqual(self.restart(2)[-1], self.SETTLING, 'counted from the beginning')

    def test_restarts_with_an_idle_interval_between_them_are_none_of_our_business(self) -> None:
        self.look()
        for _ in range(8):
            self.assertEqual(self.restart(35), [[]] * 34 + [self.SETTLING])

    def test_a_fault_that_is_known_is_not_waited_out_again_after_a_sleep(self) -> None:
        for _ in range(5):
            self.restart(20)
        for phase in (Phase.DRAINING, Phase.POWERING_OFF, *[Phase.ASLEEP] * 100, Phase.WAKING):
            self.bench.look(HostView(0.0, Power.OFF, False), phase=phase)
        self.total = 0
        self.assertEqual(self.look(0), self.UNMEASURED)

    def test_guests_that_hostnap_itself_starts_again_are_not_restless(self) -> None:
        """Drains that something cancels in the last moment, again and again."""
        self.look()
        for _ in range(8):
            for _ in range(29):
                self.assertEqual(self.look(), [])
            self.bench.look(view(media(status='stopped')), phase=Phase.DRAINING)
            self.total = 0
            found = self.bench.look(view(media()), phase=Phase.RESTORING)
            self.assertEqual(list(found), ['traffic-settling:4001'])

    def test_settling_is_marked_because_the_engine_treats_it_apart_from_use(self) -> None:
        for why in ({}, {'uptime_s': 5}):
            found = self.bench.look(view(media(0, **why)))
            self.assertEqual(found['traffic-settling:4001'].detail, {'settling': True})
        self.assertNotIn('settling', self.bench.look(view(media(100 * MIB)))['traffic:4001'].detail)

    def test_a_failed_read_does_not_forget_the_last_sample(self) -> None:
        self.look()
        self.look()
        self.bench.look(view(media(None)))
        self.bench.look(view(guests=None))
        self.assertEqual(self.look(100), [])

    def test_a_sleep_makes_a_new_beginning(self) -> None:
        self.look()
        self.look()
        self.bench.look(HostView(0.0, Power.OFF, False), phase=Phase.ASLEEP)
        self.assertEqual(self.look(), self.SETTLING)


class SuggestedLimitTest(unittest.TestCase):
    def run_day(self, rates: Callable[[int], float], minutes: int = 600) -> GuestTraffic:
        bench, total = Bench(), 0
        for minute in range(minutes):
            total += int(rates(minute) * 60)
            bench.look(view(media(total)))
        return bench.probes.traffic[0]

    def test_a_regular_burst_is_covered(self) -> None:
        """20 MB every 15 minutes: the host never slept, and nobody knew which limit would do."""
        burst = 20_000_000 / 60
        measured = self.run_day(lambda minute: burst if minute % 15 == 0 else 500)
        self.assertAlmostEqual(measured.quietest or 0, burst, delta=1)
        self.assertGreater(measured.suggested or 0, burst)
        self.assertLess(measured.suggested or 0, 2 * burst)
        self.assertEqual((measured.suggested or 0) % (16 * KIB), 0)

    def test_use_that_ends_does_not_raise_it(self) -> None:
        measured = self.run_day(lambda minute: 5 * MIB if minute < 500 else 500)
        self.assertEqual((measured.quietest, measured.suggested), (500, None))

    def test_use_after_a_quiet_time_does_not_raise_it(self) -> None:
        self.assertEqual(self.run_day(lambda minute: 500 if minute < 60 else 5 * MIB).quietest, 500)

    def test_an_interval_with_a_gap_is_not_a_whole_one(self) -> None:
        bench, total = Bench(), 0
        for minute in range(40):
            total += 6000
            bench.look(view(media(total)), after=600 if minute == 20 else 60)
        self.assertIsNone(bench.probes.traffic[0].quietest)

    def test_a_stopped_guest_has_no_rate(self) -> None:
        bench = Bench()
        for total in (0, 6000):
            bench.look(view(media(total)))
        self.assertEqual(bench.probes.traffic, (GuestTraffic(4001, 'media', 64 * KIB, 100, None, None),))
        bench.look(view(media(0, status='stopped')))
        self.assertIsNone(bench.probes.traffic[0].rate)
        for total in (0, 6000):
            bench.look(view(media(total)))
        bench.look(view())
        self.assertIsNone(bench.probes.traffic[0].rate, 'nor has one that is not on the host')

    def test_nothing_is_claimed_before_a_whole_idle_interval(self) -> None:
        self.assertIsNone(self.run_day(lambda _: 100 * KIB, 30).quietest)
        self.assertEqual(self.run_day(lambda _: 100 * KIB, 31).suggested, 160 * KIB)

    def test_a_background_that_grows_is_noticed_within_two_days(self) -> None:
        day = 1440
        measured = self.run_day(lambda minute: 500 if minute < day // 2 else 100 * KIB, 3 * day)
        self.assertEqual(measured.quietest, 100 * KIB)

    def test_the_finding_names_the_better_limit(self) -> None:
        bench = Bench()
        for minute in range(40):
            found = bench.look(view(media(minute * 60 * 100 * KIB)))
        self.assertEqual(found['traffic:4001'].detail['suggested_limit'], 160 * KIB)


class HandMadeViewTest(unittest.TestCase):
    def test_what_cannot_be_read_is_a_fault_with_a_key_that_stays(self) -> None:
        cases = {'guests': 'unread:guests', 'tasks': 'unread:tasks', 'cluster': 'unread:cluster',
                 'ha_guests': 'unread:ha'}
        for field, key in cases.items():
            for error in ('Timed out after 9.8 s.', 'Timed out after 10.1 s.'):
                with self.subTest(field, error=error):
                    more = {field: None, 'errors': (error,)}
                    found = Bench('').look(view(**more))
                    self.assertEqual([(one.key, one.kind) for one in found.values()], [(key, Kind.FAULT)])
                    self.assertIn(error, found[key].reason)

    def test_unreadable_guests_are_one_fault(self) -> None:
        self.assertEqual(list(Bench(GUESTS).look(view(guests=None, ha_guests=None))), ['unread:guests'])

    def test_unknown_votes_are_a_fault(self) -> None:
        cluster = Cluster(True, True, (Member('titan', True), Member('atlas', True)))
        found = Bench('').look(view(cluster=cluster, quorate=True, keeps_quorum=None))
        self.assertEqual({key: one.kind for key, one in found.items()}, {'unread:quorum': Kind.FAULT})

    def test_a_vote_that_is_missed_is_danger_and_so_is_a_host_that_has_left_already(self) -> None:
        cluster = Cluster(True, True, (Member('titan', True), Member('atlas', True)))
        danger, left = {'cluster-quorum': Kind.UNSAFE}, {'cluster-not-joined': Kind.UNSAFE}
        for quorate, expected in ((True, danger), (None, danger), (False, left)):
            found = Bench('').look(view(cluster=cluster, quorate=quorate, keeps_quorum=False))
            self.assertEqual({key: one.kind for key, one in found.items()}, expected)

    def test_a_plain_view_says_nothing_about_the_cluster(self) -> None:
        found = Bench('').look(HostView(0.0, Power.ON, True, guests=(), tasks=()))
        self.assertEqual(list(found), ['unread:cluster'])

    def test_a_guest_that_does_not_answer_is_neither_running_nor_stopped(self) -> None:
        for extra in ('', MEDIA, MEDIA + 'role = "ignore"\n'):
            found = Bench(extra).look(view(media(status='unknown')))
            self.assertEqual({key: one.kind for key, one in found.items()}, {'unread:guest:4001': Kind.FAULT})

    def test_the_backup_of_a_stopped_vm_does_not_look_like_use(self) -> None:
        guest = media(status='prelaunch', lock='backup')
        for extra in ('', MEDIA + 'role = "on_demand"\n', MEDIA):
            for id in ('', '4001'):
                key = f'task:vzdump:{id}'.rstrip(':')
                self.assertEqual(self.after_three_looks(guest, task('vzdump', id), extra=extra), [key])

    def after_three_looks(self, guest: GuestState, *tasks: Any, extra: str = '') -> list[str]:
        bench = Bench(extra)
        for _ in range(2):
            bench.look(view(guest, tasks=tasks))
        return list(bench.look(view(guest, tasks=tasks)))

    def test_a_vm_that_is_frozen_at_its_start_is_named_and_time_does_not_overrule_it(self) -> None:
        for extra in ('', MEDIA, MEDIA + 'role = "ignore"\n', MEDIA + 'role = "on_demand"\n'):
            bench = Bench(extra)
            frozen = view(media(status='prelaunch'))
            kinds = [bench.look(frozen)['guest-frozen:4001'].kind for _ in range(100)]
            self.assertEqual(kinds, [Kind.JOB] + [Kind.UNSAFE] * 99, 'every start passes through it')
            self.assertEqual(bench.look(view(media(status='stopped'))), {})
            self.assertEqual(bench.look(frozen)['guest-frozen:4001'].kind, Kind.JOB)

    def test_only_a_task_that_works_on_it_explains_a_frozen_vm(self) -> None:
        frozen = media(status='prelaunch')
        self.assertEqual(self.after_three_looks(replace(frozen, lock='backup')),
                         ['guest-frozen:4001', 'guest-lock:4001'], 'a backup was cut off')
        self.assertEqual(self.after_three_looks(frozen, task('vzdump', '4002')),
                         ['guest-frozen:4001', 'task:vzdump:4002'])
        self.assertEqual(self.after_three_looks(frozen, task('vncproxy', '4001')),
                         ['guest-frozen:4001', 'console:vncproxy:4001'], 'somebody looks why it hangs')
        self.assertEqual(self.after_three_looks(frozen, task('qmstart', '4001')), ['task:qmstart:4001'])
        self.assertEqual(list(Bench('').look(view(frozen, tasks=None))), ['unread:tasks'])

    def test_locks(self) -> None:
        stopped = media(status='stopped')
        self.assertEqual(self.after_three_looks(replace(stopped, lock='suspended')), [], 'hibernated')
        self.assertEqual(self.after_three_looks(replace(stopped, lock='migrate')), ['guest-lock:4001'])
        self.assertEqual(self.after_three_looks(replace(stopped, lock='backup'), task('vncshell')),
                         ['guest-lock:4001', 'console:vncshell'])
        self.assertEqual(list(Bench('').look(view(replace(stopped, lock='backup'), tasks=None))),
                         ['unread:tasks'])

    def test_a_clone_explains_the_lock_of_the_guest_it_makes(self) -> None:
        """The task names the guest that is copied. "Unlock it" would be bad advice for the copy."""
        copy = media(status='stopped', vmid=4050)
        for kind, lock in (('qmclone', 'clone'), ('vzclone', 'create')):
            with self.subTest(kind):
                locked = replace(copy, lock=lock)
                self.assertEqual(self.after_three_looks(locked, task(kind, '4001')), [f'task:{kind}:4001'])
                self.assertEqual(self.after_three_looks(locked, task('qmigrate', '4001')),
                                 ['guest-lock:4050', 'task:qmigrate:4001'], 'that is another work')
                self.assertEqual(self.after_three_looks(replace(copy, lock='backup'), task(kind, '4001')),
                                 ['guest-lock:4050', f'task:{kind}:4001'], 'that is not the lock of a clone')

    def test_what_hostnap_does_with_guests_is_no_blocker_but_its_backups_are(self) -> None:
        for kind in ('qmstart', 'qmshutdown', 'vzstart', 'vzshutdown'):
            with self.subTest(kind):
                self.assertEqual(Bench('').look(view(tasks=(task(kind, '4001', TOKEN),))), {})
                found = Bench('').look(view(tasks=(task(kind, '4001'),)))
                self.assertEqual([(key, one.kind) for key, one in found.items()],
                                 [(f'task:{kind}:4001', Kind.JOB)])
        found = Bench('').look(view(tasks=(task('vzdump', '4001', TOKEN), task('qmigrate', '4002', TOKEN))))
        self.assertEqual({key: one.kind for key, one in found.items()},
                         {'task:vzdump:4001': Kind.JOB, 'task:qmigrate:4002': Kind.JOB})

    def test_what_a_task_leaves_behind_has_a_minute_to_go(self) -> None:
        """However often hostnap looks, and again each time."""
        stopped = media(status='stopped')
        for key, odd in (('guest-lock:4001', replace(stopped, lock='backup')),
                         ('guest-frozen:4001', replace(stopped, status='prelaunch'))):
            bench = Bench('')
            for between in ({}, {'phase': Phase.ASLEEP}):
                with self.subTest(key, **between):
                    kinds = [bench.look(view(odd), after=5)[key].kind for _ in range(13)]
                    self.assertEqual(kinds[:12], [Kind.JOB] * 12)
                    self.assertNotEqual(kinds[12], Kind.JOB)
                    bench.look(view(stopped if not between else odd), **between)
                    self.assertEqual(bench.look(view(odd), after=5)[key].kind, Kind.JOB)
                    bench.look(view(stopped))

    def test_a_running_guest_is_not_hibernated(self) -> None:
        self.assertIn('guest-lock:4001', Bench('').look(view(media(lock='suspended'))))

    def test_every_kind_of_console_is_a_person(self) -> None:
        for kind in ('vncproxy', 'vncshell', 'termproxy', 'spiceproxy', 'spiceshell'):
            found = Bench('').look(view(tasks=(task(kind),)))
            self.assertEqual({key: one.kind for key, one in found.items()}, {f'console:{kind}': Kind.IN_USE})

    def test_another_lock_has_its_own_moment(self) -> None:
        bench = Bench('')
        stopped = media(status='stopped')
        for lock in ('backup', 'snapshot', 'backup'):
            found = bench.look(view(replace(stopped, lock=lock)))
            self.assertEqual(found['guest-lock:4001'].kind, Kind.JOB)

    def test_long_errors_are_cut(self) -> None:
        found = Bench('').look(view(guests=None, errors=('word ' * 400,)))
        self.assertLess(len(found['unread:guests'].reason), ERRORS_LIMIT + 100)

    def test_all_findings_are_reported_together(self) -> None:
        bench = Bench(MEDIA + '[[host.guest]]\nvmid = 4009\n' + check('nas-busy'),
                      programs={'nas-busy': 'what?'})
        cluster = Cluster(True, True, (Member('titan', True),))
        found = bench.look(view(media(None, tags=('keep-awake',)), media(5, vmid=4002), tasks=None,
                                cluster=cluster, quorate=True, keeps_quorum=False, ha_guests=(4001,)))
        self.assertEqual(set(found), {
            'guest-tag:4001', 'traffic-unread:4001', 'guest-unlisted:4002', 'guest-missing:4009',
            'unread:tasks', 'cluster-ha', 'cluster-quorum', 'check-failed:nas-busy'})

    def test_a_mistake_in_one_check_hides_nothing_else(self) -> None:
        bench = Bench()
        secret = 'hunter2'
        broken = media()
        broken.__dict__['tags'] = mock.Mock(__iter__=mock.Mock(side_effect=ValueError(secret)))
        found = bench.look(view(broken, media(vmid=4002), tasks=(task('vzdump', '4001'),)))
        self.assertEqual(list(found), ['probe-failed:tag:4001', 'traffic-settling:4001',
                                       'guest-unlisted:4002', 'task:vzdump:4001'])
        self.assertEqual(found['probe-failed:tag:4001'].kind, Kind.FAULT)
        self.assertNotIn(secret, repr(found))


class PowerTest(unittest.TestCase):
    def keys(self, bench: Bench, seen: HostView | None = None, **how: Any) -> dict[str, Kind]:
        return {key: one.kind for key, one in bench.look(seen or view(), **how).items()}

    def test_unknown_power_is_unsafe_unless_the_api_answers(self) -> None:
        bench = Bench('')
        bench.panel.power = Power.UNKNOWN
        silent = HostView(1000.0, Power.UNKNOWN, False)
        for phase in LOOKING:
            self.assertEqual(self.keys(bench, silent, phase=phase),
                             {'power-unknown': Kind.UNSAFE, 'unread:api': Kind.FAULT})
        self.assertEqual(self.keys(bench, silent, phase=Phase.UNKNOWN), {'power-unknown': Kind.UNSAFE})
        self.assertIsNone(bench.panel.asked[-1])
        self.assertEqual(self.keys(bench), {}, 'an answer of the API is proof enough')
        self.assertEqual((bench.panel.asked[-1].at, bench.panel.asked[-1].booted_at), (1000.0, 0.0))

    def test_no_drill_is_unsafe_only_when_armed(self) -> None:
        bench = Bench('', drilled=lambda: False)
        bench.panel.can_tell_off = False
        self.assertEqual(self.keys(bench), {WAKE_UNPROVEN: Kind.UNSAFE})
        self.assertEqual(self.keys(bench, mode=Mode.OBSERVE), {})

    def test_a_shutdown_that_nobody_could_see_is_unsafe(self) -> None:
        bench = Bench('')
        bench.panel.can_tell_off = False
        for mode in Mode:
            self.assertEqual(self.keys(bench, mode=mode), {'off-unseen': Kind.UNSAFE})
            self.assertFalse(bench.look(view())['off-unseen'].detail)

    def test_a_power_source_that_nobody_has_looked_at_yet_is_no_news(self) -> None:
        """After a restart in the middle of a drain the engine looks before the threads of the panel do."""
        bench = Bench('')
        bench.panel.can_tell_off = False
        for unread in (('bmc', 'network'), ('bmc',), ('network',)):
            bench.panel.unread = unread
            found = bench.look(view(), phase=Phase.DRAINING)['off-unseen']
            self.assertEqual((found.kind, found.detail), (Kind.UNSAFE, {'settling': True}))
        bench.panel.unread = ()
        for detail in ({}, {'settling': True}):     # a meter whose first answer got lost
            bench.panel.findings = (Blocker(Kind.FAULT, 'power-source:meter', 'It is silent.', detail),)
            self.assertEqual(bench.look(view(), phase=Phase.DRAINING)['off-unseen'].detail, detail)

    def test_a_dead_power_driver_is_more_than_a_fault(self) -> None:
        bench = Bench('')
        for key in ('power-source:bmc', 'power-plug:meter'):
            bench.panel.findings = (Blocker(Kind.FAULT, key, 'It cannot be reached.'),)
            self.assertEqual(self.keys(bench), {key: Kind.FAULT, 'wake-doubtful': Kind.UNSAFE})
        bench.panel.findings = (Blocker(Kind.FAULT, 'power-source:meter', 'It cannot be reached.'),)
        self.assertEqual(self.keys(bench), {'power-source:meter': Kind.FAULT}, 'the meter wakes nobody')

    def test_a_broken_driver_is_reported_while_the_host_sleeps(self) -> None:
        bench = Bench('')
        bench.panel.findings = (Blocker(Kind.FAULT, 'power-source:bmc', 'It cannot be reached.'),)
        off = HostView(1000.0, Power.OFF, False)
        self.assertEqual(self.keys(bench, off, phase=Phase.ASLEEP), {'power-source:bmc': Kind.FAULT})

    def test_an_unreadable_drill_is_not_a_passed_one(self) -> None:
        bench = Bench('', drilled=mock.Mock(side_effect=Unavailable('The store is busy.')))
        found = bench.look(view(media()))
        self.assertEqual({key: one.kind for key, one in found.items()}, {
            WAKE_UNPROVEN: Kind.UNSAFE, 'probe-failed:power': Kind.FAULT, 'guest-unlisted:4001': Kind.IN_USE})
        self.assertEqual(found['probe-failed:power'].reason, 'The store is busy.')
        self.assertEqual(self.keys(bench, mode=Mode.OBSERVE), {'probe-failed:power': Kind.FAULT})

    def test_a_power_check_that_fails_is_unsafe(self) -> None:
        bench = Bench('')
        with mock.patch.object(bench.panel, 'read', side_effect=RuntimeError('hunter2')):
            self.assertEqual(self.keys(bench),
                             {'power-unknown': Kind.UNSAFE, 'probe-failed:power': Kind.FAULT})
            self.assertEqual(self.keys(bench, phase=Phase.ASLEEP), {'probe-failed:power': Kind.FAULT})


class OwnCheckTest(unittest.TestCase):
    def ask(self, answer: Any, *settings: str, phase: Phase = Phase.AWAKE) -> dict[str, Blocker]:
        return Bench(check('nas-busy', *settings), programs={'nas-busy': answer}).look(view(), phase=phase)

    def test_the_two_answers(self) -> None:
        self.assertEqual(self.ask('{"busy": false}\n'), {})
        found = self.ask(' {"busy":true} ')
        self.assertEqual({key: one.kind for key, one in found.items()}, {'check:nas-busy': Kind.IN_USE})
        found = self.ask('{"busy": true}', 'kind = "job"')
        self.assertEqual(found['check:nas-busy'].kind, Kind.JOB)
        found = self.ask('{"busy": true}', 'kind = "unsafe"')
        self.assertEqual(found['check:nas-busy'].kind, Kind.UNSAFE)
        self.assertEqual(found['check:nas-busy'].reason,
                         'Your check "nas-busy" says that titan must not sleep now.')
        self.assertEqual(self.ask('{"busy": false}', 'kind = "unsafe"'), {})

    def test_unknown_job_reports_defer_without_resetting_idle(self) -> None:
        found = self.ask('{"busy": null}', 'kind = "job"')
        [fault] = found.values()
        self.assertEqual(fault.kind, Kind.FAULT)
        self.assertTrue(fault.detail.get('preserve_idle'))

    def test_every_run_of_a_job_has_its_own_time_before_it_counts_as_stuck(self) -> None:
        answers = {'copies': '{"busy": true}'}
        idle, failed = '{"busy": false}', Finished(1, '', '')
        cases: tuple[tuple[str, Any, float, bool], ...] = (
            ('without a break', '{"busy": true}', 60.0, True), ('one answer failed', failed, 60.0, True),
            ('it was idle once', idle, 60.0, False), ('nobody looked', '{"busy": true}', 700.0, False))
        for name, between, after, stuck in cases:
            with self.subTest(name):
                bench = Bench(check('copies', 'kind = "job"', 'stuck_after = "1h"'), programs=answers)
                for _ in range(40):
                    self.assertEqual(list(bench.look(view())), ['check:copies'])
                bench.runner.programs['copies'] = between
                bench.look(view(), after=after)
                bench.runner.programs['copies'] = '{"busy": true}'
                kinds = [next(iter(bench.look(view()).values())).kind for _ in range(20)]
                self.assertEqual(kinds[-1], Kind.FAULT if stuck else Kind.JOB)
                self.assertEqual(kinds[0], Kind.JOB)

    def test_a_job_in_a_guest_that_went_down_is_over(self) -> None:
        bench = Bench(MEDIA + check('copies', 'kind = "job"', 'stuck_after = "1h"', 'guest = 4001'),
                      programs={'copies': '{"busy": true}'})
        for _ in range(59):
            bench.look(view(media()))
        bench.look(view(media(status='stopped')))
        for _ in range(10):
            self.assertIn('check:copies', bench.look(view(media())))

    def test_a_guard_that_cannot_look_has_not_said_that_all_is_well(self) -> None:
        """A check for use that fails is broken, and stops counting after an hour. One that guards
        against a loss keeps the host on for as long as it gives no answer."""
        answers = ('', '{"busy": 1}', Finished(1, '', 'hunter2'), Finished(None, '', ''), Unavailable('x'))
        for answer in answers:
            with self.subTest(str(answer)[:40]):
                found = self.ask(answer, 'kind = "unsafe"')
                self.assertEqual({key: one.kind for key, one in found.items()},
                                 {'check-failed:nas-busy': Kind.UNSAFE})
                self.assertIn('stays on until it answers', found['check-failed:nas-busy'].reason)
                self.assertNotIn('hunter2', repr(found))
        for kind in ('in_use', 'job'):
            found = self.ask(Finished(1, '', ''), f'kind = "{kind}"')
            self.assertEqual([one.kind for one in found.values()], [Kind.FAULT])

    def test_a_check_that_asks_a_guest_runs_only_while_the_guest_does(self) -> None:
        """A guest that is down has no agent and no SSH server: asking it could only fail."""
        bench = Bench(MEDIA + check('desk', 'guest = 4001', 'kind = "unsafe"') + check('nas-busy'),
                      programs={'desk': '{"busy": true}', 'nas-busy': '{"busy": false}'})
        self.assertIn('check:desk', bench.look(view(media())))
        for state in (media(status='stopped'), media(status='paused')):
            bench.runner.limits.clear()
            self.assertNotIn('check:desk', bench.look(view(state)))
            self.assertEqual(list(bench.runner.limits), ['nas-busy'], 'the others are still asked')
        bench.runner.limits.clear()
        self.assertNotIn('check:desk', bench.look(view()), 'a guest that is gone is down')
        self.assertEqual(list(bench.runner.limits), ['nas-busy'])

    def test_an_uncertain_or_paused_guest_blocks_without_an_in_guest_check(self) -> None:
        bench = Bench(MEDIA + check('desk', 'guest = 4001'), programs={'desk': '{"busy": false}'})
        for guest in (media(status='paused'), media(status='unknown'), media(status='suspended'),
                      replace(media(), paused=True)):
            with self.subTest(guest=guest):
                bench.runner.limits.clear()
                findings = bench.look(view(guest))
                expected = 'guest-paused:4001' if guest.paused else 'unread:guest:4001'
                self.assertIn(expected, findings)
                self.assertEqual(bench.runner.limits, {})

    def test_a_check_for_a_guest_is_asked_while_the_guests_cannot_be_seen(self) -> None:
        bench = Bench(MEDIA + check('desk', 'guest = 4001'), programs={'desk': '{"busy": true}'})
        unseen = view(guests=None, errors=('The list of guests could not be read.',))
        self.assertIn('check:desk', bench.look(unseen))

    def test_anything_else_is_a_fault_and_is_not_repeated(self) -> None:
        answers = [
            '', 'busy', 'true', 'null', '[]', '{}', '[["busy", true]]', '{"busy": 1}', '{"busy": "true"}',
            '{"busy": null}', '{"Busy": true}', '{"busy": false, "hunter2": 1}',
            '{"busy": true, "busy": false}',
            '{"busy": false}{"busy": false}', '[' * 100_000,
            Finished(1, '{"busy": false}', 'hunter2'), Finished(None, '{"busy": false}', 'hunter2'),
            Unavailable('hunter2', sent=False), RuntimeError('hunter2')]
        for answer in answers:
            with self.subTest(str(answer)[:60]):
                found = self.ask(answer)
                self.assertEqual([one.kind for one in found.values()], [Kind.FAULT])
                self.assertNotIn('hunter2', repr(found))
                self.assertIn('nas-busy', repr(found))

    def test_the_reason_says_what_went_wrong(self) -> None:
        for answer, words in ((Finished(None, '', ''), 'did not finish within 7s'),
                              (Finished(3, '', ''), 'exit code 3'),
                              (Unavailable('x'), 'could not be started')):
            self.assertIn(words, self.ask(answer, 'timeout = "7s"')['check-failed:nas-busy'].reason)

    def test_the_time_limit_is_passed_on(self) -> None:
        bench = Bench(check('a', 'timeout = "7s"') + check('b'),
                      programs=dict.fromkeys('ab', '{"busy": false}'))
        bench.look(view())
        self.assertEqual(bench.runner.limits, {'a': 7, 'b': 20})

    def test_hung_checks_do_not_wait_for_each_other_or_hide_a_busy_one(self) -> None:
        together = threading.Barrier(12, timeout=10)     # breaks unless all twelve run at once

        def hang() -> Finished:
            together.wait()
            return Finished(None, '', '')

        def busy() -> str:
            together.wait()
            return '{"busy": true}'
        names = [f'c{number}' for number in range(12)]
        programs = {**dict.fromkeys(names, hang), 'c11': busy}
        found = Bench(''.join(map(check, names)), programs=programs).look(view())
        self.assertEqual(list(found), [f'check-failed:{name}' for name in names[:-1]] + ['check:c11'])

    def test_a_slow_busy_guest_keeps_its_own_timeout_while_other_checks_hang(self) -> None:
        timed_out = threading.Barrier(2, timeout=5)
        started = threading.Event()

        def hang() -> Finished:
            if not started.wait(5):
                raise AssertionError('The slow guest never started its check.')
            timed_out.wait()
            return Finished(None, '', '')

        def slow() -> str:
            started.set()
            timed_out.wait()
            return '{"busy": true}'

        bench = Bench(GUESTS + check('unreachable', 'guest = 4001', 'timeout = "1s"')
                      + check('slow', 'guest = 4101', 'timeout = "7s"', 'kind = "job"'),
                      programs={'unreachable': hang, 'slow': slow})
        found = bench.look(view(media(), GuestState(4101, 'lxc', 'storage', 'running')))
        self.assertEqual({key: found[key].kind for key in ('check-failed:unreachable', 'check:slow')},
                         {'check-failed:unreachable': Kind.FAULT, 'check:slow': Kind.JOB})
        self.assertEqual(bench.runner.limits, {'unreachable': 1, 'slow': 7})

    def test_a_simulated_power_cut_is_not_taken_for_a_failed_check(self) -> None:
        class Died(BaseException):
            pass
        for names in ('a', 'ab'):
            with self.assertRaises(Died):
                Bench(''.join(map(check, names)), programs=dict.fromkeys(names, Died())).look(view())

    def test_a_check_that_asks_a_stopped_guest_does_not_stop_the_drain(self) -> None:
        self.assertEqual(self.ask(Finished(1, '', ''), phase=Phase.DRAINING), {})
        self.assertEqual(list(self.ask('{"busy": true}', phase=Phase.DRAINING)), ['check:nas-busy'])
        self.assertEqual(self.ask(Finished(1, '', ''), 'kind = "unsafe"', phase=Phase.DRAINING), {},
                         'a guard too: it answered before the drain began')
        self.assertEqual(list(self.ask('{"busy": true}', 'kind = "unsafe"', phase=Phase.DRAINING)),
                         ['check:nas-busy'])

    def test_checks_run_only_while_their_answer_decides_something(self) -> None:
        """While the guests are started again somebody waits, and a hung check would make it minutes."""
        bench = Bench(check('nas-busy'), programs={'nas-busy': '{"busy": true}'})
        silent = HostView(1000.0, Power.UNKNOWN, False)
        self.assertEqual(list(bench.look(silent)), ['unread:api', 'check:nas-busy'])
        self.assertEqual(list(bench.look(silent, phase=Phase.DRAINING)), ['unread:api', 'check:nas-busy'])
        for phase in set(Phase) - {Phase.AWAKE, Phase.DRAINING}:
            bench.runner.limits.clear()
            self.assertNotIn('check:nas-busy', bench.look(silent, phase=phase))
            self.assertEqual(bench.runner.limits, {})


class WithTheEngineTest(unittest.TestCase):
    """What the kinds are for: broken things do not keep the host on for ever, and dangers do."""

    def lab(self, idle: str = '30m') -> engine.Lab:
        lab = engine.Lab(engine.config(idle=idle))
        self.addCleanup(lab.close)
        return lab

    def sleeps(self, lab: engine.Lab, every_s: float, within_s: float) -> bool:
        guest, end = lab.world.guests[4001], lab.world.now + within_s
        while lab.world.now < end:
            if lab.run(every_s, lambda: lab.phase is Phase.ASLEEP):
                return True
            if lab.phase is Phase.AWAKE:
                lab.world.stop_guest(guest, PERSON)
                lab.world.start_guest(guest, PERSON)
        return False

    def test_a_guest_that_restarts_all_the_time_does_not_keep_the_host_on(self) -> None:
        for minutes in (15, 25):
            with self.subTest(minutes=minutes):
                lab = self.lab()
                self.assertTrue(self.sleeps(lab, minutes * MINUTE, 4 * HOUR), lab.story())
                self.assertIn('media (4001)', lab.events('fault-tolerated')[0].text)
                lab.demand()
                lab.until(Phase.AWAKE)
                self.assertTrue(self.sleeps(lab, minutes * MINUTE, 1.5 * HOUR), 'it is not waited out twice')
                self.assertEqual(len(lab.events('fault-tolerated')), 1)

    def test_a_parked_guest_with_changed_autostart_is_reported_without_delaying_sleep(self) -> None:
        settings = engine.config()
        guests = tuple(replace(guest, expected_onboot=True) if guest.vmid == 4101 else guest
                       for guest in settings.host.guests)
        lab = engine.Lab(replace(settings, host=replace(settings.host, guests=guests)))
        self.addCleanup(lab.close)
        lab.world.guests[4101].onboot = False
        lab.world.guests[4101].status = 'stopped'
        lab.until(Phase.ASLEEP, 12 * MINUTE)
        [notice] = lab.events('fault-tolerated')
        self.assertIn('autostart', notice.text)
        self.assertIn('4101', notice.text)
        lab.demand()
        lab.until(Phase.AWAKE)
        self.assertFalse(lab.world.guests[4101].running)
        self.assertEqual(lab.world.entries('guest.start', 'guest:4101'), [])

    def test_a_running_guest_with_changed_autostart_gets_the_fault_tolerance(self) -> None:
        settings = engine.config(idle='10m')
        guests = tuple(replace(guest, expected_onboot=True) if guest.vmid == 4101 else guest
                       for guest in settings.host.guests)
        lab = engine.Lab(replace(settings, host=replace(settings.host, guests=guests)))
        self.addCleanup(lab.close)
        lab.world.guests[4101].onboot = False
        lab.run(HOUR - MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'guest-onboot:4101'}))
        self.assertEqual(lab.events('fault-tolerated'), [])
        lab.until(Phase.ASLEEP, 15 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-tolerated')],
                         ['guest-onboot:4101'])

    def test_a_guest_with_unreadable_counters_is_skipped_after_its_fault_is_due(self) -> None:
        lab = self.lab(idle='5m')
        lab.world.guests[4001].counters = False
        lab.run(HOUR - MINUTE)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'traffic-unread:4001'}))
        lab.until(Phase.ASLEEP, 12 * MINUTE)
        self.assertEqual([event.detail['key'] for event in lab.events('fault-tolerated')],
                         ['traffic-unread:4001'])

    def traffic_lab(self) -> engine.Lab:
        settings = engine.config(idle='10m')
        guests = tuple(replace(guest, traffic_limit=256 * KIB) if guest.vmid == 4001 else guest
                       for guest in settings.host.guests)
        lab = engine.Lab(replace(settings, host=replace(settings.host, guests=guests)))
        self.addCleanup(lab.close)
        return lab

    def test_traffic_below_one_guests_limit_does_not_mask_another_guests_use(self) -> None:
        lab = self.traffic_lab()
        lab.world.set_traffic(4001, 80 * KIB)
        lab.run(2 * MINUTE)
        self.assertNotIn('traffic:4001', lab.keys())
        lab.world.set_traffic(4101, 80 * KIB)
        lab.run(2 * MINUTE)
        self.assertEqual(lab.keys(), {'traffic:4101'})

    def test_periodic_traffic_below_its_limit_leaves_the_host_free_to_sleep(self) -> None:
        lab = self.traffic_lab()
        begun = lab.world.now
        for guest in lab.world.guests.values():
            guest.shutdown_s = 1.0
        for elapsed in (0, 3 * MINUTE, 6 * MINUTE, 9 * MINUTE):
            lab.world.after(elapsed, lambda: lab.world.set_traffic(4001, 80 * KIB))
            lab.world.after(elapsed + MINUTE, lambda: lab.world.set_traffic(4001, 500))
        lab.until(Phase.ASLEEP, 13 * MINUTE)
        self.assertGreater(lab.world.now - begun, 10 * MINUTE)
        self.assertEqual(lab.events('drain-cancelled'), [])

    def test_the_same_burst_on_a_guest_with_a_lower_limit_restarts_idle_time(self) -> None:
        lab = self.traffic_lab()
        lab.run(8 * MINUTE)
        lab.world.set_traffic(4101, 80 * KIB)
        self.assertTrue(lab.run(2 * MINUTE, lambda: 'traffic:4101' in lab.keys()))  # noqa: SIM118 (a set from a method)
        self.assertIsNone(lab.engine.snapshot.idle_s)
        lab.world.set_traffic(4101, 500)
        lab.run(9 * MINUTE)
        self.assertEqual(lab.phase, Phase.AWAKE)
        lab.until(Phase.DRAINING, 3 * MINUTE)

    def test_a_frozen_vm_keeps_the_host_on_and_somebody_is_told(self) -> None:
        lab = self.lab()
        lab.world.add_guest(Guest(4003, 'test'))
        lab.world.guests[4003].prelaunch = True
        lab.run(6 * HOUR)
        self.assertEqual((lab.phase, lab.keys()), (Phase.AWAKE, {'guest-frozen:4003'}))
        self.assertEqual(lab.events('drain-started'), [])
        self.assertIn('test (4003) is frozen', lab.events('awake-long')[0].text)
        lab.world.guests[4003].prelaunch = False
        lab.until(Phase.ASLEEP, HOUR)


class PartTest(unittest.TestCase):
    def test_probes_never_act(self) -> None:
        lab = Lab().settled()
        before = len(lab.world.ledger)
        look = Look(lab.pve.view(), Phase.AWAKE, lab.clock.now(), lab.clock.monotonic(), Mode.ARMED)
        self.assertFalse(lab.probes.step(look))
        lab.probes.blockers(look)
        self.assertEqual(len(lab.world.ledger), before)
        self.assertEqual(lab.world.violations, [])

    def test_every_reason_is_plain_text_that_ends(self) -> None:
        lab = Lab()
        lab.world.guests[4001].tags = ('keep-awake',)
        lab.world.guests[4001].ha = True
        lab.world.guests[4101].counters = False
        lab.world.person_works('vncshell', '', 600)
        lab.world.add_peer(Peer(name='rhea', up=False))
        found = lab.look()
        self.assertGreater(len(found), 5)
        for blocker in found.values():
            self.assertRegex(blocker.reason, r'^[A-Za-z].*[.?]$')
            self.assertLessEqual(len(blocker.key), 64)
            json.dumps(dict(blocker.detail))


if __name__ == '__main__':
    unittest.main()
