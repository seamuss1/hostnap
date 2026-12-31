"""Schedules: once per local date, whatever the clocks do."""
from __future__ import annotations

import unittest
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from hostnap.model import BadConfig
from hostnap.schedule import Schedule, load_zone, parse_days, parse_time, split_by_day

HOUR = 3600.0
DAY = 24 * HOUR
BERLIN = ZoneInfo('Europe/Berlin')
NEW_YORK = ZoneInfo('America/New_York')


def at(text: str, zone: ZoneInfo = BERLIN, fold: int = 0) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=zone, fold=fold).timestamp()


def utc(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


class OrdinaryDays(unittest.TestCase):
    def test_next_after_is_strictly_later(self) -> None:
        daily = Schedule(time(7), BERLIN)
        self.assertEqual(daily.next_after(at('2026-01-10T06:59')).start, at('2026-01-10T07:00'))
        self.assertEqual(daily.next_after(at('2026-01-10T07:00')).start, at('2026-01-11T07:00'))

    def test_latest_includes_this_very_moment(self) -> None:
        daily = Schedule(time(7), BERLIN)
        self.assertEqual(daily.latest(at('2026-01-10T07:00')).id, '2026-01-10')
        self.assertEqual(daily.latest(at('2026-01-10T06:59')).id, '2026-01-09')

    def test_weekly_days(self) -> None:
        weekly = Schedule(time(7), BERLIN, parse_days(['mon', 'Friday']))
        found = weekly.next_after(at('2026-01-10T12:00'))   # a Saturday
        self.assertEqual(found.id, '2026-01-12')
        self.assertEqual(weekly.next_after(found.start).id, '2026-01-16')
        self.assertEqual(weekly.latest(at('2026-01-12T06:00')).id, '2026-01-09')

    def test_the_id_is_the_local_date_not_the_utc_date(self) -> None:
        found = Schedule(time(0, 30), BERLIN).next_after(at('2026-07-01T00:00'))
        self.assertEqual(found.id, '2026-07-01')
        self.assertEqual(found.start, utc('2026-06-30T22:30'))


class ClockChanges(unittest.TestCase):
    def test_a_skipped_time_happens_once_after_the_gap(self) -> None:
        daily = Schedule(time(2, 30), BERLIN)
        found = daily.next_after(at('2026-03-29T00:00'))
        self.assertEqual((found.id, found.start), ('2026-03-29', at('2026-03-29T03:30')))
        self.assertEqual(daily.next_after(found.start).start, at('2026-03-30T02:30'))

    def test_a_repeated_time_happens_the_first_time_only(self) -> None:
        daily = Schedule(time(2, 30), BERLIN)
        found = daily.next_after(at('2026-10-25T00:00'))
        self.assertEqual(found.start, utc('2026-10-25T00:30'))
        second_pass = at('2026-10-25T02:30', fold=1)
        self.assertEqual(second_pass, found.start + HOUR)
        self.assertEqual(daily.latest(second_pass), found)
        self.assertIsNone(daily.due(second_pass, 2 * HOUR, {found.id}))
        self.assertEqual(daily.next_after(found.start).id, '2026-10-26')

    def test_split_by_day_is_correct_over_a_clock_change(self) -> None:
        autumn = split_by_day(at('2026-10-24T23:00'), at('2026-10-26T01:00'), BERLIN)
        self.assertEqual([(one[0].isoformat(), round(one[2] - one[1])) for one in autumn],
                         [('2026-10-24', HOUR), ('2026-10-25', 25 * HOUR), ('2026-10-26', HOUR)])
        self.assertEqual([one[1] for one in autumn],
                         [at('2026-10-24T23:00'), at('2026-10-25T00:00'), at('2026-10-26T00:00')])
        spring = split_by_day(at('2026-03-28T23:00'), at('2026-03-30T01:00'), BERLIN)
        self.assertEqual([(one[0].isoformat(), round(one[2] - one[1])) for one in spring],
                         [('2026-03-28', HOUR), ('2026-03-29', 23 * HOUR), ('2026-03-30', HOUR)])
        self.assertEqual(split_by_day(100.0, 100.0, BERLIN), [])

    def test_wall_time_stays_the_same_across_a_change(self) -> None:
        daily = Schedule(time(7), NEW_YORK)
        before = daily.next_after(at('2026-03-07T00:00', NEW_YORK))
        after = daily.next_after(before.start)
        self.assertEqual(after.start - before.start, 23 * HOUR)
        self.assertEqual(after.start, at('2026-03-08T07:00', NEW_YORK))

    def test_a_time_skipped_just_before_midnight_keeps_its_date(self) -> None:
        # Nuuk goes from Saturday 23:00 straight to Sunday 00:00.
        nuuk = ZoneInfo('America/Nuuk')
        daily = Schedule(time(23, 30), nuuk)
        found = daily.next_after(at('2024-03-30T12:00', nuuk))
        self.assertEqual((found.id, found.start), ('2024-03-30', at('2024-03-31T00:30', nuuk)))
        self.assertEqual(daily.next_after(found.start - 60), found)
        self.assertEqual(daily.latest(found.start), found)

    def test_a_date_the_zone_never_had_has_no_occurrence(self) -> None:
        apia = ZoneInfo('Pacific/Apia')
        daily = Schedule(time(8), apia)
        before = daily.next_after(at('2011-12-29T00:00', apia))
        after = daily.next_after(before.start)
        self.assertEqual((before.id, after.id), ('2011-12-29', '2011-12-31'))
        self.assertEqual(after.start - before.start, DAY)
        fridays = Schedule(time(8), apia, parse_days(['fri']))
        self.assertEqual(fridays.next_after(before.start).id, '2012-01-06')
        self.assertEqual(fridays.latest(after.start).id, '2011-12-23')

    def test_exactly_once_a_day_for_a_year_in_many_zones(self) -> None:
        zones = ('Europe/Berlin', 'America/New_York', 'Australia/Lord_Howe', 'America/Nuuk',
                 'Asia/Beirut', 'America/Havana', 'Asia/Kolkata', 'UTC')
        times = (time(0), time(0, 30), time(1, 45), time(2), time(2, 30), time(3), time(23, 30))
        for zone in zones:
            for when in times:
                with self.subTest(zone=zone, when=when):
                    self._walk_a_year(Schedule(when, ZoneInfo(zone)))

    def _walk_a_year(self, daily: Schedule) -> None:
        now = datetime(2026, 1, 1, 23, 59, tzinfo=daily.zone).timestamp()
        expected = date(2026, 1, 1)
        for _ in range(366):
            found = daily.next_after(now)
            expected += timedelta(days=1)
            self.assertEqual(found.id, expected.isoformat())
            self.assertGreater(found.start, now)
            self.assertEqual(daily.latest(found.start), found)
            now = found.start


class CatchingUp(unittest.TestCase):
    daily = Schedule(time(7), BERLIN)

    def test_due_until_the_limit_and_not_later(self) -> None:
        start = at('2026-01-10T07:00')
        self.assertIsNone(self.daily.due(start - 1, 2 * HOUR, {'2026-01-09'}))
        for late in (0, 60, 2 * HOUR):
            found = self.daily.due(start + late, 2 * HOUR)
            assert found
            self.assertEqual(found.id, '2026-01-10')
        self.assertIsNone(self.daily.due(start + 2 * HOUR + 1, 2 * HOUR))

    def test_done_once_is_done(self) -> None:
        self.assertIsNone(self.daily.due(at('2026-01-10T07:05'), HOUR, {'2026-01-10'}))

    def test_a_long_outage_gives_one_occurrence_not_a_backlog(self) -> None:
        done = {'2025-07-01'}
        found = self.daily.due(at('2026-01-10T07:05'), HOUR, done)
        assert found
        self.assertEqual(found.id, '2026-01-10')
        self.assertIsNone(self.daily.due(at('2026-01-10T07:06'), HOUR, done | {found.id}))

    def test_an_id_from_a_wrong_clock_does_not_silence_the_schedule(self) -> None:
        self.assertIsNotNone(self.daily.due(at('2026-01-10T07:05'), HOUR, {'2036-01-10'}))


class Windows(unittest.TestCase):
    def test_open_and_closed(self) -> None:
        office = Schedule(time(8), BERLIN, parse_days(['mon']), until=time(18))
        self.assertIsNone(office.current(at('2026-01-12T07:59')))
        found = office.current(at('2026-01-12T08:00'))
        assert found
        self.assertEqual(found.end, at('2026-01-12T18:00'))
        self.assertIsNone(office.current(at('2026-01-12T18:00')))
        self.assertIsNone(office.current(at('2026-01-13T09:00')))

    def test_over_midnight(self) -> None:
        night = Schedule(time(22), BERLIN, until=time(6))
        found = night.current(at('2026-01-13T05:00'))
        assert found
        self.assertEqual((found.id, found.end), ('2026-01-12', at('2026-01-13T06:00')))

    def test_still_due_while_open_however_late(self) -> None:
        office = Schedule(time(8), BERLIN, until=time(18))
        self.assertIsNotNone(office.due(at('2026-01-12T17:00'), HOUR))
        self.assertIsNone(office.due(at('2026-01-12T18:00'), HOUR))

    def test_ends_by_the_wall_clock_when_the_clocks_change_inside(self) -> None:
        night = Schedule(time(22), BERLIN, until=time(6))
        spring = night.next_after(at('2026-03-28T12:00'))
        autumn = night.next_after(at('2026-10-24T12:00'))
        self.assertEqual(spring.end - spring.start, 7 * HOUR)
        self.assertEqual(autumn.end - autumn.start, 9 * HOUR)

    def test_never_empty_although_its_start_was_skipped(self) -> None:
        short = Schedule(time(2, 30), BERLIN, until=time(3, 10))
        found = short.next_after(at('2026-03-29T00:00'))
        self.assertEqual((found.start, found.end), (at('2026-03-29T03:30'), at('2026-03-29T04:10')))


class Reading(unittest.TestCase):
    def test_times(self) -> None:
        self.assertEqual(parse_time('07:05'), time(7, 5))
        self.assertEqual(parse_time('7:05'), time(7, 5))
        for wrong in ('24:00', '7', '07:60', '07:00:00', '7pm', '', '-1:00', '\u0667:00'):
            with self.subTest(wrong), self.assertRaises(BadConfig):
                parse_time(wrong)

    def test_days(self) -> None:
        self.assertEqual(parse_days(['Mon', 'sunday']), frozenset({0, 6}))
        for wrong in (['mon', 'noday'], []):
            with self.subTest(wrong), self.assertRaises(BadConfig):
                parse_days(wrong)

    def test_zones(self) -> None:
        self.assertEqual(load_zone('Europe/Berlin'), BERLIN)
        for wrong in ('Europe/Atlantis', '../../etc/passwd', '/etc/localtime', '', 'Europe', 'CEST+1\0'):
            with self.subTest(wrong), self.assertRaises(BadConfig) as caught:
                load_zone(wrong)
            self.assertTrue(caught.exception.hint)

    def test_impossible_schedules_are_refused(self) -> None:
        with self.assertRaises(BadConfig):
            Schedule(time(7), BERLIN, frozenset())
        with self.assertRaises(BadConfig):
            Schedule(time(7), BERLIN, until=time(7))


if __name__ == '__main__':
    unittest.main()
