"""Cutting hostnap off at any of its side effects while the host goes down and comes back. After
every cut the host must end asleep, or awake with its guests, without a person; no promise may be
broken on the way; and the next sleep and wake must be ordinary.

Each test takes a sample of the cuts, spread over the day. Every single one is tried with
``HOSTNAP_ALL_CUTS=1``, which takes some minutes."""
from __future__ import annotations

import os
import unittest
from collections.abc import Callable, Sequence
from typing import Any

from hostnap.model import Phase
from hostnap.ports import Finished
from hostnap.sim.crash import Cut, Outage, When
from tests.test_engine_support import WOL, Lab, config

MINUTE, HOUR = 60.0, 3600.0
CONTROLLER_ONLY = {'down_s': 30.0}
RESTARTED_AT_ONCE = {'down_s': 1.0, 'reboots': False}     # the last request is still on its way
WHOLE_SITE = {'host_too': True}
ALL = bool(os.environ.get('HOSTNAP_ALL_CUTS'))
# One of the owner's own programs at two of the fixed moments, so a day runs hooks at the drain and
# at the wake. The names differ, for a name must be unique. The program ends well; a cut only ever
# loses its result, never changes its answer.
HOOKS = ('[[host.hook]]\nmoment = "before-drain"\nname = "gate"\ncommand = ["/usr/local/bin/my-hook"]\n'
         '[[host.hook]]\nmoment = "after-wake"\nname = "wake-gate"\ncommand = ["/usr/local/bin/my-hook"]\n')


class Crashes(unittest.TestCase):
    def day(self, outages: Sequence[Outage] = (), *, ask: Phase | None = None, power: str = '',
            after_mains: str = 'last', on_start: Callable[[Lab], None] = lambda lab: None,
            more: str = '', **options: Any) -> Lab:
        """One sleep and one wake, then a second sleep. ``ask``: somebody wants the host as soon as it
        is in this phase. The lab is closed when this returns."""
        settings = config(idle='1m', check='15s', wake='linger = "1m"', more=more,
                          **({'power': power} if power else {}))
        lab = Lab(settings, standalone=bool(power), outages=outages, **options)
        try:
            self.live(lab, after_mains, ask, on_start)
        finally:
            lab.close()         # at once: some hundred of them would fill the disk
        return lab

    def live(self, lab: Lab, after_mains: str, ask: Phase | None, on_start: Callable[[Lab], None]) -> None:
        lab.world.host.after_mains = after_mains
        on_start(lab)
        if ask is not None:
            # A process that dies in this phase may only return when the host is off already.
            self.assertTrue(lab.run(HOUR, lambda: lab.phase in (ask, Phase.ASLEEP)))
            lab.world.advance(1)    # to the invariants, the same moment would be before the decision
            self.ask(lab)
            self.settle(lab)
        lab.until(Phase.ASLEEP, HOUR)
        self.ask(lab)
        if after_mains == 'off' and not lab.run(HOUR / 2, lambda: lab.phase is Phase.AWAKE):
            self.ask(lab)       # the wish was granted, and then the mains switched the host off
        lab.until(Phase.AWAKE, HOUR)
        self.settle(lab)
        lab.until(Phase.ASLEEP, HOUR)

    def ask(self, lab: Lab) -> None:
        lab.wishes.append(lab.demand)
        lab.run(MINUTE, lambda: not lab.wishes)

    def settle(self, lab: Lab) -> None:
        def settled() -> bool:
            try:
                lab.settled()
            except AssertionError:
                return False
            return True
        if not lab.run(HOUR, settled):
            lab.settled()       # says what is missing

    def sweep(self, outage: dict[str, Any], *, every: int, first: int = 0, at: str = '',
              **scenario: Any) -> None:
        """``at``: the sample is taken only of effects whose name ends like this."""
        calm = self.day(**scenario)
        effects = calm.controller.life.effects
        cuts = [Cut(number, when) for number in calm.eventful for when in When
                # A transaction that is rolled back is as good as one that never began.
                if not (when is When.BEFORE and effects[number - 1] == 'store')]
        self.assertGreater(len(cuts), 80, 'a day in which hostnap did something')
        if not ALL:
            cuts = [cut for cut in cuts if effects[cut.effect - 1].endswith(at)][first::every]
        self.assertTrue(cuts, 'the name of the effect has changed')
        for cut in cuts:
            with self.subTest(cut=cut, effect=effects[cut.effect - 1], **outage):
                lab = self.day([Outage(cut, **outage)], **scenario)
                self.assertEqual(lab.controller.deaths, 1)
                self.assertLessEqual(lab.boots(), calm.boots() + ('host_too' in outage))

    def test_the_controller_dies(self) -> None:
        self.sweep(CONTROLLER_ONLY, every=17)

    def test_the_process_is_restarted_at_once(self) -> None:
        self.sweep(RESTARTED_AT_ONCE, every=23, first=1)

    def test_the_power_of_the_whole_site_fails(self) -> None:
        for number, after_mains in enumerate(('last', 'on', 'off')):
            self.sweep(WHOLE_SITE, every=37, first=number * 12, after_mains=after_mains)

    def test_a_power_cut_while_one_of_the_owners_programs_runs(self) -> None:
        """The controller is cut while one of the owner's programs runs, and the whole site loses its
        power. The record of the hook is left running; the next process runs the program again, and
        the sleep and the wake go on without a person."""
        def arm(lab: Lab) -> None:
            lab.simulation.runner.programs['my-hook'] = lambda argv, stdin, env: Finished(0, '', '')
        self.sweep(WHOLE_SITE, every=1, at='my-hook', on_start=arm, more=HOOKS)

    def test_while_somebody_asks_for_the_host(self) -> None:
        for number, phase in enumerate((Phase.DRAINING, Phase.POWERING_OFF)):
            self.sweep((CONTROLLER_ONLY, WHOLE_SITE)[number], every=37, ask=phase)

    def test_a_host_that_goes_down_slowly_and_takes_no_second_request(self) -> None:
        """If the record of the first request is lost, the second one fails and must not mislead."""
        def slow_and_deaf(lab: Lab) -> None:
            world = lab.world
            lab.stops_slowly(75)
            begins, ends = world._guests_are_gone, world._powers_off

            def going() -> None:
                deaf = world.faults.add('pve POST /nodes/titan/status', 'refuse', times=None)

                def gone() -> None:
                    world.faults.remove(deaf)
                    ends()
                world._powers_off = gone            # type: ignore[method-assign]
                begins()
            world._guests_are_gone = going          # type: ignore[method-assign]
        for outage, power in ((CONTROLLER_ONLY, ''), (RESTARTED_AT_ONCE, WOL)):
            self.sweep(outage, every=1, at='/titan/status', ask=Phase.POWERING_OFF,
                       on_start=slow_and_deaf, power=power)

    def test_a_host_whose_power_nothing_can_read(self) -> None:
        self.sweep(CONTROLLER_ONLY, every=37, power=WOL)

    def test_a_controller_that_comes_back_with_a_wrong_clock(self) -> None:
        def wrong_clock(lab: Lab) -> None:
            start = lab.controller._start

            def restart(*args: Any) -> Any:
                if lab.controller.starts == 2:
                    lab.clock.in_sync = False
                    lab.clock.jump(-400 * 86400.0)
                    lab.world.after(HOUR / 2, lambda: lab.clock.jump(400 * 86400.0))
                    lab.world.after(HOUR / 2, lambda: setattr(lab.clock, 'in_sync', True))
                return start(*args)
            lab.controller._start = restart
        self.sweep(CONTROLLER_ONLY, every=37, on_start=wrong_clock)

    def test_a_second_cut_soon_after_the_first(self) -> None:
        effects = len(self.day().controller.life.effects)
        self.assertGreater(effects, 70)
        # Not so close to the end of the day that the second process has nothing left to do.
        for first in range(30, effects - 12, 1 if ALL else 15):
            for second in range(2, 12, 1 if ALL else 7):
                with self.subTest(first=first, second=second):
                    lab = self.day([Outage(Cut(first, When.AFTER), host_too=True),
                                    Outage(Cut(second, When.MIDDLE))])
                    self.assertEqual(lab.controller.deaths, 2)


if __name__ == '__main__':
    unittest.main()
