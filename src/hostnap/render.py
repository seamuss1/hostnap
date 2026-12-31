"""What hostnap says, as text for people.

Data goes in and a text comes out: nothing here asks, waits or prints. The most important sentence
comes first, durations are words, and times are in the reader's own time zone. Colours only repeat
what the words say. Everything that others can choose, such as the name of a guest, passes through
``clean``, so that no name can move the cursor or hide a line.
"""
from __future__ import annotations

import re
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from difflib import get_close_matches

from .claims import ClaimStatus
from .client import (
    AnswerLine,
    BackupRun,
    BackupStatus,
    BackupWindow,
    EventLine,
    IdleGuest,
    IdleStatus,
    ReasonLine,
    Status,
    TrafficLine,
    UsageReport,
)
from .config import Shown, format_bytes
from .model import Kind, Lease, Mode, Phase, Power
from .store import CAUSES, Severity
from .web.page import (
    ANSWERS,
    FRONTS,
    RUNS,
    about_drill,
    drilling,
    outdated,
    said,
    sentence,
    unseen,
    when,
    who_asked,
)

MINUTE, HOUR, DAY = 60, 3600, 86400
NARROW = 40                     # below this many columns a text is not indented any more
MOST_REASONS = 5                # in "status"; "why" shows all of them

OBSERVE = 'OBSERVE: will not switch anything off.'
DRILL = 'DRILL: switches the host off and wakes it again. Apart from that, hostnap only observes.'

_STYLES = {'strong': '1', 'soft': '2', 'red': '31', 'green': '32', 'yellow': '33', 'blue': '36'}
_KINDS = {Kind.IN_USE: ('in use', 'blue'), Kind.UNSAFE: ('not safe', 'red'), Kind.JOB: ('working', 'blue'),
          Kind.FAULT: ('broken', 'yellow')}
_BECAUSE = {Kind.IN_USE: 'it is in use', Kind.UNSAFE: 'switching it off would not be safe now',
            Kind.JOB: 'it still has work to do', Kind.FAULT: 'something is broken'}
# Reasons that delay a sleep although nothing works on the host, by their key.
_WAITING = {'wake-soon': 'it is needed again soon', 'sleep-limit': 'it has slept often enough for one day',
            'drain-backoff': 'its last sleep came to nothing and hostnap waits before it tries again',
            'drain-pause': 'a task has just interrupted its sleep'}
_ENDS = {Kind.IN_USE: 'counts for as long as it lasts', Kind.UNSAFE: 'counts for as long as it lasts',
         Kind.JOB: 'delays sleep until it is done', Kind.FAULT: 'counts for a limited time'}
_HELP = {'pause': 'End it with "hostnap resume".', 'lease': 'See "hostnap lease list".',
         'claim': 'See "hostnap claim list".'}
_CLAIMS = {'granted': 'has it', 'preparing': 'is next', 'queued': 'waits', 'released': 'gave it back',
           'expired': 'has ended', 'failed': 'failed'}
_RESULTS = {'ok': ('all backups made', 'green'), 'partial': ('some backups missing', 'red'),
            'failed': ('no backup made', 'red'), 'abandoned': ('given up', 'red'),
            'missed': ('did not open', 'red'), '': ('open', 'blue')}


@dataclass(frozen=True)
class Look:
    """How to write. ``width`` 0 breaks no lines, for files and pipes. ``zone`` None is the zone of
    this machine."""
    width: int = 0
    colour: bool = False
    zone: tzinfo | None = None

    def paint(self, text: str, style: str) -> str:
        return f'\x1b[{_STYLES[style]}m{text}\x1b[0m' if self.colour and style and text else text


# --- words ----------------------------------------------------------------------------------------

def clean(text: str) -> str:
    """One line without anything that a terminal would obey."""
    return ''.join(one if one.isprintable() else ' ' if one in '\n\t\r' else '\N{REPLACEMENT CHARACTER}'
                   for one in text)


def clean_lines(text: str) -> str:
    """The same for a text of several lines. They are not broken, because some are commands to copy."""
    return '\n'.join(clean(line) for line in text.split('\n'))


def span(seconds: float) -> str:
    """'45 seconds', '12 minutes', '3 hours 5 minutes', '2 days 4 hours'."""
    seconds = max(0.0, seconds)
    if seconds < 90:
        return count(round(seconds), 'second')
    minutes = round(seconds / MINUTE)
    if minutes < 60:
        return count(minutes, 'minute')
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return count(hours, 'hour') + (f' {count(minutes, "minute")}' if minutes else '')
    days, hours = divmod(round(seconds / HOUR), 24)
    return count(days, 'day') + (f' {count(hours, "hour")}' if hours else '')


def count(number: int, what: str) -> str:
    return f'{number} {what}{"" if number == 1 else "s"}'


# --- layout ---------------------------------------------------------------------------------------

class Sheet:
    """Lines of text under each other, broken at the width of the reader."""

    def __init__(self, look: Look) -> None:
        self._look = look
        self._lines: list[str] = []

    def __str__(self) -> str:
        return '\n'.join(self._lines).strip('\n')

    def gap(self) -> None:
        self._lines.append('')

    def heading(self, text: str) -> None:
        self.gap()
        self.put(text, style='strong')

    def put(self, text: str, *, style: str = '', lead: str = '', lead_style: str = '', indent: int = 0,
            hang: int = 0) -> None:
        """A paragraph. ``lead`` stands before its first line; the text begins ``hang`` columns after
        the indent, on every line. A lead without room next to it gets a line of its own."""
        width = self._look.width
        if width and (width < NARROW or indent + hang > width // 2):
            if lead:
                self._lines.append(self._look.paint(clean(lead).rstrip(), lead_style))
            lead, hang, indent = '', 0, 0 if width < NARROW else indent + 2
        text, lead = clean(text), clean(lead)
        lines = [text]
        if width:
            lines = textwrap.wrap(text, max(10, width - indent - hang), break_long_words=False,
                                  break_on_hyphens=False) or ['']
        for number, line in enumerate(lines):
            before = self._look.paint(lead, lead_style) + ' ' * (hang - len(lead)) if number == 0 \
                else ' ' * hang
            self._lines.append(f'{" " * indent}{before}{self._look.paint(line, style)}'.rstrip())

    def facts(self, facts: Sequence[tuple[str, str]]) -> None:
        hang = max((len(name) for name, _ in facts), default=0) + 3
        for name, value in facts:
            self.put(value, lead=name, lead_style='soft', hang=hang)

    def table(self, rows: Sequence[Sequence[str]], names: Sequence[str] = ()) -> None:
        """Columns as wide as their longest entry. Only the last one is broken into lines."""
        every = [names, *rows] if names else rows
        widths = [max(len(clean(one)) for one in column) for column in zip(*every, strict=True)]
        for row in every:
            style = 'soft' if row is names else ''
            lead = '  '.join(clean(one).ljust(width) for one, width in zip(row[:-1], widths[:-1],
                                                                           strict=True))
            self.put(row[-1], lead=lead, lead_style=style, hang=len(lead) + 2, style=style)


def flow(text: str, look: Look) -> str:
    """A text that has its lines already, broken where they are too long. What goes on in the next
    line stands under the words it belongs to."""
    sheet = Sheet(look)
    for line in text.splitlines():
        found = re.match(r'( *)((?:\S+ {2,})?)(.*)', line)
        assert found is not None
        sheet.put(found[3], lead=found[2].rstrip(), indent=len(found[1]), hang=len(found[2]))
    return str(sheet)


# --- the state ------------------------------------------------------------------------------------

def _need(name: str) -> str:
    """What a planned wake is for."""
    kind, _, rest = name.partition(':')
    return f'for the {"backup window" if kind == "backup" else "schedule"} "{rest}"'


def _in(at: float, now: float) -> str:
    return f'in {span(at - now)}' if at - now >= 1 else 'at any moment'


def lead(status: Status, zone: tzinfo | None) -> str:
    """The one sentence, or two, that somebody needs who reads nothing else."""
    host, phase, now = status.host, status.phase, status.now
    if not status.ticking or status.failing:
        title = f'hostnap cannot check {host} at the moment' if status.ticking else unseen(status)
        return f'{title}. {outdated(status, zone)}'
    if (drill := about_drill(status)) is not None:
        return f'{drill[0]}. {drill[1]}'.rstrip()
    if phase is Phase.AWAKE:
        return _awake(status, zone)
    if phase is Phase.ASLEEP:
        if status.last_failure:
            return f'{host} is off, and the last attempt to wake it failed. {sentence(status.last_failure)}'
        if status.cause == 'external':
            return f'{host} switched off unexpectedly. {sentence(status.power.text)}'.rstrip()
        if status.cause == 'found':
            return f'hostnap found {host} switched off. {sentence(status.power.text)}'.rstrip()
        if status.demands:      # the engine has not looked since
            return f'{host} is asleep, and is about to be woken.'
        since = f'{host} has been asleep since {when(status.since, now, zone)} ({span(now - status.since)})'
        if status.next_wake is None:
            return f'{since}. No wake is planned: it sleeps until somebody needs it.'
        return (f'{since}. It wakes at {when(status.next_wake.at, now, zone)} '
                f'{_need(status.next_wake.source)}.')
    if phase is Phase.WAKING:
        return f'{host} {"has not woken up yet" if status.last_failure else "is waking up"}. {status.step}'
    if phase is Phase.DRAINING:
        return f'{host} is going to sleep. {status.step}'
    if phase is Phase.POWERING_OFF:
        return f'{host} is switching off. {status.step}'
    if phase is Phase.RESTORING:
        return f'{host} stays on, because its sleep was interrupted. {status.step}'
    return f'It is not known whether {host} is on. {status.power.text}'


def _awake(status: Status, zone: tzinfo | None) -> str:
    host, now = status.host, status.now
    counting = [one for one in status.reasons if one.counts]
    found = next((one for one in counting if not one.settling), None)
    if status.virtual_sleep is not None:
        return (f'{host} is on, but it is not used. If hostnap were armed, {host} would have been asleep '
                f'since {when(status.virtual_sleep, now, zone)}.')
    if found is not None:
        return f'{host} is on because {_WAITING.get(found.key, _BECAUSE[found.kind])}.'
    if counting:
        return f'{host} is on, and hostnap is still finding out whether it is in use.'
    if status.idle.sleeps_at is None:
        return f'{host} is on, and nothing keeps it awake.'
    at = max(status.idle.sleeps_at, now)
    verb = 'would go' if status.mode is Mode.OBSERVE else 'goes'
    return (f'{host} is on, but it is not used. It {verb} to sleep at {when(at, now, zone)}, '
            f'{_in(at, now)}, if that stays so.')


def _begin(status: Status, look: Look) -> Sheet:
    sheet = Sheet(look)
    if status.mode is Mode.OBSERVE:
        sheet.put(DRILL if drilling(status) else OBSERVE, style='yellow')
        sheet.gap()
    old = not status.ticking or status.failing
    trouble = old or status.phase is Phase.UNKNOWN or \
        (status.phase is Phase.ASLEEP and (bool(status.last_failure) or status.cause == 'external'))
    sheet.put(lead(status, look.zone), style='red' if trouble else 'strong')
    if status.problem:
        sheet.put(status.problem, style='red')
    if old:
        sheet.put(f'The last thing known: {status.step}')
        sheet.put('Look at the service with "systemctl status hostnapd" and "journalctl -u hostnapd".')
    if status.phase is Phase.ASLEEP and status.power.reason == 'presumed_off':
        sheet.put(f'Nothing here can measure the power of {status.host}. It counts as off, because it has '
                  'been silent since hostnap shut it down.')
    return sheet


def _counting(status: Status) -> list[ReasonLine]:
    """What keeps the host on. A measurement that has only begun comes after what is known."""
    return sorted((one for one in status.reasons if one.counts), key=lambda one: one.settling)


def _add_reason(sheet: Sheet, one: ReasonLine, now: float, zone: tzinfo | None, *, full: bool) -> None:
    word, style = ('checking', 'soft') if one.settling else _KINDS[one.kind]
    lasted = span(now - one.since)
    if one.settling:
        age = f'For {lasted}. It is over as soon as this has been measured.'
    elif not one.counts:
        age = f'For {lasted}. It no longer keeps the host on.'
    elif one.kind is Kind.FAULT and one.until is not None:
        age = (f'For {lasted}. It counts until {when(one.until, now, zone)}, {_in(one.until, now)}, and is '
               'reported then.')
    elif one.until is not None:
        age = f'For {lasted}, until {when(one.until, now, zone)}, {_in(one.until, now)}.'
    else:
        age = f'For {lasted}. It {_ENDS[one.kind]}.' if full else f'For {lasted}.'
    tip = _HELP.get(one.key.partition(':')[0], '') if full else ''
    sheet.put(sentence(said(one.text)), lead=word, lead_style=style, indent=2, hang=10)
    sheet.put(f'{age} {tip}'.rstrip(), style='soft', indent=2, hang=10)


def _countdown(idle: IdleStatus) -> str:
    if idle.for_s is None:
        return f'not yet; {span(idle.needed_s)} are needed'
    # In whole minutes that have passed, like the page: "30 of 30 minutes" would not be true a moment before.
    done_s = min(idle.for_s, idle.needed_s)
    return f'{span(done_s if done_s < 2 * MINUTE else done_s // MINUTE * MINUTE)} of {span(idle.needed_s)}'


def why(status: Status, look: Look) -> str:
    """Everything that keeps the host on, or why it is off, and nothing else."""
    sheet, now, zone = _begin(status, look), status.now, look.zone
    counting = _counting(status)
    passed = [one for one in status.reasons if not one.counts]
    if status.phase in (Phase.ASLEEP, Phase.WAKING):
        for who in who_asked(status):
            sheet.put(who)
        return str(sheet)
    if counting:
        sheet.heading('Why it is on' if status.phase is Phase.AWAKE else 'What speaks against sleeping')
        for one in counting:
            _add_reason(sheet, one, now, zone, full=True)
    if passed:
        sheet.heading('Broken, but passed over')
        for one in passed:
            _add_reason(sheet, one, now, zone, full=True)
    if status.phase is Phase.AWAKE:
        sheet.gap()
        hurried = _hurried(status)
        facts = [] if hurried else [('Time without use', _countdown(status.idle))]
        if status.next_wake is not None:
            facts.append(('Next planned wake', _next_wake(status, zone)))
        sheet.facts(facts)
        if not hurried and any(one.kind is not Kind.JOB and not one.settling for one in counting):
            sheet.put('When all of this is over, the whole time without use has to pass.', style='soft')
    return str(sheet)


def _hurried(status: Status) -> bool:
    """A drill and "sleep now" do not wait for the time without use."""
    return drilling(status) or (status.sleep_request is not None and status.sleep_request.state == 'waiting')


def _next_wake(status: Status, zone: tzinfo | None) -> str:
    assert status.next_wake is not None
    return f'{when(status.next_wake.at, status.now, zone)}, {_need(status.next_wake.source)}'


def status(state: Status, look: Look) -> str:
    """The whole picture on one screen."""
    sheet, now, zone = _begin(state, look), state.now, look.zone
    on = state.phase not in (Phase.ASLEEP, Phase.WAKING)
    for who in [] if on else who_asked(state):
        sheet.put(who)
    reasons = _counting(state) if on else []
    if reasons:
        sheet.gap()
        for one in reasons[:MOST_REASONS]:
            _add_reason(sheet, one, now, zone, full=False)
        if len(reasons) > MOST_REASONS:
            sheet.put(f'And {count(len(reasons) - MOST_REASONS, "more reason")}: "hostnap why" shows all.',
                      indent=2)
    if state.alerts:
        sheet.heading('Needs your attention')
        for alert in state.alerts:
            sheet.put(f'{sentence(alert.text)} (since {when(alert.since, now, zone)})', lead='!',
                      lead_style='red', indent=2, hang=3)
    if state.idle_guests:
        sheet.gap()
        for guest in state.idle_guests:
            sheet.put(_idle_line(guest))
    sheet.gap()
    sheet.facts(_facts(state, zone, on))
    return str(sheet)


def _idle_line(one: IdleGuest) -> str:
    """One guest of the idle-stop policy, as a line of the status screen."""
    who = f'{one.name} ({one.vmid})' if one.name else f'Guest {one.vmid}'
    if one.state == 'asked':
        return f'{who} was asked to shut down.'
    if one.why:
        return f'{who} keeps running: {one.why}'
    assert one.idle_s is not None, 'a quiet guest has been measured'
    return (f'{who} has not been used for {span(one.idle_s)}; '
            f'hostnap asks it to shut down after {span(one.window_s)}.')


def _facts(state: Status, zone: tzinfo | None, on: bool) -> list[tuple[str, str]]:
    now = state.now
    facts = []
    if state.phase is Phase.AWAKE and not _hurried(state):
        facts.append(('Without use', _countdown(state.idle)))
    power = {Power.ON: 'on', Power.OFF: 'off', Power.UNKNOWN: 'not known'}[state.power.state]
    facts.append(('Power', power if state.power.watts is None else f'{power}, {state.power.watts:.0f} W'))
    if state.phase is not Phase.ASLEEP:
        facts.append(('On since' if state.phase is Phase.AWAKE else 'Since', when(state.since, now, zone)))
        if state.last_asleep is not None:
            facts.append(('Last asleep', when(state.last_asleep, now, zone)))
        if state.next_wake is not None:
            facts.append(('Next wake', _next_wake(state, zone)))
    facts.append(('Sleeps', f'{state.sleeps_today or "none"} in the last 24 hours'))
    if on and state.guests:
        groups: dict[str, list[str]] = {}
        for guest in state.guests:
            groups.setdefault(guest.status, []).append(guest.name or f'guest {guest.vmid}')
        facts.append(('Guests', '; '.join(f'{name}: {", ".join(groups[name])}' for name in sorted(groups))))
    if not on:
        facts += [('Kept for later', f'{lease.owner}: {lease.reason}, '
                                     f'until {_end(lease.expires, now, zone)}') for lease in state.leases]
    facts += [('Graphics card', _claim(one, now, zone)) for one in state.claims]
    if backup := _backup_fact(state.backup, now, zone):
        facts.append(('Backups', backup))
    if state.fronts:
        facts.append(('Wake fronts', '; '.join(
            f'{one.name}: {FRONTS.get(one.state, one.state) if one.ok else one.problem}'
            for one in state.fronts)))
    if state.answer:
        facts.append(('Answered addresses', '; '.join(_answer(one) for one in state.answer)))
    if state.sleep_request is not None and state.sleep_request.state in ('waiting', 'running'):
        facts.append(('Sleep now', f'asked for by {state.sleep_request.who}. {state.sleep_request.note}'))
    if state.drill is not None and drilling(state):
        rounds = f', round {state.drill.round} of {state.drill.rounds}' if state.drill.rounds > 1 else ''
        waits = 'waiting' if state.drill.state == 'waiting' else 'under way'
        facts.append(('Drill', f'{waits}{rounds}. {state.drill.note}'.rstrip()))
    elif state.mode is Mode.OBSERVE:
        facts.append(('Next step', _next_step(state)))
    return facts


def _next_step(state: Status) -> str:
    if state.drill is None:
        return 'run "hostnap drill" at a moment when the host may go down for some minutes'
    if state.drill.state != 'passed':
        step = f'the last drill failed: {sentence(state.drill.note)} Repair that, then run '
        return step + ('"hostnap arm", because the drill before it still counts' if state.drill.counts
                       else '"hostnap drill" again')
    if not state.drill.counts:
        return 'the power settings have changed since the last drill, so run "hostnap drill" again'
    if state.virtual_sleep is not None:
        return f'the drill has passed, and {state.host} would be asleep now. Run "hostnap arm"'
    return (f'the drill has passed. Once the host has been unused for {span(state.idle.needed_s)}, run '
            '"hostnap arm"')


def _end(at: float | None, now: float, zone: tzinfo | None) -> str:
    return 'it is resumed' if at is None else when(at, now, zone)


def _claim(one: ClaimStatus, now: float, zone: tzinfo | None) -> str:
    claim = one.claim
    text = f'{", ".join(claim.gpus)}: {claim.owner} {_CLAIMS.get(claim.state, claim.state)}'
    until = f'until {when(claim.expires, now, zone)}'
    return f'{text} {until}' if claim.state == 'granted' else f'{text}. {sentence(one.note)}'.rstrip()


def _answer(one: AnswerLine) -> str:
    """One claimed address, as a line of the status screen."""
    who = one.address if one.guest is None else f'{one.address} (guest {one.guest})'
    if one.problem:
        return f'{who}: {one.problem}'
    if one.state == 'held' and one.lease_left_s is not None:
        return f'{who}: answered for, {span(one.lease_left_s)} of the lease left'
    return f'{who}: {ANSWERS.get(one.state, one.state)}'


def answer(lines: Sequence[AnswerLine], look: Look) -> str:
    """The addresses hostnap answers for, as "hostnap answer status" shows them."""
    if not lines:
        return flow('hostnap is not answering for any address. It answers for an address while its '
                    'owner is proven off, and gives it back before the owner comes on.', look)
    return flow('\n'.join(_answer(one) for one in lines), look)


def _backup_fact(backup: BackupStatus, now: float, zone: tzinfo | None) -> str:
    parts = [f'"{one.name}" is {"open" if one.state != "closed" else "still watched"}, '
             f'{sum(run.state == "ok" for run in one.runs)} of {len(one.runs)} made' for one in backup.open]
    missing = [one.job for one in backup.last_good if one.at is None]
    if missing:
        parts.append(f'no good one known yet of {", ".join(missing)}')
    if backup.next_opening is not None:
        parts.append(f'next window at {when(backup.next_opening, now, zone)}')
    return '; '.join(parts)


# --- lists ----------------------------------------------------------------------------------------

def leases(found: Sequence[Lease], now: float, look: Look) -> str:
    if not found:
        return 'There is no lease, and sleeping is not paused.'
    sheet = Sheet(look)
    sheet.table([('(pause)' if one.kind == 'pause' else one.id, one.owner, _end(one.expires, now, look.zone),
                  one.reason) for one in found], ('ID', 'OWNER', 'UNTIL', 'REASON'))
    return str(sheet)


def claims(found: Sequence[ClaimStatus], now: float, look: Look) -> str:
    if not found:
        return 'Nobody has or wants a graphics card.'
    sheet = Sheet(look)
    sheet.table([(one.claim.id, ', '.join(one.claim.gpus), one.claim.owner, one.claim.state,
                  when(one.claim.expires, now, look.zone),
                  f'{sentence(one.claim.reason)} {one.note}' if one.note else one.claim.reason)
                 for one in found], ('ID', 'CARDS', 'OWNER', 'STATE', 'UNTIL', 'REASON'))
    return str(sheet)


def backup_status(backup: BackupStatus, now: float, look: Look) -> str:
    sheet = Sheet(look)
    for window in backup.open:
        _add_window(sheet, window, now, look.zone, every_run=True)
    if not (backup.open or backup.last_good or backup.next_opening is not None):
        return 'No backup window is set up.'
    if backup.last_good:
        sheet.heading('Last good backup')
        sheet.table([(f'  {one.window}', one.job, 'none known' if one.at is None else
                      f'{when(one.at, now, look.zone)} ({span(now - one.at)} ago)')
                     for one in backup.last_good])
    if backup.next_opening is not None:
        sheet.gap()
        sheet.put(f'The next window opens at {when(backup.next_opening, now, look.zone)}.')
    return str(sheet)


def backup_history(windows: Sequence[BackupWindow], now: float, look: Look) -> str:
    if not windows:
        return 'No backup window has opened yet.'
    sheet = Sheet(look)
    for window in windows:
        _add_window(sheet, window, now, look.zone, every_run=False)
    return str(sheet)


def _add_window(sheet: Sheet, window: BackupWindow, now: float, zone: tzinfo | None, *,
                every_run: bool) -> None:
    """``every_run``: also those that went well."""
    words, style = _RESULTS.get(window.result, (window.result, ''))
    made = sum(run.state == 'ok' for run in window.runs)
    sheet.put(f'{window.name}: {words}, {made} of {len(window.runs)}. Opened at '
              f'{when(window.opened, now, zone)}.', lead=window.date, lead_style=style, hang=14)
    for run in window.runs:
        if every_run or run.state != 'ok':
            sheet.put(backup_run(run), indent=4)


def backup_run(run: BackupRun) -> str:
    guest = '' if run.guest is None else f' (guest {run.guest})'
    proof = ', but only its exit code says so' if run.state == 'ok' and run.proof == 'exit-code-only' else ''
    return f'{run.job}{guest}: {RUNS.get(run.state, run.state)}{proof}. {run.note}'.rstrip()


def settings(found: Sequence[Shown], look: Look) -> str:
    """Every setting, by table, and where its value comes from."""
    origins = {'file': '', 'default': '(default)', 'derived': '(worked out)'}
    tables: dict[str, list[Shown]] = {}
    for one in found:
        tables.setdefault(one.path.rpartition('.')[0], []).append(one)
    sheet = Sheet(look)
    for table, rows in tables.items():
        sheet.heading(table)
        width = max(len(one.path.rpartition('.')[2]) for one in rows)
        for one in rows:
            origin = origins.get(one.origin, f'(from {one.origin})')
            sheet.put(f'{one.value}  {origin}'.rstrip(), lead=one.path.rpartition('.')[2], indent=2,
                      hang=width + 2, style='' if one.origin == 'file' else 'soft')
    return str(sheet)


# --- events and the diary -------------------------------------------------------------------------

class DayBook:
    """Lines with a time of day, and a heading for each new day. It gives them out one by one, so
    that somebody can follow."""

    def __init__(self, look: Look, *, seconds: bool = True) -> None:
        self._look = look
        self._clock = '%H:%M:%S' if seconds else '%H:%M'
        self._day = ''

    def add(self, at: float, text: str, severity: Severity = Severity.INFO) -> str:
        """``severity``: an alert gets an exclamation mark, a notice only a colour."""
        moment = datetime.fromtimestamp(at, self._look.zone)
        mark = '!' if severity is Severity.ALERT else ' '
        style = {Severity.ALERT: 'red', Severity.NOTICE: 'yellow', Severity.INFO: 'soft'}[severity]
        clock = moment.strftime(self._clock)
        sheet = Sheet(self._look)
        sheet.put(said(text), lead=f'{clock} {mark}', lead_style=style, indent=2, hang=len(clock) + 3)
        day = f'{moment:%A} {moment.day} {moment:%B %Y}'
        if day == self._day:
            return str(sheet)
        before, self._day = '\n' if self._day else '', day
        return f'{before}{self._look.paint(day, "strong")}\n{sheet}'


def events(found: Iterable[EventLine], look: Look, cause: str = '') -> str:
    """``cause``: the only kind that was asked for."""
    book = DayBook(look)
    return '\n'.join(book.add(one.at, one.text, one.severity) for one in found) or _no_events(cause)


def _no_events(cause: str) -> str:
    if not cause:
        return 'There are no events here.'
    if cause in CAUSES:
        return f'There is no event of the kind "{clean(cause)}".'
    near = get_close_matches(cause, CAUSES, 1)
    return f'hostnap knows no events of the kind "{clean(cause)}".' + (
        f' Did you mean "{near[0]}"?' if near else '')


# --- the report -----------------------------------------------------------------------------------

_KEYS = {'': 'nothing: the time without use has to pass', 'demand': 'somebody had asked for it',
         'pause': 'sleeping was paused', 'lease': 'somebody held a lease',
         'claim': 'somebody had claimed a graphics card', 'backup': 'backups ran',
         'backup-window': 'a backup window was open', 'backup-silent': 'a backup could not be asked',
         'traffic': '{} was in use', 'traffic-settling': 'the traffic of {} was not measured yet',
         'guest-on-demand': '{} was running', 'guest-unlisted': '{} was running and is not listed',
         'guest-tag': '{} has the tag to stay awake', 'front': 'a client of the wake front {}',
         'wake-soon': 'a planned wake was near', 'sleep-limit': 'it had slept often enough for one day',
         'drain-backoff': 'the last sleep had come to nothing', 'check': 'your check {} found it busy',
         'power-unknown': 'its power state was not known', 'wake-unproven': 'no drill had passed'}


def _reason_words(key: str, names: Mapping[str, str]) -> str:
    kind, _, rest = key.partition(':')
    if kind in _KEYS:
        return _KEYS[kind].format(names.get(rest, f'guest {rest}' if rest.isdecimal() else f'"{rest}"'))
    return key.replace('-', ' ').replace(':', ' ')


def report(found: UsageReport, look: Look) -> str:
    total = sum(found.phases_s.values())
    if total <= 0:
        return 'There is nothing to report yet. hostnap has only just begun to watch.'
    sheet = Sheet(look)
    asleep, virtual = found.phases_s.get('asleep', 0.0), found.phases_s.get('virtual-sleep', 0.0)
    slept = f'slept for {span(asleep)} in {count(found.sleeps, "sleep")}' if asleep else 'did not sleep'
    sheet.put(f'In {span(found.until - found.since)} the host {slept}.', style='strong')
    if virtual or found.would_sleeps:
        sheet.put(f'While hostnap only observed, it would have slept for {span(virtual)} in '
                  f'{count(found.would_sleeps, "sleep")}.')
    if total < 0.9 * (found.until - found.since):
        sheet.put(f'hostnap has records of {span(total)} of this time.', style='soft')
    if found.used_early:
        sheet.put(f'{count(found.used_early, "sleep")} ended within 15 minutes because somebody needed the '
                  'host. If that happens often, "idle" in [host.sleep] is too short.', style='yellow')
    sheet.heading('Where the time went')
    words = {'virtual-sleep': 'on, would have slept', 'awake': 'on', 'powering_off': 'switching off',
             'unknown': 'on or off, not known', 'draining': 'going to sleep', 'waking': 'waking up'}
    for phase, seconds in sorted(found.phases_s.items(), key=lambda item: -item[1]):
        _add_share(sheet, words.get(phase, phase), seconds, total)
    names = {str(one.vmid): one.name or f'guest {one.vmid}' for one in found.traffic}
    if found.days:
        sheet.heading('Day by day')
        for one in found.days:
            top = sorted(one.reasons.items(), key=lambda item: -item[1])[:3]
            why = ', '.join(_reason_words(key, names) for key, seconds in top if seconds >= MINUTE)
            sheet.put(f'{one.day}  off {one.off_s / HOUR:4.1f} h  on {one.on_s / HOUR:4.1f} h  '
                      f'unlogged {one.unlogged_s / HOUR:4.1f} h' + (f'  {why}' if why else ''))
        if any(one.unlogged_s for one in found.days):
            sheet.put('Unlogged is the time in which hostnap did not run, or did not know whether the '
                      'host was on. It counts as neither on nor off.', style='soft')
    awake = [(key, seconds) for key, seconds in sorted(found.awake_for_s.items(), key=lambda item: -item[1])
             if seconds >= MINUTE]
    if awake:
        sheet.heading('What kept it on')
        for key, seconds in awake[:8]:
            _add_share(sheet, _reason_words(key, names), seconds, total)
    _add_limits(sheet, found.traffic)
    return str(sheet)


def _add_share(sheet: Sheet, what: str, seconds: float, total: float) -> None:
    lasted = f'{seconds / HOUR:6.1f} h  ' if seconds >= HOUR else (
        f'{seconds / MINUTE:6.0f} min' if seconds >= MINUTE else '   < 1 min')
    sheet.put(what, lead=f'{lasted} {100 * seconds / total:3.0f} %', indent=2, hang=18)


def _add_limits(sheet: Sheet, traffic: Sequence[TrafficLine]) -> None:
    fitting = [one for one in traffic if one.suggested is not None]
    if fitting:
        sheet.heading('Traffic limits that do not fit')
    for one in fitting:
        quietest = 0.0 if one.quietest is None else one.quietest / 1024
        sheet.put(f'{one.name or f"Guest {one.vmid}"} is never below {quietest:.0f} KiB/s, so its limit of '
                  f'{format_bytes(one.limit)}/s keeps the host on for ever. If nobody uses it then, write '
                  f'traffic_limit = "{format_bytes(one.suggested or 0)}/s" for guest {one.vmid}.', indent=2)
