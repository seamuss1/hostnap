"""One full day of a whole hostnap, cut off at any of its side effects.

The day has a sleep, a wake for a backup window, a claim that starts a guest, a client at a wake front
that needs the same guest, and a sleep after each. Wherever the process or the mains end, nobody has to
help: every wish is served or its failure is told, no promise is broken on the way, the host sleeps
again, and the second window of the day is an ordinary one.

By default a small sample of the cuts is made. ``HOSTNAP_ALL_CUTS=1`` makes every one, about 5,000 days,
which takes some hours of one processor.
"""
from __future__ import annotations

import os
import unittest
from collections.abc import Sequence
from functools import cache
from typing import Any

from hostnap.claims import ClaimRequest, release
from hostnap.config import Config
from hostnap.model import Phase
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.lab import Lab
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.systemd import Program
from hostnap.sim.world import PERSON, HostState, World
from hostnap.wiring import App
from tests.test_days import DESKTOP, HOUR, MINUTE, PRESUMED, START, brisk

ALL = bool(os.environ.get('HOSTNAP_ALL_CUTS'))

FIRST, CLAIMED, KNOCKED, SECOND = (START + hours * HOUR for hours in (1, 2, 3, 4.5))
# The two windows share no job, or the simulator would rightly call the second one a repetition.
WINDOWS = """
[[backup.window]]
name = "first"
at = "08:00"
[[backup.window.job]]
name = "media"
kind = "vzdump"
guests = [4001]
storage = "backup1"
max_runtime = "1h"
[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
verify = ["/usr/local/bin/verify-photos"]
max_runtime = "1h"
[[backup.window.job]]
name = "database"
kind = "unit"
target = "nas"
unit = "save-database.service"
max_runtime = "1h"
[[backup.window]]
name = "second"
at = "11:30"
[[backup.window.job]]
name = "nas"
kind = "vzdump"
guests = [4101]
storage = "backup1"
max_runtime = "1h"
[[backup.window.job]]
name = "mail"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-mail"]
max_runtime = "1h"
"""
# A cut between saving the intent and the start costs a job its night, and the owner is told.
OF_THE_CONTROLLER = {'ok', 'never_started'}
OF_THE_HOST_TOO = OF_THE_CONTROLLER | {'cut_off', 'target_rebooted', 'target_stopped', 'not_verified'}


def quick_lab(*, standalone: bool = False) -> World:
    """Short jobs, so that a day has few ticks between its side effects."""
    world = (standalone_lab if standalone else small_lab)()
    for guest in world.guests.values():
        guest.backup_s = 40.0
    nas = world.machines['nas']
    for name, duration_s in (('save-photos', 40.0), ('verify-photos', 15.0), ('save-mail', 40.0)):
        nas.programs[f'/usr/local/bin/{name}'] = Program(duration_s=duration_s)
    nas.services['save-database.service'].program = Program(duration_s=40.0)
    return world


def config(**changes: str) -> Config:
    return brisk(more=WINDOWS, idle='3m', sleep='max_per_day = 24', **changes)


class EveryCut(unittest.TestCase):
    def day(self, outages: Sequence[Outage] = (), *, power: str = '', after_mains: str = 'last') -> Lab:
        world = quick_lab(standalone=bool(power))
        world.host.after_mains = after_mains
        lab = Lab(config(**({'power': power} if power else {})), world)
        try:
            lab.arm()
            lab.restart(outages)
            self.live(lab, host_too=any(outage.host_too for outage in outages),
                      lost_s=sum(outage.down_s for outage in outages))
        finally:
            lab.close()         # at once: some hundred of them would fill the disk
        return lab

    def live(self, lab: Lab, *, host_too: bool, lost_s: float) -> None:
        """``lost_s``: for how long hostnap does not run on this day."""
        world, desktop = lab.world, lab.world.guests[DESKTOP]
        lab.run_to(CLAIMED)
        self.assert_asleep(lab, 'after the first window', host_too)
        outcomes = {one.outcome for one in lab.app.backup.history()[0].attempts}
        if lab.phase is Phase.UNKNOWN:
            outcomes.discard('')        # what it was, only the host can tell when it is back
        self.assertLessEqual(outcomes, OF_THE_HOST_TOO if host_too else OF_THE_CONTROLLER, lab.describe())

        claim = lab.claim(ClaimRequest(('card0',), 'cleo', 'render a film', ttl_s=15 * MINUTE,
                                       wait_s=HOUR / 2 + lost_s, guest=DESKTOP, op_id='film'))
        lab.until(lambda: lab.claim_state(claim) in ('granted', 'failed', 'expired'),
                  HOUR / 2 + 2 * MINUTE + lost_s)
        self.assertTrue(host_too or lab.events('claim-granted'), lab.describe())
        if lab.claim_state(claim) == 'granted':
            lab.run(5 * MINUTE)
        self.give_back(lab, claim)

        lab.run_to(KNOCKED)
        self.assert_asleep(lab, 'after the claim', host_too)
        lab.knock('desktop')
        if not lab.run(15 * MINUTE + lost_s, lambda: desktop.ready):
            # The host went away again, or hostnap did for longer than the host waits for somebody who
            # woke it. The connection is gone as well then, so the client tries again.
            self.assertTrue(host_too or lost_s > 15 * MINUTE, lab.describe())
            lab.knock('desktop')
            lab.until(lambda: desktop.ready, 15 * MINUTE)
        world.shutdown_guest(desktop, PERSON, 180)

        lab.run_to(SECOND - HOUR / 2)
        self.assert_asleep(lab, 'after the client', host_too)
        lab.run_to(SECOND + HOUR)
        self.assert_asleep(lab, 'after the second window', host_too)
        last = lab.app.backup.history(1)[0]
        if lab.controller.last_death < SECOND:
            self.assertEqual((last.name, last.result), ('second', 'ok'), lab.describe())

    def give_back(self, lab: Lab, claim: str) -> None:
        def ask(app: App) -> None:
            with app.store.tx() as tx:
                release(tx, claim)
        lab.do(ask)

    def assert_asleep(self, lab: Lab, when: str, host_too: bool) -> None:
        """The mains may have switched it on a moment ago. If they switched it off and nothing measures
        its power, hostnap can only say that it does not know."""
        def asleep() -> bool:
            unseen = host_too and lab.world.bmc is None and lab.phase is Phase.UNKNOWN
            return lab.world.host.state is HostState.OFF and (lab.phase is Phase.ASLEEP or unseen)
        self.assertTrue(lab.run(HOUR / 2, asleep), f'{when}\n{lab.describe()}')

    def sweep(self, outage: dict[str, Any], *, every: int, first: int = 0, **scenario: str) -> None:
        """``every`` and ``first`` choose the sample; the sweeps take different ones. Most side effects are
        commits, so those that reach outside have a sample of their own, three times as dense."""
        found = cuts(**scenario)
        if not ALL:
            outside = [one for one in found if one[1] != 'store']
            inside = [one for one in found if one[1] == 'store']
            found = outside[first % (every // 3)::every // 3] + inside[first::every]
        for cut, effect in found:
            with self.subTest(cut=cut, effect=effect, **outage, **scenario):
                lab = self.day([Outage(cut, **outage)], **scenario)
                self.assertEqual(lab.controller.deaths, 1)

    def test_hostnap_is_killed(self) -> None:
        self.sweep({'down_s': 1.0, 'reboots': False}, every=240)

    def test_the_controller_loses_power(self) -> None:
        self.sweep({'down_s': 45.0}, every=240, first=61)

    def test_the_controller_is_away_for_long(self) -> None:
        self.sweep({'down_s': 25 * MINUTE}, every=400, first=151)

    def test_the_mains_fail(self) -> None:
        for number, after_mains in enumerate(('last', 'on', 'off')):
            self.sweep({'host_too': True}, every=500, first=31 + 170 * number, after_mains=after_mains)

    def test_the_mains_fail_where_nothing_measures_power(self) -> None:
        self.sweep({'host_too': True}, every=600, first=101, power=PRESUMED)
        self.sweep({'host_too': True}, every=600, first=301, power=PRESUMED, after_mains='off')
        self.sweep({'down_s': 45.0}, every=600, first=501, power=PRESUMED)


@cache
def cuts(*, power: str = '', after_mains: str = 'last') -> list[tuple[Cut, str]]:
    """Every moment of an undisturbed day at which something happens, with the name of the effect. What
    the mains would do does not matter on such a day."""
    if after_mains != 'last':
        return cuts(power=power)
    calm = EveryCut().day(power=power)
    effects = calm.controller.life.effects
    found = [(Cut(number, when), effects[number - 1]) for number in calm.eventful for when in When
             # A transaction that is rolled back is as good as one that never began.
             if not (when is When.BEFORE and effects[number - 1] == 'store')]
    assert len(found) > 300, 'a day in which hostnap did a lot'
    return found


if __name__ == '__main__':
    unittest.main()
