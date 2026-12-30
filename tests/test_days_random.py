"""Days on which anything may happen, chosen by a number.

In the morning people come and go while machines, cables, clocks and the mains fail at random. At noon
everything is repaired, as an owner would do after reading the alerts, and hostnap gets only what it has to
ask a person for: a new drill, to be armed, or "hostnap sleep". It must find its way back by itself, and
the evening with its backup window must be an ordinary one.

A failure names its number. ``HOSTNAP_DAY=17`` runs that day alone, ``HOSTNAP_DAYS=1000`` the first 1000.
"""
from __future__ import annotations

import os
import random
import unittest
from collections.abc import Callable
from functools import partial
from typing import Any

from hostnap import holds
from hostnap.claims import ClaimRequest, acquire, release
from hostnap.fronts.limits import Limits
from hostnap.fronts.service import Desk
from hostnap.model import HostnapError, Mode, Phase
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.faults import Fault
from hostnap.sim.lab import Lab
from hostnap.sim.systemd import Program
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, START, HostState
from hostnap.wiring import App
from tests.test_days import DESKTOP, HOUR, IPMI, MEDIA, MINUTE, NAS, PLUG, PRESUMED, brisk
from tests.test_days_crash import FIRST, SECOND, WINDOWS, quick_lab

DAYS = int(os.environ.get('HOSTNAP_DAYS', '300' if os.environ.get('HOSTNAP_ALL_CUTS') else '6'))
ONLY = os.environ.get('HOSTNAP_DAY')

NOON, EVENING = START + 5 * HOUR, START + 9.5 * HOUR
LAST_WINDOW = """
[[backup.window]]
name = "evening"
at = "16:30"
[[backup.window.job]]
name = "desktop"
kind = "vzdump"
guests = [4002]
storage = "backup1"
max_runtime = "1h"
[[backup.window.job]]
name = "notes"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-notes"]
max_runtime = "1h"
"""
QUESTIONS = ('pve GET *', 'pve GET */status/current', 'pve GET /cluster/*', 'pve GET */tasks*',
             'ipmi *status', 'ping *', 'tcp *', 'plug *', 'ssh nas *')
REQUESTS = ('pve POST *', 'pve POST /nodes/titan/status', 'pve POST */shutdown', 'pve POST */start',
            'pve POST */vzdump', 'ipmi *on', 'udp *', 'ssh nas *systemd-run*')


class Day:
    """One day, decided by its number alone."""

    def __init__(self, number: int) -> None:
        self.dice = dice = random.Random(number)
        self.power = dice.choice((IPMI, IPMI, IPMI + PLUG, PRESUMED))
        world = quick_lab(standalone=dice.random() < 0.4)
        world.machines['nas'].programs['/usr/local/bin/save-notes'] = Program(duration_s=40.0)
        world.host.after_mains = dice.choice(('last', 'on', 'off'))
        self.lab = Lab(brisk(power=self.power, sleep='max_per_day = 48', more=WINDOWS + LAST_WINDOW,
                             wake='automatic_per_day = 48'), world)
        self.world = world
        self.told: list[str] = []       # what happened, for the message of a failure

    def close(self) -> None:
        self.lab.close()

    # --- the morning

    def plan(self) -> None:
        dice, begin = self.dice, START + HOUR / 2
        people = (self.watch, self.wake, self.knock, self.claim, self.lease, self.pause, self.sleep_now,
                  self.console, self.work_at_the_desktop, self.disarm_for_a_while)
        trouble = (self.fault, self.fault, self.fault, self.bmc, self.stubborn_guest, self.storage,
                   self.clock, self.votes, self.cable, self.power_button, self.mains)
        wanted = [dice.uniform(begin, NOON - HOUR / 4) for _ in range(dice.randint(2, 12))]
        # Most trouble comes while something happens; a sleeping host has little of it.
        busy = [begin, FIRST, SECOND, *wanted]
        broken = [dice.choice(busy) + dice.uniform(0, 12 * MINUTE) for _ in range(dice.randint(1, 8))]
        for kinds, times in ((people, wanted), (trouble, broken)):
            for at in times:
                self.world.after(at - self.world.now, partial(self.begin, dice.choice(kinds)))
        self.lab.restart([Outage(Cut(dice.randint(2, 500), dice.choice(list(When))),
                                 down_s=dice.choice((1.0, 40.0, 900.0)), reboots=dice.random() < 0.6,
                                 host_too=dice.random() < 0.4) for _ in range(dice.choice((0, 0, 1, 2)))])

    def begin(self, do: Callable[[], None]) -> None:
        self.told.append(f'{self.world.now - START:.0f} {do.__name__}')
        do()

    def ask(self, act: Callable[[App], object]) -> None:
        """Through the store, just before the next tick. A refusal is an answer like any other."""
        def politely(app: App) -> None:
            try:
                act(app)
            except HostnapError as error:
                self.told.append(f'{self.world.now - START:.0f}   refused: {error}')
        self.lab.after(self.dice.uniform(1, 30), politely)

    def later(self, most_s: float, act: Callable[[], None]) -> None:
        self.world.after(self.dice.uniform(MINUTE, most_s), act)

    # --- people

    def watch(self) -> None:
        self.knock('media')

        def arrive() -> None:
            if self.world.guests[MEDIA].ready:
                self.world.person_arrives(MEDIA)
                self.later(HOUR, lambda: self.world.person_leaves(MEDIA))
        self.world.after(3 * MINUTE, arrive)

    def wake(self) -> None:
        demand = partial(holds.demand, source='cli:ann', reason='ann asks', explicit=True, person=True)
        self.ask(lambda app: self.tx(app, partial(demand, limits=app.limits)))

    def knock(self, front: str = 'desktop') -> None:
        guest = {'media': MEDIA, 'desktop': DESKTOP}[front]
        self.ask(lambda app: Desk(front, guest, app.store, app.clock, Limits(), app.limits,
                                  app.engine.nudge).ask('a client connects'))
        if guest == DESKTOP:
            self.later(1.5 * HOUR, self.leave_the_desktop)

    def claim(self) -> None:
        dice = self.dice
        request = ClaimRequest(('card0',), dice.choice(('cleo', 'dora')), 'render', dice.uniform(60, HOUR),
                               wait_s=dice.uniform(60, HOUR), guest=dice.choice((None, DESKTOP)),
                               wake=dice.random() < 0.8, op_id=f'op-{len(self.told)}')
        got: list[str] = []

        def give_back() -> None:
            if got:
                self.ask(lambda app: self.tx(app, partial(release, claim_id=got[0])))
        self.ask(lambda app: got.append(self.tx(app, partial(
            acquire, request=request, host=self.lab.config.host)).claim.id))
        if dice.random() < 0.6:     # the others are forgotten
            self.later(HOUR, give_back)

    def lease(self) -> None:
        ttl_s = self.dice.uniform(60, 1.5 * HOUR)
        self.ask(lambda app: self.tx(app, partial(
            holds.acquire, owner='script', reason='a job', ttl_s=ttl_s)))

    def pause(self) -> None:
        ttl_s = self.dice.uniform(60, HOUR)
        self.ask(lambda app: self.tx(app, partial(holds.pause, owner='ann', ttl_s=ttl_s)))

    def sleep_now(self) -> None:
        self.ask(lambda app: app.engine.sleep_now('ann'))

    def disarm_for_a_while(self) -> None:
        self.ask(lambda app: app.engine.disarm('ann'))
        self.later(HOUR, lambda: self.ask(lambda app: app.engine.arm('ann')))

    def console(self) -> None:
        if self.world.host.api_up:
            kind = self.dice.choice(('vncproxy', 'qmclone', 'imgcopy'))
            self.world.person_works(kind, str(NAS), self.dice.uniform(5, HOUR / 2))

    def work_at_the_desktop(self) -> None:
        if self.world.host_ready:
            self.world.start_guest(self.world.guests[DESKTOP], PERSON)
            self.later(HOUR, self.leave_the_desktop)

    def leave_the_desktop(self) -> None:
        if self.world.guests[DESKTOP].running:
            self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 180)

    @staticmethod
    def tx(app: App, do: Callable[..., Any]) -> Any:
        with app.store.tx() as tx:
            return do(tx)

    # --- trouble; all of it is over at noon

    def fault(self) -> None:
        dice = self.dice
        lasting = dice.random() < 0.3
        effects = ('drop', 'refuse', 'garbage', 'status') if lasting else (
            'lose_reply', 'drop', 'refuse', 'slow', 'status', 'garbage')
        fault: Fault = self.world.faults.add(
            dice.choice(QUESTIONS if lasting else QUESTIONS + REQUESTS), dice.choice(effects),
            times=None if lasting else dice.randint(1, 8), seconds=dice.choice((3.0, 12.0)),
            status=dice.choice((403, 500, 595)))
        self.told.append(f'     {fault}')
        if lasting:
            self.later(1.5 * HOUR, lambda: self.world.faults.remove(fault))

    def bmc(self) -> None:
        bmc = self.world.bmc
        if bmc is not None:
            what, wrong, right = self.dice.choice((('reachable', False, True), ('says', 'off', ''),
                                                   ('says', 'on', ''), ('ignores', ('on',), ())))
            setattr(bmc, what, wrong)
            self.told.append(f'     {what} = {wrong}')
            self.later(1.5 * HOUR, lambda: setattr(bmc, what, right))

    def stubborn_guest(self) -> None:
        guest = self.world.guests[self.dice.choice((MEDIA, NAS, DESKTOP))]
        guest.ignores_shutdown = True
        self.later(2 * HOUR, lambda: setattr(guest, 'ignores_shutdown', False))

    def storage(self) -> None:
        storage = self.world.storages['backup1']
        storage.available = False
        self.later(HOUR, lambda: setattr(storage, 'available', True))

    def clock(self) -> None:
        clock, wrong_s = self.lab.simulation.clock, self.dice.choice((-90 * MINUTE, -30.0, 30.0))
        clock.jump(wrong_s)
        self.later(HOUR, lambda: clock.jump(-wrong_s))

    def votes(self) -> None:
        self.world.qdevice_up = False
        self.later(HOUR, lambda: setattr(self.world, 'qdevice_up', True))

    def cable(self) -> None:
        what = self.dice.choice(('unplugged', 'out_of_cluster', 'hangs_in_post', 'hangs_on_shutdown'))
        host = self.world.host
        self.told.append(f'     {what}')
        setattr(host, what, True)
        self.later(HOUR / 2, lambda: self.repair_the_host(what))

    def repair_the_host(self, what: str) -> None:
        """A machine that hangs has to be switched off by hand."""
        host = self.world.host
        setattr(host, what, False)
        stuck = {'hangs_in_post': HostState.POST, 'hangs_on_shutdown': HostState.STOPPING}.get(what)
        if host.state is stuck:
            self.world.force_off(Actor.OUTSIDER, 'power button')

    def power_button(self) -> None:
        if self.world.host.state is HostState.OFF:
            self.world.power_on(Actor.OUTSIDER, 'power button')
        else:
            self.world.request_shutdown(Actor.OUTSIDER, 'power button')

    def mains(self) -> None:
        self.world.cut_mains()
        self.later(5 * MINUTE, self.world.restore_mains)

    # --- the rest of the day

    def live(self) -> None:
        lab, world = self.lab, self.world
        lab.arm()
        self.plan()
        lab.run_to(NOON)
        lab.controller.no_more_outages()
        lab.run(2 * HOUR)       # the last repairs, and the ends of claims, leases and pauses
        world.faults.clear()    # those that no request has met
        self.leave_the_desktop()
        if world.guests[MEDIA].person_since is not None:
            world.person_leaves(MEDIA)
        lab.run(HOUR)
        self.owner_looks_after_it()
        lab.run_to(EVENING - MINUTE)
        self.expect_asleep('before the evening')
        lab.run_to(EVENING + 1.25 * HOUR)
        self.expect_asleep('after the evening')
        window = lab.app.backup.history(1)[0]
        assert (window.name, window.result) == ('evening', 'ok'), window
        # A fault is over once it was not found for ten minutes, for which this window was too short.
        lab.wake()
        lab.run(HOUR)
        self.expect_asleep('at the end')
        assert lab.app.alerts.open() == (), lab.app.alerts.open()

    def owner_looks_after_it(self) -> None:
        """Only what a person really has to decide: another drill after a source was caught in a lie,
        arming hostnap again, and not to wait four hours for its next try after a guest was repaired."""
        lab = self.lab
        drill = lab.snapshot.drill
        distrusted = {'wake-unproven', 'off-unseen'} & {one.key for one in lab.snapshot.reasons}
        lied = any(one.key.startswith('power-wrong') for one in lab.snapshot.reasons)
        if drill is None or drill.state != 'passed' or distrusted or lied:
            lab.wake()
            lab.until(lambda: lab.phase is Phase.AWAKE and lab.world.host_ready, HOUR)
            lab.drill()
        if lab.snapshot.mode is Mode.OBSERVE:
            lab.do(lambda app: app.engine.arm('ann'))
        if 'drain-backoff' in [one.key for one in lab.snapshot.reasons]:
            lab.do(lambda app: app.engine.sleep_now('ann'))

    def expect_asleep(self, when: str) -> None:
        unseen = self.power == PRESUMED and self.lab.phase is Phase.UNKNOWN
        assert self.world.host.state is HostState.OFF and (self.lab.phase is Phase.ASLEEP or unseen), \
            f'not asleep {when}'


class RandomDays(unittest.TestCase):
    def test_every_day_ends_as_an_ordinary_one(self) -> None:
        for number in [int(ONLY)] if ONLY else range(DAYS):
            with self.subTest(f'HOSTNAP_DAY={number}'):
                day = Day(number)
                try:
                    day.live()
                except AssertionError as error:
                    story = '\n'.join(day.told)
                    self.fail(f'{error}\n{story}\n{day.lab.describe()}')
                finally:
                    day.close()


if __name__ == '__main__':
    unittest.main()
