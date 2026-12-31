"""Daily and weekly times and windows in a time zone. Pure: the caller passes the time in.

People mean the clock on the wall: "07:00" stays 07:00 when the clocks change. The rules:

- An occurrence belongs to one local date, and that date is its ``id``. Whoever acts on an
  occurrence stores the id, so it happens once however often the controller restarts.
- A time that the clock skips in spring (02:30 where 02:00 is followed by 03:00) happens as
  long after the change as it was meant to be after 02:00, so at 03:30.
- A time that comes twice in autumn happens the first time only.
- A date the zone never had (a move across the date line) has no occurrence.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo

from .model import BadConfig

DAY_NAMES = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
_LONG_DAY_NAMES = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
EVERY_DAY = frozenset(range(7))

# Far enough for a weekly time whose day the calendar skipped once.
_SEARCH_DAYS = 16


@dataclass(frozen=True)
class Occurrence:
    """One time a schedule comes round. ``end`` equals ``start`` unless it is a window."""
    id: str        # the local date it belongs to, 'YYYY-MM-DD'
    start: float
    end: float


@dataclass(frozen=True)
class Schedule:
    """A time of day on some days of the week; with ``until`` a window that ends at that time,
    on the next day if ``until`` is the earlier of the two."""
    at: time
    zone: ZoneInfo
    days: frozenset[int] = EVERY_DAY   # 0 is Monday, as in datetime.weekday()
    until: time | None = None

    def __post_init__(self) -> None:
        if not self.days or not self.days <= EVERY_DAY:
            raise BadConfig('A schedule needs at least one day of the week.')
        if self.until == self.at:
            raise BadConfig('A window cannot end at the time it starts.',
                            'Leave the end out for a single moment.')

    def next_after(self, now: float) -> Occurrence:
        """The first occurrence that starts later than ``now``."""
        # Yesterday counts: a time skipped just before midnight falls on the next date.
        first = self._local_date(now) - timedelta(days=1)
        for offset in range(_SEARCH_DAYS):
            found = self._on(first + timedelta(days=offset))
            if found and found.start > now:
                return found
        raise AssertionError('a schedule with a day in it always comes round')

    def latest(self, now: float) -> Occurrence:
        """The last occurrence that started at ``now`` or before."""
        today = self._local_date(now)
        for offset in range(_SEARCH_DAYS):
            found = self._on(today - timedelta(days=offset))
            if found and found.start <= now:
                return found
        raise AssertionError('a schedule with a day in it always comes round')

    def current(self, now: float) -> Occurrence | None:
        """The window that is open at ``now``, if one is."""
        found = self.latest(now)
        return found if now < found.end else None

    def due(self, now: float, catch_up_s: float, done: Collection[str] = ()) -> Occurrence | None:
        """The occurrence to act on now: the latest one, if its id is not in ``done`` and it is
        at most ``catch_up_s`` late or its window is still open.

        Never more than one, so a long outage or a wrong clock causes no burst. ``done`` is
        compared by equality: an id from a time when the clock was wrong and far ahead must not
        silence the schedule until that date.
        """
        found = self.latest(now)
        if found.id in done:
            return None
        return found if now - found.start <= catch_up_s or now < found.end else None

    def _local_date(self, now: float) -> date:
        return datetime.fromtimestamp(now, self.zone).date()

    def _on(self, day: date) -> Occurrence | None:
        if day.weekday() not in self.days or not self._exists(day):
            return None
        start = self._instant(day, self.at)
        if self.until is None:
            return Occurrence(day.isoformat(), start, start)
        last_day = day if self.until > self.at else day + timedelta(days=1)
        end = self._instant(last_day, self.until)
        if end <= start:
            # The clock change swallowed the window's start but not its end. Keep its length.
            end = start + (datetime.combine(last_day, self.until)
                           - datetime.combine(day, self.at)).total_seconds()
        return Occurrence(day.isoformat(), start, end)

    def _instant(self, day: date, at: time) -> float:
        # fold=0 is what gives both clock-change rules in the module's docstring.
        return datetime.combine(day, at, self.zone).timestamp()

    def _exists(self, day: date) -> bool:
        return self._local_date(self._instant(day, time(12))) == day


def split_by_day(start: float, end: float, zone: tzinfo | None) -> list[tuple[date, float, float]]:
    """``[start, end)`` cut at local midnight, as ``(day, from, to)`` in POSIX times, oldest first.
    ``zone`` None is the zone of this machine. A day a clock change lengthens or shortens keeps its
    real length, and no phantom day appears: the cuts are the local midnights themselves."""
    if end <= start:
        return []
    found: list[tuple[date, float, float]] = []
    day = datetime.fromtimestamp(start, zone).date()
    while start < end:
        stop = min(_midnight(day + timedelta(days=1), zone), end)
        if stop > start:
            found.append((day, start, stop))
        day += timedelta(days=1)
        start = stop
    return found


def _midnight(day: date, zone: tzinfo | None) -> float:
    return datetime.combine(day, time(0), zone).timestamp()


def parse_time(text: str) -> time:
    """'07:00' to a time of day."""
    found = re.fullmatch(r'([01]?\d|2[0-3]):([0-5]\d)', text.strip(), re.ASCII)
    if not found:
        raise BadConfig('is not a time of day', 'Write it as hours and minutes, for example "07:00".')
    return time(int(found[1]), int(found[2]))


def parse_days(names: Sequence[str]) -> frozenset[int]:
    """['mon', 'Friday'] to weekday numbers, Monday being 0."""
    days = set()
    for name in names:
        word = name.strip().lower()
        for known in (DAY_NAMES, _LONG_DAY_NAMES):
            if word in known:
                days.add(known.index(word))
                break
        else:
            raise BadConfig(f'names "{name}", which is not a day of the week', f'Use {", ".join(DAY_NAMES)}.')
    if not days:
        raise BadConfig('names no day', 'Leave it out for every day.')
    return frozenset(days)


def load_zone(name: str) -> ZoneInfo:
    """'Europe/Berlin' to the zone's rules, from the system's time zone data."""
    try:
        return ZoneInfo(name)
    except (LookupError, ValueError, OSError):
        raise BadConfig(f'is not a time zone this machine knows: "{name}"',
                        'Use a name such as "Europe/Berlin" or "America/New_York". If the name is '
                        'right, install the package tzdata.') from None
