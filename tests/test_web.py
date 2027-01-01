"""The page and the metrics: what they say in each state, and that nothing in a name gets out of it."""

from __future__ import annotations

import re
import unittest
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

from hostnap.claims import ClaimStatus
from hostnap.client import (
    AlertLine,
    BackupRun,
    BackupStatus,
    BackupWindow,
    DrillStatus,
    FrontLine,
    GuestStatus,
    IdleStatus,
    LastGood,
    PowerStatus,
    ReasonLine,
    Status,
    WakeTime,
)
from hostnap.model import Claim, Demand, Kind, Lease, Mode, Phase, Power, Role
from hostnap.web.metrics import metrics
from hostnap.web.page import headline, page, when
from tests.test_api import snapshot

NOW = datetime(2026, 3, 4, 21, 30, tzinfo=UTC).timestamp()  # a Wednesday


def status(**changes: Any) -> Status:
    usual = Status(
        api=1,
        version='1.2.3',
        now=NOW,
        at=NOW - 5,
        looked_at=NOW - 5,
        ticking=True,
        host='titan',
        headline='',
        mode=Mode.ARMED,
        phase=Phase.AWAKE,
        step='titan is on.',
        cause='cli:ada',
        since=NOW - 3600,
        deadline=None,
        busy=False,
        ready=True,
        power=PowerStatus(Power.ON, 'titan is on.', 'api', 212.4, ('ipmi',), ()),
        idle=IdleStatus(None, 1800, None),
        reasons=(),
        next_wake=None,
        guests=(),
        demands=(),
        leases=(),
        claims=(),
        backup=BackupStatus((), None, ()),
        fronts=(),
        alerts=(),
        virtual_sleep=None,
        last_failure='',
        last_asleep=None,
        last_awake=None,
        sleeps_today=2,
        sleep_request=None,
        drill=None,
        problem='',
    )
    return replace(usual, **changes)


def reason(kind: Kind, text: str, **changes: Any) -> ReasonLine:
    return replace(ReasonLine(kind, f'key-{text}', text, NOW - 60, None, True, False, {}), **changes)


class Page(HTMLParser):
    """The elements of a page, and the text of each."""

    def __init__(self, made: bytes) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.words: list[str] = []
        self.texts: dict[str, list[str]] = {}
        self._open = ''
        self.feed(made.decode())
        self.close()

    def handle_starttag(self, tag: str, attrs: Sequence[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._open = tag

    def handle_data(self, data: str) -> None:
        self.texts.setdefault(self._open, []).append(data)
        if self._open not in ('style', 'script') and data.strip():
            self.words.append(data.strip())

    @property
    def text(self) -> str:
        return ' '.join(self.words)


def show(one: Status) -> Page:
    return Page(page(one, UTC)[0])


class HeadlineTest(unittest.TestCase):
    """The first line says whether the host is on and why, or when it wakes."""

    def check(self, wanted: str, **changes: Any) -> None:
        one = status(**changes)
        self.assertEqual(headline(one, UTC), wanted)
        shown = show(one)
        title = shown.texts['h1'][0]
        self.assertTrue(wanted.startswith(title), title)
        self.assertEqual(shown.texts['title'][0], title)

    def test_what_people_have_typed_ends_before_the_next_sentence_begins(self) -> None:
        self.check(
            'titan is on, because it is in use. ada keeps it on: photos. There is one more reason.',
            reasons=(reason(Kind.IN_USE, 'ada keeps it on: photos'), reason(Kind.IN_USE, 'More.')),
        )

    def test_a_host_that_is_not_on_is_given_no_reasons_to_be_on(self) -> None:
        for phase in Phase:
            with self.subTest(phase):
                shown = show(status(phase=phase, reasons=(reason(Kind.UNSAFE, 'Nobody answers.'),))).text
                self.assertEqual('Nobody answers.' in shown, phase not in (Phase.ASLEEP, Phase.WAKING))

    def test_the_time_without_use_is_not_said_to_be_over_before_it_is(self) -> None:
        shown = show(status(idle=IdleStatus(1790, 1800, NOW + 10))).text
        self.assertIn('Unused for 29 minutes of 30 minutes', shown)

    def test_what_is_known_stands_before_what_is_still_measured(self) -> None:
        measured = reason(Kind.IN_USE, 'The traffic is measured.', settling=True)
        shown = show(status(reasons=(measured, reason(Kind.IN_USE, 'ann keeps it on.')))).text
        shown = shown.partition('Why it is on')[2]
        self.assertLess(shown.index('ann keeps it on.'), shown.index('The traffic is measured.'))

    def test_in_use(self) -> None:
        self.check(
            'titan is on, because it is in use. media is in use. There is one more reason.',
            reasons=(
                reason(Kind.IN_USE, 'media is in use.'),
                reason(Kind.JOB, 'A backup runs.'),
                reason(Kind.FAULT, 'A check fails.', counts=False),
            ),
        )

    def test_the_other_kinds(self) -> None:
        for kind, words in (
            (Kind.JOB, 'it still has work to do'),
            (Kind.FAULT, 'something is broken'),
            (Kind.UNSAFE, 'switching it off would not be safe'),
        ):
            self.check(f'titan is on, because {words}. Look.', reasons=(reason(kind, 'Look.'),))

    def test_a_measurement_that_has_begun_is_not_use(self) -> None:
        self.check(
            'titan is on, and hostnap is still finding out whether it is in use. It has just begun.',
            reasons=(reason(Kind.IN_USE, 'It has just begun.', settling=True),),
        )

    def test_about_to_sleep(self) -> None:
        self.check(
            'titan is on, and goes to sleep at 21:42 if nobody uses it. It has been unused for 18 minutes.',
            idle=IdleStatus(1080, 1800, NOW + 720),
        )

    def test_observing_never_promises_a_sleep(self) -> None:
        self.check(
            'titan is on, and would go to sleep at 21:42. It has been unused for 18 minutes. hostnap only '
            'observes and switches nothing off.',
            idle=IdleStatus(1080, 1800, NOW + 720),
            mode=Mode.OBSERVE,
        )
        self.check(
            'titan is on, but would have been asleep since 20:30. hostnap only observes and switches '
            'nothing off.',
            virtual_sleep=NOW - 3600,
            mode=Mode.OBSERVE,
        )

    def test_asleep(self) -> None:
        self.check(
            'titan is asleep, and wakes at 07:00 tomorrow. The schedule "morning" needs it then. Whoever '
            'needs it earlier can wake it at any time.',
            phase=Phase.ASLEEP,
            next_wake=WakeTime(NOW + 9.5 * 3600, 'schedule:morning'),
        )
        self.check('titan is asleep until somebody needs it. No wake is scheduled.', phase=Phase.ASLEEP)
        self.check(
            'titan is off, and the last attempt to wake it failed. It did not answer.',
            phase=Phase.ASLEEP,
            last_failure='It did not answer',
        )

    def test_unexpected_off_has_its_own_headline(self) -> None:
        one = status(phase=Phase.ASLEEP, cause='external',
                     power=PowerStatus(Power.OFF, 'The BMC says it is off.', '', None, (), ()))
        self.assertEqual(headline(one, UTC), 'titan switched off unexpectedly. The BMC says it is off.')
        shown = show(one).text
        self.assertIn('Off since', shown)
        self.assertNotIn('Asleep since', shown)

    def test_a_drill_wakes_the_host_again_and_not_the_next_schedule(self) -> None:
        soon = WakeTime(NOW + 9.5 * 3600, 'schedule:morning')
        for phase, state, words in (
            (
                Phase.AWAKE,
                'waiting',
                'titan is on, and a drill begins as soon as it is free. '
                'The drill switches titan off and then wakes it again.',
            ),
            (Phase.DRAINING, 'running', 'titan is going down for a drill, which wakes it again. Wait.'),
            (
                Phase.POWERING_OFF,
                'running',
                'titan is switching off for a drill, which wakes it again. Wait.',
            ),
            (Phase.ASLEEP, 'running', 'titan is off for a drill, which wakes it again in a moment.'),
            (Phase.WAKING, 'running', 'The drill wakes titan again. Wait.'),
        ):
            with self.subTest(phase):
                drill = DrillStatus(state, NOW, 'ada', 1, 1, '', None, None, False)
                changes: dict[str, Any] = {'phase': phase, 'drill': drill, 'step': 'Wait.', 'next_wake': soon}
                self.check(words, **changes)
                self.check(words, mode=Mode.OBSERVE, virtual_sleep=NOW - 60, **changes)
                text = show(status(mode=Mode.OBSERVE, idle=IdleStatus(60, 1800, None), **changes)).text
                self.assertIn('Only observing, apart from the drill', text)
                self.assertNotIn('Unused for', text)  # a drill does not wait for that

    def test_a_request_that_failed_on_the_way_does_not_make_the_drill_forgotten(self) -> None:
        """The engine keeps the failure while it asks again, and also after that has worked."""
        drill = DrillStatus('running', NOW, 'ada', 1, 1, '', None, None, False)
        for phase, words in (
            (Phase.DRAINING, 'titan is going down for a drill, which wakes it again. Wait.'),
            (Phase.POWERING_OFF, 'titan is switching off for a drill, which wakes it again. Wait.'),
            (Phase.WAKING, 'titan has not woken up from the drill yet. Wait.'),
        ):
            with self.subTest(phase):
                self.check(words, phase=phase, drill=drill, step='Wait.', last_failure='atlas refused it.')

    def test_a_sleep_that_is_not_the_drills_is_not_taken_for_one(self) -> None:
        for state, failure, words in (
            ('waiting', '', 'titan is asleep until somebody needs it.'),
            ('passed', '', 'titan is asleep until somebody needs it.'),
            ('running', 'It hung.', 'titan is off, and the last attempt to wake it failed.'),
        ):
            with self.subTest(state):
                drill = DrillStatus(state, NOW, 'ada', 1, 1, '', None, None, False)
                one = status(phase=Phase.ASLEEP, drill=drill, last_failure=failure)
                self.assertEqual('Asleep since' in show(one).text, state == 'passed')
                self.assertTrue(headline(one, UTC).startswith(words), headline(one, UTC))

    def test_a_sleep_that_somebody_has_just_ended_is_not_said_to_last(self) -> None:
        self.check(
            'titan is asleep, and is about to be woken. ada asked for it: a film.',
            phase=Phase.ASLEEP,
            next_wake=WakeTime(NOW + 9.5 * 3600, 'schedule:morning'),
            demands=(Demand('d-1', 'cli:ada', 'a film', NOW, NOW + 60),),
        )

    def test_a_wake_that_has_failed_so_far_is_not_called_waking_up(self) -> None:
        self.check(
            'titan has not woken up yet. The last attempt to wake titan failed: It did not switch on. '
            'hostnap tries again soon.',
            phase=Phase.WAKING,
            step='The last attempt to wake titan failed: It did not switch on. hostnap tries again soon.',
            last_failure='It did not switch on.',
        )

    def test_a_presumed_sleep_says_so(self) -> None:
        one = status(phase=Phase.ASLEEP, power=PowerStatus(Power.OFF, '', 'presumed_off', None, (), ()))
        self.assertIn('takes it for off because it is silent', headline(one, UTC))

    def test_under_way(self) -> None:
        demand = Demand('d-1', 'cli:ada', 'a film', NOW, NOW + 60)
        self.check(
            'titan is waking up. ada asked for it: a film. Waiting for titan to start.',
            phase=Phase.WAKING,
            step='Waiting for titan to start.',
            demands=(demand,),
        )
        self.check(
            'titan is going to sleep. Waiting for media.', phase=Phase.DRAINING, step='Waiting for media.'
        )
        self.check('titan is switching off. Wait.', phase=Phase.POWERING_OFF, step='Wait.')
        self.check(
            'titan stays on, because its sleep was interrupted. Wait.', phase=Phase.RESTORING, step='Wait.'
        )

    def test_not_known(self) -> None:
        self.check(
            'It is not known whether titan is on. Nobody answers.',
            phase=Phase.UNKNOWN,
            power=PowerStatus(Power.UNKNOWN, 'Nobody answers.', 'silent', None, (), ()),
        )

    def test_an_old_look_is_never_sold_as_news(self) -> None:
        for phase in Phase:
            with self.subTest(phase):
                self.assertTrue(
                    headline(status(phase=phase, ticking=False, looked_at=NOW - 1200), UTC).startswith(
                        'hostnap has not looked at titan for 20 minutes.'
                    )
                )

    def test_a_look_that_failed_is_not_sold_as_news_either(self) -> None:
        for phase in Phase:
            with self.subTest(phase):
                self.check(
                    'hostnap cannot check titan at the moment. All that it says is from 21:10 and may be out '
                    'of date. Look at the log of the hostnapd service.',
                    phase=phase,
                    failing=True,
                    looked_at=NOW - 1200,
                    problem='hostnap made a mistake.',
                )
        self.assertIn('last look at 21:29', show(status()).text)
        failing = show(status(failing=True, looked_at=NOW - 1200)).text
        self.assertRegex(failing, 'last look at 21:10 ?, and every try since then has failed')

    def test_a_hostnap_that_has_never_seen_the_host_does_not_make_up_a_time(self) -> None:
        for ticking in (True, False):
            shown = show(status(failing=True, ticking=ticking, looked_at=None, problem='No.')).text
            self.assertIn('It has not seen titan since it was started.', shown)
            self.assertIn('no look has succeeded yet', shown)

    def test_the_id_of_a_claim_is_left_out(self) -> None:
        text = 'claim:c-0123 asked for the host: training'
        shown = show(status(reasons=(reason(Kind.IN_USE, text),)))
        self.assertNotIn('c-0123', shown.text)
        self.assertIn('A claim on a graphics card asked for the host: training', shown.text)

    def test_times_are_those_of_the_configuration(self) -> None:
        berlin = ZoneInfo('Europe/Berlin')
        for hours, wanted in (
            (0, '22:30'),
            (2, '00:30 tomorrow'),
            (-23, '23:30 yesterday'),
            (72, '22:30 on Saturday'),
            (24 * 7, '22:30 on 11 March'),
            (-24 * 100, '22:30 on 24 November 2025'),
        ):
            self.assertEqual(when(NOW + hours * 3600, NOW, berlin), wanted)


HOSTILE = (
    '"\'><script>alert(1)</script><img src=x onerror=alert(2)>&amp;{title}'
    '\u202eeman\x00\x1b[2J</title></style></main>'
)


class HostileTest(unittest.TestCase):
    """Whoever may name a guest, a job or a claim could try to run something in the owner's browser."""

    def setUp(self) -> None:
        text = HOSTILE
        run = BackupRun(text, text, text, 4001, text, text, NOW, NOW, text, NOW, text, text, text, text)
        claim = Claim('c-1', (text, text), text, text, 0, NOW, NOW + 60, None, 'queued')
        self.status = status(
            host=text,
            version=text,
            step=text,
            cause=text,
            last_failure=text,
            problem=text,
            power=PowerStatus(Power.ON, text, text, 1.0, (text,), ()),
            next_wake=WakeTime(NOW + 60, f'x:{text}'),
            reasons=tuple(reason(kind, text, until=NOW, counts=kind is not Kind.JOB) for kind in Kind),
            guests=(GuestStatus(4001, text, None, text), GuestStatus(4002, text, Role.SERVICE, 'running')),
            demands=(Demand('d', text, text, NOW, NOW),),
            leases=(Lease('l', text, text, NOW, NOW),),
            claims=(
                ClaimStatus(claim, text, 1.0, None),
                ClaimStatus(replace(claim, state=text), text, 1.0, None),
            ),
            backup=BackupStatus(
                (BackupWindow(text, text, text, NOW, NOW, NOW, text, text, (run,)),),
                NOW,
                (LastGood(text, text, None), LastGood(text, text, NOW)),
            ),
            fronts=(
                FrontLine(text, text, (text,), True, text, text, text, 0, 0, {text: 1}, text),
                FrontLine(text, text, (text,), False, text, None, text, 0, 0, {}, text),
            ),
            alerts=(AlertLine(text, text, text, NOW, NOW),),
            drill=DrillStatus('running', NOW, text, 1, 2, text, None, None, False),
        )

    def test_no_name_becomes_markup(self) -> None:
        harmless = Page(
            page(replace(self.status, **{name: value for name, value in vars(self.plain()).items()}), UTC)[0]
        )
        for phase in Phase:
            for mode in Mode:
                with self.subTest(f'{phase} {mode}'):
                    shown = show(replace(self.status, phase=phase, mode=mode))
                    self.assertEqual(
                        [tag for tag, _ in shown.tags if tag in ('script', 'style', 'title')],
                        ['title', 'style', 'script'],
                    )
                    self.assertNotIn('img', [tag for tag, _ in shown.tags])
                    for tag, attributes in shown.tags:
                        self.assertFalse([name for name in attributes if name.startswith('on')], tag)
        self.assertEqual([tag for tag, _ in show(self.status).tags], [tag for tag, _ in harmless.tags])

    def plain(self) -> Status:
        """The same status with a word in place of every hostile text."""

        def tamed(value: Any) -> Any:
            if isinstance(value, str) and type(value) is str:
                return value.replace(HOSTILE, 'word')
            if isinstance(value, tuple):
                return tuple(tamed(item) for item in value)
            if isinstance(value, dict):
                return {tamed(key): tamed(item) for key, item in value.items()}
            if hasattr(value, '__dataclass_fields__'):
                return replace(
                    value, **{name: tamed(getattr(value, name)) for name in value.__dataclass_fields__}
                )
            return value

        return tamed(self.status)

    def test_nothing_turns_the_text_around_or_hides_it(self) -> None:
        made = page(self.status, UTC)[0].decode()
        self.assertNotIn(HOSTILE[:3], made)  # quotes too, for names in attributes
        for sign in ('\u202e', '\x00', '\x1b'):
            self.assertNotIn(sign, made)
        self.assertIn('{title}', show(self.status).text)  # a name is not a template either

    def test_metrics_stay_one_line_each(self) -> None:
        name = 'a"b\\c\nd'
        one = status(
            backup=BackupStatus((), None, (LastGood(name, 'x', NOW),)),
            fronts=(FrontLine(name, 'tcp', (), True, '', None, '', 0, 0, {}, ''),),
        )
        text = metrics(one, snapshot(NOW))
        self.assertIn('hostnap_front_up{front="a\\"b\\\\c\\nd"} 1', text.splitlines())


class PageTest(unittest.TestCase):
    def test_the_policy_allows_only_what_is_in_the_page(self) -> None:
        made, headers = page(status(), UTC)
        policy = dict(part.split(' ', 1) for part in dict(headers)['Content-Security-Policy'].split('; '))
        self.assertEqual(policy['default-src'], "'none'")
        self.assertEqual(policy['frame-ancestors'], "'none'")
        nonce = policy['script-src'].removeprefix("'nonce-").removesuffix("'")
        self.assertNotIn('unsafe', ' '.join(policy.values()))
        for tag, attributes in Page(made).tags:
            if tag in ('script', 'style'):
                self.assertEqual(attributes['nonce'], nonce)
            self.assertNotIn('style', attributes)  # the policy would drop it silently
        again = dict(page(status(), UTC)[1])['Content-Security-Policy']
        self.assertNotIn(nonce, again)

    def test_nothing_is_loaded_from_elsewhere(self) -> None:
        made = page(status(), UTC)[0].decode()
        self.assertEqual(re.findall(r'https?://[^\'" ]+', made), ['http://www.w3.org/2000/svg'])
        self.assertNotRegex(made, r'@import|url\(')
        for tag, attributes in Page(made.encode()).tags:
            self.assertNotIn('src', attributes, tag)

    def test_it_only_shows(self) -> None:
        shown = show(status())
        self.assertFalse({'form', 'input', 'button', 'a'} & {tag for tag, _ in shown.tags})

    def test_a_screen_reader_finds_its_way(self) -> None:
        shown = show(
            status(
                idle=IdleStatus(600, 1800, NOW + 1200),
                guests=(GuestStatus(4001, 'media', Role.SERVICE, 'running'),),
                problem='The disk is full.',
            )
        )
        self.assertIn(('html', {'lang': 'en'}), shown.tags)
        ids = [attributes['id'] for _, attributes in shown.tags if 'id' in attributes]
        self.assertEqual(len(ids), len(set(ids)))
        for _, attributes in shown.tags:
            for name in ('for', 'aria-labelledby'):
                if name in attributes:
                    self.assertIn(attributes[name], ids)
        self.assertEqual([tag for tag, _ in shown.tags].count('h1'), 1)
        self.assertIn(('p', {'id': 'news', 'role': 'status', 'class': 'unseen'}), shown.tags)
        self.assertIn('Unused for 10 minutes of 30 minutes', shown.text)

    def test_what_a_person_wants_to_know(self) -> None:
        claim = Claim('c-1', ('card0',), 'ada', 'training', 0, NOW, NOW + 3600, None, 'granted')
        text = show(
            status(
                mode=Mode.OBSERVE,
                problem='The disk is full.',
                alerts=(AlertLine('k', 'c', 'A guest hangs.', NOW, NOW),),
                reasons=(
                    reason(Kind.IN_USE, 'ada keeps it on.', until=NOW + 600),
                    reason(Kind.FAULT, 'A check fails.', until=NOW + 1200),
                    reason(Kind.FAULT, 'Another check fails.', counts=False),
                ),
                guests=(
                    GuestStatus(4001, 'media', Role.SERVICE, 'running'),
                    GuestStatus(4009, '', None, 'running'),
                ),
                claims=(ClaimStatus(claim, '', 3600, NOW),),
                next_wake=WakeTime(NOW + 9.5 * 3600, 'schedule:x'),
                backup=BackupStatus(
                    (),
                    NOW + 7200,
                    (LastGood('nightly', 'guests', NOW - 86400), LastGood('nightly', 'files', None)),
                ),
                fronts=(
                    FrontLine(
                        'films',
                        'http',
                        ('192.0.2.10:80',),
                        False,
                        'The port is taken.',
                        None,
                        '',
                        0,
                        0,
                        {},
                        '',
                    ),
                ),
            )
        ).text
        for wanted in (
            'Only observing',
            'The disk is full.',
            'A guest hangs.',
            'until 21:40'.replace('until ', ''),
            'It keeps the host on until 21:50 . Then it is only reported.',
            'Broken, but no longer keeping it on',
            'media (4001) running',
            'Guest (4009) running not configured',
            'card0: ada has the card',
            '22:30',
            '07:00 tomorrow',
            'On, 212 W',
            '21:30 yesterday',
            'none known yet',
            'out of service The port is taken.',
            'hostnap 1.2.3',
        ):
            with self.subTest(wanted):
                self.assertIn(wanted, text)

    def test_a_measurement_that_has_begun_is_not_shown_as_use(self) -> None:
        begun = reason(Kind.IN_USE, 'It has just begun.', settling=True)
        shown = show(status(reasons=(begun,)))
        self.assertIn('Checking It has just begun.', shown.text)
        self.assertNotIn('In use', shown.text)
        self.assertIn(('div', {'class': 'sheet', 'data-mood': 'idle'}), shown.tags)
        used = show(status(reasons=(begun, reason(Kind.IN_USE, 'media is in use.'))))
        self.assertIn('In use media is in use.', used.text)
        self.assertIn(('div', {'class': 'sheet', 'data-mood': 'on'}), used.tags)

    def test_who_asked_is_said_in_words(self) -> None:
        for source, words in (
            ('drill', 'The drill'),
            ('claim:c-1', 'A claim on a graphics card'),
            ('front:media', 'A client of the wake front "media"'),
            ('cli:ada', 'ada'),
            ('api:panel', 'panel (through the API)'),
        ):
            with self.subTest(source):
                one = status(reasons=(reason(Kind.IN_USE, f'{source} asked for the host: a film'),))
                self.assertIn(f'{words} asked for the host: a film', headline(one, UTC))
                self.assertIn(f'In use {words} asked for the host: a film', show(one).text)

    def test_colour_is_never_the_only_sign(self) -> None:
        moods = {}
        for name, one in {
            'on': status(reasons=(reason(Kind.IN_USE, 'x'),)),
            'idle': status(),
            'asleep': status(phase=Phase.ASLEEP),
            'moving': status(phase=Phase.WAKING),
            'trouble': status(phase=Phase.UNKNOWN),
        }.items():
            shown = show(one)
            moods[name] = shown.texts['h1'][0]
            self.assertIn(name, [attributes.get('data-mood') for _, attributes in shown.tags])
        self.assertEqual(len(set(moods.values())), len(moods))
        for broken in (
            status(ticking=False),
            status(problem='x'),
            status(phase=Phase.ASLEEP, last_failure='x'),
            status(reasons=(reason(Kind.UNSAFE, 'x'),)),
        ):
            self.assertIn('trouble', [attributes.get('data-mood') for _, attributes in show(broken).tags])


class MetricsTest(unittest.TestCase):
    NAMES = frozenset(
        {
            'last_tick_timestamp_seconds',
            'asleep_on_purpose',
            'open_alerts',
            'next_wake_timestamp_seconds',
            'build_info',
            'ticking',
            'look_failed',
            'phase',
            'mode',
            'power_state',
            'power_watts',
            'idle_seconds',
            'idle_needed_seconds',
            'blockers',
            'faults_passed_over',
            'sleeps_last_day',
            'last_asleep_timestamp_seconds',
            'last_awake_timestamp_seconds',
            'leases',
            'paused',
            'claims',
            'backup_windows_open',
            'backup_last_success_timestamp_seconds',
            'front_up',
            'api_refused_connections',
        }
    )

    def setUp(self) -> None:
        claim = Claim('c-1', ('card0',), 'ada', 'secret plan', 0, NOW, NOW + 60, None, 'granted')
        self.status = status(
            phase=Phase.ASLEEP,
            idle=IdleStatus(90.5, 1800, None),
            last_asleep=NOW - 60,
            last_awake=NOW - 600,
            reasons=(
                reason(Kind.IN_USE, 'x'),
                reason(Kind.IN_USE, 'y'),
                reason(Kind.FAULT, 'z', counts=False),
            ),
            leases=(Lease('l', 'ada', 'x', NOW, NOW + 60), Lease('p', 'ada', 'x', NOW, None, 'pause')),
            claims=(ClaimStatus(claim, '', 60, NOW),),
            backup=BackupStatus(
                (), None, (LastGood('nightly', 'guests', NOW), LastGood('nightly', 'files', None))
            ),
            fronts=(FrontLine('films', 'http', (), False, 'x', None, '', 0, 0, {}, ''),),
        )
        self.sleeping = snapshot(NOW, phase=Phase.ASLEEP, cause='idle', power=Power.OFF,
                                 since=self.status.last_asleep, last_asleep=self.status.last_asleep)
        self.text = metrics(self.status, self.sleeping)
        self.values = dict(line.rsplit(' ', 1) for line in self.text.splitlines() if not line.startswith('#'))

    def test_a_stale_or_other_hosts_sleep_cannot_suppress_an_alert(self) -> None:
        self.assertIn('hostnap_asleep_on_purpose 1\n', self.text)
        for one in (replace(self.status, host='atlas'), replace(self.status, ticking=False),
                    replace(self.status, now=NOW - 1)):
            with self.subTest(host=one.host, ticking=one.ticking, now=one.now):
                self.assertIn('hostnap_asleep_on_purpose 0\n', metrics(one, self.sleeping))

    def test_the_names_are_a_promise(self) -> None:
        """Alarms are built on them: add new ones here, never rename or remove one."""
        self.assertEqual({key.partition('{')[0].removeprefix('hostnap_') for key in self.values}, self.NAMES)

    def test_the_format(self) -> None:
        self.assertTrue(self.text.endswith('\n'))
        seen: list[str] = []
        for line in self.text.splitlines():
            if line.startswith('# HELP '):
                seen.append(line.split()[2])
                self.assertGreater(len(line.split()), 4)
            elif line.startswith('# TYPE '):
                self.assertEqual(line.split()[2:], [seen[-1], 'gauge'])
            else:
                self.assertRegex(line, r'^[a-z_]+(\{[a-z]+="[^"\n]*"(,[a-z]+="[^"\n]*")*\})? -?[0-9.e+]+$')
                self.assertEqual(re.split(r'[{ ]', line)[0], seen[-1])
        self.assertEqual(len(seen), len(set(seen)))

    def test_the_values(self) -> None:
        for key, value in {
            'asleep_on_purpose': '1',
            'phase{phase="asleep"}': '1',
            'phase{phase="awake"}': '0',
            'mode{mode="armed"}': '1',
            'mode{mode="observe"}': '0',
            'power_state{state="on"}': '1',
            'power_watts': '212.4',
            'idle_seconds': '90.5',
            'blockers{kind="in_use"}': '2',
            'blockers{kind="fault"}': '0',
            'faults_passed_over': '1',
            'sleeps_last_day': '2',
            'leases': '1',
            'paused': '1',
            'claims{state="granted"}': '1',
            'claims{state="queued"}': '0',
            'backup_last_success_timestamp_seconds{window="nightly",job="guests"}': f'{NOW:.0f}',
            'backup_last_success_timestamp_seconds{window="nightly",job="files"}': '0',
            'front_up{front="films"}': '0',
            'last_asleep_timestamp_seconds': f'{NOW - 60:.0f}',
        }.items():
            with self.subTest(key):
                self.assertEqual(self.values[f'hostnap_{key}'], value)

    def test_what_is_not_known_is_left_out(self) -> None:
        one = replace(self.status, power=PowerStatus(Power.UNKNOWN, '', '', None, (), ()), last_asleep=None)
        text = metrics(one, snapshot(NOW, next_wake=None))
        for name in ('power_watts', 'last_asleep', 'next_wake'):
            self.assertNotIn(name, text)

    def test_nobody_is_named(self) -> None:
        self.assertNotIn('ada', self.text)
        self.assertNotIn('secret plan', self.text)


if __name__ == '__main__':
    unittest.main()
