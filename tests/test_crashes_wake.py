"""hostnap is cut off before, in the middle of and after every side effect of a wake, and of a drill. The
kinds of outage, what must be true afterwards and how to run all of it are described in
test_crashes_support.py."""
from __future__ import annotations

import unittest
from typing import ClassVar

from hostnap.model import Mode, Phase, Refused
from tests.test_crashes_support import ALL, ONLY, Scenario, Sweep, Wanted, ask
from tests.test_days import HOUR, MINUTE


class Wake(Wanted):
    name = 'wake'

    def before(self) -> None:
        self.lab.arm()
        self.lab.until(Phase.ASLEEP, HOUR)

    def act(self) -> None:
        self.wants_it()
        self.lab.run(MINUTE)


class Drill(Scenario):
    """The first one, by an owner who has only watched hostnap so far."""
    name = 'drill'
    may_be_told: ClassVar[list[str]] = ['drill-failed']

    def before(self) -> None:
        self.lab.until(lambda: self.lab.snapshot.virtual_sleep is not None, HOUR)

    def act(self) -> None:
        lab = self.lab

        def is_over() -> bool:
            drill = lab.snapshot.drill
            return drill is not None and drill.at > begun and drill.state in ('passed', 'failed')
        begun = lab.world.now
        ask(lab, lambda app: app.engine.start_drill('ann'), Refused)    # refused if it was heard before
        lab.until(is_over, 2 * HOUR)
        lab.run(MINUTE)

    def check(self) -> None:
        """A drill may fail when the power goes. Then the owner is told, and makes another."""
        lab = self.lab
        drill = lab.snapshot.drill
        assert drill is not None
        if drill.state == 'failed':
            assert self.case is not None and 'drill-failed' in lab.alerts(), lab.describe()

    def ordinary_evening(self) -> None:
        lab = self.lab
        drill = lab.snapshot.drill
        if drill is not None and drill.state == 'failed':
            if not self.serves():
                lab.wake()
                lab.until(self.serves, HOUR)
            lab.drill()
        if lab.snapshot.mode is Mode.OBSERVE:
            lab.do(lambda app: app.engine.arm('ann'))
        super().ordinary_evening()


class DrillAgain(Drill):
    """Another one, long after hostnap was armed."""
    name = 'drill-armed'

    def before(self) -> None:
        self.lab.arm()


class EveryCut(Sweep):
    def test_a_wake(self) -> None:
        self.sweep(Wake)

    def test_a_drill(self) -> None:
        self.sweep(Drill)

    @unittest.skipUnless(ALL or ONLY, 'the first drill has all these moments, too')
    def test_a_drill_of_an_armed_host(self) -> None:
        self.sweep(DrillAgain)


if __name__ == '__main__':
    unittest.main()
