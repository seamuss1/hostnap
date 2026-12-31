"""The cluster watch, seen with the real API client against the simulated cluster: it wakes a
sleeping host when its vote would bring the quorum back, tells the owner when it would not, and
keeps out of everything else. Crashes are here too: the streak and the demand are durable."""
from __future__ import annotations

import unittest
from collections.abc import Sequence
from typing import Any
from unittest import mock

from hostnap import holds
from hostnap.config import Config
from hostnap.model import Phase
from hostnap.pve import PveClient
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.labs import small_lab
from hostnap.sim.truth import Actor
from hostnap.sim.world import Peer, World
from tests.test_engine_support import IPMI, WOL, Lab, config

MINUTE = 60.0
WATCH = 'cluster-watch'          # the durable record and the fault key of the watch
NOTHING = {'streak': 0, 'short': False, 'held': False, 'clustered': True}   # an awake member, no news


def two_peers() -> World:
    """The small lab with a second peer, so that the host's vote alone need not be enough."""
    world = small_lab()
    world.add_peer(Peer(name='hermes', address='192.0.2.11', nodeid=2))
    return world


class Watch(unittest.TestCase):
    def watched(self, *, confirmations: int = 3, watch: bool = True, wake: str = '', sleep: str = '',
                power: str = '') -> Config:
        table = '[host.cluster]\n'
        if watch:
            table += 'watch = true\n'
        table += f'confirmations = {confirmations}\n'
        return config(check='15s', wake=wake, sleep=sleep, power=power or IPMI, more=table)

    def lab(self, *, settings: Config | None = None, confirmations: int = 3, watch: bool = True,
            wake: str = '', sleep: str = '', power: str = '', world: World | None = None,
            standalone: bool = False, outages: Sequence[Outage] = ()) -> Lab:
        lab = Lab(settings or self.watched(confirmations=confirmations, watch=watch, wake=wake,
                                           sleep=sleep, power=power),
                  world=world, standalone=standalone, outages=outages)
        self.addCleanup(lab.close)
        return lab

    def asleep_short(self, lab: Lab) -> None:
        """The host is asleep, and the vote device is down: the cluster has lost its quorum."""
        lab.until(Phase.ASLEEP)
        lab.world.qdevice_up = False

    @staticmethod
    def record(lab: Lab) -> dict[str, Any] | None:
        # A read that saves nothing: a cut armed on the running process must not be struck by a look.
        with lab.store.read() as tx:
            return tx.get(WATCH)

    @staticmethod
    def streak(lab: Lab) -> int:
        found = Watch.record(lab)
        return int(found['streak']) if found else 0

    @staticmethod
    def demands(lab: Lab) -> list[Any]:
        with lab.store.read() as tx:
            return list(holds.waiting(tx))

    @staticmethod
    def asked(lab: Lab, what: str) -> list[Any]:
        return lab.world.entries(what, actor=Actor.CONTROLLER)

    # --- left alone or woken ---------------------------------------------------------------

    def test_a_sleeping_host_with_a_healthy_cluster_is_left_alone(self) -> None:
        lab = self.lab()
        lab.until(Phase.ASLEEP)
        lab.run(10 * MINUTE)
        self.assertEqual(lab.phase, Phase.ASLEEP)
        self.assertEqual((lab.events('demand'), lab.events('cluster-short')), ([], []))
        self.assertEqual(self.record(lab), NOTHING, 'a healthy cluster leaves no mark')

    def test_a_short_quorum_wakes_the_sleeping_host(self) -> None:
        lab = self.lab(confirmations=1)
        self.asleep_short(lab)
        self.assertTrue(lab.run(10 * MINUTE, lambda: self.demands(lab)))
        asked = self.demands(lab)[0]
        self.assertEqual((asked.source, asked.reason), ('cluster', 'the cluster lost its quorum'))
        self.assertEqual(lab.phase, Phase.WAKING)
        self.assertEqual([one.detail['source'] for one in lab.events('wake-started')], ['cluster'])
        slept = lab.boots()
        lab.until(Phase.AWAKE)
        self.assertEqual(lab.boots(), slept + 1, 'one wake')
        self.assertEqual(lab.events('cluster-short'), [], 'the host\'s vote would help; nothing to tell')

    def test_one_sighting_alone_does_not_wake(self) -> None:
        lab = self.lab()          # three confirmations
        self.asleep_short(lab)
        self.assertTrue(lab.run(5 * MINUTE, lambda: self.streak(lab) >= 1))
        self.assertEqual((self.streak(lab), self.demands(lab), lab.phase), (1, [], Phase.ASLEEP))
        self.assertEqual(lab.events('demand'), [])

    # --- faults and unknown power -------------------------------------------------------------

    def test_unknown_power_is_reported_and_never_wakes(self) -> None:
        """Power that cannot be proven off is not sleep the watch acts on, even when the cluster
        is short: the engine reports it, and the watch keeps its hands off."""
        lab = self.lab(confirmations=1, power=WOL, sleep='fault_tolerance = "1m"')
        lab.world.qdevice_up = False
        lab.world.request_shutdown(Actor.OUTSIDER, 'power button')
        lab.until(Phase.UNKNOWN)
        lab.run(5 * MINUTE)
        self.assertEqual(len(lab.events('power-unknown')), 1)
        self.assertEqual((self.demands(lab), lab.events('demand'), lab.phase), ([], [], Phase.UNKNOWN))
        self.assertEqual(self.record(lab), NOTHING, 'the watch never looked')

    def test_an_unreadable_cluster_is_a_fault_and_never_a_wake(self) -> None:
        lab = self.lab(confirmations=1, sleep='fault_tolerance = "1m"')
        self.asleep_short(lab)
        lab.world.faults.add('pve GET /cluster/status', 'drop', times=None)
        self.assertTrue(lab.run(2 * MINUTE, lambda: WATCH in lab.keys()),  # noqa: SIM118
                        'the failed read is a fault that counts')
        self.assertEqual((self.demands(lab), lab.phase), ([], Phase.ASLEEP))
        self.assertTrue(lab.run(5 * MINUTE, lambda: bool(lab.events('fault-tolerated'))))
        self.assertEqual(lab.events('fault-tolerated')[0].detail['key'], WATCH)
        self.assertEqual((self.demands(lab), lab.events('demand')), ([], []), 'a fault is never a wake')

    def test_votes_that_cannot_be_read_never_authorize_a_wake(self) -> None:
        lab = self.lab(confirmations=1, sleep='fault_tolerance = "1m"')
        self.asleep_short(lab)
        lab.world.faults.add('pve GET /cluster/config/nodes', 'drop', times=None)
        self.assertTrue(lab.run(2 * MINUTE, lambda: WATCH in lab.keys()))  # noqa: SIM118
        self.assertEqual((self.demands(lab), lab.events('demand'), lab.phase), ([], [], Phase.ASLEEP))
        self.assertEqual(self.streak(lab), 0, 'a look that cannot tell confirms nothing')

    # --- the verdict that cannot help ---------------------------------------------------------

    def test_a_wake_that_cannot_restore_quorum_alerts_instead(self) -> None:
        world = two_peers()
        lab = self.lab(world=world)
        lab.until(Phase.ASLEEP)
        world.peers[1].up = False       # hermes is gone, and with it the vote device
        world.qdevice_up = False
        lab.run(5 * MINUTE)
        told = lab.events('cluster-short')
        self.assertEqual(len(told), 1)
        self.assertIn('hermes is offline', told[0].text)
        self.assertEqual(told[0].detail, {'key': 'cluster-short', 'offline': ['hermes']})
        self.assertEqual((self.demands(lab), lab.events('demand'), lab.phase), ([], [], Phase.ASLEEP))
        self.assertEqual(self.record(lab), NOTHING | {'short': True})
        self.assertEqual(lab.events('wake-budget'), [], 'no wake was tried, so none was held back')

    def test_the_verdict_is_visible_after_every_check(self) -> None:
        """After every look the store tells what the watch made of it: the alert with the members
        that are offline, and the record that says the owner was told. It does not fade."""
        world = two_peers()
        lab = self.lab(world=world)
        lab.until(Phase.ASLEEP)
        world.peers[1].up = False
        world.qdevice_up = False
        self.assertTrue(lab.run(5 * MINUTE, lambda: lab.events('cluster-short')))
        for _ in range(3):
            lab.run(30)
            self.assertEqual(len(lab.events('cluster-short')), 1, 'told once, and still told')
            self.assertEqual(self.record(lab), NOTHING | {'short': True})
            self.assertEqual(lab.events('demand'), [])
        world.qdevice_up = True         # the verdict changes: now the host's vote would help
        self.assertTrue(lab.run(5 * MINUTE, lambda: lab.events('fault-cleared')))
        self.assertEqual(lab.events('fault-cleared')[-1].detail['key'], 'cluster-short')

    # --- guards, budget, and what a crash may not buy ------------------------------------------

    def test_the_watch_asks_once_while_a_demand_waits(self) -> None:
        lab = self.lab(confirmations=1)
        self.asleep_short(lab)
        at = lab.world.now
        lab.tx(lambda tx: tx.execute(
            """INSERT INTO demands (id, source, reason, created, expires)
               VALUES ('d-waiting-1', 'cluster', 'the cluster lost its quorum', ?, ?)""",
            at, at + 600.0))
        before = lab.tx(lambda tx: dict(tx.query_one("SELECT * FROM demands WHERE id = 'd-waiting-1'")))
        lab.run(2 * MINUTE)
        after = lab.tx(lambda tx: dict(tx.query_one("SELECT * FROM demands WHERE id = 'd-waiting-1'")))
        self.assertEqual(after['expires'], before['expires'], 'the waiting demand was left alone')
        self.assertEqual(lab.events('demand'), [], 'it asked once, and not again')
        self.assertEqual([one.detail['source'] for one in lab.events('wake-started')], ['cluster'],
                         'the engine woke for the demand that waited')

    def test_the_budget_holds_the_watch_back(self) -> None:
        lab = self.lab(confirmations=1, wake='automatic_per_day = 1')
        self.asleep_short(lab)
        at = lab.world.now
        lab.tx(lambda tx: tx.execute(
            """INSERT INTO demands (id, source, reason, created, expires, automatic, wakes)
               VALUES ('d-old-1', 'packet', 'a packet asked before', ?, ?, 1, 1)""",
            at - 3600.0, at - 3540.0))
        lab.run(5 * MINUTE)
        told = lab.events('wake-budget')
        self.assertEqual(len(told), 1, 'told once, not on every look')
        self.assertIn('already been woken automatically 1 times', told[0].text)
        self.assertEqual((self.demands(lab), lab.events('demand'), lab.phase), ([], [], Phase.ASLEEP))
        self.assertEqual(self.record(lab), NOTHING | {'streak': 1, 'held': True})

    def test_the_streak_survives_a_restart(self) -> None:
        """A power cut between two confirming looks. The cut strikes the process after the look
        that saved the second confirmation. The new process finds the count where it was: its
        first look cannot tell the power yet, and after that one look is enough, not three."""
        settings = self.watched()          # three confirmations
        calm = Lab(settings)
        self.addCleanup(calm.close)
        calm.until(Phase.ASLEEP)
        calm.world.qdevice_up = False
        self.assertTrue(calm.run(5 * MINUTE, lambda: self.streak(calm) >= 2))
        cut = len(calm.controller.life.effects)
        lab = self.lab(settings=settings, outages=[Outage(Cut(cut, When.AFTER), down_s=30.0)])
        lab.until(Phase.ASLEEP)
        lab.world.qdevice_up = False
        self.assertTrue(lab.run(20 * MINUTE, lambda: self.streak(lab) >= 2))
        self.assertEqual(lab.controller.deaths, 1)
        self.assertEqual(self.streak(lab), 2, 'the cut took the process, not the count')
        self.assertTrue(lab.run(10 * MINUTE, lambda: self.streak(lab) != 2),
                        'the new process went on confirming')
        self.assertEqual(self.streak(lab), 3, 'the look went on from the saved count')
        asked = self.demands(lab)[0]
        self.assertEqual(asked.source, 'cluster', 'the third confirmation woke the host')

    def test_a_crash_cannot_buy_a_new_budget(self) -> None:
        """The demand is saved before the power-on is sent. A cut between the two takes the
        power-on away, not the demand: the wake goes on for it, and no second one is asked for."""
        settings = self.watched(confirmations=1, wake='automatic_per_day = 1')
        calm = Lab(settings)
        self.addCleanup(calm.close)
        calm.until(Phase.ASLEEP)
        after = len(calm.controller.life.effects)
        calm.world.qdevice_up = False
        self.assertTrue(calm.run(10 * MINUTE, lambda: len(self.asked(calm, 'host.on'))))
        power_on = next(number for number, effect in enumerate(calm.controller.life.effects, 1)
                        if number > after and effect == 'run ipmitool')
        lab = self.lab(settings=settings, outages=[Outage(Cut(power_on, When.BEFORE), down_s=60.0)])
        lab.until(Phase.ASLEEP)
        slept = lab.boots()
        lab.world.qdevice_up = False
        self.assertTrue(lab.run(30 * MINUTE, lambda: lab.phase is Phase.AWAKE))
        self.assertEqual(lab.controller.deaths, 1)
        self.assertEqual(len(lab.events('demand')), 1, 'the watch asked once, before the cut')
        self.assertLessEqual(lab.events('demand')[0].at, lab.controller.last_death,
                             'the intent was saved before the cut')
        with lab.store.read() as tx:
            spent = tx.query_one('SELECT count(*) FROM demands WHERE wakes = 1 AND automatic = 1')[0]
        self.assertEqual(spent, 1, 'the budget counted the wake once')
        self.assertEqual(len(self.asked(lab, 'host.on')), 1, 'power was asked for once')
        self.assertEqual(lab.boots(), slept + 1, 'the host booted once, for the one demand')

    # --- off, and whole again -------------------------------------------------------------------

    def test_the_watch_stops_when_the_cluster_is_whole(self) -> None:
        lab = self.lab()          # three confirmations
        self.asleep_short(lab)
        self.assertTrue(lab.run(5 * MINUTE, lambda: self.streak(lab) >= 2))
        lab.world.qdevice_up = True
        lab.run(10 * MINUTE)
        self.assertEqual((self.streak(lab), self.demands(lab), lab.phase), (0, [], Phase.ASLEEP),
                         'the count ended, and no wake came of it')
        world = two_peers()
        told = self.lab(world=world)
        told.until(Phase.ASLEEP)
        world.peers[1].up = False
        world.qdevice_up = False
        self.assertTrue(told.run(5 * MINUTE, lambda: told.events('cluster-short')))
        world.peers[1].up = True        # hermes is back, and with it the device
        world.qdevice_up = True
        told.run(5 * MINUTE)
        self.assertEqual((self.demands(told), told.phase), ([], Phase.ASLEEP))
        cleared = [one for one in told.events('fault-cleared')
                   if one.detail.get('key') == 'cluster-short']
        self.assertEqual(len(cleared), 1, 'the alert ended with the cluster')
        self.assertEqual(self.record(told), NOTHING)

    def test_watch_off_changes_nothing(self) -> None:
        lab = self.lab(watch=False)
        self.asleep_short(lab)
        lab.run(10 * MINUTE)
        self.assertEqual(lab.phase, Phase.ASLEEP)
        self.assertEqual((lab.events('demand'), lab.events('cluster-short')), ([], []))
        self.assertIsNone(self.record(lab))
        self.assertNotIn(WATCH, lab.keys())

    def test_a_standalone_host_is_never_watched(self) -> None:
        """A host that stands alone has no other member to ask while it sleeps. The host said so
        itself while it was awake, and the watch makes nothing of its silence: no wake, no alert
        and no fault, sleep after sleep."""
        lab = self.lab(confirmations=1, standalone=True, sleep='fault_tolerance = "1m"')
        lab.until(Phase.ASLEEP)
        lab.run(10 * MINUTE)
        self.assertEqual(lab.phase, Phase.ASLEEP)
        self.assertEqual((self.demands(lab), lab.events('demand'), lab.events('cluster-short')),
                         ([], [], []))
        self.assertEqual(self.record(lab), NOTHING | {'clustered': False})
        self.assertNotIn(WATCH, lab.keys())
        self.assertEqual([one for one in lab.events('fault-tolerated') if one.detail.get('key') == WATCH],
                         [], 'nothing to read is nothing wrong')

    # --- where the watch meets the engine --------------------------------------------------------

    def test_a_fault_of_the_watch_is_over_when_the_cluster_can_be_read_again(self) -> None:
        """The watch looks while the host sleeps, when most other checks do not run. Its fault
        must end there too, or it would stay on the page until the host is next awake."""
        lab = self.lab(sleep='fault_tolerance = "1m"')
        lab.until(Phase.ASLEEP)
        silence = lab.world.faults.add('pve GET /cluster/status', 'drop', times=None)
        self.assertTrue(lab.run(5 * MINUTE, lambda: bool(lab.events('fault-tolerated'))))
        lab.world.faults.remove(silence)
        self.assertTrue(lab.run(20 * MINUTE, lambda: any(
            one.detail.get('key') == WATCH for one in lab.events('fault-cleared'))),
            'the owner hears that it is over')
        self.assertEqual(lab.phase, Phase.ASLEEP)
        with lab.store.read() as tx:
            self.assertEqual([fault.key for fault in tx.faults()], [])
        self.assertNotIn(WATCH, lab.keys())

    def test_members_that_come_and_go_raise_one_alert(self) -> None:
        """The verdict changes with every look: now the host's vote would help, now it would not.
        The owner is told once. The alert ends only when the better verdict held for the whole
        streak, which is also the moment the host is woken."""
        world = two_peers()
        lab = self.lab(world=world)          # three confirmations
        lab.until(Phase.ASLEEP)
        world.peers[1].up = False
        world.qdevice_up = False
        self.assertTrue(lab.run(5 * MINUTE, lambda: bool(lab.events('cluster-short'))))
        for _ in range(8):
            world.qdevice_up = not world.qdevice_up
            lab.run(20)
        world.qdevice_up = False
        lab.run(MINUTE)
        self.assertEqual(len(lab.events('cluster-short')), 1, 'told once')
        over = [one for one in lab.events('fault-cleared') if one.detail.get('key') == 'cluster-short']
        self.assertEqual(over, [], 'and not told that it is over while it is not')
        self.assertEqual((lab.events('demand'), lab.phase), ([], Phase.ASLEEP))
        self.assertEqual(self.record(lab), NOTHING | {'short': True})

    def test_the_pause_after_a_wake_is_no_news(self) -> None:
        """An automatic wake a minute ago: the watch waits for the cooldown like every automatic
        wake, and then wakes the host. That pause is minutes long and no alert. The alert that
        says the host was woken too often today is for the daily limit only."""
        lab = self.lab(confirmations=1)
        lab.until(Phase.ASLEEP)
        at = lab.world.now
        lab.tx(lambda tx: tx.execute(
            """INSERT INTO demands (id, source, reason, created, expires, state, automatic, wakes)
               VALUES ('d-old-1', 'packet', 'a packet asked before', ?, ?, 'met', 1, 1)""",
            at - 60.0, at - 30.0))
        lab.world.qdevice_up = False
        lab.run(2 * MINUTE)
        self.assertEqual((self.demands(lab), lab.events('wake-budget'), lab.phase), ([], [], Phase.ASLEEP))
        self.assertEqual(self.record(lab), NOTHING | {'streak': 1})
        self.assertTrue(lab.run(10 * MINUTE, lambda: bool(lab.events('wake-started'))),
                        'after the cooldown the host is woken')
        self.assertEqual([one.detail['source'] for one in lab.events('wake-started')], ['cluster'])
        self.assertEqual(lab.events('wake-budget'), [])

    def test_a_damaged_record_counts_as_nothing(self) -> None:
        lab = self.lab(confirmations=1)
        lab.until(Phase.ASLEEP)
        lab.tx(lambda tx: tx.put(WATCH, {'streak': 'many', 'short': 'yes', 'clustered': 3}))
        lab.world.qdevice_up = False
        self.assertTrue(lab.run(10 * MINUTE, lambda: bool(lab.events('wake-started'))))
        self.assertEqual(lab.events('tick-failed'), [])
        self.assertEqual([one.detail['source'] for one in lab.events('wake-started')], ['cluster'])

    def test_a_look_never_delays_somebody_who_waits_for_the_host(self) -> None:
        """A cluster that answers slowly, and a person who asks for the host. The tick that wakes
        the host does not look at the cluster first."""
        lab = self.lab()
        lab.until(Phase.ASLEEP)
        lab.world.faults.add('pve GET /cluster/*', 'slow', times=None, seconds=8.0)
        lab.demand('somebody at the door')
        at = lab.world.now
        lab.tick(lab.process)
        self.assertEqual(lab.phase, Phase.WAKING)
        self.assertLess(lab.world.now - at, 8.0, 'the wake did not wait for the cluster')

    def test_the_watch_remembers_the_member_that_answered(self) -> None:
        """With the host first among the endpoints, each look would begin with a machine that is
        off and wait out its silence. The member that answered is asked first at the next look."""
        lab = self.lab()
        lab.until(Phase.ASLEEP)
        with mock.patch.object(PveClient, 'keep', autospec=True) as kept:
            lab.run(MINUTE)
        self.assertTrue(kept.called)
        subject, look = kept.call_args.args
        self.assertIsNot(look, subject, 'the look was a copy with its own time limit')

    def test_what_a_sleep_counted_ends_when_the_host_is_awake(self) -> None:
        """The host was woken for its cluster. Awake, its alerts of that sleep are over, and the
        next sleep counts from the beginning: one look alone does not wake it again."""
        lab = self.lab()          # three confirmations
        self.asleep_short(lab)
        lab.until(Phase.AWAKE)
        lab.world.qdevice_up = True
        lab.run(MINUTE)
        self.assertEqual(self.record(lab), NOTHING)


if __name__ == '__main__':
    unittest.main()
