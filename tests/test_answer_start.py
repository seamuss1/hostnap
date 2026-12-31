"""The start gate in the engine: a guest whose address is claimed hands the address back before
Proxmox is asked to boot it, and the start waits while the kernel will not let the address go."""
from __future__ import annotations

import ipaddress
import tempfile
import unittest
from pathlib import Path

from hostnap.answer import Answerer
from hostnap.config import AnswerAddress, AnswerConfig
from hostnap.engine import Engine
from hostnap.hooks import HookRunner
from hostnap.model import GuestState, HostView, Mode, Phase, Power
from hostnap.parts import Look
from hostnap.pve import Endpoint, PveClient
from hostnap.sim.controller import simulate
from hostnap.sim.labs import small_lab
from hostnap.store import Operation, Store
from tests.test_answer_support import ADDRESS, OWNER, FakeClock, FakeNet, Listeners
from tests.test_engine_support import config

VMID = 4002            # the desktop: the on-demand guest of the test lab's host


def answer_config(address: AnswerAddress) -> AnswerConfig:
    return AnswerConfig(interface='end0', management='end1',
                        lan_cidr=ipaddress.ip_network('192.0.2.0/24'),
                        addresses=(address,))


class TheEngineGate(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.store = Store(Path(folder.name) / 'hostnap.sqlite3', self.clock)
        self.addCleanup(self.store.close)
        self.settings = config()
        simulation = simulate(small_lab(awake=True))
        target = AnswerAddress(address=ADDRESS, mac=OWNER, guest=VMID)
        self.answerer = Answerer(answer_config(target), self.store, self.clock,
                                 self.net, self.listeners)
        self.answerer.start(threads=False)
        self.engine = Engine(self.settings, self.store, self.clock,
                             PveClient('titan', [Endpoint('atlas', 'https://atlas.example.net:8006')],
                                       'root@pam!hostnap=a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d',
                                       self.clock),
                             None, [self.answerer],
                             hooks=HookRunner(self.settings.host, simulation.ports().runner,
                                              self.store))
        self.sent: list[int] = []
        self.addCleanup(self.answerer.stop)

    def ask_start(self, vmid: int = VMID) -> object:
        return self.engine._ask(Operation(), f'start:{vmid}',
                                lambda: self.sent.append(vmid), refused=lambda why: why)

    def claim(self) -> None:
        """The guest is proven stopped on a running host, and its address is taken."""
        view = HostView(self.clock.now(), Power.ON, True,
                        guests=(GuestState(VMID, 'qemu', 'desktop', 'stopped'),), tasks=())
        look = Look(view, Phase.AWAKE, self.clock.now(), self.clock.monotonic(), Mode.ARMED)
        self.answerer.blockers(look)
        self.answerer.blockers(look)
        self.answerer.tick()
        self.clock.advance(1.0)
        self.answerer.tick()
        self.clock.advance(1.0)
        self.answerer.tick()
        self.clock.advance(2.0)
        self.answerer.tick()
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_the_engine_hands_the_address_back_before_the_start(self) -> None:
        self.claim()
        self.ask_start()
        self.assertEqual(self.sent, [VMID])          # the start went out
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])

    def test_the_start_is_withheld_while_the_kernel_will_not_let_the_address_go(self) -> None:
        self.claim()
        self.net.fail_remove = True
        why = self.ask_start()
        self.assertEqual(self.sent, [])
        self.assertIn('withheld', str(why))
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_the_start_goes_once_the_address_is_off_the_interface(self) -> None:
        self.claim()
        self.net.fail_remove = True
        self.ask_start()                             # refused: the address stays
        self.net.fail_remove = False
        self.ask_start()
        self.assertEqual(self.sent, [VMID])
        self.assertEqual(self.net.on, {})

    def test_a_guest_without_a_claimed_address_starts_at_once(self) -> None:
        self.ask_start(4001)
        self.assertEqual(self.sent, [4001])
        self.assertEqual(self.net.on, {})

    def test_the_address_stays_handed_back_while_the_start_is_pending(self) -> None:
        self.claim()
        self.ask_start()
        view = HostView(self.clock.now(), Power.ON, True,
                        guests=(GuestState(VMID, 'qemu', 'desktop', 'stopped'),), tasks=())
        look = Look(view, Phase.AWAKE, self.clock.now(), self.clock.monotonic(), Mode.ARMED)
        self.answerer.blockers(look)
        self.answerer.blockers(look)
        self.answerer.tick()
        self.assertEqual(self.net.kinds(), ['probe'] * 3 + ['announce'])   # no second claim


if __name__ == '__main__':
    unittest.main()
