"""Which events reach a person: once per episode, with an end, and never lost."""
from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from hostnap import holds
from hostnap.alerts import HEADLINES, LASTING, Alerts, heartbeat
from hostnap.engine import NextWake
from hostnap.model import Blocker, Kind, Phase, Power, Unavailable
from hostnap.sim.controller import SimClock
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, World
from hostnap.store import CAUSES, DAY_S, Severity, Store, StoreError
from tests.test_engine_support import Lab, config

MINUTE, HOUR = 60.0, 3600.0


class Mailbox:
    """A notifier that can be out of order."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, Mapping[str, Any]]] = []
        self.broken: Exception | None = None

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        if self.broken is not None:
            raise self.broken
        json.dumps(event)       # the notification command gets it as JSON
        self.sent.append((subject, text, event))

    @property
    def subjects(self) -> list[str]:
        return [subject for subject, _, _ in self.sent]


class AlertsTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.world = World()
        self.store = Store(Path(folder.name) / 'hostnap.sqlite3', SimClock(self.world))
        self.addCleanup(self.store.close)
        self.mailbox = Mailbox()
        self.alerts = Alerts(self.store, self.mailbox, 'titan')
        self.alerts.deliver()

    def event(self, cause: str, text: str = '', **detail: Any) -> list[str]:
        """Record it, deliver, and return the subjects of what was sent for it."""
        with self.store.tx() as tx:
            tx.event(cause, text or f'About {cause}.', detail)
        before = len(self.mailbox.sent)
        self.alerts.deliver()
        self.world.advance(1)
        return self.mailbox.subjects[before:]

    def test_every_alert_has_a_headline_and_every_name_exists(self) -> None:
        alerts = {cause for cause, severity in CAUSES.items() if severity is Severity.ALERT}
        self.assertEqual(alerts, set(HEADLINES))
        self.assertLessEqual({*LASTING, *(end for ends in LASTING.values() for end in ends)}, set(CAUSES))

    def test_the_ordinary_course_of_things_is_no_message(self) -> None:
        for cause, severity in CAUSES.items():
            if severity is not Severity.ALERT:
                self.assertEqual(self.event(cause), [], cause)

    def test_an_episode_is_told_once_and_its_end_once(self) -> None:
        self.assertEqual(self.event('drain-failed', 'nas did not stop.', key='drain:4101'),
                         ['titan: could not go to sleep'])
        self.assertEqual(self.event('drain-failed', 'nas did not stop.', key='drain:4101'), [])
        self.assertEqual(len(self.event('drain-failed', 'media did not stop.', key='drain:4001')), 1)
        self.assertEqual([one.key for one in self.alerts.open()], ['drain:4101', 'drain:4001'])
        self.assertEqual(self.event('asleep', 'titan is off.'), ['titan: over: could not go to sleep'] * 2)
        self.assertEqual(self.event('asleep'), [])
        self.assertEqual(self.alerts.open(), ())
        self.assertEqual(len(self.event('drain-failed', 'It is back.', key='drain:4101')), 1)

    def test_only_the_same_fault_ends_a_fault(self) -> None:
        self.event('fault-tolerated', 'The check is broken.', key='check:a')
        self.event('fault-tolerated', 'The meter is broken.', key='power-source:meter')
        self.assertEqual(self.event('fault-cleared', 'It works.', key='check:a'),
                         ['titan: over: something is broken'])
        self.assertEqual([one.key for one in self.alerts.open()], ['power-source:meter'])
        self.assertEqual(self.event('fault-cleared', 'Nobody was told.', key='check:b'), [])

    def test_a_guest_is_the_key_whoever_reports_it(self) -> None:
        self.assertEqual(len(self.event('guest-start-failed', guest=4001)), 1)
        self.assertEqual(self.event('guest-started', guest=4002), [])
        self.assertEqual(len(self.event('guest-started', guest=4001)), 1)

    def test_a_guest_that_does_not_stop_and_one_that_does_not_start_are_two_troubles(self) -> None:
        self.assertEqual(self.event('guest-stop-failed', guest=4002, key='guest-stop:4002'),
                         ["titan: a guest still runs after its claim"])
        self.assertEqual(len(self.event('guest-start-failed', guest=4002)), 1)
        self.assertEqual(len(self.event('guest-started', guest=4002)), 1)
        self.assertEqual([one.key for one in self.alerts.open()], ['guest-stop:4002'])
        self.assertEqual(self.event('asleep'), ['titan: over: a guest still runs after its claim'])

    def test_the_last_word_is_told_while_the_episode_is_open(self) -> None:
        for text, final, messages in (('It is tried again.', False, 1), ('It is tried again.', False, 0),
                                      ('It is up to you.', True, 1), ('It is up to you.', True, 0)):
            sent = self.event('guest-start-failed', text, guest=4001, final=final)
            self.assertEqual(len(sent), messages, text)
        self.assertEqual([one.text for one in self.alerts.open()], ['It is up to you.'])
        self.assertEqual(len(self.event('guest-started', guest=4001)), 1)

    def test_what_cannot_be_read_never_stops_the_alerts(self) -> None:
        self.event('wake-failed', 'It did not wake up.', key='wake')
        with self.store.read() as tx:
            saved = tx.get('alerts')
        episode = saved['open']['wake']
        for change, still_open in (({'colour': 'blue'}, 1), ({'open': {'wake': {**episode, 'x': 1}}}, 1),
                                   ({'open': {'wake': 7}}, 0), ({'open': 7, 'said': 7}, 0),
                                   ({'seq': 'x'}, 1), (None, 0), ([7], 0)):
            with self.subTest(change):
                with self.store.tx() as tx:
                    tx.put('alerts', {**saved, 'seq': tx.last_seq(), **change} if isinstance(change, dict)
                           else change)
                before = len(self.mailbox.sent)
                self.assertEqual(self.alerts.deliver(), 15)
                self.assertEqual((len(self.alerts.open()), self.mailbox.sent[before:]), (still_open, []))
                self.assertEqual(len(self.event('window-failed', f'No backup: {change}.')), 1)

    def test_an_event_with_damaged_details_is_told_and_does_not_hold_up_the_next_one(self) -> None:
        with self.store.tx() as tx:
            tx.event('window-failed', 'Damaged.')
            tx.execute("UPDATE events SET detail = '{bad' WHERE cause = 'window-failed'")
            tx.event('window-partial', 'Told.')
        self.alerts.deliver()
        self.assertEqual([text for _, text, _ in self.mailbox.sent], ['Damaged.', 'Told.'])

    def test_a_mistake_in_the_alerts_does_not_end_the_process(self) -> None:
        self.store.read = lambda: 1 / 0     # type: ignore[assignment,method-assign,return-value]
        self.assertGreaterEqual(self.alerts.deliver(), 15)

    def test_trouble_that_goes_on_is_called_to_mind_once_a_day(self) -> None:
        sent = 0
        for _ in range(3 * 24):
            sent += len(self.event('wake-failed', 'It did not wake up.', key='wake'))
            self.world.advance(HOUR)
        self.assertEqual(sent, 3)

    def test_a_fact_without_an_end_is_told_each_time_but_not_repeated_in_a_row(self) -> None:
        self.assertEqual(len(self.event('schedule-missed', 'Monday was missed.')), 1)
        self.assertEqual(self.event('schedule-missed', 'Monday was missed.'), [])
        self.assertEqual(len(self.event('schedule-missed', 'Tuesday was missed.')), 1)
        self.world.advance(2 * HOUR)
        self.assertEqual(len(self.event('schedule-missed', 'Monday was missed.')), 1)
        self.assertEqual(self.alerts.open(), ())

    def test_a_pause_without_an_end_is_reminded_of_daily(self) -> None:
        with self.store.tx() as tx:
            holds.pause(tx, 'me', 'new fans', None)
        for _ in range(int(3.5 * 24)):
            self.world.advance(HOUR)
            with self.store.tx() as tx:
                holds.tidy(tx)
            self.alerts.deliver()
        self.assertEqual(self.mailbox.subjects, ['titan: sleeping is still paused'] * 3)
        self.assertIn('new fans', self.mailbox.sent[-1][1])

    def test_nothing_is_lost_while_messages_cannot_be_sent(self) -> None:
        self.mailbox.broken = Unavailable('The webhook does not answer.')
        self.event('wake-failed', 'It did not wake up.', key='wake')
        delays = [self.alerts.deliver() for _ in range(4)]
        self.assertEqual(delays, sorted(delays))
        self.assertGreaterEqual(delays[-1], 10 * MINUTE)
        self.event('window-failed', 'No backup.')
        with self.store.read() as tx:
            self.assertEqual(len(tx.latest_events(100, 'notify-failed')), 1)
        self.mailbox.broken = None
        self.assertLess(self.alerts.deliver(), MINUTE)
        self.assertEqual(self.mailbox.subjects, ['titan: did not wake up', 'titan: no backup was made'])

    def test_a_mistake_in_a_notifier_is_survived_and_its_text_kept_out(self) -> None:
        self.mailbox.broken = ValueError('https://hooks.example.net/secret')
        self.event('wake-failed')
        with self.store.read() as tx:
            text = tx.latest_events(1, 'notify-failed')[0].text
        self.assertIn('ValueError', text)
        self.assertNotIn('secret', text)

    def test_a_restart_repeats_at_most_the_message_that_was_being_sent(self) -> None:
        self.event('wake-failed', key='wake')
        save = self.store.tx

        class Dies(BaseException):
            pass

        def die() -> None:
            raise Dies
        with save() as tx:
            tx.event('window-failed', 'No backup.')
        self.store.tx = die     # type: ignore[assignment,method-assign]
        with self.assertRaises(Dies):
            self.alerts.deliver()
        self.store.tx = save    # type: ignore[method-assign]
        again = Alerts(self.store, self.mailbox, 'titan')
        again.deliver()
        self.assertEqual(self.mailbox.subjects.count('titan: no backup was made'), 2)
        self.assertEqual(self.mailbox.subjects.count('titan: did not wake up'), 1)
        self.assertEqual([one.key for one in again.open()], ['wake'])

    def test_a_long_backlog_is_worked_off_in_one_go(self) -> None:
        with self.store.tx() as tx:
            for _ in range(450):
                tx.event('demand', 'Somebody asks.')
            tx.event('window-failed', 'No backup.')
        self.alerts.deliver()
        self.assertEqual(self.mailbox.subjects, ['titan: no backup was made'])

    def test_a_file_that_starts_afresh_with_lower_numbers_is_read_from_its_beginning(self) -> None:
        self.event('window-failed', 'No backup.')
        with self.store.tx() as tx:
            tx.execute('DELETE FROM events')
            tx.execute("UPDATE sqlite_sequence SET seq = 5 WHERE name = 'events'")
        self.assertEqual(len(self.event('store-replaced')), 1)

    def test_a_test_message_arrives_or_says_why_not(self) -> None:
        self.alerts.send_test('me')
        subject, text, event = self.mailbox.sent[0]
        self.assertEqual((subject, event['kind'], 'me' in text), ('titan: test message', 'test', True))
        self.mailbox.broken = Unavailable('The webhook does not answer.')
        with self.assertRaisesRegex(Unavailable, 'does not answer'):
            self.alerts.send_test('me')


class WithTheEngine(unittest.TestCase):
    def test_a_guest_that_does_not_start_is_told_to_the_end(self) -> None:
        for by_hand in (True, False):
            with self.subTest(by_hand=by_hand):
                lab = Lab()
                self.addCleanup(lab.close)
                lab.until(Phase.ASLEEP)
                mailbox = Mailbox()
                alerts = Alerts(lab.store, mailbox, 'titan')
                nas = lab.world.guests[4101]
                nas.onboot = False
                lab.world.faults.add('pve POST */lxc/4101/status/start', 'status', times=None)
                lab.demand()
                lab.until(Phase.AWAKE, 20 * MINUTE)
                lab.tx(lambda tx: holds.pause(tx, 'me'))
                lab.run(30 * MINUTE)
                alerts.deliver()
                self.assertEqual(mailbox.subjects, ['titan: came back without a guest'] * 2)
                self.assertIn('leaves it to you', alerts.open()[0].text)
                if by_hand:
                    lab.world.start_guest(nas, PERSON)
                else:
                    del lab.world.guests[4101]
                lab.run(5 * MINUTE)
                alerts.deliver()
                self.assertEqual((alerts.open(), len(mailbox.sent)), ((), 3))
                self.assertIn('runs again' if by_hand else 'no longer a guest', mailbox.sent[-1][1])

    def test_a_guest_that_ignores_its_shutdown_is_one_message_a_day_and_an_end(self) -> None:
        lab = Lab(config(check='5m', sleep='sample_max_age = "10m"'))
        self.addCleanup(lab.close)
        lab.world.guests[4101].ignores_shutdown = True
        mailbox = Mailbox()

        def deliver() -> None:
            Alerts(lab.store, mailbox, 'titan').deliver()
        lab.part.on_blockers = deliver
        lab.run(20 * HOUR)
        self.assertGreater(len(lab.events('drain-failed')), 4)
        self.assertEqual(mailbox.subjects.count('titan: could not go to sleep'), 1)
        lab.world.guests[4101].ignores_shutdown = False
        lab.until(Phase.ASLEEP, 6 * HOUR)
        lab.run(2 * MINUTE)
        self.assertEqual(mailbox.subjects[-1], 'titan: over: could not go to sleep')
        self.assertEqual(Alerts(lab.store, mailbox, 'titan').open(), ())

    def test_a_fault_is_two_messages(self) -> None:
        lab = Lab()
        self.addCleanup(lab.close)
        mailbox = Mailbox()
        lab.part.found = [Blocker(Kind.FAULT, 'odd', 'Something is odd.'),
                          Blocker(Kind.JOB, 'job', 'A job runs.')]
        lab.run(2 * HOUR)
        lab.part.found = lab.part.found[1:]
        lab.run(15 * MINUTE)
        alerts = Alerts(lab.store, mailbox, 'titan')
        alerts.deliver()
        self.assertEqual(mailbox.subjects, ['titan: something is broken', 'titan: over: something is broken'])
        lab.run(3 * HOUR)
        alerts.deliver()
        self.assertEqual(mailbox.subjects[2:], ['titan: is on without being used'])

    def test_a_monitor_can_tell_a_planned_silence_from_a_dead_hostnap(self) -> None:
        lab = Lab()
        self.addCleanup(lab.close)
        lab.until(Phase.ASLEEP)
        lab.run(MINUTE)
        seen = replace(lab.engine.snapshot, next_wake=NextWake(lab.world.now + DAY_S, 'schedule:x'))
        text = heartbeat(seen, 2)
        values = dict(line.split() for line in text.splitlines() if not line.startswith('#'))
        self.assertLess(lab.world.now - float(values['hostnap_last_tick_timestamp_seconds']), 2 * MINUTE)
        self.assertEqual((values['hostnap_asleep_on_purpose'], values['hostnap_open_alerts']), ('1', '2'))
        self.assertAlmostEqual(float(values['hostnap_next_wake_timestamp_seconds']), lab.world.now + DAY_S)
        for unplanned in (replace(seen, cause='external'), replace(seen, phase=Phase.AWAKE),
                          replace(seen, last_failure='titan did not switch on.')):
            self.assertIn('hostnap_asleep_on_purpose 0', heartbeat(unplanned))
        for looked_at, told in ((1000.0, '1000.0'), (None, '0')):    # it ticks, and every tick fails
            self.assertIn(f'hostnap_last_tick_timestamp_seconds {told}\n',
                          heartbeat(replace(seen, looked_at=looked_at)))

    def test_planned_sleep_needs_a_successful_off_check_after_the_shutdown(self) -> None:
        lab = Lab()
        self.addCleanup(lab.close)
        lab.until(Phase.ASLEEP)
        lab.run(MINUTE)
        seen = lab.engine.snapshot
        self.assertIn('hostnap_asleep_on_purpose 1\n', heartbeat(seen))
        for changes in (
                {'power': Power.ON}, {'power': Power.UNKNOWN}, {'last_asleep': None},
                {'last_asleep': seen.since - 1}, {'looked_at': None}, {'looked_at': seen.since - 1},
                {'at': seen.since - 1, 'looked_at': seen.since - 1}):
            with self.subTest(changes=changes):
                self.assertIn('hostnap_asleep_on_purpose 0\n', heartbeat(replace(seen, **changes)))

    def test_only_the_finished_sleep_is_called_planned(self) -> None:
        """Not its beginning, not one that was cancelled, and not the wake after it."""
        lab = Lab(config(wake='linger = "1m"'))
        self.addCleanup(lab.close)
        told: dict[Phase, set[bool]] = {}

        def note() -> bool:
            planned = 'hostnap_asleep_on_purpose 1\n' in heartbeat(lab.engine.snapshot)
            told.setdefault(lab.phase, set()).add(planned)
            return False

        for _ in range(2):      # the second time over a sleep that has already been completed once
            lab.run(20 * MINUTE, lambda: note() or lab.phase is Phase.DRAINING)
            lab.run(10, note)
            lab.demand()        # cancels it
            lab.run(5 * MINUTE, lambda: note() or lab.phase is Phase.AWAKE)
            lab.run(HOUR, lambda: note() or lab.phase is Phase.ASLEEP)
            lab.run(5 * MINUTE, note)
            lab.demand()
            lab.run(20 * MINUTE, lambda: note() or lab.phase is Phase.AWAKE)
        self.assertEqual((len(lab.events('asleep')), len(lab.events('drain-cancelled'))), (2, 2))
        others = {Phase.AWAKE, Phase.DRAINING, Phase.RESTORING, Phase.POWERING_OFF, Phase.WAKING}
        self.assertEqual(told, {Phase.ASLEEP: {True}, **{phase: {False} for phase in others}})

    def test_a_sleep_is_not_called_planned_while_the_power_or_the_records_cannot_be_read(self) -> None:
        lab = Lab()
        self.addCleanup(lab.close)
        lab.until(Phase.ASLEEP)
        lab.run(MINUTE)
        self.assertIn('hostnap_asleep_on_purpose 1\n', heartbeat(lab.engine.snapshot))
        with mock.patch.object(lab.store, 'read', side_effect=StoreError('The database is damaged.')):
            lab.engine.tick()
        self.assertIs(lab.phase, Phase.ASLEEP)
        self.assertIn('hostnap_asleep_on_purpose 0\n', heartbeat(lab.engine.snapshot))
        lab.run(MINUTE)
        self.assertIn('hostnap_asleep_on_purpose 1\n', heartbeat(lab.engine.snapshot))
        lab.world.bmc.reachable = False
        lab.run(10 * MINUTE, lambda: lab.engine.snapshot.power is Power.UNKNOWN)
        self.assertEqual((lab.phase, lab.engine.snapshot.power), (Phase.ASLEEP, Power.UNKNOWN))
        self.assertIn('hostnap_asleep_on_purpose 0\n', heartbeat(lab.engine.snapshot))

    def test_an_unexpected_off_alert_leaves_an_existing_guest_failure_open(self) -> None:
        lab = Lab(config(idle='30m'))
        self.addCleanup(lab.close)
        lab.until(Phase.AWAKE)
        self.assertTrue(lab.run(5 * MINUTE, lambda: lab.world.host_ready))
        lab.world.guests[4001].onboot = False
        lab.until(Phase.ASLEEP, HOUR)
        lab.world.faults.add('pve POST */qemu/4001/status/start', 'status', times=None)
        lab.demand()
        lab.until(Phase.AWAKE, HOUR)
        mailbox = Mailbox()
        alerts = Alerts(lab.store, mailbox, 'titan')
        alerts.deliver()
        self.assertIn('guest:4001', [one.key for one in alerts.open()])
        sleeps = len(lab.events('asleep'))
        lab.world.request_shutdown(Actor.OUTSIDER, 'button')
        lab.until(Phase.ASLEEP, 5 * MINUTE)
        alerts.deliver()
        self.assertIn('titan: switched off unexpectedly', mailbox.subjects)
        self.assertIn('guest:4001', [one.key for one in alerts.open()])
        self.assertEqual(len(lab.events('asleep')), sleeps)
        self.assertIn('hostnap_asleep_on_purpose 0\n', heartbeat(lab.engine.snapshot))


if __name__ == '__main__':
    unittest.main()
