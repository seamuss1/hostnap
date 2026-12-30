"""The real drivers and panel against the simulated host: a drill, then a sleep and a wake during
which the mains fail at every possible moment."""
from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from typing import Any

from hostnap.model import Power, Unavailable
from hostnap.power import ApiAnswer, PowerPanel, PowerView, ShellyMeter, build_driver
from hostnap.sim.controller import simulate
from hostnap.sim.labs import standalone_lab
from hostnap.sim.world import HostState

STEP_S = 5.0
CYCLE_S = 180       # soft off at 0, wake at 60, up again at about 135
OUTAGE_S = 40
KNOWN_AFTER_S = 420.0   # the BMC needs a while to start, and a failed session delays the next try


class Proofs:
    def __init__(self) -> None:
        self.text = '{}'

    def load_proofs(self) -> Mapping[str, Any]:
        return json.loads(self.text)

    def save_proofs(self, proofs: Mapping[str, Any]) -> None:
        self.text = json.dumps(proofs)


class Lab:
    def __init__(self, kind: str, *, meter: bool, after_mains: str = 'last') -> None:
        self.world = standalone_lab()
        self.world.host.after_mains = after_mains
        for guest in self.world.guests.values():    # drained already
            guest.status = 'stopped'
        self.ports = simulate(self.world).ports()
        self.kind = kind
        self.meter = meter
        self.proofs = Proofs()
        self.off_was_true_at = 0.0
        self.mains_failed = False
        self.start_controller()

    def start_controller(self) -> None:
        world, ports = self.world, self.ports
        driver = build_driver(
            self.kind, clock=ports.clock, runner=ports.runner, network=ports.network,
            transport=ports.redfish, address=world.bmc.address, user=world.bmc.user,
            password=world.bmc.password)
        meter = ShellyMeter(transport=ports.plug, clock=ports.clock, mac=world.plug.mac,
                            password=world.plug.password) if self.meter else None
        self.panel = PowerPanel(driver=driver, meter=meter, network=ports.network, clock=ports.clock,
                                proofs=self.proofs, address=world.host.address)

    def look(self, **how: Any) -> PowerView:
        """One tick. Off must never be said of a host that is on. One exception: after a mains
        cut the BMC is away, and its last answer, true when it was given, counts for 150 s."""
        self.world.advance(STEP_S)
        self.panel.refresh()
        host = self.world.host
        api = ApiAnswer(self.ports.clock.now(), host.booted_at) if host.api_up else None
        view = self.panel.read(api, **how)
        if not self.world.chassis_on:
            self.off_was_true_at = self.world.now
        allowed = self.mains_failed and self.world.now - self.off_was_true_at <= 150
        if view.power is Power.OFF and self.world.chassis_on and not allowed:
            raise AssertionError(f'"{view.text}" But it is {host.state}.')
        return view

    def until(self, power: Power, **how: Any) -> None:
        for _ in range(60):
            if self.look(**how).power is power:
                return
        raise AssertionError(f'The panel never said {power}.')

    def drill(self) -> None:
        self.look()
        self.panel.testify(Power.ON)
        self.panel.soft_off()
        self.until(Power.OFF, drill=True, shutdown_accepted_at=self.ports.clock.now())
        self.panel.testify(Power.OFF)
        self.panel.turn_on()
        self.until(Power.ON)
        while not self.world.host.api_up:
            self.look()


class MainsCutTest(unittest.TestCase):
    def cut_at(self, moment: float, *, restart: bool, **settings: Any) -> None:
        lab = Lab(**settings)
        lab.drill()
        proven = lab.panel.proven
        self.assertTrue(proven)
        begun = lab.world.now
        asked, woken, cut, back = False, False, False, False
        while lab.world.now - begun < CYCLE_S + OUTAGE_S:
            since = lab.world.now - begun
            try:
                if not asked:
                    asked = True
                    lab.panel.soft_off()
                if since >= 60 and not woken:
                    lab.panel.turn_on()
                    woken = True
            except Unavailable:
                pass    # no mains: the engine tries again
            if since >= moment and not cut:
                lab.mains_failed = True
                lab.world.cut_mains()
                cut = True
                if restart:
                    lab.start_controller()
            if since >= moment + OUTAGE_S and not back:
                lab.world.restore_mains()
                back = True
            lab.look()
        settled = lab.world.now + KNOWN_AFTER_S
        while lab.world.now < settled:
            view = lab.look()
        truth = Power.OFF if lab.world.host.state is HostState.OFF else Power.ON
        self.assertEqual(view.power, truth, view.text)
        self.assertEqual(view.findings, ())
        self.assertTrue(lab.panel.can_tell_off)
        self.assertEqual(lab.panel.proven, proven)
        self.assertEqual([str(violation) for violation in lab.world.violations], [])

    def test_the_power_is_known_again_after_every_cut(self) -> None:
        for kind, meter in (('ipmi', False), ('redfish', True)):
            for after_mains in ('last', 'on', 'off'):
                for restart in (False, True):
                    for moment in range(0, CYCLE_S, 10):
                        with self.subTest(kind=kind, after_mains=after_mains, restart=restart, moment=moment):
                            self.cut_at(moment, restart=restart, kind=kind, meter=meter,
                                        after_mains=after_mains)


if __name__ == '__main__':
    unittest.main()
