"""The answerer as the engine's part: verdicts from the looks of the engine and no older than
their look, never a blocker, the start gate, the power gate, the frames that arrive on its own
threads, and the OBSERVE switch."""
from __future__ import annotations

import ipaddress
import struct
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from hostnap.answer import FRESH_S, Answerer, frames
from hostnap.config import AnswerAddress, AnswerConfig
from hostnap.engine import Engine
from hostnap.hooks import HookRunner
from hostnap.model import GuestState, HostView, Mode, Phase, Power
from hostnap.parts import Look
from hostnap.power import PowerView
from hostnap.pve import Endpoint, PveClient
from hostnap.sim.controller import simulate
from hostnap.sim.labs import small_lab
from hostnap.store import Store
from hostnap.wiring import Ports, assemble, connect, real_ports, tick_limit_s
from tests.test_answer_support import (
    ADDRESS,
    ASKER,
    OTHER,
    OWNER,
    THIRD,
    VMID,
    FakeClock,
    FakeNet,
    Listeners,
)
from tests.test_engine_support import config


def answer_config(*targets: AnswerAddress) -> AnswerConfig:
    return AnswerConfig(interface='end0', management='end1',
                        lan_cidr=ipaddress.ip_network('192.0.2.0/24'),
                        addresses=targets)


def host_entry() -> AnswerAddress:
    return AnswerAddress(address=ADDRESS, mac=OWNER)


def guest_entry(vmid: int = VMID, address: str = ADDRESS) -> AnswerAddress:
    return AnswerAddress(address=address, mac=OWNER, guest=vmid)


class BrokenStore:
    """A store that cannot be written to: the answerer must warn and carry on."""

    def tx(self):
        raise OSError('the disk is full')

    def read(self):
        raise OSError('the disk is full')


class FakePanel:
    """The power panel of the engine test: it reads what the test says, and counts the switches
    it gets. The engine asks it for the power state in every tick, and for the switch-on once."""

    proven: tuple[str, ...] = ()

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.power = Power.OFF
        self.on = 0

    def read(self, answer: object = None, *, shutdown_accepted_at: float | None = None,
             drill: object = None) -> PowerView:
        return PowerView(self._clock.now(), self.power, 'test', 'The test says so.')

    def turn_on(self) -> None:
        self.on += 1


class NeverUsed:
    """In the place of a port that must not be used while hostnap is put together."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f'{name} was used')


class AnswererCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.store = Store(Path(folder.name) / 'hostnap.sqlite3', self.clock)
        self.addCleanup(self.store.close)

    def answerer(self, *targets: AnswerAddress, net=None, store=None,
                 threads: bool = False) -> Answerer:
        made = Answerer(answer_config(*targets), store if store is not None else self.store,
                        self.clock, net if net is not None else self.net, self.listeners)
        made.start(threads=threads)
        self.addCleanup(made.stop)
        return made

    def look(self, phase: Phase = Phase.AWAKE, guests=(), tasks=(), power: Power = Power.ON,
             mode: Mode = Mode.ARMED, api: bool = True) -> Look:
        view = HostView(self.clock.now(), power, api,
                        guests=tuple(guests) if guests is not None else None,
                        tasks=tuple(tasks) if tasks is not None else None)
        return Look(view, phase, self.clock.now(), self.clock.monotonic(), mode)

    @staticmethod
    def stopped(vmid: int = VMID, **changes) -> GuestState:
        fields = {'vmid': vmid, 'type': 'qemu', 'name': 'titan', 'status': 'stopped'}
        fields.update(changes)
        return GuestState(**fields)

    def probe_wait_take(self, made: Answerer) -> None:
        """The RFC sequence through the manager, with the verdicts the last ``blockers`` left."""
        made.tick()
        self.clock.advance(1.0)
        made.tick()
        self.clock.advance(1.0)
        made.tick()
        self.clock.advance(2.0)
        made.tick()

    def claim_host(self, made: Answerer) -> None:
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF))
        self.probe_wait_take(made)

    def claim_guest(self, made: Answerer) -> None:
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        self.probe_wait_take(made)

    def events(self, cause: str) -> list:
        with self.store.read() as tx:
            return tx.latest_events(10, cause)


class ThePart(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = FakeClock()
        self.net = FakeNet()
        self.store = Store(Path(folder.name) / 'hostnap.sqlite3', self.clock)
        self.addCleanup(self.store.close)

    def answerer(self, *targets: AnswerAddress, net, store) -> Answerer:
        return Answerer(answer_config(*targets), store, self.clock, net, Listeners())

    def look(self, phase: Phase = Phase.ASLEEP, mode: Mode = Mode.ARMED) -> Look:
        view = HostView(self.clock.now(), Power.ON, True)
        return Look(view, phase, self.clock.now(), self.clock.monotonic(), mode)

    def test_the_answerer_never_blocks_sleep(self) -> None:
        made = self.answerer(host_entry(), net=self.net, store=self.store)
        for phase in (Phase.AWAKE, Phase.DRAINING, Phase.ASLEEP, Phase.WAKING):
            self.assertEqual(made.blockers(self.look(phase)), [])
        self.assertEqual(made.step(self.look()), False)

    def test_without_addresses_there_is_no_work_at_all(self) -> None:
        made = self.answerer(net=self.net, store=self.store)
        self.assertFalse(made.configured)
        self.assertEqual(made.blockers(self.look()), [])
        self.assertEqual(made.status(), ())
        self.assertEqual(made.holds(), {})
        self.assertEqual(made.scope_of(ADDRESS), '')
        self.assertEqual(made.before_start(VMID), True)

    def test_without_an_interface_there_is_no_work_at_all(self) -> None:
        made = self.answerer(host_entry(), net=None, store=self.store)
        self.assertFalse(made.configured)
        self.assertEqual(made.blockers(self.look(phase=Phase.ASLEEP)), [])
        self.assertEqual(self.net.sent, [])


class TheAgeOfAVerdict(AnswererCase):
    """A verdict only carries while it is young. An engine that stops looking lets its verdicts
    grow old, and an old verdict is "no": the answer tick goes on, and what the old verdict took
    is given back."""

    def answerer_with_age(self, max_age_s: float) -> Answerer:
        made = Answerer(answer_config(host_entry()), self.store, self.clock, self.net,
                        self.listeners, max_age_s=max_age_s)
        made.start()
        self.addCleanup(made.stop)
        return made

    def test_an_address_is_renewed_until_its_verdict_is_old_and_then_given_back(self) -> None:
        made = self.answerer_with_age(10.0)
        self.claim_host(made)
        self.assertEqual(self.net.on, {ADDRESS: 27})
        self.clock.advance(5.0)                          # the last look was nine seconds ago
        made.tick()
        self.assertEqual(self.net.renews, [(ADDRESS, 27)])
        self.clock.advance(2.0)                          # the last look was eleven seconds ago
        made.tick()
        self.assertEqual(self.net.on, {})
        self.assertEqual(len(self.events('address-released')), 1)

    def test_the_default_age_of_a_verdict_is_two_minutes(self) -> None:
        made = self.answerer(host_entry())
        self.assertEqual(made._max_age_s, 120.0)


class TheWiring(unittest.TestCase):
    def test_the_answerer_may_act_on_verdicts_for_one_check_and_one_slow_tick(self) -> None:
        """The age of a verdict is the time after which the daemon fails an engine that stands
        still: one check interval, plus a tick that is slow but not stuck."""
        settings = config()
        token = 'hostnap@pve!controller=00000000-0000-0000-0000-000000000000'

        def secret(path: Path) -> str:
            return token if 'token' in path.name else 'hunter2'

        with tempfile.TemporaryDirectory() as folder:
            app = assemble(settings, Ports(real_ports().clock, NeverUsed(), NeverUsed(),
                                           connect, secret),
                           state_dir=Path(folder))
        self.addCleanup(app.close)
        self.assertEqual(app.answer._max_age_s,
                         settings.controller.check_every_s + tick_limit_s(settings))


class TheHostAddress(AnswererCase):
    def test_the_host_address_is_claimed_only_while_the_host_is_proven_off(self) -> None:
        made = self.answerer(host_entry())
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF))
        self.probe_wait_take(made)
        self.assertEqual(self.net.on, {ADDRESS: 27})
        self.assertEqual(self.net.kinds(), ['probe'] * 3 + ['announce'])

    def test_a_sleeping_host_that_is_not_proven_off_proves_nothing(self) -> None:
        made = self.answerer(host_entry())
        made.blockers(self.look(phase=Phase.ASLEEP))          # power ON: not proven off
        self.probe_wait_take(made)
        self.assertEqual(self.net.sent, [])
        (line,) = made.status()
        self.assertEqual(line.problem, 'The power of the host is not proven off.')

    def test_an_awake_host_proves_nothing(self) -> None:
        made = self.answerer(host_entry())
        made.blockers(self.look(phase=Phase.AWAKE))
        self.probe_wait_take(made)
        self.assertEqual(self.net.sent, [])
        (line,) = made.status()
        self.assertEqual(line.problem, 'The host is awake.')

    def test_a_held_address_goes_when_the_host_is_seen_to_have_power(self) -> None:
        """Somebody pressed the power button, and hostnap has no part in it."""
        for power in (Power.ON, Power.UNKNOWN):
            with self.subTest(power):
                made = self.answerer(host_entry())
                self.claim_host(made)
                self.assertEqual(self.net.on, {ADDRESS: 27})
                made.blockers(self.look(phase=Phase.ASLEEP, power=power))
                made.tick()
                self.assertEqual(self.net.on, {})
                made.stop()

    def test_a_host_on_the_way_down_proves_nothing(self) -> None:
        made = self.answerer(host_entry())
        made.blockers(self.look(phase=Phase.POWERING_OFF))
        made.tick()
        self.assertEqual(self.net.sent, [])

    def test_every_doubt_about_the_host_claims_nothing(self) -> None:
        doubts = [(Phase.ASLEEP, Power.UNKNOWN), (Phase.ASLEEP, Power.ON),
                  *((phase, power) for phase in Phase if phase is not Phase.ASLEEP for power in Power)]
        for phase, power in doubts:
            with self.subTest(phase=phase, power=power):
                made = self.answerer(host_entry())
                made.blockers(self.look(phase=phase, power=power))
                self.probe_wait_take(made)
                self.assertEqual(self.net.sent, [])
                self.assertTrue(made.status()[0].problem)


class TheGuestAddress(AnswererCase):
    def test_a_guest_address_needs_two_looks_in_a_row(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])          # the first look alone proves nothing
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.kinds(), ['probe'])

    def test_a_running_guest_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped(status='running')], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])
        (line,) = made.status()
        self.assertIn('not proven stopped', line.problem)

    def test_a_locked_guest_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped(lock='backup')], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])

    def test_a_guest_in_an_unknown_state_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        for status in ('unknown', 'paused', 'suspended', ''):
            with self.subTest(status):
                look = self.look(guests=[self.stopped(status=status)], tasks=())
                made.blockers(look)
                made.blockers(look)
                made.tick()
                self.assertEqual(self.net.sent, [])

    def test_a_guest_whose_card_was_just_heard_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        self.net.incoming.append(frames.ethernet(frames.BROADCAST, OWNER, 0x86DD, b'anything'))
        made.pump()
        self.claim_guest(made)
        self.assertEqual(self.net.sent, [])
        self.clock.advance(30.0)
        self.claim_guest(made)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_task_for_the_guest_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=[{'id': str(VMID)}, {'id': '9999'}])
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])

    def test_a_task_for_another_guest_still_proves(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=[{'id': '9999'}])
        made.blockers(look)
        made.blockers(look)
        self.probe_wait_take(made)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_guest_that_is_not_in_the_view_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped(vmid=VMID + 1)], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])

    def test_a_list_that_could_not_be_read_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        made.blockers(self.look(guests=None, tasks=[{'id': '9999'}]))
        made.blockers(self.look(guests=None, tasks=[{'id': '9999'}]))
        made.blockers(self.look(guests=[self.stopped()], tasks=None))
        made.blockers(self.look(guests=[self.stopped()], tasks=None))
        made.tick()
        self.assertEqual(self.net.sent, [])

    def test_a_host_without_power_proves_nothing(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=(), power=Power.OFF)
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])

    def test_a_sleeping_host_that_is_not_proven_off_proves_nothing_about_its_guests(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(phase=Phase.ASLEEP, guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])
        (line,) = made.status()
        self.assertEqual(line.problem, 'The power of the host is not proven off.')

    def test_a_guest_address_is_claimed_while_the_host_is_proven_off(self) -> None:
        """The guests are off with the host: its address is answered in the host's own scope."""
        made = self.answerer(guest_entry())
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF))
        made.tick()                                  # the claim takes the host scope first
        self.probe_wait_take(made)
        self.assertEqual(self.net.on, {ADDRESS: 27})          # the host's lease, not the guest's
        (line,) = made.status()
        self.assertEqual((line.scope, line.state), ('host', 'held'))

    def test_a_proof_that_breaks_starts_over(self) -> None:
        made = self.answerer(guest_entry())
        good = self.look(guests=[self.stopped()], tasks=())
        bad = self.look(guests=[self.stopped(status='running')], tasks=())
        made.blockers(good)
        made.blockers(good)
        made.blockers(bad)
        made.blockers(good)
        made.tick()
        self.assertEqual(self.net.sent, [])          # the two looks were not in a row
        made.blockers(good)
        made.tick()
        self.assertEqual(self.net.kinds(), ['probe'])


class Watching(AnswererCase):
    def test_observe_releases_every_claim(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        made.blockers(self.look(phase=Phase.ASLEEP, mode=Mode.OBSERVE))
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])
        self.assertEqual(len(self.events('address-released')), 1)

    def test_armed_again_claims_again(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF, mode=Mode.OBSERVE))
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF))
        self.probe_wait_take(made)
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_observe_from_the_first_look_is_quiet(self) -> None:
        made = self.answerer(host_entry())
        made.blockers(self.look(phase=Phase.ASLEEP, mode=Mode.OBSERVE))
        self.probe_wait_take(made)
        self.assertEqual(self.net.sent, [])
        self.assertEqual(self.net.on, {})


class TheStartGate(AnswererCase):
    def test_a_start_hands_the_address_back_first(self) -> None:
        made = self.answerer(guest_entry())
        self.claim_guest(made)
        self.assertTrue(made.before_start(VMID))
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])

    def test_a_start_is_refused_while_the_kernel_will_not_let_the_address_go(self) -> None:
        made = self.answerer(guest_entry())
        self.claim_guest(made)
        self.net.fail_remove = True
        self.assertFalse(made.before_start(VMID))
        self.net.fail_remove = False
        self.assertTrue(made.before_start(VMID))
        self.assertEqual(self.net.on, {})

    def test_a_start_of_a_guest_without_an_address_always_proceeds(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        self.assertTrue(made.before_start(VMID))
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_a_pending_start_keeps_the_address_handed_back(self) -> None:
        made = self.answerer(guest_entry())
        made.before_start(VMID)
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        self.probe_wait_take(made)
        self.assertEqual(self.net.sent, [])

    def test_a_guest_that_was_seen_running_ends_its_hold(self) -> None:
        """The guest is used and shut down again: its address is answered for at once, not
        forty minutes after the start."""
        made = self.answerer(guest_entry())
        made.before_start(VMID)
        made.blockers(self.look(guests=[self.stopped(status='running')], tasks=()))
        self.claim_guest(made)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_running_guest_of_another_address_ends_no_hold(self) -> None:
        made = self.answerer(guest_entry())
        made.before_start(VMID)
        made.blockers(self.look(guests=[self.stopped(), self.stopped(VMID + 1, status='running')], tasks=()))
        self.claim_guest(made)
        self.assertEqual(self.net.on, {})

    def test_a_confirmed_failed_start_lifts_the_hold_for_newer_proof(self) -> None:
        made = self.answerer(guest_entry())
        made.before_start(VMID)
        made.finish_start(VMID, confirmed_failed=True)
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.kinds(), ['probe'])

    def test_an_unknown_start_outcome_keeps_the_hold(self) -> None:
        made = self.answerer(guest_entry())
        made.before_start(VMID)
        made.finish_start(VMID, confirmed_failed=False)
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        self.probe_wait_take(made)
        self.assertEqual(self.net.sent, [])


class ThePowerGate(AnswererCase):
    """The host is switched on: every address is handed back before the power goes, and none is
    claimed again until a look that proves the host off comes after it."""

    def test_before_power_on_releases_a_held_address(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        self.assertTrue(made.before_power_on())
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])
        self.assertEqual(len(self.events('address-released')), 1)

    def test_before_power_on_releases_an_address_that_is_still_probing(self) -> None:
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.kinds(), ['probe'])          # it is probing for its address
        self.assertTrue(made.before_power_on())
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.net.kinds(), ['probe'])          # the release sends nothing
        (line,) = made.status()
        self.assertEqual(line.state, 'idle')

    def test_the_answer_tick_claims_nothing_again_while_the_host_is_being_switched_on(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        made.before_power_on()
        self.probe_wait_take(made)                # the last verdict still said "yes"
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.net.kinds(), ['probe'] * 3 + ['announce'])

    def test_a_new_look_that_proves_the_host_off_claims_again(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        made.before_power_on()
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF))
        self.probe_wait_take(made)
        self.assertEqual(self.net.on, {ADDRESS: 27})


class TheEnginePowerGate(unittest.TestCase):
    """The engine asks the answerer before it switches the host on: the power waits while an
    address the answerer claims is still on the interface."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.store = Store(Path(folder.name) / 'hostnap.sqlite3', self.clock)
        self.addCleanup(self.store.close)
        with self.store.tx() as tx:
            tx.set_mode(Mode.ARMED)
        self.settings = config()
        simulation = simulate(small_lab(awake=True))
        self.panel = FakePanel(self.clock)
        self.answerer = Answerer(answer_config(host_entry()), self.store, self.clock,
                                 self.net, self.listeners)
        self.answerer.start(threads=False)
        self.addCleanup(self.answerer.stop)
        self.engine = Engine(self.settings, self.store, self.clock,
                             PveClient('titan', [Endpoint('atlas', 'https://atlas.example.net:8006')],
                                       'root@pam!hostnap=a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d',
                                       self.clock),
                             self.panel, [self.answerer],
                             hooks=HookRunner(self.settings.host, simulation.ports().runner,
                                              self.store))

    def claim_the_address(self) -> None:
        """The host is proven off, and its address is taken."""
        view = HostView(self.clock.now(), Power.OFF, True)
        self.answerer.blockers(Look(view, Phase.ASLEEP, self.clock.now(), self.clock.monotonic(),
                                    Mode.ARMED))
        self.answerer.tick()
        self.clock.advance(1.0)
        self.answerer.tick()
        self.clock.advance(1.0)
        self.answerer.tick()
        self.clock.advance(2.0)
        self.answerer.tick()
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def ask_for_the_power(self) -> None:
        """Somebody asked for the host, and the engine is on its way to switch it on."""
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=Phase.WAKING, cause='cli',
                                      started=tx.now, attempts=1, deadline=tx.now + 600))

    def test_the_power_on_waits_while_an_address_is_on_the_interface(self) -> None:
        self.claim_the_address()
        self.ask_for_the_power()
        self.net.fail_remove = True
        self.engine.tick()
        self.assertEqual(self.panel.on, 0)                      # the power was not sent
        self.assertEqual(self.net.on, {ADDRESS: 27})            # the address is still there

    def test_the_power_goes_at_the_next_tick_once_the_address_is_off_the_interface(self) -> None:
        self.claim_the_address()
        self.ask_for_the_power()
        self.net.fail_remove = True
        self.engine.tick()
        self.assertEqual(self.panel.on, 0)
        self.net.fail_remove = False
        self.engine.tick()
        self.assertEqual(self.panel.on, 1)                      # the power was sent
        self.assertEqual(self.net.on, {})


class TheFrames(AnswererCase):
    def frame(self, src: str, payload: bytes, ethertype: int = frames.ETHERTYPE_ARP) -> bytes:
        """A frame the owner sends: broadcast, from its own card."""
        return frames.ethernet(frames.BROADCAST, src, ethertype, payload)

    def test_turn_answers_a_who_has_that_waited(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        self.net.incoming.append(self.frame(
            THIRD, frames.arp_frame(THIRD, ASKER, ADDRESS, frames.ARP_REQUEST)))
        made.turn()
        self.assertEqual(self.net.kinds(), ['probe'] * 3 + ['announce', 'reply'])

    def test_a_frame_from_the_owner_ends_the_claim(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        self.net.incoming.append(self.frame(OWNER, frames.probe_frame(OWNER, ADDRESS)))
        made.pump()
        self.assertEqual(self.net.on, {})

    def test_a_datagram_from_the_owner_ends_the_claim(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        header = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20, 1, 0, 64, 1, 0,
                             ipaddress.ip_address(ADDRESS).packed,
                             ipaddress.ip_address(OTHER).packed)
        self.net.incoming.append(self.frame(OWNER, header, frames.ETHERTYPE_IPV4))
        made.pump()
        self.assertEqual(self.net.on, {})

    def test_a_stranger_that_asks_from_the_address_ends_the_claim_on_record(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        self.net.incoming.append(self.frame(THIRD, frames.arp_frame(
            THIRD, ADDRESS, OTHER, frames.ARP_REQUEST), frames.ETHERTYPE_ARP))
        made.pump()
        self.assertEqual(self.net.on, {})
        conflict, = self.events('address-conflict')
        self.assertIn(f'{THIRD} sends from {ADDRESS}', conflict.text)

    def test_a_broken_frame_is_passed_over(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        self.net.incoming.append(b'\x00' * 9)
        made.pump()
        self.assertEqual(self.net.on, {ADDRESS: 27})


class TheJournal(AnswererCase):
    def test_a_restart_restores_the_hold_of_a_guest_under_way(self) -> None:
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=Phase.WAKING, guests=(VMID,),
                                      started=tx.now))
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.sent, [])          # the hold is still there

    def test_a_restart_in_a_calm_phase_holds_nothing(self) -> None:
        with self.store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=Phase.AWAKE, guests=(VMID,),
                                      started=tx.now))
        made = self.answerer(guest_entry())
        look = self.look(guests=[self.stopped()], tasks=())
        made.blockers(look)
        made.blockers(look)
        made.tick()
        self.assertEqual(self.net.kinds(), ['probe'])


class TheRecords(AnswererCase):
    def test_a_claim_reaches_the_event_log(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        events = self.events('address-claimed')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].detail['address'], ADDRESS)

    def test_a_release_reaches_the_event_log(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        made.blockers(self.look(phase=Phase.AWAKE))
        made.tick()
        self.assertEqual(len(self.events('address-released')), 1)

    def test_a_store_that_cannot_be_written_is_a_warning_not_a_crash(self) -> None:
        made = self.answerer(host_entry(), store=BrokenStore())
        with self.assertLogs('hostnap', level='WARNING'):
            self.claim_host(made)
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_status_and_holds_pass_through(self) -> None:
        made = self.answerer(host_entry())
        self.claim_host(made)
        (line,) = made.status()
        self.assertEqual((line.address, line.scope, line.state), (ADDRESS, 'host', 'held'))
        self.assertEqual(made.holds(), {ADDRESS: made._targets[0]})
        self.assertEqual(made.scope_of(ADDRESS), 'host')

    def test_the_answerer_is_fresh_until_its_tick_is_overdue(self) -> None:
        made = self.answerer(host_entry())
        self.assertTrue(made.fresh)
        made.tick()
        self.assertTrue(made.fresh)
        self.clock.advance(FRESH_S)
        self.assertFalse(made.fresh)


if __name__ == '__main__':
    unittest.main()
