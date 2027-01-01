"""How the panel combines its sources, and which of them it believes."""
from __future__ import annotations

import json
import threading
import unittest

from hostnap.model import BadConfig, HostnapError, Kind, Power
from hostnap.ports import Reading
from hostnap.power import ApiAnswer, PowerPanel, check_power
from hostnap.power.common import Driver
from hostnap.power.panel import FRESH_S

START = 1_700_000_000.0
ON, OFF, UNKNOWN = Power.ON, Power.OFF, Power.UNKNOWN


class FakeClock:
    def __init__(self) -> None:
        self.wall = START
        self.steady = 5_000.0

    def pass_(self, seconds: float) -> None:
        self.wall += seconds
        self.steady += seconds

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.steady

    def boot_id(self) -> str:
        return 'b' * 32

    def synchronised(self) -> bool:
        return True


class FakeNetwork:
    def __init__(self) -> None:
        self.answers_ping: bool | None = True
        self.open: dict[int, bool | None] = {}

    def ping(self, address: str, timeout_s: float = 2.0) -> bool | None:
        return self.answers_ping

    def port_open(self, address: str, port: int, timeout_s: float = 2.0) -> bool | None:
        return self.open.get(port, False)

    def send_udp(self, payload: bytes, address: str, port: int, *, interface: str = '') -> None:
        raise AssertionError('reading sends nothing')


class FakeSource(Driver):
    can_read = True
    can_turn_on = True

    def __init__(self, clock: FakeClock, name: str, identity: str = '1') -> None:
        super().__init__(clock, identity)
        self.name = name
        self.label = f'the {name}'
        self.says: tuple[Power, str] = (ON, '')
        self.watts: float | None = None
        self.takes_s = 0.0
        self.reads = 0
        self.asked: list[str] = []

    def turn_on(self) -> None:
        self.asked.append('on')

    def soft_off(self) -> None:
        self.asked.append('soft')

    def read(self) -> Reading:
        self.reads += 1
        self.clock.pass_(self.takes_s)
        power, reason = self.says
        return self.reading(power, reason, watts=self.watts, changing=reason == 'changing')


class FakeWol(Driver):
    name = 'wol'
    label = 'Wake-on-LAN'
    can_turn_on = True


class FakeProofs:
    """The store: goes through JSON, as the real one does."""

    def __init__(self) -> None:
        self.text = '{}'
        self.saves = 0
        self.broken = False

    def load_proofs(self):
        return json.loads(self.text)

    def save_proofs(self, proofs) -> None:
        self.saves += 1
        if self.broken:
            raise HostnapError('The store is busy.')
        self.text = json.dumps(proofs)


class PanelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.network = FakeNetwork()
        self.proofs = FakeProofs()
        self.bmc = FakeSource(self.clock, 'bmc')
        self.meter = FakeSource(self.clock, 'meter')
        self.booted_at = START - 86_400
        self.panel = self.build()

    def build(self, **changes) -> PowerPanel:
        settings = {'driver': self.bmc, 'meter': self.meter, 'address': '192.0.2.10', **changes}
        return PowerPanel(network=self.network, clock=self.clock, proofs=self.proofs, **settings)

    def api(self) -> ApiAnswer:
        return ApiAnswer(self.clock.now(), self.booted_at)

    def prove(self, panel: PowerPanel | None = None) -> None:
        """What a passed drill leaves behind."""
        panel = panel or self.panel
        self.host(True)
        panel.refresh()
        panel.testify(ON)
        self.host(False)
        self.look(panel=panel)
        panel.testify(OFF)
        self.host(True)
        panel.refresh()

    def host(self, on: bool) -> None:
        """Everything tells the truth."""
        self.bmc.says = self.meter.says = (ON if on else OFF, '')
        self.network.answers_ping = on

    def look(self, times: int = 3, every: float = 5.0, panel: PowerPanel | None = None) -> None:
        """Refresh a few times; three times 5 s apart is just enough to prove Off."""
        for number in range(times):
            if number:
                self.clock.pass_(every)
            (panel or self.panel).refresh()

    def sees(self, power: Power, reason: str, api: ApiAnswer | None = None, **how) -> None:
        view = self.panel.read(api, **how)
        self.assertEqual((view.power, view.reason), (power, reason), view.text)

    def keys(self, api: ApiAnswer | None = None) -> list[str]:
        findings = self.panel.read(api).findings
        self.assertTrue(all(finding.kind is Kind.FAULT for finding in findings))
        return [finding.key for finding in findings]

    # On

    def test_the_api_beats_everything(self) -> None:
        self.prove()
        self.host(False)
        self.look()
        self.sees(ON, 'api', self.api())

    def test_one_sign_is_enough_for_on(self) -> None:
        broken = (UNKNOWN, 'timeout')
        self.network.answers_ping = False
        for bmc, meter in (((ON, ''), broken), (broken, (ON, ''))):
            with self.subTest(bmc=bmc):
                self.bmc.says, self.meter.says = bmc, meter
                self.panel = self.build()
                self.panel.refresh()
                self.sees(ON, 'source_on')
        self.bmc.says = self.meter.says = broken
        for ping, port in ((True, False), (False, True), (None, True)):
            with self.subTest(ping=ping, port=port):
                self.network.answers_ping, self.network.open = ping, {8006: port}
                self.panel = self.build()
                self.panel.refresh()
                self.sees(ON, 'network_answers')

    def test_an_old_api_answer_says_nothing_about_now(self) -> None:
        answer = self.api()
        self.clock.pass_(31)
        self.sees(UNKNOWN, 'network_unread', answer)

    def test_an_api_answer_from_the_future_counts_for_nothing(self) -> None:
        self.sees(ON, 'api', ApiAnswer(self.clock.now() + 0.5, self.booted_at))     # only a rounding
        for ahead_s in (1.5, 3600, float('inf'), float('nan')):
            with self.subTest(ahead_s=ahead_s):
                self.sees(UNKNOWN, 'network_unread', ApiAnswer(self.clock.now() + ahead_s, self.booted_at))

    # Off

    def test_off_needs_a_proven_source_and_silence_twice_ten_seconds_apart(self) -> None:
        self.prove()
        self.host(False)
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.clock.pass_(9.9)
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.clock.pass_(0.1)
        self.sees(UNKNOWN, 'confirming')    # time alone proves nothing: a second look does
        self.panel.refresh()
        self.sees(OFF, 'proven_off')
        self.assertFalse(self.panel.read().presumed_off)

    def test_a_sign_of_life_starts_the_series_again(self) -> None:
        self.prove()
        self.host(False)
        self.panel.refresh()
        self.clock.pass_(5)
        self.network.answers_ping = True
        self.panel.refresh()
        self.sees(UNKNOWN, 'disagree')
        self.network.answers_ping = False
        self.clock.pass_(5)
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.look()
        self.sees(OFF, 'proven_off')

    def test_an_off_from_before_the_silence_does_not_count(self) -> None:
        """The BMC lies while the host answers; then a switch fails and both are out of reach."""
        self.prove()
        self.panel = self.build(meter=None)
        self.bmc.says = (OFF, '')
        self.look(every=60)
        self.sees(UNKNOWN, 'disagree')
        self.bmc.says, self.network.answers_ping = (UNKNOWN, 'unreachable'), False
        for _ in range(20):
            self.clock.pass_(5)
            self.panel.refresh()
            self.sees(UNKNOWN, 'confirming')

    def test_one_off_during_the_silence_is_not_enough(self) -> None:
        self.prove()
        self.panel = self.build(meter=None)
        self.bmc.says = (OFF, '')
        self.panel.refresh()
        self.sees(UNKNOWN, 'disagree')
        self.network.answers_ping = False
        self.clock.pass_(90)
        self.panel.refresh('network')
        self.clock.pass_(10)
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.clock.pass_(10)
        self.panel.refresh()
        self.sees(OFF, 'proven_off')

    def test_a_silence_from_before_the_off_does_not_count(self) -> None:
        self.prove()
        self.panel = self.build(meter=None)
        self.network.answers_ping = False
        self.look()
        self.sees(ON, 'source_on')
        self.bmc.says, self.network.answers_ping = (OFF, ''), None
        self.clock.pass_(80)
        self.look()
        self.sees(UNKNOWN, 'confirming')
        self.network.answers_ping = False
        self.clock.pass_(5)
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.look()
        self.sees(OFF, 'proven_off')

    def test_an_off_from_before_the_last_on_does_not_count(self) -> None:
        self.prove()
        self.panel = self.build(meter=None)
        self.network.answers_ping = False
        for says in ((OFF, ''), (OFF, ''), (ON, ''), (OFF, '')) + ((UNKNOWN, 'timeout'),) * 4:
            self.bmc.says = says
            self.panel.refresh()
            self.assertIsNot(self.panel.read().power, OFF)
            self.clock.pass_(5)

    def test_two_witnesses_do_not_add_up_to_one(self) -> None:
        """Each source has to show Off twice by itself."""
        self.prove()
        self.network.answers_ping = False
        self.panel = self.build()
        self.bmc.says, self.meter.says = (OFF, ''), (UNKNOWN, 'timeout')
        self.panel.refresh()
        self.bmc.says, self.meter.says = (UNKNOWN, 'timeout'), (OFF, '')
        self.clock.pass_(10)
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')

    def test_off_stays_off_for_a_whole_night(self) -> None:
        self.prove()
        self.host(False)
        self.look()
        for _ in range(500):
            self.clock.pass_(60)
            self.panel.refresh('bmc')
            self.clock.pass_(1)
            self.panel.refresh('network')
            self.sees(OFF, 'proven_off')

    def test_an_unproven_source_never_says_off(self) -> None:
        self.host(False)
        self.look(times=50)
        self.sees(UNKNOWN, 'unproven')
        self.assertFalse(self.panel.can_tell_off)

    def test_one_proven_source_is_enough(self) -> None:
        self.prove()
        self.host(False)
        self.meter.says = (UNKNOWN, 'timeout')
        self.panel = self.build()
        self.look()
        self.sees(OFF, 'proven_off')

    def test_silence_alone_is_never_off(self) -> None:
        self.prove()
        self.host(False)
        self.bmc.says = self.meter.says = (UNKNOWN, 'timeout')
        self.panel = self.build()
        self.look(times=100)
        self.sees(UNKNOWN, 'silent')
        self.sees(UNKNOWN, 'silent', shutdown_accepted_at=START - 9_999)

    def test_a_probe_that_cannot_run_is_not_silence(self) -> None:
        self.prove()
        self.host(False)
        for ping, port in ((None, False), (False, None)):
            with self.subTest(ping=ping):
                self.network.answers_ping, self.network.open = ping, {8006: port}
                self.panel = self.build()
                self.look()
                self.sees(UNKNOWN, 'network_unread')
                self.assertIn('power-source:network', self.keys())

    def test_watts_against_the_bmc(self) -> None:
        self.prove()
        self.host(False)
        self.meter.says, self.meter.watts = (ON, ''), 100.0
        self.look()
        self.sees(UNKNOWN, 'disagree')
        view = self.panel.read()
        self.assertIn('power-disagree', self.keys())
        self.assertIn('off according to the bmc', view.text)
        self.assertIn('on according to the meter', view.text)
        self.assertEqual(view.watts, 100.0)

    def test_neither_on_nor_off_is_no_witness(self) -> None:
        self.prove()
        self.host(False)
        self.meter.says = (UNKNOWN, 'between_thresholds')
        self.look()
        self.sees(OFF, 'proven_off')
        self.assertEqual(self.keys(), [])

    def test_no_off_while_a_source_says_it_is_changing(self) -> None:
        self.prove()
        self.host(False)
        self.bmc.says = (UNKNOWN, 'changing')
        self.look()
        self.sees(UNKNOWN, 'changing')
        self.assertTrue(self.panel.read().changing)

    # No news

    def test_a_failed_read_while_waiting_is_no_news(self) -> None:
        self.prove()
        self.host(False)
        self.panel.refresh()
        self.clock.pass_(5)
        self.bmc.says = self.meter.says = (UNKNOWN, 'timeout')
        self.network.answers_ping = None
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.assertEqual(self.keys(), [])   # one lost answer is no fault either
        self.host(False)
        self.clock.pass_(5)
        self.panel.refresh()
        self.sees(OFF, 'proven_off')

    def test_old_readings_do_not_count(self) -> None:
        self.prove()
        self.host(False)
        self.look()
        self.clock.pass_(151)
        self.sees(UNKNOWN, 'network_unread')
        self.assertEqual(self.keys(), ['power-source:bmc', 'power-source:meter', 'power-source:network'])
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')    # and a series with a hole in it starts again

    def test_a_restart_knows_nothing_but_the_proof(self) -> None:
        self.prove()
        self.host(False)
        self.look()
        self.panel = self.build()
        self.sees(UNKNOWN, 'network_unread')
        self.assertEqual(self.keys(), [])
        self.panel.refresh()
        self.sees(UNKNOWN, 'confirming')
        self.look()
        self.sees(OFF, 'proven_off')

    def test_setting_the_clock_changes_nothing(self) -> None:
        self.prove()
        self.host(False)
        self.panel.refresh()
        self.clock.wall += 86_400
        self.sees(UNKNOWN, 'confirming')
        self.clock.wall -= 2 * 86_400
        self.clock.pass_(10)
        self.panel.refresh()
        self.sees(OFF, 'proven_off')

    def test_a_source_that_stays_broken_is_a_fault_with_a_cause(self) -> None:
        self.panel.refresh()
        self.bmc.says = (UNKNOWN, 'pin_mismatch')
        self.look(times=2)
        self.assertEqual(self.keys(self.api()), [])
        self.look(times=4, every=60)
        view = self.panel.read(self.api())
        self.assertEqual([finding.key for finding in view.findings], ['power-source:bmc'])
        self.assertEqual(view.findings[0].detail, {'source': 'bmc', 'reason': 'pin_mismatch'})
        self.assertIn('certificate', view.findings[0].reason)

    def test_a_first_read_that_fails_may_be_a_lost_packet_for_a_while(self) -> None:
        for code, waits in (('no_session', True), ('timeout', True), ('login_refused', False)):
            with self.subTest(code):
                self.panel = self.build()
                self.bmc.says = UNKNOWN, code
                self.panel.refresh()
                found = {one.key: one for one in self.panel.read().findings}['power-source:bmc']
                self.assertEqual(found.detail.get('settling', False), waits)
                self.clock.pass_(FRESH_S + 1)
                self.panel.refresh()
                found = {one.key: one for one in self.panel.read().findings}['power-source:bmc']
                self.assertNotIn('settling', found.detail)

    def test_a_source_that_never_says_anything_usable_is_a_fault(self) -> None:
        self.prove()
        self.panel = self.build(meter=None)
        self.bmc.says = (UNKNOWN, 'changing')
        self.panel.refresh()
        self.assertEqual(self.keys(self.api()), [])     # not on the very first look
        self.bmc.says = (ON, '')
        self.panel.refresh()
        self.assertTrue(self.panel.can_tell_off)
        for reason in ('state_unclear', 'changing'):
            with self.subTest(reason=reason):
                self.bmc.says = (UNKNOWN, reason)
                self.look(times=3, every=60)
                self.assertEqual(self.keys(self.api()), [])
                self.look(times=3, every=60)
                view = self.panel.read(self.api())
                self.assertEqual([finding.key for finding in view.findings], ['power-source:bmc'])
                self.assertEqual(view.findings[0].detail['reason'], reason)
                self.assertFalse(self.panel.can_tell_off)
                self.bmc.says = (ON, '')
                self.panel.refresh()
                self.assertEqual(self.keys(self.api()), [])
                self.assertTrue(self.panel.can_tell_off)

    def test_a_sleep_cannot_be_seen_without_a_live_source_and_probe(self) -> None:
        self.prove()
        self.assertTrue(self.panel.can_tell_off)
        self.bmc.says = (UNKNOWN, 'timeout')
        self.look(times=5, every=60)
        self.assertTrue(self.panel.can_tell_off)     # the meter is proven too
        self.meter.says = (UNKNOWN, 'timeout')
        self.look(times=3, every=60)
        self.assertTrue(self.panel.can_tell_off)     # two lost answers are no outage
        self.look(times=3, every=60)
        self.assertFalse(self.panel.can_tell_off)
        self.meter.says = (ON, '')
        self.panel.refresh()
        self.assertTrue(self.panel.can_tell_off)
        self.network.answers_ping = None
        self.look(times=5, every=60)
        self.assertFalse(self.panel.can_tell_off)

    def test_silence_is_normal_for_the_network_probe(self) -> None:
        self.prove()
        self.host(False)
        self.look(times=10, every=60)
        self.sees(OFF, 'proven_off')
        self.assertEqual(self.keys(), [])

    def test_a_plug_that_is_off_is_a_fault(self) -> None:
        self.prove()
        self.host(False)
        self.meter.says = (OFF, 'plug_off')
        self.look()
        self.sees(OFF, 'proven_off')
        self.assertEqual(self.keys(), ['power-plug:meter'])

    # Proof

    def test_a_drill_proves_a_source_in_both_states(self) -> None:
        self.panel.refresh()
        self.assertEqual(self.panel.testify(ON), ('bmc', 'meter'))
        self.assertEqual(self.panel.proven, ())
        self.host(False)
        self.look()
        self.sees(UNKNOWN, 'unproven')
        self.sees(UNKNOWN, 'unproven', drill=True)    # only after the drill's own shutdown
        self.sees(OFF, 'drill_off', drill=True, shutdown_accepted_at=self.clock.now())
        self.assertEqual(self.panel.testify(OFF), ('bmc', 'meter'))
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))
        self.assertEqual(self.build().proven, ('bmc', 'meter'))
        self.sees(OFF, 'proven_off')

    def test_a_drill_does_not_believe_a_source_that_never_said_on(self) -> None:
        self.bmc.says = (OFF, '')
        self.meter.says = (UNKNOWN, 'timeout')
        self.panel.refresh()
        self.assertEqual(self.panel.testify(ON), ())
        self.network.answers_ping = False
        self.look()
        self.sees(UNKNOWN, 'unproven', drill=True, shutdown_accepted_at=self.clock.now())
        self.assertEqual(self.panel.testify(OFF), ())
        self.assertEqual(self.panel.proven, ())

    def test_a_source_that_says_on_when_the_host_is_off_loses_its_proof(self) -> None:
        self.prove()
        self.host(False)
        self.meter.says = (ON, '')
        self.look()
        self.panel.testify(OFF)
        self.assertEqual(self.panel.proven, ('bmc',))

    def test_proof_belongs_to_one_configuration(self) -> None:
        self.prove()
        before = self.panel.fingerprint
        self.bmc.identity = 'another address'
        self.panel = self.build()
        self.assertEqual(self.panel.proven, ('meter',))
        self.assertNotEqual(self.panel.fingerprint, before)
        self.assertNotEqual(self.build(address='192.0.2.11').fingerprint, self.panel.fingerprint)
        self.assertEqual(self.build().fingerprint, self.panel.fingerprint)

    def test_nonsense_in_the_store_is_no_proof(self) -> None:
        for text in ('null', '[]', '{"bmc": {"identity": "1", "off": 1}}',
                     '{"bmc": 1, "meter": {"on": 1, "off": 1}}', '{"bmc": null}'):
            with self.subTest(text=text):
                self.proofs.text = text
                self.assertEqual(self.build().proven, ())

    def test_a_source_that_says_off_while_the_host_runs_is_not_believed_again(self) -> None:
        self.prove()
        self.bmc.says = (OFF, '')
        self.clock.pass_(60)
        self.panel.refresh()
        self.assertEqual(self.keys(self.api()), ['power-wrong:bmc'])
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))    # once may be bad timing
        self.clock.pass_(60)
        self.panel.refresh()
        self.sees(ON, 'api', self.api())
        self.assertEqual(self.panel.proven, ('meter',))
        self.assertEqual(self.build().proven, ('meter',))
        saves = self.proofs.saves
        self.sees(ON, 'api', self.api())
        self.assertEqual(self.proofs.saves, saves)
        self.sees(ON, 'source_on')          # its "off" does not even count as a contradiction
        self.bmc.says = (ON, '')
        self.panel.refresh()
        self.assertEqual(self.keys(self.api()), ['power-wrong:bmc'])
        self.prove()
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))
        self.assertEqual(self.keys(self.api()), [])

    def lie(self) -> None:
        self.bmc.says = (OFF, '')
        self.look(times=2, every=60)

    def test_a_lie_that_could_not_be_saved_is_saved_later(self) -> None:
        self.prove()
        self.lie()
        self.proofs.broken = True
        self.sees(ON, 'api', self.api())                     # the answer is not lost with the save
        self.assertIn('power-unsaved', self.keys(self.api()))
        self.assertEqual(self.panel.proven, ('meter',))      # and distrusted at once
        self.assertEqual(self.build().proven, ('bmc', 'meter'))
        self.proofs.broken = False
        self.assertEqual(self.keys(), ['power-wrong:bmc'])   # any later look saves it
        self.assertEqual(self.build().proven, ('meter',))

    def test_a_proof_that_could_not_be_saved_does_not_count(self) -> None:
        self.panel.refresh()
        self.panel.testify(ON)
        self.host(False)
        self.look()
        self.proofs.broken = True
        with self.assertRaises(HostnapError):
            self.panel.testify(OFF)
        self.assertEqual(self.panel.proven, ())
        self.proofs.broken = False
        self.panel.testify(OFF)
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))

    def during_the_save(self, act) -> None:
        """Runs ``act`` in another thread while the store is busy with the next save."""
        save = self.proofs.save_proofs

        def slow(proofs) -> None:
            self.proofs.save_proofs = save
            other = threading.Thread(target=act, daemon=True)
            other.start()
            other.join(3)
            self.assertFalse(other.is_alive(), 'a slow store holds up the others')
            save(proofs)
        self.proofs.save_proofs = slow

    def test_a_slow_store_holds_up_nobody_else(self) -> None:
        self.prove()
        self.lie()
        reads = self.meter.reads
        self.during_the_save(lambda: (self.panel.refresh('meter'), self.panel.read(self.api())))
        self.sees(ON, 'api', self.api())
        self.assertEqual(self.meter.reads, reads + 1)
        self.assertEqual(self.build().proven, ('meter',))

    def test_a_second_lie_caught_while_the_first_is_saved_is_not_lost(self) -> None:
        self.prove()
        self.lie()

        def catch() -> None:
            self.meter.says = (OFF, '')
            self.look(times=2, every=60)
            self.panel.read(self.api())
        self.during_the_save(catch)
        self.panel.read(self.api())
        self.panel.read()
        self.assertEqual(self.build().proven, ())

    def test_a_lie_caught_while_a_drill_saves_is_not_lost(self) -> None:
        self.prove()
        self.lie()
        self.bmc.says = (UNKNOWN, 'timeout')    # so that the drill itself passes over it
        self.panel.refresh('bmc')
        self.clock.pass_(151)
        self.panel.refresh('meter')
        api = ApiAnswer(self.clock.now(), self.booted_at)

        def catch() -> None:
            self.lie()
            self.panel.read(ApiAnswer(self.clock.now(), api.booted_at))
        self.during_the_save(catch)
        self.panel.testify(ON)
        self.assertEqual(self.panel.proven, ('meter',))
        self.panel.read()
        self.assertEqual(self.build().proven, ('meter',))

    def test_a_boot_time_that_is_no_number_proves_no_lie(self) -> None:
        self.prove()
        self.lie()
        self.booted_at = float('nan')
        self.assertEqual(self.keys(self.api()), [])
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))

    def test_an_off_from_before_the_boot_is_no_lie(self) -> None:
        self.prove()
        self.host(False)
        self.look(times=4)
        self.booted_at = self.clock.now()
        self.clock.pass_(20)
        self.assertEqual(self.keys(self.api()), [])
        self.panel.refresh()                # a BMC may lag a little behind a fresh boot
        self.assertEqual(self.keys(self.api()), [])
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))

    def test_an_off_read_after_the_api_answered_is_no_lie(self) -> None:
        self.prove()
        answer = self.api()
        self.host(False)
        self.clock.pass_(1)
        self.look()
        self.panel.read(answer)
        self.assertEqual(self.panel.proven, ('bmc', 'meter'))

    # Wake-on-LAN only

    def test_presumed_off(self) -> None:
        self.panel = self.build(driver=FakeWol(self.clock, 'wol'), meter=None, presumed_off=True)
        self.assertFalse(self.panel.can_tell_off)
        self.panel.refresh()
        self.assertTrue(self.panel.can_tell_off)
        self.network.answers_ping = False
        self.look(times=61)                 # silent already before the shutdown
        accepted = self.clock.now()
        self.sees(UNKNOWN, 'silent')
        self.clock.pass_(5)
        self.look(times=35)                 # until 175 s after it
        self.sees(UNKNOWN, 'confirming', shutdown_accepted_at=accepted)
        self.clock.pass_(5)
        self.sees(UNKNOWN, 'confirming', shutdown_accepted_at=accepted)
        self.panel.refresh()
        self.sees(OFF, 'presumed_off', shutdown_accepted_at=accepted)
        self.assertTrue(self.panel.read(shutdown_accepted_at=accepted).presumed_off)
        self.sees(UNKNOWN, 'silent')        # silence we did not cause
        for broken in (float('nan'), float('-inf'), float('inf')):
            self.assertIs(self.panel.read(shutdown_accepted_at=broken).power, UNKNOWN)
        self.network.answers_ping = True
        self.panel.refresh()
        self.sees(ON, 'network_answers', shutdown_accepted_at=accepted)

    def test_a_shutdown_in_the_future_presumes_nothing(self) -> None:
        self.panel = self.build(driver=FakeWol(self.clock, 'wol'), meter=None, presumed_off=True)
        self.network.answers_ping = False
        self.look(times=61)
        self.sees(OFF, 'presumed_off', shutdown_accepted_at=self.clock.now() - 200)
        self.sees(UNKNOWN, 'confirming', shutdown_accepted_at=self.clock.now() + 200)

    def test_presumed_off_is_only_for_hosts_nobody_can_read_and_only_if_wanted(self) -> None:
        self.network.answers_ping = False
        for changes in ({'driver': FakeWol(self.clock, 'wol'), 'meter': None},
                        {'driver': FakeWol(self.clock, 'wol'), 'meter': self.meter, 'presumed_off': True}):
            self.panel = self.build(**changes)
            self.meter.says = (UNKNOWN, 'timeout')
            self.look(times=100)
            self.sees(UNKNOWN, 'silent', shutdown_accepted_at=START - 1)
            self.assertFalse(self.panel.can_tell_off)

    # Asking

    def test_reading_never_asks_a_device(self) -> None:
        for _ in range(5):
            self.panel.read(self.api())
        self.assertEqual((self.bmc.reads, self.meter.reads), (0, 0))

    def test_each_bmc_refresh_reads_the_device_without_power_commands(self) -> None:
        self.panel.refresh('bmc')
        self.sees(ON, 'source_on')
        self.bmc.says = (OFF, '')
        self.clock.pass_(5)
        self.panel.refresh('bmc')
        [reading] = self.panel.read().readings
        self.assertIs(reading.power, OFF)
        self.assertEqual(self.bmc.reads, 2)
        self.assertEqual(self.bmc.asked, [])

    def test_a_slow_bmc_holds_up_nobody_else(self) -> None:
        asked, release = threading.Event(), threading.Event()
        answer = self.bmc.read

        def hang() -> Reading:
            asked.set()
            release.wait(10)
            return answer()
        self.bmc.read = hang
        poller = threading.Thread(target=self.panel.refresh, args=('bmc',))
        poller.start()
        try:
            self.assertTrue(asked.wait(10))
            self.panel.refresh('network')
            self.sees(ON, 'network_answers')
        finally:
            release.set()
            poller.join(10)

    def test_a_slow_answer_is_as_old_as_its_question(self) -> None:
        self.prove()
        self.host(False)
        self.bmc.takes_s = 20
        self.meter.says = (UNKNOWN, 'timeout')
        self.panel = self.build()
        self.panel.refresh('network')
        self.panel.refresh('bmc')
        self.panel.refresh('network')
        self.sees(UNKNOWN, 'confirming')

    def test_a_refused_login_is_not_repeated_until_the_account_is_locked(self) -> None:
        self.bmc.says = (UNKNOWN, 'login_refused')
        self.look(times=60)                 # five minutes, less one step
        self.assertEqual(self.bmc.reads, 1)
        self.panel.refresh('bmc', insist=True)
        self.assertEqual(self.bmc.reads, 2)
        self.clock.pass_(300)
        self.panel.refresh()
        self.assertEqual(self.bmc.reads, 3)

    def test_an_ipmi_session_is_tried_less_and_less_often(self) -> None:
        for reason in ('session_refused', 'no_session'):
            with self.subTest(reason=reason):
                self.bmc.says = (ON, '')
                self.panel = self.build()
                self.panel.refresh()
                self.bmc.says, self.bmc.reads = (UNKNOWN, reason), 0
                self.look(times=2)
                self.assertEqual(self.bmc.reads, 2)     # it worked before: one lost packet costs nothing
                self.clock.pass_(5)
                self.look(times=720)                    # an hour
                self.assertLess(self.bmc.reads, 20)
                self.panel.refresh('bmc', insist=True)
                self.bmc.says = (ON, '')
                self.panel.refresh('bmc', insist=True)
                reads = self.bmc.reads
                self.look(times=3)
                self.assertEqual(self.bmc.reads, reads + 3)     # a good answer ends the waiting
                self.bmc.says = (UNKNOWN, reason)
                self.look(times=3)
                self.assertEqual(self.bmc.reads, reads + 5)     # and the next failure is a first one

    def test_an_ipmi_login_that_never_worked_is_tried_once(self) -> None:
        self.bmc.says = (UNKNOWN, 'session_refused')
        self.look(times=60)
        self.assertEqual(self.bmc.reads, 1)

    def test_a_bmc_that_starts_together_with_the_controller_is_found_soon(self) -> None:
        self.panel = self.build(meter=None)
        self.network.answers_ping = False
        self.bmc.says = (UNKNOWN, 'no_session')
        self.look(times=18)                 # 90 s, as after a mains cut
        self.bmc.says = (ON, '')
        self.look(times=14)
        self.sees(ON, 'source_on')

    def test_the_panel_passes_actions_to_the_driver(self) -> None:
        self.panel.turn_on()
        self.assertEqual((self.bmc.asked, self.meter.asked), (['on'], []))
        self.panel.soft_off()
        self.assertEqual((self.bmc.asked, self.meter.asked), (['on', 'soft'], []))

    def test_the_host_needs_an_address(self) -> None:
        with self.assertRaises(BadConfig):
            self.build(address='')

    # hostnap power check

    def test_the_check_reports_each_source(self) -> None:
        self.meter.says, self.meter.watts = (UNKNOWN, 'wrong_device'), None
        found = check_power(self.panel, self.api)
        self.assertEqual(found.view.power, ON)
        self.assertEqual([(source.name, source.ok) for source in found.sources],
                         [('bmc', True), ('meter', False), ('network', True)])
        self.assertEqual(found.sources[0].text, 'The bmc says the host is on.')
        self.assertIn('MAC address differs', found.sources[1].text)
        self.assertTrue(found.sources[1].hint)

    def test_the_check_finds_a_source_that_says_off_while_the_host_runs(self) -> None:
        self.prove()
        self.bmc.says = (OFF, '')
        self.bmc.takes_s, self.meter.takes_s = 20, 11    # longer than an API answer stays valid
        found = check_power(self.panel, self.api)
        self.assertEqual((found.view.power, found.view.reason), (ON, 'api'))
        self.assertEqual([finding.key for finding in found.view.findings], ['power-wrong:bmc'])
        bmc, meter, _ = found.sources
        self.assertEqual((bmc.ok, bmc.power, bmc.reason, bmc.proven), (False, OFF, 'contradicted', True))
        self.assertTrue(bmc.hint)
        self.assertTrue(meter.ok)
        self.clock.pass_(10)
        bmc = check_power(self.panel, self.api).sources[0]
        self.assertEqual((bmc.ok, bmc.reason, bmc.proven), (False, 'distrusted', False))
        self.bmc.says = (UNKNOWN, 'pin_mismatch')
        self.assertEqual(check_power(self.panel, self.api).sources[0].reason, 'pin_mismatch')

    def test_the_check_asks_again_after_a_refused_login(self) -> None:
        self.bmc.says = (UNKNOWN, 'login_refused')
        self.panel.refresh()
        self.bmc.says = (ON, '')
        bmc = check_power(self.panel, lambda: None).sources[0]
        self.assertEqual((bmc.ok, bmc.power, bmc.proven), (True, ON, False))

    def test_the_check_names_a_driver_that_can_only_wake(self) -> None:
        self.panel = self.build(driver=FakeWol(self.clock, 'wol'), meter=None)
        wol = check_power(self.panel).sources[0]
        self.assertEqual((wol.ok, wol.can_read, wol.can_turn_on), (True, False, True))
        self.assertEqual(wol.reason, 'cannot_read')


if __name__ == '__main__':
    unittest.main()
