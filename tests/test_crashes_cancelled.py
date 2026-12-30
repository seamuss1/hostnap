"""hostnap is cut off before, in the middle of and after every side effect of a sleep that somebody cancels,
or would like to. The kinds of outage, what must be true afterwards and how to run all of it are described
in test_crashes_support.py."""
from __future__ import annotations

import unittest

from hostnap import holds
from hostnap.model import Lease, Phase, Refused
from hostnap.wiring import App
from tests.test_crashes_support import ALL, ONLY, Sweep, Wanted, ask
from tests.test_days import HOUR, MINUTE, NAS


class CancelledByDemand(Wanted):
    """After the first guest has stopped and before the second one has."""
    name = 'demand-in-drain'

    def is_the_moment(self) -> bool:
        lab = self.lab
        return (lab.phase is Phase.DRAINING and not self.world.guests[NAS].running) or lab.phase in (
            Phase.POWERING_OFF, Phase.ASLEEP, Phase.UNKNOWN)

    def act(self) -> None:
        self.lab.until(self.is_the_moment, HOUR)
        self.wants_it()


class TooLateToCancel(CancelledByDemand):
    """Asked for while the host goes off. It goes off and comes back."""
    name = 'demand-too-late'

    def is_the_moment(self) -> bool:
        return self.lab.phase in (Phase.POWERING_OFF, Phase.ASLEEP, Phase.UNKNOWN)


class CancelledByLease(CancelledByDemand):
    """A lease keeps a host that is on, or is told that it comes too late."""
    name = 'lease-in-drain'

    def act(self) -> None:
        lab = self.lab

        def take(app: App) -> Lease:
            with app.store.tx() as tx:
                return holds.acquire(tx, 'script', 'a job', 5 * MINUTE)
        lab.until(self.is_the_moment, HOUR)
        if ask(lab, take, Refused) is not None:
            lab.run(6 * MINUTE)


class EveryCut(Sweep):
    def test_a_demand(self) -> None:
        self.sweep(CancelledByDemand)

    @unittest.skipUnless(ALL or ONLY, 'a demand cancels at the same moments')
    def test_a_lease(self) -> None:
        self.sweep(CancelledByLease)

    def test_a_demand_that_comes_too_late(self) -> None:
        self.sweep(TooLateToCancel)


if __name__ == '__main__':
    unittest.main()
