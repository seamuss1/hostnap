"""``GET /``: the state of the host on one page, for reading only.

The page is complete without its script, which only fetches it again every few seconds and puts the
new content in place of the old. It has no buttons, loads nothing from elsewhere, and its policy
forbids the browser everything that it does not need, so a hostile guest name stays a name even if
the escaping had a mistake.
"""
from __future__ import annotations

import html
import re
import secrets
from collections.abc import Iterable, Sequence
from datetime import datetime, tzinfo
from importlib import resources
from typing import Protocol

from ..client import AnswerLine, BackupRun, ReasonLine, Status
from ..model import Kind, Mode, Phase, Power, Role

Headers = tuple[tuple[str, str], ...]

_KINDS = {Kind.IN_USE: 'In use', Kind.UNSAFE: 'Not safe', Kind.JOB: 'Working', Kind.FAULT: 'Broken'}
_ROLES = {Role.SERVICE: 'sleeps with the host', Role.ON_DEMAND: 'in use while it runs',
          Role.IGNORE: 'not looked at', None: 'not configured'}
_BECAUSE = {Kind.IN_USE: 'it is in use', Kind.UNSAFE: 'switching it off would not be safe',
            Kind.JOB: 'it still has work to do', Kind.FAULT: 'something is broken'}
_CLAIMS = {'granted': 'has the card', 'preparing': 'is being prepared', 'queued': 'waits in the queue'}

# Words for the states of backups and wake fronts, also for the command line. A front that has not been
# used for a while does not know how its service is, and that is no trouble.
RUNS = {'ok': 'made', 'failed': 'failed', 'skipped': 'skipped', 'lost': 'out of sight', 'waiting': 'waits',
        'starting': 'starts', 'running': 'runs', 'stopping': 'is asked to stop'}
FRONTS = {None: 'listening', 'unchecked': 'listening', 'ready': 'ready', 'asleep': 'asleep',
          'waking': 'waking up', 'busy': 'waiting', 'failed': 'failed', 'unavailable': 'no answer'}
# Words for the states of the addresses hostnap answers for, also for the command line.
ANSWERS = {'idle': 'not claimed', 'probing': 'checking', 'waiting': 'checking',
           'held': 'answered for', 'backoff': 'keeping away'}


# --- in words -------------------------------------------------------------------------------------

class _HasState(Protocol):
    @property
    def state(self) -> str: ...


class _Drilled(Protocol):
    """What the answers of the API and the engine's own snapshot have in common."""
    @property
    def host(self) -> str: ...
    @property
    def phase(self) -> Phase: ...
    @property
    def step(self) -> str: ...
    @property
    def last_failure(self) -> str: ...
    @property
    def drill(self) -> _HasState | None: ...


def drilling(status: _Drilled) -> bool:
    return status.drill is not None and status.drill.state in ('waiting', 'running')


def about_drill(status: _Drilled) -> tuple[str, str] | None:
    """What a drill does to the host just now: a title and what follows it. Everything that says how the
    host is asks here first, because a host that is off for a drill comes back in a moment and not at its
    next planned wake. None if no drill is under way, and if the host is off for another reason."""
    if not drilling(status):
        return None
    assert status.drill is not None
    host, running = status.host, status.drill.state == 'running'
    if status.phase is Phase.AWAKE and not running:
        return (f'{host} is on, and a drill begins as soon as it is free',
                f'The drill switches {host} off and then wakes it again.')
    # A request that failed on the way down is asked again and changes nothing about the drill. Only a host
    # that is off after a failed wake does not come back "in a moment".
    if not running or (status.phase is Phase.ASLEEP and status.last_failure):
        return None
    wakes = (f'{host} has not woken up from the drill yet' if status.last_failure
             else f'The drill wakes {host} again')
    titles = {Phase.DRAINING: f'{host} is going down for a drill, which wakes it again',
              Phase.POWERING_OFF: f'{host} is switching off for a drill, which wakes it again',
              Phase.ASLEEP: f'{host} is off for a drill, which wakes it again in a moment',
              Phase.WAKING: wakes}
    if status.phase not in titles:
        return None
    return titles[status.phase], '' if status.phase is Phase.ASLEEP else status.step


def headline(status: Status, zone: tzinfo | None) -> str:
    """The whole state in one or two sentences."""
    title, more = _headline(status, zone)
    return f'{title}. {more}'.strip()


def _headline(status: Status, zone: tzinfo | None) -> tuple[str, str]:
    host, phase = status.host, status.phase
    if not status.ticking or status.failing:
        title = f'hostnap cannot check {host} at the moment' if status.ticking else unseen(status)
        return title, f'{outdated(status, zone)} Look at the log of the hostnapd service.'
    if (drill := about_drill(status)) is not None:
        return drill
    if phase is Phase.AWAKE:
        return _awake(status, zone)
    if phase is Phase.ASLEEP:
        return _asleep(status, zone)
    if phase is Phase.WAKING and status.last_failure:
        return f'{host} has not woken up yet', status.step      # which says that hostnap goes on trying
    if phase is Phase.WAKING:
        return f'{host} is waking up', f'{"".join(who_asked(status)[:1])} {status.step}'.strip()
    if phase is Phase.DRAINING:
        return f'{host} is going to sleep', status.step
    if phase is Phase.POWERING_OFF:
        return f'{host} is switching off', status.step
    if phase is Phase.RESTORING:
        return f'{host} stays on, because its sleep was interrupted', status.step
    return f'It is not known whether {host} is on', status.power.text


def unseen(status: Status) -> str:
    """For a hostnap that hangs."""
    since = status.at if status.looked_at is None else status.looked_at
    return f'hostnap has not looked at {status.host} for {_span(abs(status.now - since))}'


def outdated(status: Status, zone: tzinfo | None) -> str:
    """How old the rest is if the last look failed or never ended."""
    if status.looked_at is None:
        return f'It has not seen {status.host} since it was started.'
    return f'All that it says is from {when(status.looked_at, status.now, zone)} and may be out of date.'


def _awake(status: Status, zone: tzinfo | None) -> tuple[str, str]:
    host, counting = status.host, [one for one in status.reasons if one.counts]
    observing = status.mode is Mode.OBSERVE
    if status.virtual_sleep is not None:
        since = when(status.virtual_sleep, status.now, zone)
        return (f'{host} is on, but would have been asleep since {since}',
                'hostnap only observes and switches nothing off.')
    if counting:
        found = next((one for one in counting if not one.settling), None)
        if found is None:
            return (f'{host} is on, and hostnap is still finding out whether it is in use',
                    sentence(counting[0].text))
        more = {0: '', 1: ' There is one more reason.'}.get(
            len(counting) - 1, f' There are {len(counting) - 1} more reasons.')
        return f'{host} is on, because {_BECAUSE[found.kind]}', sentence(said(found.text)) + more
    unused = '' if status.idle.for_s is None else f'It has been unused for {_span(status.idle.for_s)}.'
    if status.idle.sleeps_at is None:
        return f'{host} is on, and nothing keeps it awake', unused
    then = when(max(status.idle.sleeps_at, status.now), status.now, zone)
    if observing:
        return (f'{host} is on, and would go to sleep at {then}',
                f'{unused} hostnap only observes and switches nothing off.'.strip())
    return f'{host} is on, and goes to sleep at {then} if nobody uses it', unused


def _asleep(status: Status, zone: tzinfo | None) -> tuple[str, str]:
    host = status.host
    if status.last_failure:
        return f'{host} is off, and the last attempt to wake it failed', sentence(status.last_failure)
    if status.cause == 'external':
        return f'{host} switched off unexpectedly', status.power.text
    if status.cause == 'found':
        return f'hostnap found {host} switched off', status.power.text
    if status.demands:          # the engine has not looked since
        return f'{host} is asleep, and is about to be woken', who_asked(status)[0]
    label = ' hostnap takes it for off because it is silent; nothing can measure that here.' \
        if status.power.reason == 'presumed_off' else ''
    if status.next_wake is None:
        return f'{host} is asleep until somebody needs it', f'No wake is scheduled.{label}'
    return (f'{host} is asleep, and wakes at {when(status.next_wake.at, status.now, zone)}',
            f'{first_source(status.next_wake.source)} needs it then. Whoever needs it earlier can wake it '
            f'at any time.{label}')


def who_asked(status: Status) -> list[str]:
    """A sentence for everybody who wants a host that is not on yet."""
    return [f'{first_source(one.source)} asked for it: {sentence(one.reason)}' for one in status.demands]


def source(name: str) -> str:
    """Who asked for the host, as people say it. Ids tell a person nothing."""
    kind, _, rest = name.partition(':')
    known = {'cli': rest, 'api': f'{rest} (through the API)', 'claim': 'a claim on a graphics card',
             'schedule': f'the schedule "{rest}"', 'backup': f'the backup window "{rest}"',
             'front': f'a client of the wake front "{rest}"', 'drill': 'the drill'}
    return known.get(kind, name) if rest or kind in ('claim', 'drill') else name


def first_source(name: str) -> str:
    """The same as the beginning of a sentence. The names of people and programs stay as they are."""
    words = source(name)
    return words if name.startswith(('cli:', 'api:')) else words[:1].upper() + words[1:]


_ASKED = re.compile(r'\A((?:cli|api|schedule|backup|front):\S+|claim(?::\S+)?|drill)'
                    r'(?= (?:asked|wakes|waited|needs|no longer needs)\b)')


def said(text: str) -> str:
    """A sentence of hostnap that begins with the source of a demand, with that source in words."""
    found = _ASKED.match(text)
    if found is None:
        return text
    # Some give their own name as the reason.
    rest = text[found.end():].removesuffix(f': {source(found[0])}')
    return first_source(found[0]) + rest


def sentence(text: str) -> str:
    """With an end, so that another one can follow. What people type has none."""
    return text if not text or text.endswith(('.', '!', '?')) else f'{text}.'


def when(at: float, now: float, zone: tzinfo | None) -> str:
    """A moment as people say it, in the time zone of the configuration."""
    moment, today = datetime.fromtimestamp(at, zone), datetime.fromtimestamp(now, zone)
    days = (moment.date() - today.date()).days
    clock = moment.strftime('%H:%M')
    if days == 0:
        return clock
    if days in (1, -1):
        return f'{clock} {"tomorrow" if days == 1 else "yesterday"}'
    if 1 < days < 7:
        return f'{clock} on {moment.strftime("%A")}'
    return f'{clock} on {moment.day} {moment.strftime("%B")}' + ('' if moment.year == today.year
                                                                  else f' {moment.year}')


def _span(seconds: float) -> str:
    """In whole minutes that have passed: "2 of 2 minutes" would not be true a moment before."""
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 1:
        return 'less than a minute'
    if minutes < 60:
        return _count(minutes, 'minute')
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return _count(hours, 'hour') + (f' {_count(minutes, "minute")}' if minutes else '')
    days, hours = divmod(hours, 24)
    return _count(days, 'day') + (f' {_count(hours, "hour")}' if hours else '')


def _count(number: int, what: str) -> str:
    return f'{number} {what}{"" if number == 1 else "s"}'


# --- the page -------------------------------------------------------------------------------------

class _Html(str):
    """Text that is markup already. Everything else is escaped where it is put into markup."""
    __slots__ = ()


def _safe(value: object) -> _Html:
    """For any place in the page, also between quotes. Characters that no name needs and that could
    turn the text around or hide part of it are shown as a mark."""
    if isinstance(value, _Html):
        return value
    text = ''.join(one if one.isprintable() else '\N{REPLACEMENT CHARACTER}' for one in str(value))
    return _Html(html.escape(text, quote=True))


def _put(template: str, **values: object) -> _Html:
    """The one way in which values get into markup. ``template`` is always written in this file."""
    return _Html(template.format(**{name: _safe(value) for name, value in values.items()}))


def _join(parts: Iterable[_Html]) -> _Html:
    return _Html(''.join(parts))


def page(status: Status, zone: tzinfo | None) -> tuple[bytes, Headers]:
    """The page and the headers that belong to it."""
    nonce = secrets.token_urlsafe(16)
    title, more = _headline(status, zone)
    text = _put(_PAGE, nonce=nonce, style=_STYLE, script=_SCRIPT, icon=_ICON, headline=title,
                content=_content(status, title, more, zone))
    policy = (f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
              "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
              "frame-ancestors 'none'")
    return text.encode(), (('Content-Security-Policy', policy), ('Referrer-Policy', 'no-referrer'),
                           ('X-Frame-Options', 'DENY'), ('Cross-Origin-Opener-Policy', 'same-origin'))


def _content(status: Status, title: str, more: str, zone: tzinfo | None) -> _Html:
    def at(moment: float | None) -> _Html:
        return _Html('') if moment is None else _time(moment, status.now, zone)

    return _put(_CONTENT, mood=_mood(status), title=title, more=more, lamp=_LAMP,
                mode=_mode(status),
                countdown=_countdown(status), trouble=_trouble(status, zone), reasons=_reasons(status, zone),
                facts=_facts(status, zone), guests=_guests(status), claims=_claims(status, zone),
                backups=_backups(status, zone), fronts=_fronts(status), answers=_answers(status),
                version=status.version, looked=_looked(status, at(status.looked_at)))


def _looked(status: Status, at: _Html) -> _Html:
    if status.looked_at is None:
        return _put('no look has succeeded yet')
    return _put('last look at {at}, and every try since then has failed' if status.failing
                else 'last look at {at}', at=at)


def _mode(status: Status) -> _Html:
    if status.mode is Mode.ARMED:
        return _Html('')
    return _put('<p class="mode">{words}</p>',
                words='Only observing, apart from the drill' if drilling(status) else 'Only observing')


def _mood(status: Status) -> str:
    """Which colour and lamp the page has. Always also said in words."""
    if not status.ticking or status.phase is Phase.UNKNOWN or status.problem \
            or (status.phase is Phase.ASLEEP and (status.last_failure or status.cause == 'external')):
        return 'trouble'
    if status.phase is Phase.ASLEEP:
        return 'asleep'
    if status.phase is not Phase.AWAKE:
        return 'moving'
    counting = [one.kind for one in status.reasons if one.counts]
    if Kind.UNSAFE in counting[:1] or Kind.FAULT in counting[:1]:
        return 'trouble'
    return 'on' if any(one.counts and not one.settling for one in status.reasons) else 'idle'


def _time(at: float, now: float, zone: tzinfo | None) -> _Html:
    exact = datetime.fromtimestamp(at, zone).astimezone().isoformat(timespec='seconds')
    return _put('<time datetime="{exact}">{said}</time>', exact=exact, said=when(at, now, zone))


def _section(name: str, title: str, content: _Html) -> _Html:
    if not content:
        return content
    return _put('<section aria-labelledby="{name}"><h2 id="{name}">{title}</h2>{content}</section>',
                name=name, title=title, content=content)


def _list(rows: Sequence[_Html], kind: str = 'rows') -> _Html:
    return _put('<ul class="{kind}">{rows}</ul>', kind=kind, rows=_join(rows)) if rows else _Html('')


def _row(name: object, state: object, text: object = '', *, sign: str = '') -> _Html:
    return _put('<li><span class="name"><bdi>{name}</bdi></span><span class="state {sign}">{state}</span>'
                '{text}</li>', name=name, state=state, sign=sign,
                text=_put('<span class="text">{text}</span>', text=text) if text else '')


def _countdown(status: Status) -> _Html:
    idle = status.idle
    if status.phase is not Phase.AWAKE or idle.for_s is None or status.virtual_sleep is not None \
            or drilling(status):        # a drill does not wait for that
        return _Html('')
    needed = max(1.0, idle.needed_s)
    return _put('<div class="countdown"><label for="idle">Unused for {done} of {needed}</label>'
                '<progress id="idle" value="{value}" max="{most}"></progress></div>',
                done=_span(min(idle.for_s, needed)), needed=_span(needed),
                value=round(min(idle.for_s, needed)), most=round(needed))


def _trouble(status: Status, zone: tzinfo | None) -> _Html:
    rows = [_put('<li><p>{text}</p></li>', text=status.problem)] if status.problem else []
    rows += [_put('<li><p>{text}</p><p class="soft">Since {since}</p></li>', text=one.text,
                  since=_time(one.since, status.now, zone)) for one in status.alerts]
    return _section('trouble', 'Needs your attention', _list(rows, 'trouble'))


def _reasons(status: Status, zone: tzinfo | None) -> _Html:
    if status.phase in (Phase.ASLEEP, Phase.WAKING):
        return _Html('')            # nothing keeps on what is not on, and the headline says who wants it
    # What is known comes before a measurement that has only begun, as in the headline.
    counting = [_reason(one, status.now, zone)
                for one in sorted(status.reasons, key=lambda one: one.settling) if one.counts]
    passed = [_reason(one, status.now, zone) for one in status.reasons if not one.counts]
    title = 'Why it is on' if status.phase is Phase.AWAKE else 'What speaks against sleeping'
    return _join([_section('reasons', title, _list(counting, 'reasons')),
                  _section('passed', 'Broken, but no longer keeping it on', _list(passed, 'reasons'))])


def _reason(one: ReasonLine, now: float, zone: tzinfo | None) -> _Html:
    end = _Html('')
    if one.until is not None and one.counts:
        # Something broken keeps the host on for a limited time only. Say what happens then.
        words = ('. It keeps the host on until {until}. Then it is only reported.'
                 if one.kind is Kind.FAULT else ', until {until}')
        end = _put(words, until=_time(one.until, now, zone))
    sign, kind = ('settling', 'Checking') if one.settling else (one.kind.value, _KINDS[one.kind])
    return _put('<li><span class="kind {sign}">{kind}</span><p>{text}</p>'
                '<p class="soft">Since {since}{end}</p></li>', sign=sign, kind=kind,
                text=sentence(said(one.text)), since=_time(one.since, now, zone), end=end)


def _facts(status: Status, zone: tzinfo | None) -> _Html:
    power = {Power.ON: 'On', Power.OFF: 'Off', Power.UNKNOWN: 'Not known'}[status.power.state]
    if status.power.watts is not None:
        power += f', {status.power.watts:.0f} W'
    asleep = 'Off since' if status.last_failure or status.cause in ('external', 'found') \
        or drilling(status) else 'Asleep since'
    since = {Phase.AWAKE: 'On since', Phase.ASLEEP: asleep}.get(status.phase, 'Like this since')
    facts: list[tuple[str, object]] = [('Power', power), (since, _time(status.since, status.now, zone))]
    if status.next_wake is not None:
        facts.append(('Next planned wake', _time(status.next_wake.at, status.now, zone)))
    if status.last_asleep is not None and status.phase is not Phase.ASLEEP:
        facts.append(('Last fell asleep', _time(status.last_asleep, status.now, zone)))
    facts.append(('Sleeps in 24 hours', status.sleeps_today))
    if status.drill is not None and drilling(status):
        rounds = f', round {status.drill.round} of {status.drill.rounds}' if status.drill.rounds > 1 else ''
        facts.append(('Drill', f'{"Waiting" if status.drill.state == "waiting" else "Under way"}{rounds}'))
    rows = _join(_put('<div><dt>{name}</dt><dd>{value}</dd></div>', name=name, value=value)
                 for name, value in facts)
    return _put('<dl class="facts">{rows}</dl>', rows=rows)


def _guests(status: Status) -> _Html:
    rows = [_row(f'{one.name or "Guest"} ({one.vmid})', one.status, _ROLES[one.role],
                 sign='good' if one.status == 'running' else '') for one in status.guests]
    return _section('guests', 'Guests', _list(rows))


def _claims(status: Status, zone: tzinfo | None) -> _Html:
    rows = []
    for one in status.claims:
        claim, granted = one.claim, one.claim.state == 'granted'
        words = '{reason} Until {end}.' if granted else '{reason} {note} Waits until {end} at the latest.'
        text = _put(words, reason=sentence(claim.reason), note=sentence(one.note),
                    end=_time(claim.expires, status.now, zone))
        rows.append(_row(f'{", ".join(claim.gpus)}: {claim.owner}', _CLAIMS.get(claim.state, claim.state),
                         text, sign='good' if granted else ''))
    return _section('claims', 'Graphics cards', _list(rows))


def _backups(status: Status, zone: tzinfo | None) -> _Html:
    rows = [_row(window.name, 'open' if window.state != 'closed' else 'still watched',
                 _join([_put('Opened at {at}. ', at=_time(window.opened, status.now, zone)),
                        _list([_backup_run(run) for run in window.runs], 'runs')]), sign='good')
            for window in status.backup.open]
    for good in status.backup.last_good:
        state = 'none known yet' if good.at is None else _put(
            'last good {at}', at=_time(good.at, status.now, zone))
        rows.append(_row(f'{good.window}: {good.job}', state))
    if rows and status.backup.next_opening is not None:
        rows.append(_row('Next window', _time(status.backup.next_opening, status.now, zone)))
    return _section('backups', 'Backups', _list(rows))


def _backup_run(run: BackupRun) -> _Html:
    guest = f' (guest {run.guest})' if run.guest is not None else ''
    return _put('<li><bdi>{job}{guest}</bdi>: {state}. {note}</li>', job=run.job, guest=guest,
                state=RUNS.get(run.state, run.state), note=run.note)


def _fronts(status: Status) -> _Html:
    rows = []
    for one in status.fronts:
        state = FRONTS.get(one.state, one.state) if one.ok else 'out of service'
        text = f'{" and ".join(one.listen)}. {one.text}' if one.ok else one.problem
        rows.append(_row(one.name, state, text,
                         sign='bad' if not one.ok or one.state in ('failed', 'unavailable') else
                         'good' if one.state in (None, 'unchecked', 'ready') else ''))
    return _section('fronts', 'Wake fronts', _list(rows))


def _answers(status: Status) -> _Html:
    rows = [_row(_answer_who(one), ANSWERS.get(one.state, one.state), _answer_text(one),
                 sign='good' if one.state == 'held' else '') for one in status.answer]
    return _section('answers', 'Answered addresses', _list(rows))


def _answer_who(one: AnswerLine) -> str:
    return one.address if one.guest is None else f'{one.address} (guest {one.guest})'


def _answer_text(one: AnswerLine) -> str:
    if one.problem:
        return one.problem
    if one.state == 'held' and one.lease_left_s is not None:
        return f'{one.lease_left_s:.0f} s of the lease left'
    return ''


def _file(name: str) -> _Html:
    return _Html(resources.files(__package__).joinpath(name).read_text('utf-8'))


_STYLE = _file('page.css')
_SCRIPT = _file('page.js')
_LAMP = _Html('<svg class="lamp" viewBox="0 0 48 48" aria-hidden="true" focusable="false">'
              '<circle class="disc" cx="24" cy="24" r="15"/>'
              '<path class="moon" d="M31 9a16 16 0 1 0 8 22A13 13 0 0 1 31 9z"/></svg>')
_ICON = _Html("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'%3E"
              "%3Cpath fill='%237a86d8' d='M31 9a16 16 0 1 0 8 22A13 13 0 0 1 31 9z'/%3E%3C/svg%3E")

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta name="color-scheme" content="light dark">
<title>{headline}</title>
<link rel="icon" href="{icon}">
<style nonce="{nonce}">{style}</style>
<noscript><meta http-equiv="refresh" content="60"></noscript>
</head>
<body>
<p id="lost" role="alert" hidden>hostnap does not answer at the moment. This is the last it said.</p>
<p id="news" role="status" class="unseen"></p>
<main id="content">{content}</main>
<script nonce="{nonce}">{script}</script>
</body>
</html>
"""

_CONTENT = """<div class="sheet" data-mood="{mood}">
<header>
{lamp}
<div>
<h1>{title}</h1>
<p class="more">{more}</p>
{mode}
</div>
</header>
{countdown}
{trouble}
{reasons}
{facts}
{claims}
{guests}
{backups}
{fronts}
{answers}
<footer>hostnap {version}, {looked}</footer>
</div>"""
