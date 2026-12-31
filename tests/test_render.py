"""The texts for people: that the important thing comes first, is true, and fits on the screen."""
from __future__ import annotations

import re
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from hostnap import render
from hostnap.claims import ClaimStatus
from hostnap.client import (
    AlertLine,
    BackupRun,
    BackupStatus,
    BackupWindow,
    DayLine,
    DrillStatus,
    FrontLine,
    GuestStatus,
    IdleGuest,
    IdleStatus,
    LastGood,
    PowerStatus,
    ReasonLine,
    SleepStatus,
    Status,
    TrafficLine,
    UsageReport,
    WakeTime,
)
from hostnap.config import Shown
from hostnap.model import Claim, Demand, Kind, Lease, Mode, Phase, Power, Role
from hostnap.render import Look, span
from hostnap.store import Severity

NOW = datetime(2026, 3, 4, 21, 30, tzinfo=UTC).timestamp()      # a Wednesday
PLAIN = Look(zone=UTC)
ESCAPE = '\x1b'


def state(**changes: Any) -> Status:
    usual = Status(
        api=1, version='1.2.3', now=NOW, at=NOW - 5, looked_at=NOW - 5, ticking=True, host='titan',
        headline='', mode=Mode.ARMED, phase=Phase.AWAKE, step='titan is on.', cause='cli:ada',
        since=NOW - 3600, deadline=None, busy=False, ready=True,
        power=PowerStatus(Power.ON, 'titan is on.', 'api', 212.4, ('ipmi',), ()),
        idle=IdleStatus(None, 1800, None), reasons=(), next_wake=None, guests=(), idle_guests=(),
        demands=(), leases=(),
        claims=(), backup=BackupStatus((), None, ()), fronts=(), alerts=(), virtual_sleep=None,
        last_failure='', last_asleep=None, last_awake=None, sleeps_today=2, sleep_request=None, drill=None,
        problem='')
    return replace(usual, **changes)


def reason(kind: Kind, text: str, **changes: Any) -> ReasonLine:
    return replace(ReasonLine(kind, 'traffic:4001', text, NOW - 720, None, True, False, {}), **changes)


def asleep(**changes: Any) -> Status:
    return state(phase=Phase.ASLEEP, since=NOW - 3 * 3600, ready=False, **changes)


def made(job: str) -> BackupRun:
    return BackupRun('a', job, 'command', None, 'nas', 'ok', NOW, NOW, '', None, 'ok', 'verified', '', '')


def drill(outcome: str, note: str = '', counts: bool | None = None) -> DrillStatus:
    return DrillStatus(outcome, NOW - 60, 'ada', 1, 2, note, None, None,
                       outcome == 'passed' if counts is None else counts)


NIGHTLY = WakeTime(NOW + 5 * 3600, 'backup:nightly')


class NoEvents(unittest.TestCase):
    """Nothing of one kind is not nothing at all."""

    def test_it_says_what_there_is_none_of(self) -> None:
        self.assertEqual(render.events((), PLAIN, 'window-failed'),
                         'There is no event of the kind "window-failed".')
        self.assertEqual(render.events((), PLAIN), 'There are no events here.')

    def test_a_kind_that_does_not_exist_is_a_typing_error(self) -> None:
        self.assertEqual(render.events((), PLAIN, 'window-faild'),
                         'hostnap knows no events of the kind "window-faild". Did you mean "window-failed"?')
        self.assertEqual(render.events((), PLAIN, f'{ESCAPE}[2J'),
                         'hostnap knows no events of the kind "\N{REPLACEMENT CHARACTER}[2J".')


class FirstSentence(unittest.TestCase):
    def test_it_says_why_the_host_is_on(self) -> None:
        for kind, words in ((Kind.IN_USE, 'in use'), (Kind.UNSAFE, 'not be safe'), (Kind.JOB, 'work to do'),
                            (Kind.FAULT, 'broken')):
            with self.subTest(kind=kind):
                text = render.lead(state(reasons=(reason(kind, 'x'),)), UTC)
                self.assertTrue(text.startswith('titan is on because '), text)
                self.assertIn(words, text)

    def test_waiting_for_the_next_wake_is_not_called_work(self) -> None:
        soon = reason(Kind.JOB, 'backup:nightly needs titan in 9 minutes.', key='wake-soon')
        self.assertEqual(render.lead(state(reasons=(soon,)), UTC),
                         'titan is on because it is needed again soon.')
        self.assertIn('The backup window "nightly" needs titan in 9 minutes.',
                      render.why(state(reasons=(soon,)), PLAIN))

    def test_a_fault_that_is_passed_over_is_no_reason(self) -> None:
        passed = reason(Kind.FAULT, 'The plug is silent.', counts=False)
        text = render.lead(state(reasons=(passed,), idle=IdleStatus(600, 1800, NOW + 1200)), UTC)
        self.assertEqual(text, 'titan is on, but it is not used. It goes to sleep at 21:50, in 20 minutes, '
                               'if that stays so.')

    def test_a_measurement_that_has_only_begun_is_not_called_use(self) -> None:
        text = render.lead(state(reasons=(reason(Kind.IN_USE, 'x', settling=True),)), UTC)
        self.assertIn('still finding out', text)

    def test_while_observing_it_never_says_that_the_host_will_sleep(self) -> None:
        idle = IdleStatus(600, 1800, NOW + 1200)
        self.assertIn('It would go to sleep', render.lead(state(mode=Mode.OBSERVE, idle=idle), UTC))
        virtual = render.lead(state(mode=Mode.OBSERVE, virtual_sleep=NOW - 600), UTC)
        self.assertIn('If hostnap were armed, titan would have been asleep since 21:20', virtual)

    def test_it_says_since_when_the_host_sleeps_and_when_it_wakes(self) -> None:
        self.assertEqual(
            render.lead(asleep(next_wake=WakeTime(NOW + 5 * 3600, 'backup:nightly')), UTC),
            'titan has been asleep since 18:30 (3 hours). It wakes at 02:30 tomorrow for the backup window '
            '"nightly".')
        self.assertIn('No wake is planned', render.lead(asleep(), UTC))

    def test_a_failed_wake_is_not_called_sleep(self) -> None:
        text = render.lead(asleep(last_failure='titan did not switch on'), UTC)
        self.assertIn('the last attempt to wake it failed. titan did not switch on.', text)

    def test_external_and_found_off_are_not_called_sleep(self) -> None:
        power = PowerStatus(Power.OFF, 'IPMI says the host is off.', 'ipmi', 0.0, ('ipmi',), ())
        external = asleep(cause='external', power=power)
        found = asleep(cause='found', power=power)
        self.assertEqual(render.lead(external, UTC),
                         'titan switched off unexpectedly. IPMI says the host is off.')
        self.assertEqual(render.lead(found, UTC),
                         'hostnap found titan switched off. IPMI says the host is off.')
        coloured = Look(colour=True, zone=UTC)
        self.assertTrue(render.status(external, coloured).startswith('\x1b[31m'))
        self.assertTrue(render.status(found, coloured).startswith('\x1b[1m'))

    def test_a_sleep_that_somebody_has_just_ended_is_not_said_to_last(self) -> None:
        one = asleep(next_wake=NIGHTLY, demands=(Demand('d-1', 'cli:ada', 'a film', NOW, NOW + 60),))
        for text in (render.status(one, PLAIN), render.why(one, PLAIN)):
            self.assertTrue(text.startswith('titan is asleep, and is about to be woken.\n'
                                            'ada asked for it: a film.'), text)

    def test_a_wake_that_has_failed_so_far_is_not_called_waking_up(self) -> None:
        one = state(phase=Phase.WAKING, last_failure='It hung.', step='hostnap tries again soon.')
        self.assertEqual(render.lead(one, UTC), 'titan has not woken up yet. hostnap tries again soon.')

    def test_the_next_step_is_not_to_wait_for_what_has_happened(self) -> None:
        for since, words in ((None, 'Once the host has been unused for 30 minutes, run "hostnap arm"'),
                             (NOW - 60, 'titan would be asleep now. Run "hostnap arm"')):
            one = state(mode=Mode.OBSERVE, drill=drill('passed'), virtual_sleep=since)
            self.assertIn(words, render.status(one, PLAIN))

    def test_an_old_look_is_said_before_all_else(self) -> None:
        self.assertIn('has not looked at titan for 10 minutes',
                      render.lead(state(ticking=False, looked_at=NOW - 600), UTC))

    def test_a_look_that_failed_is_said_before_all_else(self) -> None:
        for ticking in (True, False):
            one = state(failing=True, ticking=ticking, problem='The last look at titan failed: ValueError.',
                        idle=IdleStatus(600, 1800, NOW + 1200), step='titan is on.')
            for text in (render.status(one, PLAIN), render.why(one, PLAIN)):
                self.assertIn('may be out of date.\nThe last look at titan failed: ValueError.\n'
                              'The last thing known: titan is on.', text)
                self.assertNotIn('goes to sleep at', text)
        self.assertIn('cannot check titan at the moment', render.lead(state(failing=True), UTC))

    def test_a_drill_is_named_in_every_phase_and_the_next_wake_is_not_its_end(self) -> None:
        for phase, outcome, words in (
                (Phase.AWAKE, 'waiting', 'titan is on, and a drill begins as soon as it is free. The drill '
                                         'switches titan off and then wakes it again.'),
                (Phase.DRAINING, 'running', 'titan is going down for a drill, which wakes it again. '),
                (Phase.POWERING_OFF, 'running', 'titan is switching off for a drill, which wakes it again. '),
                (Phase.ASLEEP, 'running', 'titan is off for a drill, which wakes it again in a moment.'),
                (Phase.WAKING, 'running', 'The drill wakes titan again. ')):
            with self.subTest(phase=phase):
                one = state(phase=phase, mode=Mode.OBSERVE, since=NOW - 40, next_wake=NIGHTLY,
                            drill=drill(outcome))
                self.assertTrue(render.lead(one, UTC).startswith(words), render.lead(one, UTC))
                for text in (render.status(one, PLAIN), render.why(one, PLAIN)):
                    self.assertTrue(text.startswith('DRILL: switches the host off and wakes it again.'))
                    self.assertNotIn('OBSERVE', text)
                    self.assertNotIn('It wakes at', text)

    def test_a_drill_is_named_also_after_a_request_has_failed(self) -> None:
        for phase in (Phase.DRAINING, Phase.POWERING_OFF, Phase.WAKING):
            with self.subTest(phase=phase):
                one = state(phase=phase, drill=drill('running'), last_failure='atlas refused it.')
                self.assertIn('drill', render.lead(one, UTC))

    def test_a_drill_of_one_round_has_no_number_and_a_waiting_one_is_not_under_way(self) -> None:
        once = replace(drill('running'), rounds=1)
        self.assertIn('under way.', render.status(state(drill=once), PLAIN))
        self.assertIn('waiting, round 1 of 2.', render.status(state(drill=drill('waiting')), PLAIN))

    def test_what_a_drill_has_not_done_is_not_said_of_it(self) -> None:
        failed = asleep(last_failure='titan did not switch on.', drill=drill('running'))
        self.assertIn('the last attempt to wake it failed', render.lead(failed, UTC))
        by_somebody_else = asleep(next_wake=NIGHTLY, drill=drill('waiting'))
        self.assertIn('It wakes at 02:30 tomorrow', render.lead(by_somebody_else, UTC))
        for outcome in ('passed', 'failed'):
            one = asleep(mode=Mode.OBSERVE, next_wake=NIGHTLY, drill=drill(outcome))
            self.assertIn('It wakes at 02:30 tomorrow', render.lead(one, UTC))
            self.assertIn('OBSERVE', render.why(one, PLAIN))

    def test_every_phase_has_a_sentence_with_the_name_of_the_host(self) -> None:
        for phase in Phase:
            with self.subTest(phase=phase):
                self.assertIn('titan', render.lead(state(phase=phase), UTC))


class Screens(unittest.TestCase):
    def both(self, one: Status, look: Look = PLAIN) -> list[str]:
        return [render.status(one, look), render.why(one, look)]

    def test_observing_is_the_first_thing_said(self) -> None:
        for text in self.both(state(mode=Mode.OBSERVE)):
            self.assertEqual(text.splitlines()[0], 'OBSERVE: will not switch anything off.')
        for text in self.both(state()):
            self.assertNotIn('OBSERVE', text)

    def test_each_reason_has_its_age_and_the_end_of_its_counting(self) -> None:
        reasons = (reason(Kind.IN_USE, 'media is in use.'),
                   reason(Kind.FAULT, 'The plug is silent', until=NOW + 2880, key='power-source:plug'),
                   reason(Kind.FAULT, 'The check fails.', counts=False, key='check-failed:queue'))
        text = render.why(state(reasons=reasons), PLAIN)
        self.assertIn('in use    media is in use.\n            For 12 minutes.', text)
        self.assertIn('The plug is silent.\n            For 12 minutes. '
                      'It counts until 22:18, in 48 minutes, and is reported then.', text)
        self.assertIn('It no longer keeps the host on.', text)
        self.assertNotIn('The check fails', render.status(state(reasons=reasons), PLAIN))

    def test_why_tells_how_to_end_a_pause(self) -> None:
        pause = reason(Kind.IN_USE, 'ada paused sleeping: disks', key='pause', until=NOW + 3600)
        self.assertIn('until 22:30, in 1 hour. End it with "hostnap resume".',
                      render.why(state(reasons=(pause,)), PLAIN))

    def test_what_is_known_comes_before_what_is_being_measured(self) -> None:
        reasons = (reason(Kind.IN_USE, 'Measuring.', settling=True),
                   reason(Kind.IN_USE, 'A console is open.'))
        for text in self.both(state(reasons=reasons)):
            self.assertLess(text.index('A console is open'), text.index('Measuring'))

    def test_the_countdown(self) -> None:
        counting = state(idle=IdleStatus(720, 1800, NOW + 1080))
        for text in self.both(counting):
            self.assertIn('12 minutes of 30 minutes', text)
        for text in self.both(state(idle=IdleStatus(1790, 1800, NOW + 10))):
            self.assertIn('29 minutes of 30 minutes', text, 'not "30 of 30" while it still counts')
        for text in self.both(state()):
            self.assertIn('not yet; 30 minutes are needed', text)

    def test_a_drill_and_sleep_now_do_not_wait_for_the_time_without_use(self) -> None:
        broken = (reason(Kind.FAULT, 'The plug is silent.'),)
        self.assertIn('the whole time without use has to pass', render.why(state(reasons=broken), PLAIN))
        asked = SleepStatus('waiting', NOW, 'ada', 'The plug is silent.')
        for change in ({'drill': drill('waiting')}, {'sleep_request': asked}):
            text = render.why(state(reasons=broken, **change), PLAIN)
            self.assertIn('The plug is silent.', text)
            self.assertNotIn('without use', text)

    def test_trouble_of_hostnap_itself_is_shown(self) -> None:
        for text in self.both(state(problem='The disk is full.')):
            self.assertIn('The disk is full.', text)

    def test_the_power_is_called_what_it_is(self) -> None:
        for power, words in ((Power.ON, 'on'), (Power.OFF, 'off'), (Power.UNKNOWN, 'not known')):
            one = state(power=PowerStatus(power, '', '', None, (), ()))
            self.assertRegex(render.status(one, PLAIN), rf'(?m)^Power +{words}$')

    def test_each_idle_guest_gets_a_line(self) -> None:
        quiet = IdleGuest(4002, 'desktop', 900.0, 720.0, 900.0, 'idle', '')
        asked = IdleGuest(4002, 'desktop', 900.0, 720.0, 900.0, 'asked', '')
        busy = IdleGuest(4002, 'desktop', 900.0, 720.0, 900.0, 'busy', 'a backup job may be at work in it.')
        text = render.status(state(idle_guests=(quiet,)), PLAIN)
        self.assertIn('desktop (4002) has not been used for 12 minutes; hostnap asks it to shut down '
                      'after 15 minutes.', text)
        self.assertIn('desktop (4002) was asked to shut down.',
                      render.status(state(idle_guests=(asked,)), PLAIN))
        self.assertIn('desktop (4002) keeps running: a backup job may be at work in it.',
                      render.status(state(idle_guests=(busy,)), PLAIN))
        self.assertNotIn('was asked to shut down', render.status(state(), PLAIN))

    def test_who_only_waits_for_a_card_does_not_have_it(self) -> None:
        claim = Claim('c-1', ('card0',), 'cleo', 'render', 0, NOW, NOW + 3600)
        for now, words in (('queued', 'cleo waits. bob has it.'), ('preparing', 'cleo is next. bob has it.')):
            one = ClaimStatus(replace(claim, state=now), 'bob has it.', 3600.0, None)
            text = render.status(state(claims=(one,)), PLAIN)
            self.assertIn(f'card0: {words}', text)
            self.assertNotIn('cleo has it', text)

    def test_a_full_status_fits_on_one_screen(self) -> None:
        claim = Claim('c-1', ('card0',), 'cleo', 'render', 0, NOW, NOW + 3600, None, 'granted')
        run = made('dump')
        full = state(
            mode=Mode.OBSERVE, reasons=tuple(reason(Kind.IN_USE, f'Reason {number}.') for number in range(9)),
            guests=(GuestStatus(4001, 'media', Role.SERVICE, 'running'),
                    GuestStatus(4002, '', Role.ON_DEMAND, 'stopped')),
            claims=(ClaimStatus(claim, '', 3600.0, NOW),), next_wake=WakeTime(NOW + 3600, 'schedule:evening'),
            backup=BackupStatus((BackupWindow('w', 'nightly', '2026-03-04', NOW, NOW, NOW, 'working', '',
                                              (run, replace(run, state='running'))),), NOW + 7200,
                                (LastGood('nightly', 'dump', None),)),
            fronts=(FrontLine('desktop', 'tcp', ('192.0.2.5:3389',), False, 'the port is taken', None, '',
                              0, 0, {}, ''),),
            alerts=(AlertLine('k', 'awake-long', 'titan is on for long.', NOW - 60, NOW),),
            last_asleep=NOW - 9000)
        text = render.status(full, Look(80, zone=UTC))
        self.assertLessEqual(len(text.splitlines()), 40)
        self.assertLessEqual(max(map(len, text.splitlines())), 80)
        for part in ('And 4 more reasons: "hostnap why" shows all.', 'running: media; stopped: guest 4002',
                     'card0: cleo has it until 22:30', '"nightly" is open, 1 of 2 made', 'the port is taken',
                     'titan is on for long.', 'run "hostnap drill"', 'the schedule "evening"'):
            self.assertIn(part, ' '.join(text.split()))

    def test_the_next_step_while_observing(self) -> None:
        for outcome, counts, words in (
                ('passed', True, 'run "hostnap arm"'),
                ('passed', False, 'the power settings have changed since the last drill, so run'),
                ('failed', False, 'It hung. Repair that, then run "hostnap drill" again'),
                ('failed', True, 'It hung. Repair that, then run "hostnap arm", because')):
            with self.subTest(outcome, counts=counts):
                text = render.status(state(mode=Mode.OBSERVE, drill=drill(outcome, 'It hung', counts)), PLAIN)
                self.assertIn(words, text)
        running = render.status(state(mode=Mode.OBSERVE, drill=drill('running')), PLAIN)
        self.assertIn('under way, round 1 of 2', running)
        self.assertNotIn('Next step', running)

    def test_a_sleeping_host_is_not_given_reasons_to_be_on(self) -> None:
        one = asleep(reasons=(reason(Kind.UNSAFE, 'Nobody answers.'),),
                     demands=(Demand('d', 'claim:c-secret', 'render', NOW, NOW),),
                     leases=(Lease('l-secret', 'ada', 'copying', NOW, NOW + 60),))
        text, why = self.both(one)
        self.assertNotIn('Nobody answers', text + why)
        self.assertIn('A claim on a graphics card asked for it: render.', why)
        self.assertIn('ada: copying, until 21:31', text)
        self.assertNotIn('secret', text + why)

    def test_silence_that_counts_as_off_is_called_that(self) -> None:
        power = PowerStatus(Power.OFF, '', 'presumed_off', None, (), ())
        for text in self.both(asleep(power=power)):
            self.assertIn('It counts as off, because it has been silent', text)

    def test_colours_only_repeat_what_the_words_say(self) -> None:
        one = state(mode=Mode.OBSERVE, reasons=(reason(Kind.FAULT, 'The plug is silent.'),),
                    problem='Disk full.')
        for plain, coloured in zip(self.both(one), self.both(one, Look(colour=True, zone=UTC)), strict=True):
            self.assertNotIn(ESCAPE, plain)
            self.assertIn(ESCAPE, coloured)
            self.assertEqual(re.sub(r'\x1b\[\d*m', '', coloured), plain)

    def test_any_width_is_kept(self) -> None:
        one = state(reasons=(reason(Kind.IN_USE, 'somebody moves many files to the guest ' * 5),))
        for width in (30, 50, 80):
            for text in self.both(one, Look(width, zone=UTC)):
                self.assertLessEqual(max(map(len, text.splitlines())), width)

    def test_a_name_cannot_give_orders_to_the_terminal(self) -> None:
        name = 'media\x1b[2J\x1b]0;x\x07\u202e\nPower on'
        text = render.status(state(guests=(GuestStatus(4001, name, None, 'running'),),
                                   reasons=(reason(Kind.IN_USE, name),)), Look(colour=True, zone=UTC))
        self.assertNotIn('\x1b[2J', text)
        self.assertFalse(any(one in text for one in '\x07\u202e'))
        self.assertNotIn('\nPower on', text)


class Words(unittest.TestCase):
    def test_durations(self) -> None:
        for seconds, words in ((-5, '0 seconds'), (1, '1 second'), (89, '89 seconds'), (90, '2 minutes'),
                               (3600, '1 hour'), (3660, '1 hour 1 minute'), (3599, '1 hour'),
                               (86400, '1 day'), (100_000, '1 day 4 hours')):
            self.assertEqual(span(seconds), words)

    def test_who_asked_is_said_in_words(self) -> None:
        for text, words in (
                ('cli:ann asked for the host: a film', 'ann asked for the host: a film'),
                ('claim:c-1f2e wakes titan: render', 'A claim on a graphics card wakes titan: render'),
                ('backup:nightly no longer needs the host.',
                 'The backup window "nightly" no longer needs the host.'),
                ('front:media waited for the host in vain.',
                 'A client of the wake front "media" waited for the host in vain.'),
                ('backup:nightly wakes titan: the backup window "nightly"',
                 'The backup window "nightly" wakes titan'),
                ('drill wakes titan: again', 'The drill wakes titan: again'),
                ('media is in use', 'media is in use'), ('front:door is a name', 'front:door is a name')):
            self.assertEqual(render.said(text), words)

    def test_flow_keeps_the_columns(self) -> None:
        text = render.flow('  pass  one two three four five six seven\nend', Look(42))
        self.assertEqual(text, '  pass  one two three four five six seven\nend')
        self.assertEqual(render.flow('  pass  one two three four five six seven', Look(40)),
                         '  pass  one two three four five six\n        seven')


class Lists(unittest.TestCase):
    def test_leases_and_the_pause(self) -> None:
        self.assertIn('no lease', render.leases((), NOW, PLAIN))
        text = render.leases((Lease('l-1', 'ada', 'copying', NOW, NOW + 3600),
                              Lease('p-1', 'root', 'disks', NOW, None, 'pause')), NOW, PLAIN)
        self.assertEqual(text.splitlines(), ['ID       OWNER  UNTIL          REASON',
                                             'l-1      ada    22:30          copying',
                                             '(pause)  root   it is resumed  disks'])

    def test_claims(self) -> None:
        waiting = Claim('c-1', ('card0', 'card1'), 'cleo', 'render', 0, NOW, NOW + 60)
        text = render.claims((ClaimStatus(waiting, 'bob has card0.', 60.0, None),), NOW, PLAIN)
        self.assertIn('c-1  card0, card1  cleo   queued  21:31  render. bob has card0.', text)

    def test_only_backups_that_went_wrong_are_listed_in_the_history(self) -> None:
        good, bad = made('dump'), replace(made('copy'), state='failed', note='The disk is full.')
        window = BackupWindow('w', 'nightly', '2026-03-04', NOW, NOW, NOW, 'closed', 'partial', (good, bad))
        text = render.backup_history((window,), NOW, PLAIN)
        self.assertIn('some backups missing, 1 of 2', text)
        self.assertIn('copy: failed. The disk is full.', text)
        self.assertNotIn('dump', text)

    def test_the_result_of_a_window_is_said_as_it_is(self) -> None:
        bad = replace(made('copy'), state='failed')
        for result, runs, words in (('ok', (made('dump'),), 'all backups made, 1 of 1'),
                                    ('failed', (bad,), 'no backup made, 0 of 1'),
                                    ('abandoned', (bad,), 'given up, 0 of 1'),
                                    ('missed', (bad,), 'did not open, 0 of 1'), ('', (bad,), 'open, 0 of 1')):
            window = BackupWindow('w', 'nightly', '2026-03-04', NOW, NOW, NOW, 'closed', result, runs)
            self.assertIn(f'nightly: {words}.', render.backup_history((window,), NOW, PLAIN))

    def test_a_backup_that_only_its_exit_code_vouches_for_says_so(self) -> None:
        unproven = replace(made('dump'), proof='exit-code-only')
        self.assertIn('only its exit code says so', render.backup_run(unproven))
        self.assertNotIn('exit code', render.backup_run(made('dump')))

    def test_settings_show_where_they_come_from(self) -> None:
        text = render.settings((Shown('host.name', 'titan', '', 'file', ''),
                                Shown('host.sleep.idle', '30m', 'duration', 'default', ''),
                                Shown('host.sleep.stop', '3m', 'duration', 'host.sleep.all', '')), PLAIN)
        self.assertEqual(text, 'host\n  name  titan\n\nhost.sleep\n  idle  30m  (default)\n'
                               '  stop  3m  (from host.sleep.all)')

    def test_a_day_has_one_heading_and_alerts_a_mark(self) -> None:
        book = render.DayBook(PLAIN)
        self.assertEqual(book.add(NOW, 'One.'), 'Wednesday 4 March 2026\n  21:30:00   One.')
        self.assertEqual(book.add(NOW + 1, 'Two.', Severity.ALERT), '  21:30:01 ! Two.')
        self.assertEqual(book.add(NOW + 86400, 'Three.'), '\nThursday 5 March 2026\n  21:30:00   Three.')


class Report(unittest.TestCase):
    def test_nothing_known_yet(self) -> None:
        self.assertIn('nothing to report yet', render.report(UsageReport(0, 0, {}, {}, 0, 0, 0, ()), PLAIN))

    def test_hours_reasons_and_advice(self) -> None:
        text = render.report(UsageReport(
            NOW - 86400, NOW, {'asleep': 54000.0, 'awake': 32400.0},
            {'traffic:4001': 28800.0, 'lease': 3600.0}, 3, 0, 2,
            (TrafficLine(4001, 'media', 65536, 100.0, 81920.0, 114688),
             TrafficLine(4002, 'nas', 65536, 1.0, 1.0, None))), PLAIN)
        for part in ('the host slept for 15 hours in 3 sleeps', '15.0 h    62 %  asleep',
                     '8.0 h    33 %  media was in use', 'somebody held a lease',
                     '2 sleeps ended within 15 minutes', 'traffic_limit = "112 KiB/s"',
                     'media is never below 80 KiB/s'):
            self.assertIn(part, text)
        self.assertNotIn('nas', text)

    def test_observing_is_not_reported_as_sleep(self) -> None:
        text = render.report(UsageReport(NOW - 7200, NOW, {'virtual-sleep': 7200.0}, {}, 0, 1, 0, ()), PLAIN)
        self.assertIn('the host did not sleep', text)
        self.assertIn('it would have slept for 2 hours in 1 sleep', text)

    def test_the_report_prints_one_row_per_day(self) -> None:
        """Each day is one row with its hours off, on and unlogged, and the reasons of the on time;
        a report of a daemon that knows no days says nothing about them."""
        text = render.report(UsageReport(
            NOW - 36 * 3600, NOW, {'asleep': 115200.0, 'awake': 7200.0, 'unknown': 7200.0},
            {'traffic:4001': 7200.0}, 3, 0, 0,
            (TrafficLine(4001, 'media', 65536, 100.0, 81920.0, 114688),),
            (DayLine('2026-03-03', 43200.0, 7200.0, 3600.0, {'traffic:4001': 7200.0}),
             DayLine('2026-03-04', 72000.0, 0.0, 3600.0, {}))), PLAIN)
        self.assertIn('Day by day', text)
        self.assertIn('2026-03-03  off 12.0 h  on  2.0 h  unlogged  1.0 h  media was in use', text)
        self.assertIn('2026-03-04  off 20.0 h  on  0.0 h  unlogged  1.0 h', text)
        self.assertIn('Unlogged is the time in which hostnap did not run, or did not know', text)
        without = render.report(UsageReport(NOW - 3600, NOW, {'asleep': 3600.0}, {}, 0, 0, 0, ()), PLAIN)
        self.assertNotIn('Day by day', without)
        self.assertNotIn('Unlogged', without)


if __name__ == '__main__':
    unittest.main()
