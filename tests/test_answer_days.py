"""Answering for sleeping machines over a whole night of a whole hostnap, against the simulated
host and the simulated claim interface.

After every tick the lab checks the promise that matters most here: hostnap never answers for an
address while the machine that owns it is on. The night below adds when it must answer, and the
cuts at the end add that a hostnap that dies at any of the answerer's side effects breaks nothing.
"""
from __future__ import annotations

import os
import unittest
from collections.abc import Sequence
from functools import cache

from hostnap.config import Config
from hostnap.model import Phase
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.lab import Lab
from hostnap.sim.labs import small_lab
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, HostState
from tests.test_days import DESKTOP, HOUR, MEDIA, MINUTE, brisk

ALL = bool(os.environ.get('HOSTNAP_ALL_CUTS'))

MEDIA_ADDRESS, DESKTOP_ADDRESS = '192.0.2.41', '192.0.2.42'     # where the fronts of test_days point
HOST_ADDRESS = '192.0.2.20'
ASLEEP = (HOST_ADDRESS, MEDIA_ADDRESS, DESKTOP_ADDRESS)     # answered for while the host is off
ANSWER = f"""
[answer]
interface = "answer0"
management = "vmbr0"
lan_cidr = "192.0.2.0/24"
[[answer.address]]
address = "{MEDIA_ADDRESS}"
guest = {MEDIA}
[[answer.address]]
address = "{DESKTOP_ADDRESS}"
guest = {DESKTOP}
[[answer.address]]
address = "{HOST_ADDRESS}"
[[front]]
kind = "tcp"
name = "proxmox"
listen = "127.0.0.1:18006"
target = "{HOST_ADDRESS}:8006"
allow = ["192.0.2.0/24"]
"""
CLAIM_S = 2 * MINUTE            # two looks of a minute, three probes, two seconds of listening


def config() -> Config:
    return brisk(more=ANSWER, idle='3m', sleep='max_per_day = 24')


class Night(unittest.TestCase):
    def lab(self, outages: Sequence[Outage] = ()) -> Lab:
        lab = Lab(config(), small_lab())
        self.addCleanup(lab.close)
        lab.arm()
        if outages:
            lab.restart(outages)    # as in ``answer_cuts``: the side effects are counted from here
        return lab

    def answered(self, lab: Lab) -> set[str]:
        return set(lab.simulation.answer.addresses())

    def until_answered(self, lab: Lab, *addresses: str, within_s: float = CLAIM_S) -> None:
        wanted = set(addresses)
        self.assertTrue(lab.run(within_s, lambda: self.answered(lab) == wanted),
                        f'answered: {sorted(self.answered(lab))}, wanted: {sorted(wanted)}\n{lab.describe()}')

    def asleep(self, lab: Lab, lost_s: float = 0.0) -> None:
        def off() -> bool:
            return lab.world.host.state is HostState.OFF and lab.phase is Phase.ASLEEP
        self.assertTrue(lab.run(HOUR / 2 + lost_s, off), lab.describe())

    def live(self, lab: Lab, lost_s: float = 0.0) -> None:
        """A sleep, a client for the media guest, a client for the desktop, and a sleep again."""
        world = lab.world
        media, desktop = world.guests[MEDIA], world.guests[DESKTOP]
        # The host is on. The desktop runs only on demand: its address is the first to be answered.
        self.until_answered(lab, DESKTOP_ADDRESS, within_s=CLAIM_S + 2 * MINUTE + lost_s)
        # The host sleeps: hostnap answers for every machine on it.
        self.asleep(lab, lost_s)
        self.until_answered(lab, *ASLEEP, within_s=CLAIM_S + lost_s)
        # A client of the media guest wakes the host. The media address is the guest's own again;
        # the desktop stays off, and hostnap answers for it once the host is known to be on.
        lab.knock('media')
        self.assertTrue(lab.run(15 * MINUTE + lost_s, lambda: media.ready), lab.describe())
        self.assertNotIn(MEDIA_ADDRESS, self.answered(lab))
        self.until_answered(lab, DESKTOP_ADDRESS, within_s=CLAIM_S + 3 * MINUTE + lost_s)
        # A client of the desktop: the address goes back before the guest is started.
        lab.knock('desktop')
        self.assertTrue(lab.run(15 * MINUTE + lost_s, lambda: desktop.ready), lab.describe())
        self.assertEqual(self.answered(lab), set())
        world.shutdown_guest(desktop, PERSON, 180)
        # Nobody is left: the host sleeps again, and both addresses are answered for again.
        self.asleep(lab, lost_s)
        self.until_answered(lab, *ASLEEP, within_s=CLAIM_S + lost_s)

    def test_a_night_of_answering(self) -> None:
        lab = self.lab()
        self.live(lab)
        claimed = [event.detail['address'] for event in lab.events('address-claimed')]
        self.assertEqual(claimed.count(MEDIA_ADDRESS), 2)
        self.assertEqual(claimed.count(HOST_ADDRESS), 2)
        # The desktop: while the host runs at first, in the first sleep, after the wake, after its
        # own shutdown, and in the second sleep.
        self.assertEqual(claimed.count(DESKTOP_ADDRESS), 5, claimed)
        self.assertEqual(lab.events('address-conflict', 'answer-failed'), [])

    def test_an_owner_that_comes_on_by_itself_gets_its_address_at_once(self) -> None:
        """Somebody starts the desktop in the Proxmox interface. hostnap had no part in it."""
        lab = self.lab()
        self.until_answered(lab, DESKTOP_ADDRESS, within_s=CLAIM_S + 2 * MINUTE)
        desktop = lab.world.guests[DESKTOP]
        lab.world.start_guest(desktop, PERSON)
        lab.run(MINUTE)             # the check after every tick is the test
        self.assertEqual(self.answered(lab), set())
        self.assertTrue(lab.events('address-conflict'), lab.describe())

    def test_a_host_that_somebody_else_switches_on_gets_its_addresses_back(self) -> None:
        """The power button. hostnap sent no power-on, so nothing gave the addresses back first: the
        machines ask for their addresses as they come up, and hostnap lets go at once."""
        lab = self.lab()
        self.asleep(lab)
        self.until_answered(lab, *ASLEEP)
        lab.world.power_on(Actor.OUTSIDER, 'power button')
        media = lab.world.guests[MEDIA]
        awake = lab.run(15 * MINUTE, lambda: media.ready and lab.phase is Phase.AWAKE)
        self.assertTrue(awake, lab.describe())
        self.assertNotIn(HOST_ADDRESS, self.answered(lab))
        self.assertNotIn(MEDIA_ADDRESS, self.answered(lab))
        self.until_answered(lab, DESKTOP_ADDRESS, within_s=CLAIM_S + 3 * MINUTE)

    def test_a_client_of_the_host_address_wakes_the_host(self) -> None:
        lab = self.lab()
        self.asleep(lab)
        self.until_answered(lab, *ASLEEP)
        lab.knock('proxmox')
        self.assertTrue(lab.run(15 * MINUTE, lambda: lab.phase is Phase.AWAKE), lab.describe())
        self.assertNotIn(HOST_ADDRESS, self.answered(lab))

    def test_a_dead_hostnap_loses_its_addresses(self) -> None:
        """The addresses have a finite life: nobody answers for them after hostnap is gone."""
        lab = self.lab()
        self.asleep(lab)
        self.until_answered(lab, *ASLEEP)
        lab.world.advance(30.0)     # no tick: hostnap does nothing in this half minute
        self.assertEqual(self.answered(lab), set())

    def test_hostnap_dies_at_a_side_effect_of_the_answerer(self) -> None:
        found = answer_cuts()
        self.assertGreater(len(found), 30, 'the calm night has the effects of several claims')
        if not ALL:
            found = found[::7]
        for outage in ({'down_s': 1.0, 'reboots': False}, {'down_s': 45.0}):
            for cut, effect in found:
                with self.subTest(cut=cut, effect=effect, **outage):
                    lab = self.lab([Outage(cut, **outage)])
                    try:
                        self.live(lab, lost_s=float(outage['down_s']) + 2 * MINUTE)
                        self.assertEqual(lab.controller.deaths, 1)
                    finally:
                        lab.close()


@cache
def answer_cuts() -> list[tuple[Cut, str]]:
    """Every moment of the calm night at which the answerer changes the claim interface or sends
    a frame, with the name of the effect. One renewal in twenty stands for the others."""
    calm = Night()
    lab = Lab(config(), small_lab())
    try:
        lab.arm()
        lab.restart(())
        calm.live(lab)
        effects = lab.controller.life.effects
    finally:
        lab.close()
    found: list[tuple[Cut, str]] = []
    renewals = 0
    for number, effect in enumerate(effects, 1):
        if not effect.startswith('answer '):
            continue
        if effect.startswith('answer renew'):
            renewals += 1
            if renewals % 20:
                continue
        found += [(Cut(number, when), effect) for when in When]
    return found


if __name__ == '__main__':
    unittest.main()
