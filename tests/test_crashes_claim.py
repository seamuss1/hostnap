"""hostnap is cut off before, in the middle of and after every side effect of a claim that takes a card from
one guest and starts another. The kinds of outage, what must be true afterwards and how to run all of it are
described in test_crashes_support.py."""
from __future__ import annotations

import unittest

from hostnap.claims import ClaimRequest, release
from hostnap.model import Phase
from hostnap.sim.world import Guest, World
from hostnap.wiring import App
from tests.test_crashes_support import Scenario, Sweep
from tests.test_days import DESKTOP, HOUR, MINUTE, MODELS


class Claim(Scenario):
    """The host sleeps. A claim wakes it, takes the card from the guest that lends it and starts its own
    guest; when it is given back, everything becomes as it was."""
    name = 'claim'
    evening = 10.5
    more = '[[host.guest]]\nvmid = 4201\nname = "models"\nreclaimable = true\n'

    def make_world(self, power: str) -> World:
        world = super().make_world(power)
        world.add_guest(Guest(MODELS, 'models', order=3, gpus=('0000:03:00,pcie=1',)), running=True)
        return world

    def before(self) -> None:
        self.lab.arm()
        self.lab.until(Phase.ASLEEP, HOUR)

    def act(self) -> None:
        lab = self.lab
        claim = lab.claim(ClaimRequest(('card0',), 'cleo', 'render a film', ttl_s=15 * MINUTE,
                                       wait_s=HOUR / 2 + self.lost_s, guest=DESKTOP, op_id='film'))
        lab.until(lambda: lab.claim_state(claim) in ('granted', 'failed', 'expired'), HOUR + self.lost_s)
        if lab.claim_state(claim) == 'granted':
            lab.run(MINUTE)
        self.give_back(claim)
        lab.until(self.is_as_before, HOUR / 2 + self.lost_s)

    def is_as_before(self) -> bool:
        """The guest that lent its card has it back. Only a host that went off by itself owes it nothing:
        Proxmox starts that guest with the next boot."""
        if self.world.guests[DESKTOP].running:
            return False
        return self.serves() or (self.host_was_hit and self.lab.phase in (Phase.ASLEEP, Phase.UNKNOWN))

    def give_back(self, claim: str) -> None:
        def ask(app: App) -> None:
            with app.store.tx() as tx:
                release(tx, claim)
        self.lab.do(ask)

    def check(self) -> None:
        lab = self.lab
        granted = bool(lab.events('claim-granted'))
        assert granted or self.host_was_hit, lab.describe()
        assert granted or lab.events('claim-failed', 'claim-expired'), lab.describe()


class EveryCut(Sweep):
    def test_a_claim(self) -> None:
        self.sweep(Claim)


if __name__ == '__main__':
    unittest.main()
