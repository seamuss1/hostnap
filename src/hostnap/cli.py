"""The ``hostnap`` command.

Each command asks the daemon through ``client``, or runs the setup, the checks or the simulator, and
returns an ``Answer``: what it learned as data, the same as text, and the exit code. ``main`` prints
one of the two. So ``--json`` prints exactly one JSON document, whatever happens, and progress goes
to the standard error then.

Exit codes: 0 done, 1 failed or not confirmed, 2 refused or wrong use, 3 the daemon cannot be
reached, 130 ended with Ctrl-C.
"""
from __future__ import annotations

import argparse
import difflib
import io
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import sys
import tempfile
import textwrap
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NoReturn, TypeVar

from . import __version__, render
from .claims import MAX_PRIORITY, WAIT_S, ClaimRequest, ClaimStatus
from .client import (
    DEFAULT_SOCKET,
    BackupWindow,
    Client,
    DrillStatus,
    NotReachable,
    SleepStatus,
    Status,
    to_json,
)
from .config import Config, ConfigProblems, advice, describe, file_problems, load, parse_duration, read_secret
from .holds import DemandState
from .model import BadConfig, HostnapError, Refused, Role, Unavailable
from .render import Look
from .store import FINAL_CLAIMS

if TYPE_CHECKING:       # imported only by the commands that need it: a look at the status should be quick
    from .doctor import Checkup
    from .wiring import Ports

DONE, FAILED, WRONG, UNREACHABLE, STOPPED = 0, 1, 2, 3, 130

CONFIG_FILE = Path('/etc/hostnap/hostnap.toml')
SERVICE_USER = 'hostnap'
ISSUES = 'https://github.com/seamuss1/hostnap/issues'
FOLLOW_S = 2.0              # between two looks while something is watched
VERDICT_S = 15.0            # how long the first answer to "sleep" is waited for
VERDICT_LOOK_S = 0.5
PATIENCE_S = 120.0          # a daemon that is restarted meanwhile gets this long to come back
CLAIM_TRIES = 3             # after a lost answer; the request id makes a repetition safe
RELEASE_PATIENCE_S = 30.0   # how long a release whose answer was lost is asked for again
RELEASE_ASK_S = 2.0         # between two asks for a release that was lost
BUNDLE_EVENTS = 500
WIDEST = 100                # longer lines are hard to read

T = TypeVar('T')


class WrongUse(Refused):
    """The command line itself cannot be understood."""


class Interrupted(HostnapError):
    """Ctrl-C while something was only watched. The message says what goes on without us."""


@dataclass(frozen=True)
class Answer:
    text: str
    data: Any
    code: int = DONE


def _stream(name: str) -> IO[str]:
    """One of the three standard streams. Python has None for one that was closed before the start; whoever
    did that wants to see nothing, but still wants the command to do its work."""
    found: IO[str] | None = getattr(sys, name)
    if found is not None:
        return found
    return open(os.devnull, 'r' if name == 'stdin' else 'w', encoding='utf-8')


def _real_ports() -> Ports:
    from .wiring import real_ports
    return real_ports()


@dataclass
class Outside:
    """What the command line touches, for tests to replace."""
    out: IO[str] = field(default_factory=lambda: _stream('stdout'))
    err: IO[str] = field(default_factory=lambda: _stream('stderr'))
    typed: IO[str] = field(default_factory=lambda: _stream('stdin'))
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    connect: Callable[[str, str], Client] = Client
    ports: Callable[[], Ports] = _real_ports
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic


class Session:
    """One run of the command: its options and ways to talk to the daemon and to the person."""

    def __init__(self, options: argparse.Namespace, command: Sequence[str], outside: Outside) -> None:
        self.options = options
        self.command = tuple(command)       # what stands behind "--"
        self.outside = outside
        self.json: bool = getattr(options, 'json', False)

    @cached_property
    def client(self) -> Client:
        environ = self.outside.environ
        server = getattr(self.options, 'server', None) or environ.get('HOSTNAP_SERVER') or str(DEFAULT_SOCKET)
        file = getattr(self.options, 'token_file', None) or environ.get('HOSTNAP_TOKEN_FILE')
        return self.outside.connect(server, read_secret(file) if file else '')

    @cached_property
    def look(self) -> Look:
        return _look_of(self.outside.out, self.outside.environ)

    @property
    def by_hand(self) -> bool:
        """Does a person sit there? A program that repeats a wake must not count as one."""
        return self.outside.typed.isatty()

    def tell(self, text: str) -> None:
        """Progress. It is no part of the JSON document."""
        if self.json:
            self.warn(text)
        else:
            _write(self.outside.out, text)

    def warn(self, text: str) -> None:
        """It never fails: work must not end because nobody can read about it any more."""
        with suppress(OSError):
            print(text, file=self.outside.err, flush=True)

    def ask(self, question: str) -> str:
        """One line without its end. '' stands for an empty line and for the end of the input."""
        return (self.read(f'{question} ') or '').strip()

    def read(self, question: str) -> str | None:
        """One line, or None at the end of the input. A question that nobody can see is not asked."""
        _write(self.outside.err, question, end='')
        answer = self.outside.typed.readline()
        if not answer:
            self.warn('')
            return None
        return answer.rstrip('\n')

    def confirmed_name(self, host: str, explanation: str, what: str) -> str:
        """The name of the host, typed by a person or given with --confirm."""
        given: str | None = self.options.confirm
        if given is None:
            if not self.by_hand:
                raise Refused(f'To {what}, the name of the host is needed as a confirmation.',
                              'In a script, add --confirm with the name.')
            self.tell(explanation)
            given = self.ask(f'\nType the name of the host ({host}) to go on:')
        if given != host:
            raise Refused(f'That is not the name of the host, which is {host}. Nothing was done.')
        return given

    def follow(self, look: Callable[[], T], words: Callable[[T], str], over: Callable[[T], bool],
               goes_on: str) -> T:
        """Look again and again until it is over, and tell what is new. ``goes_on`` is what somebody
        has to know who stops watching. A daemon that is restarted meanwhile is waited for."""
        said, silent_since = '', None
        try:
            while True:
                try:
                    found = look()
                except Unavailable as error:
                    now = self.outside.monotonic()
                    if silent_since is None:
                        self.tell('hostnap does not answer at the moment. Waiting for it to come back.')
                        silent_since = now
                    if now - silent_since >= PATIENCE_S:
                        raise error
                else:
                    silent_since = None
                    text = words(found)
                    if text and text != said:
                        self.tell(text)
                        said = text
                    if over(found):
                        return found
                self.outside.sleep(FOLLOW_S)
        except KeyboardInterrupt:
            raise Interrupted(goes_on) from None


def _write(file: IO[str], text: str, end: str = '\n') -> None:
    """``BrokenPipeError`` goes on to ``main``: whoever read this has left, and that is no mistake."""
    try:
        print(text, end=end, file=file, flush=True)
    except BrokenPipeError:
        raise
    except OSError as error:
        raise HostnapError(f'The output cannot be written: {error.strerror or "unknown reason"}.',
                           'What the command had to do may be done already.') from None


def _look_of(out: IO[str], environ: Mapping[str, str]) -> Look:
    terminal = out.isatty()
    columns = environ.get('COLUMNS', '')
    width = int(columns) if columns.isdecimal() else 0
    if terminal and not width:
        width = shutil.get_terminal_size().columns
    colour = terminal and not environ.get('NO_COLOR') and environ.get('TERM') != 'dumb'
    return Look(min(width, WIDEST), colour)


def _plain(text: str) -> str:
    """A sentence of hostnap for a terminal. The name of a guest or a reason in it may be anything."""
    return render.clean(render.sentence(render.said(text)))


def _me(environ: Mapping[str, str]) -> str:
    """Whose lease or claim it is if nobody says so. With sudo it is the person behind it."""
    with suppress(KeyError):
        return environ.get('SUDO_USER') or pwd.getpwuid(os.getuid()).pw_name
    return f'uid-{os.getuid()}'


# --- looking --------------------------------------------------------------------------------------

def status(session: Session) -> Answer:
    found = session.client.status()
    return Answer(render.status(found, session.look), to_json(found))


def why(session: Session) -> Answer:
    found = session.client.status()
    data = to_json(found)
    kept = ('now', 'host', 'headline', 'mode', 'phase', 'step', 'since', 'reasons', 'idle', 'next_wake',
            'demands', 'virtual_sleep', 'last_failure', 'problem')
    return Answer(render.why(found, session.look), {key: data[key] for key in kept})


def events(session: Session) -> Answer:
    options, client = session.options, session.client
    if options.follow and session.json:
        raise WrongUse('--follow and --json exclude each other, because --json prints one document.',
                       'Ask again and again with --after and the "next" of the last answer.')
    page = client.events(options.after, options.limit, options.cause)
    if not options.follow:
        return Answer(render.events(page.events, session.look, options.cause), to_json(page))
    book, after = render.DayBook(session.look), page.next
    for one in page.events:
        session.tell(book.add(one.at, one.text, one.severity))

    def look() -> str:
        nonlocal after
        new = client.events(after, 500, options.cause)
        after = new.next
        return '\n'.join(book.add(one.at, one.text, one.severity) for one in new.events)
    with suppress(Interrupted):         # the usual way to end this
        session.follow(look, lambda text: text, lambda text: False, '')
    return Answer('', None)


def report(session: Session) -> Answer:
    found = session.client.report(session.options.days)
    return Answer(render.report(found, session.look), to_json(found))


# --- waking and sleeping --------------------------------------------------------------------------

def wake(session: Session) -> Answer:
    options, client = session.options, session.client
    asked = client.wake(options.reason, options.give_up_after, person=session.by_hand)
    if not options.wait:
        return Answer(_called(_glance(client)), to_json(asked))

    def look() -> tuple[DemandState, Status | None]:
        return client.demand(asked.demand.id), _status_or_none(client)

    def words(found: tuple[DemandState, Status | None]) -> str:
        demand, state = found
        if demand.state != 'waiting' or state is None or state.ready:
            return _plain(demand.note)
        return _plain(state.step if demand.note in state.step else f'{state.step} {demand.note}')

    def over(found: tuple[DemandState, Status | None]) -> bool:
        demand, state = found
        if demand.state != 'met':
            return demand.state != 'waiting'
        # The demand is met a moment before the status shows it.
        return state is None or state.ready or state.now >= demand.demand.expires
    demand, state = session.follow(look, words, over, 'You stopped watching. The host is still being woken; '
                                                      '"hostnap status" shows how far it is.')
    name = 'The host' if state is None else state.host
    if demand.state == 'met' and (state is None or state.ready):
        return Answer(f'{name} is ready.', to_json(demand))
    if demand.state == 'met':
        return Answer(f'{name} was awake for a moment and is not ready any more.', to_json(demand), FAILED)
    why_not = _plain(demand.note) or 'It was not ready in time.'
    return Answer(f'{name} did not wake up. {why_not} "hostnap events" shows more.', to_json(demand), FAILED)


def _status_or_none(client: Client) -> Status | None:
    """For a token that may wake but not read."""
    with suppress(Refused):
        return client.status()
    return None


def _glance(client: Client) -> Status | None:
    """For after a request that has been accepted. It stays accepted if this look fails."""
    with suppress(HostnapError):
        return client.status()
    return None


def _called(state: Status | None) -> str:
    if state is None:
        return 'The host was called. Add --wait to see when it is ready.'
    if state.ready:
        return f'{state.host} is on already, and the call keeps it on.'
    return (f'{state.host} was called. That takes a few minutes; "hostnap status" shows how far it is, and '
            '--wait waits for it.')


def sleep(session: Session) -> Answer:
    client = session.client
    if not session.options.wait:
        return _sleep_verdict(session, client.sleep())
    host = client.status().host     # a token that may not look is turned away before anything happens
    asked = client.sleep()

    def look() -> tuple[SleepStatus, Status]:
        found = client.status()
        return _answered(asked, found) or asked, found

    def words(found: tuple[SleepStatus, Status]) -> str:
        request, state = found
        if state.failing:
            return _plain(state.problem)
        if request.state != 'waiting':
            return _plain(state.step)
        return f'{host} cannot go to sleep yet. {_plain(request.note)}' if request.note else ''
    done, _ = session.follow(
        look, words, lambda found: found[0].state not in ('waiting', 'running'),
        f'You stopped watching. {host} still goes to sleep if it can; "hostnap wake" stops that.')
    if done.state == 'done':
        return Answer(f'{host} is asleep.', to_json(done))
    return Answer(f'{host} did not go to sleep. {_plain(done.note)}'.rstrip(), to_json(done), FAILED)


def _answered(asked: SleepStatus, state: Status) -> SleepStatus | None:
    """What has become of this request."""
    return state.sleep_request if _has_looked_since(asked.at, state) else None


def _has_looked_since(at: float, state: Status) -> bool:
    """Until then a status still tells about an earlier request, or an earlier drill."""
    return state.looked_at is not None and state.looked_at >= at


def _sleep_verdict(session: Session, asked: SleepStatus) -> Answer:
    """hostnap turns the request down at its next look if the host is in use, and waits for what ends by
    itself. That look comes at once, so it is waited for: only hostnap can say which of the two it is."""
    give_up_at = session.outside.monotonic() + VERDICT_S
    while (state := _glance(session.client)) is not None:
        found = _answered(asked, state)
        if found is not None and (found.state != 'waiting' or found.note):
            return _going_down(state.host, found)
        if session.outside.monotonic() >= give_up_at:
            break
        session.outside.sleep(VERDICT_LOOK_S)
    return Answer('The host was asked to go to sleep. "hostnap status" shows what becomes of it.',
                  to_json(asked))


def _going_down(host: str, found: SleepStatus) -> Answer:
    note = _plain(found.note)
    if found.state in ('running', 'done'):
        return Answer(f'{host} goes to sleep now. "hostnap status" shows how far it is.', to_json(found))
    if found.state == 'waiting':
        return Answer(f'{host} goes to sleep as soon as nothing speaks against it any more, but only if that '
                      f'is the case within 15 minutes and nobody uses {host} meanwhile. At the moment this '
                      f'does:\n  {note}\n"hostnap why" shows everything.', to_json(found))
    return Answer(f'{host} does not go to sleep. {note}\nWhen that is over, run "hostnap sleep" again.',
                  to_json(found), FAILED)


def pause(session: Session) -> Answer:
    options = session.options
    if options.until_resumed and options.length is not None:
        raise WrongUse('A pause has either a length or --until-resumed, not both.')
    found = session.client.pause(options.reason, options.length, until_resumed=options.until_resumed)
    expires, created, resume = found.lease.expires, found.lease.created, 'until you run "hostnap resume"'
    if found.too_late:
        end = resume if expires is None else f'until {render.when(expires, created, session.look.zone)}'
        return Answer('The host is off already, or on its way there, and the pause does not wake it. If it '
                      f'is woken, it stays on {end}. "hostnap wake" wakes it.', to_json(found), FAILED)
    end = resume if expires is None else f'for {render.span(expires - created)}'
    return Answer(f'Sleeping is paused {end}.', to_json(found))


def resume(session: Session) -> Answer:
    ended = session.client.resume()
    text = ('Sleeping is allowed again. If the host is on, the whole time without use has to pass first.'
            if ended else 'There was no pause, so nothing has changed.')
    return Answer(text, {'resumed': ended})


# --- drill and arming -----------------------------------------------------------------------------

@contextmanager
def _stopped_while_asking(what: str) -> Iterator[None]:
    """hostnapd does nothing for somebody who has left before it was done looking. But Ctrl-C can also come
    in the moment after that, so nobody is told that nothing has happened."""
    try:
        yield
    except KeyboardInterrupt:
        raise Interrupted(f'Stopped. "hostnap status" shows whether {what}.') from None


def drill(session: Session) -> Answer:
    client = session.client
    state = client.status()
    running = [guest.name or str(guest.vmid) for guest in state.guests
               if guest.status == 'running' and guest.role in (Role.SERVICE, Role.IGNORE)]
    guests = f' ({", ".join(running)})' if running else ''
    name = session.confirmed_name(state.host, render.flow(
        f'A drill shows that {state.host} can be switched off and comes back. This will happen:\n'
        f'  1.  hostnap waits until nobody uses {state.host}, for at most 20 minutes.\n'
        f'  2.  It asks the guests that run now to shut down, one after the other{guests}.\n'
        f'  3.  It shuts {state.host} down and leaves it off for a minute.\n'
        f'  4.  It wakes {state.host} and starts the same guests again.\n'
        'With Wake-on-LAN this happens twice, because some network cards wake a machine only once.\n'
        f'Everything on {state.host} is out of reach meanwhile. Nothing is '
        f'ever forced. If {state.host} does not come back, switch it on by hand.', session.look),
        f'run a drill, which switches {state.host} off for some minutes')
    after = client.events(limit=1).next
    with _stopped_while_asking('the drill has begun'):
        started = client.drill(name, other_machine=session.options.confirm_other_machine)
    session.tell('The drill is under way. You may stop watching with Ctrl-C; it goes on without you.')
    book = render.DayBook(session.look)

    def look() -> tuple[DrillStatus | None, str]:
        nonlocal after
        found = client.status()         # before the events, so that none is missed at the end
        page = client.events(after, 500)
        after = page.next
        lines = [book.add(one.at, one.text, one.severity) for one in page.events]
        now = found.drill if _has_looked_since(started.at, found) else started
        waits = now is not None and now is not started and now.state == 'waiting'
        return now, '\n'.join([*lines, *([_plain(found.step)] if waits and not lines else [])])
    done, _ = session.follow(look, lambda found: found[1],
                             lambda found: found[0] is None or found[0].state not in ('waiting', 'running'),
                             'You stopped watching. The drill goes on; "hostnap status" shows how far it is.')
    if done is None or done.state != 'passed':
        note = _plain(done.note) if done else 'hostnap has lost its records of it.'
        if done and done.counts:
            then = (f'It ended before {name} was to be switched off. So the drill that passed before it '
                    'still counts, and hostnap goes on as it did. Repair the cause all the same: it would '
                    'stop a real sleep as well.')
        else:
            then = (f'hostnap will not switch {name} off by itself. Repair the cause and run "hostnap drill" '
                    f'again. If {name} is off now, wake it with "hostnap wake" or switch it on by hand.')
        return Answer(f'\nThe drill failed. {note}\n{then}', to_json(done), FAILED)
    times = [f'{name} was off after {render.span(done.off_s)}'] if done.off_s is not None else []
    times += [f'ready again {render.span(done.ready_s)} after it was switched on'] \
        if done.ready_s is not None else []
    told = f' {" and ".join(times)}.' if times else ''
    return Answer(f'\nThe drill passed.{told}\n"hostnap arm" lets hostnap switch {name} off by itself.',
                  to_json(done))


def arm(session: Session) -> Answer:
    client = session.client
    state = client.status()
    name = session.confirmed_name(state.host, render.flow(
        f'Until now hostnap only watches. Once it is armed, it switches {state.host} off:\n'
        f'  -  After {render.span(state.idle.needed_s)} without use it asks the guests to shut down, and '
        f'then {state.host}.\n'
        f'  -  It wakes {state.host} on demand, for its schedules and for backup windows.\n'
        '  -  "hostnap why" always says what keeps it on, "hostnap pause" keeps it on, and '
        '"hostnap disarm" goes back to watching.', session.look),
        f'let hostnap switch {state.host} off by itself')
    with _stopped_while_asking('hostnap is armed'):
        client.arm(name, other_machine=session.options.confirm_other_machine)
    return Answer(f'hostnap is armed. {name} goes to sleep after {render.span(state.idle.needed_s)} without '
                  'use, counted from now.', {'mode': 'armed'})


def disarm(session: Session) -> Answer:
    session.client.disarm()
    return Answer('hostnap only watches from now on. A host that is asleep stays asleep until it is woken.',
                  {'mode': 'observe'})


# --- leases ---------------------------------------------------------------------------------------

def lease_acquire(session: Session) -> Answer:
    options = session.options
    owner = options.owner or _me(session.outside.environ)
    lease = session.client.acquire_lease(owner, options.reason, options.length)
    left = render.span((lease.expires or lease.created) - lease.created)
    return Answer(f'The host stays on for {left}. The id of this lease is {lease.id}\n'
                  f'Give it back with: hostnap lease release {lease.id}', to_json(lease))


def lease_renew(session: Session) -> Answer:
    lease = session.client.renew_lease(session.options.id, session.options.length)
    now = session.outside.now()
    return Answer(f'The lease lasts until {render.when(lease.expires or now, now, session.look.zone)}.',
                  to_json(lease))


def lease_release(session: Session) -> Answer:
    lease = session.client.release_lease(session.options.id)
    return Answer('The lease has been given back.', to_json(lease))


def lease_list(session: Session) -> Answer:
    found = session.client.leases()
    return Answer(render.leases(found, session.outside.now(), session.look), {'leases': to_json(found)})


# --- claims ---------------------------------------------------------------------------------------

def _request(session: Session) -> ClaimRequest:
    options = session.options
    owner = options.owner or _me(session.outside.environ)
    return ClaimRequest(tuple(options.gpu), owner, options.reason, options.ttl,
                        wait_s=options.give_up_after, priority=options.priority, guest=options.guest,
                        wake=not options.no_wake, op_id=f'cli-{secrets.token_hex(12)}')


def claim_acquire(session: Session) -> Answer:
    client, request = session.client, _request(session)
    found = _surely(lambda: client.acquire(request))
    release = f'hostnap claim release {found.claim.id}'
    if session.options.wait and found.claim.state != 'granted':
        found = session.follow(
            lambda: client.find(found.claim.id, 30.0), lambda one: _plain(one.note),
            lambda one: one.claim.state in ('granted', *FINAL_CLAIMS),
            f'You stopped watching. The claim {found.claim.id} still waits for its card. Give it up with: '
            f'{release}')
    cards = ' and '.join(found.claim.gpus)
    if found.claim.state in FINAL_CLAIMS:
        return Answer(f'You did not get {cards}. {_plain(found.note)}'.rstrip(), to_json(found), FAILED)
    if found.claim.state == 'granted':
        text = f'You have {cards} for {render.span(found.left_s)}.'
    else:
        text = f'You are waiting for {cards}. {_plain(found.note)}'.rstrip()
    return Answer(f'{text}\nThe id of this claim is {found.claim.id}\nGive it back with: {release}',
                  to_json(found))


def _surely(acquire: Callable[[], ClaimStatus]) -> ClaimStatus:
    """A lost answer may have made a claim that nobody would know of."""
    for _ in range(CLAIM_TRIES - 1):
        with suppress(Unavailable):
            return acquire()
    return acquire()


def claim_renew(session: Session) -> Answer:
    found = session.client.renew(session.options.id, session.options.ttl)
    return Answer(f'The claim lasts for {render.span(found.left_s)}.', to_json(found))


def claim_release(session: Session) -> Answer:
    """Give a claim back and say, piece by piece, what was given back. A lost answer is asked for
    again, as "claim run" does; a piece that hostnap cannot confirm is not called given back."""
    client, claim_id = session.client, session.options.id
    ends_at = session.outside.monotonic() + RELEASE_PATIENCE_S
    while True:
        try:
            found = client.release(claim_id)
            break
        except Unavailable as error:    # no answer; anything else is an answer, and is told as it is
            if session.outside.monotonic() >= ends_at:
                raise Unavailable(f'hostnap did not confirm that the claim was given back: {error}',
                                  'The claim ends by itself. "hostnap claim list" shows what became of '
                                  'it.', sent=error.sent, code=error.code) from None
        session.outside.sleep(RELEASE_ASK_S)
    text = f'{" and ".join(found.claim.gpus)} has been given back.'
    said = [f'{_piece(one.effect)} {_GIVEN_WAS[one.state]}.' for one in found.given]
    if said:
        text = f'{text}\n' + '\n'.join(said)
    if any(one.state == 'unconfirmed' for one in found.given):
        return Answer(f'{text}\nWhat could not be confirmed is not given back; look with '
                      '"hostnap claim list" and "hostnap why".', to_json(found), FAILED)
    return Answer(text, to_json(found))


_GIVEN_WAS = {'withdrawn': 'was withdrawn', 'ended': 'had already ended',
              'starts again': 'starts again when its card is free',
              'stops when idle': 'is shut down when it is idle and no other claim wants it',
              'keeps running': 'keeps running', 'untouched': 'was not touched',
              'unconfirmed': 'could not be confirmed'}


def _piece(effect: str) -> str:
    return 'The demand for the host' if effect == 'demand' else f'Guest {effect.partition(":")[2]}'


def claim_list(session: Session) -> Answer:
    found = session.client.claims()
    return Answer(render.claims(found, session.outside.now(), session.look), {'claims': to_json(found)})


def claim_run(session: Session) -> Answer:
    from .claim_run import LocalProcesses, run_with_claim
    with LocalProcesses() as processes:
        code = run_with_claim(session.client, _request(session), session.command, processes,
                              _time_with_suspend, lambda text: session.warn(f'hostnap: {render.clean(text)}'))
    return Answer('', None, code)


def _time_with_suspend() -> float:
    """The clock of the kernel that goes on while a laptop is suspended, as a claim does."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


# --- backups and alerts ---------------------------------------------------------------------------

def backup_status(session: Session) -> Answer:
    found = session.client.status()
    return Answer(render.backup_status(found.backup, found.now, session.look), to_json(found.backup))


def backup_history(session: Session) -> Answer:
    found = session.client.backup_windows(session.options.limit)
    return Answer(render.backup_history(found, session.outside.now(), session.look),
                  {'windows': to_json(found)})


def backup_run(session: Session) -> Answer:
    options, client = session.options, session.client
    if options.wait:
        client.backup_windows(1)    # a token that may not look is turned away before anything happens
    window_id = client.backup_run(options.window, options.job)
    if not options.wait:
        return Answer(f'The backup window "{options.window}" is open. "hostnap backup status" shows how far '
                      'it is.', {'window_id': window_id})

    def look() -> BackupWindow | None:
        return next((one for one in client.backup_windows() if one.id == window_id), None)

    def words(window: BackupWindow | None) -> str:
        runs = window.runs if window else ()
        if all(run.state == 'waiting' for run in runs):
            return 'Waiting for the host.'
        return '\n'.join(render.clean(render.backup_run(run)) for run in runs
                         if run.state in ('starting', 'running', 'stopping'))
    window = session.follow(look, words, lambda one: one is None or one.state == 'closed',
                            'You stopped watching. The backups go on; "hostnap backup status" shows them.')
    if window is None:
        raise HostnapError('hostnap has lost its records of this backup window.')
    text = render.backup_history([window], session.outside.now(), session.look)
    return Answer(text, to_json(window), DONE if window.result == 'ok' else FAILED)


def notify_test(session: Session) -> Answer:
    session.client.notify_test()
    return Answer('A test message was sent. Look whether it has arrived.', {'sent': True})


# --- the claimed addresses ---------------------------------------------------------------------------

def answer_status(session: Session) -> Answer:
    found = session.client.status()
    return Answer(render.answer(found.answer, session.look), to_json(found.answer))


def answer_release(session: Session) -> Answer:
    """Take every claimed address off the claim interface, with the service stopped or running."""
    from .system import LinuxAnswerNet
    config = load(session.options.config)
    if not config.answer.addresses and config.answer.interface is None:
        return Answer('hostnap is not answering for any address.', {'released': []})
    net = LinuxAnswerNet(config.answer, session.outside.ports().runner)
    before = sorted(net.addresses())
    net.remove_all()
    net.close()
    text = 'Every claimed address is off the claim interface.'
    if before:
        text += f' Given back: {", ".join(before)}.'
    return Answer(text, {'released': before})


# --- setup and checks -----------------------------------------------------------------------------

def setup(session: Session) -> Answer:
    from .setup import SystemFiles, Terminal, read_answers
    from .setup import setup as run_setup

    class Console(Terminal):
        """With --json everything that is said goes to the standard error."""

        def say(self, text: str) -> None:
            session.tell(render.clean_lines(text))

        def ask(self, question: str) -> str:
            answer = session.read(question)
            if answer is None:
                raise EOFError
            return answer
    answers = read_answers(session.options.answers) if session.options.answers else None
    if answers is None and not session.by_hand:
        raise Refused('The setup asks questions, and nobody is there to answer them.',
                      'Run it in a terminal, or give the answers in a file with --answers.')
    done = run_setup(answers, session.outside.ports(), SystemFiles(), Console(),
                     unattended=answers is not None, config_file=session.options.config)
    return Answer('', {'config_file': str(done.config_file),
                       'written': [str(path) for path in done.written]})


def check(session: Session) -> Answer:
    from . import doctor
    return _checked(doctor.check_file(str(session.options.config), session.outside.ports(),
                                      proven=_proven(session)), 'check')


def power_check(session: Session) -> Answer:
    from . import doctor
    config = load(session.options.config)
    return _checked(doctor.power_checkup(config, session.outside.ports(), proven=_proven(session)),
                    'power check')


def _checked(found: Checkup, command: str) -> Answer:
    """The results. Somebody else than the service, also root, gets problems that the service does not
    have, because every user only trusts files of his own."""
    from . import doctor
    failed = found.level is doctor.Level.FAIL
    text = render.clean_lines(doctor.render(found)).rstrip()
    if failed and not _is_service_user():
        text += (f'\n\nYou are not the user of the service, so some of these problems may be yours alone. '
                 f'Better run this: sudo -u {SERVICE_USER} hostnap {command}')
    return Answer(text, to_json(found.as_dict()), FAILED if failed else DONE)


def _proven(session: Session) -> tuple[str, ...]:
    """What a drill has shown, if the daemon runs already."""
    with suppress(HostnapError):
        return session.client.status().power.proven
    return ()


def config_check(session: Session) -> Answer:
    """What ``hostnapd --check`` looks at, so that whatever passes here also starts."""
    from .daemon import state_dir_problem
    from .wiring import assemble, real_ports
    config = load(session.options.config)
    ours = _is_service_user()
    if ours:
        folder = state_dir_problem(config.controller.state_dir)
        if problems := [*file_problems(config), *([folder] if folder else [])]:
            raise ConfigProblems(config.source, problems)
        # Build everything once with records that are thrown away: that reads every secret and asks nobody.
        with tempfile.TemporaryDirectory(prefix='hostnap-check-') as scratch:
            assemble(config, real_ports(), state_dir=Path(scratch)).close()
    notes = advice(config)
    lines = [f'{config.source} can be used.', *(f'Note: {note}' for note in notes)]
    if not ours:
        lines.append('The files that it names were not looked at, because only the user of the service can '
                     f'tell whether it may read them: sudo -u {SERVICE_USER} hostnap config check')
    return Answer(render.flow('\n'.join(lines), session.look), {
        'source': config.source, 'files_checked': ours, 'notes': [asdict(note) for note in notes]})


def _is_service_user() -> bool:
    """Also true where there is no such user, for example in a trial without the package."""
    try:
        return os.geteuid() == pwd.getpwnam(SERVICE_USER).pw_uid
    except KeyError:
        return True


def config_show(session: Session) -> Answer:
    found = session.client.config() if session.options.running else describe(load(session.options.config))
    return Answer(render.settings(found, session.look), {'settings': to_json(found)})


def support_bundle(session: Session) -> Answer:
    from . import doctor
    from .api import hide_ids
    options = session.options
    path = options.output or Path(f'hostnap-support-{time.strftime("%Y%m%d-%H%M%S")}.tar.gz')
    if not (options.yes or session.by_hand):
        raise Refused('Nobody is there to agree to the contents of the support bundle.',
                      'Add --yes to write it without a question.')
    session.tell('Looking at everything. This can take a minute.')
    config: Config | None = None
    state, happened = None, []
    with suppress(HostnapError):        # a configuration that cannot be read is one of the findings
        config = load(options.config)
    try:
        state = hide_ids(to_json(session.client.status()), ())
        happened = hide_ids(to_json(session.client.events(limit=BUNDLE_EVENTS).events), ())
    except HostnapError as error:
        session.tell(f'The service could not be asked, so its state is missing. {error}')
    found = doctor.check_file(str(options.config), session.outside.ports(),
                              proven=(state or {}).get('power', {}).get('proven', ()))
    bundle = doctor.support_bundle(found, config, status=state, events=happened)
    written = doctor.write_support_bundle(
        bundle, str(path), session.outside.now(), say=session.tell, write=_write_private,
        confirm=lambda question: options.yes or session.ask(f'{question} [y/N]').lower() in ('y', 'yes'))
    if not written:
        return Answer('Nothing was written.', {'written': None}, FAILED)
    return Answer('', {'written': str(path), 'files': [file.name for file in bundle.files]})


def _write_private(path: str, content: bytes) -> None:
    """Never over a file that is there, and readable only for its owner."""
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
            file.write(content)
    except FileExistsError:
        raise Refused(f'{path} is there already.', 'Choose another name with --output.') from None
    except OSError as error:
        raise HostnapError(f'{path} cannot be written: {error.strerror}.',
                           'Choose another place with --output.') from None


# --- the simulator --------------------------------------------------------------------------------

def simulate(session: Session) -> Answer:
    from .sim import demo
    options = session.options
    if options.serve:
        if options.days is not None or options.fault or options.config:
            raise WrongUse('--days, --fault and --config belong to the diary and not to --serve.')
        return _serve(session)
    if options.folder:
        raise WrongUse('--folder belongs to --serve.')
    config = load(options.config) if options.config else demo.example()
    days = 7 if options.days is None else options.days
    demo.require_possible(config, days, options.fault)
    look = replace(session.look, zone=config.controller.time_zone)
    book = render.DayBook(look, seconds=False)
    session.tell(render.flow(
        f'A simulated {config.host.name}, looked after by the real hostnap for {days} days. Nothing real is '
        'touched.' + (f' What goes wrong: {demo.TROUBLES[options.fault].about}.' if options.fault else ''),
        look) + '\n')
    found = demo.run(config, days, options.fault, lambda line: session.tell(
        book.add(line.at, line.text, render.Severity.ALERT if line.alert else render.Severity.INFO)))
    return Answer(_summary(found, look), to_json(found), FAILED if found.broken else DONE)


def _summary(found: Any, look: Look) -> str:
    sheet, hours = render.Sheet(look), (found.until - found.since) / 3600
    sheet.gap()
    sheet.put(f'{found.host} slept {found.asleep_s / 3600:.0f} of {hours:.0f} hours, in '
              f'{render.count(found.sleeps, "sleep")}.', style='strong')
    if found.outage_s >= 60:
        sheet.put(f'For {render.span(found.outage_s)} it was out of order: it did not wake up, or it had no '
                  'power. That time is not counted as sleep.', style='red')
    rest = ' in the rest of the time' if found.outage_s >= 60 else ''
    sheet.put(f'It used {found.kwh:.1f} kWh{rest}. Without hostnap it would have been '
              f'{found.kwh_always_on:.1f} kWh, if it takes as much as the simulated one.')
    if found.alerts:
        sheet.put(f'hostnap told the owner about {render.count(found.alerts, "problem")} at once, marked '
                  'with "!".')
    if found.broken:
        sheet.put('hostnap has broken a promise. Please report this:', style='red')
        for text in found.broken:
            sheet.put(text, indent=2)
    else:
        sheet.put('Compared with what really happened in the simulation: no guest was forced, no work was '
                  'cut off, and nobody lost the host while using it.', style='green')
    if found.gaps:
        sheet.put(f'The simulator could not follow everything in this configuration: {"; ".join(found.gaps)}',
                  style='yellow')
    return '\n' + str(sheet)


def _serve(session: Session) -> Answer:
    from .sim import demo
    with _private_folder(session.options.folder) as folder, demo.serve(folder) as served:
        data = {'folder': str(served.folder), 'config_file': str(served.config_file),
                'socket': str(served.socket), 'start': str(served.starter), 'check': str(served.checker),
                'control': served.control}
        _print_answer(session.outside.out, session.json, Answer(
            'The simulated machines are running. Nothing about them is real.\n\n'
            f'Start the real service in a second terminal:\n  {served.starter}\n\n'
            f'Then ask it in a third one:\n  export HOSTNAP_SERVER={served.socket}\n  hostnap why\n'
            f'  hostnap drill\n\nWhat "hostnap check" says about these machines:\n  {served.checker}\n\n'
            f'Its configuration is in {served.config_file}\n'
            f'Let somebody use a guest, so that the host has to stay on:\n'
            f'  curl -d \'{{"verb": "person_arrives", "vmid": 4001}}\' -H "Content-Type: application/json" '
            f'{served.control}/do\n\nCtrl-C ends the simulation.', data))
        with _terminated_like_ctrl_c(), suppress(KeyboardInterrupt):
            while True:
                session.outside.sleep(3600.0)
    return Answer('', None)


@contextmanager
def _private_folder(chosen: Path | None) -> Iterator[Path]:
    """A new folder of the owner's choice, which stays, or one that is deleted at the end."""
    if chosen is None:
        with tempfile.TemporaryDirectory(prefix='hostnap-simulated-') as folder:
            yield Path(folder)
        return
    try:
        chosen.mkdir(mode=0o700)
    except FileExistsError:
        raise Refused(f'{chosen} is there already.', 'Give the name of a new folder.') from None
    except OSError as error:
        raise HostnapError(f'The folder {chosen} cannot be made: {error.strerror}.') from None
    yield chosen.resolve()


@contextmanager
def _terminated_like_ctrl_c() -> Iterator[None]:
    def end(*_: object) -> NoReturn:
        raise KeyboardInterrupt
    before = signal.signal(signal.SIGTERM, end)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


# --- the command line -----------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    """Raises instead of printing, so that a mistake can be told as JSON as well."""

    def error(self, message: str) -> NoReturn:
        raise WrongUse(_plainly(message), f'See "{self.prog} --help".')


def _plainly(message: str) -> str:
    """What argparse complains about, in a sentence for people."""
    missing = 'the following arguments are required: '
    if message == f'{missing}COMMAND':
        return 'A command is missing here.'
    if message.startswith(missing):
        return f'This is missing: {message.removeprefix(missing)}.'
    if found := re.fullmatch(r"argument (\S+): invalid choice: '(.*)' \(choose from (.*)\)", message):
        allowed = found[3].replace("'", '').split(', ')
        if found[1] != 'COMMAND':
            return f'"{found[2]}" is not possible for {found[1]}. Choose one of {", ".join(allowed)}.'
        near = difflib.get_close_matches(found[2], allowed, 1)
        return f'There is no command "{found[2]}" here.' + (f' Did you mean "{near[0]}"?' if near else '')
    message = message.removeprefix('argument ')
    return f'{message[:1].upper()}{message[1:]}'.rstrip('.') + '.'


def _length(text: str) -> float:
    try:
        return parse_duration(text)
    except BadConfig as error:
        raise argparse.ArgumentTypeError(f'"{text}" {error}. {error.hint}') from None


Command = Callable[[Session], Answer]


class _Commands:
    """Adds commands to a parser. Each has a sentence that says what it does and one example."""

    def __init__(self, parser: argparse.ArgumentParser) -> None:
        self._group = parser.add_subparsers(metavar='COMMAND', required=True)

    def add(self, name: str, do: Command | None, about: str, example: str, more: str = '', *,
            asks_daemon: bool = True, output: bool = True) -> argparse.ArgumentParser:
        text = f'{about}. {more}'.strip()
        parser = self._group.add_parser(
            name, help=about[:1].lower() + about[1:], description=textwrap.fill(text, 78),
            epilog=f'Example:\n  {example}', allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter)
        if do is not None:
            parser.set_defaults(do=do)
            _add_common(parser, asks_daemon=asks_daemon, output=output, again=True)
        return parser

    def group(self, name: str, about: str, example: str) -> _Commands:
        return _Commands(self.add(name, None, about, example))


def _add_common(parser: argparse.ArgumentParser, *, asks_daemon: bool = True, output: bool = True,
                again: bool = False) -> None:
    """These may stand before the command or behind it. ``again``: the one behind it does not undo the
    one before. ``output``: False for a command whose output is not hostnap's; it is told so then."""
    absent: Any = argparse.SUPPRESS if again else None
    parser.add_argument('--json', action='store_true', default=argparse.SUPPRESS if again else False,
                        help='print one JSON document' if output else argparse.SUPPRESS)
    if asks_daemon:
        parser.add_argument('--server', metavar='PLACE', default=absent,
                            help='socket or address of the service (default: $HOSTNAP_SERVER or '
                                 f'{DEFAULT_SOCKET})')
        parser.add_argument('--token-file', metavar='FILE', default=absent,
                            help='file with the token for an address (default: $HOSTNAP_TOKEN_FILE)')


def _add_reason(parser: argparse.ArgumentParser, default: str = '') -> None:
    parser.add_argument('--reason', required=not default, default=default, metavar='TEXT',
                        help='shown to everybody who asks why the host is on')


def _add_wait(parser: argparse.ArgumentParser, until: str) -> None:
    parser.add_argument('--wait', action='store_true', help=f'come back only when {until}')


def _add_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--config', type=Path, default=CONFIG_FILE, metavar='FILE',
                        help='the configuration file (default: %(default)s)')


def _add_confirm(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--confirm', metavar='NAME', help='the name of the host, instead of typing it')
    parser.add_argument('--confirm-other-machine', action='store_true',
                        help='you are sure that hostnap runs neither on the host nor in one of its guests; '
                             'only needed if hostnap cannot tell')


def _add_request(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--gpu', action='append', required=True, metavar='NAME',
                        help='a card, by its name in the configuration; may be repeated')
    parser.add_argument('--ttl', type=_length, required=True, metavar='TIME',
                        help='how long you need it, from the moment you get it, for example 2h')
    _add_reason(parser)
    parser.add_argument('--owner', metavar='NAME', help='whose claim it is (default: you)')
    parser.add_argument('--give-up-after', type=_length, default=WAIT_S, metavar='TIME',
                        help='how long to wait for the card at most (default: 1h)')
    parser.add_argument('--priority', type=int, default=0, metavar='N',
                        help=f'up to {MAX_PRIORITY}; higher ones are served first, nobody is ever sent away')
    parser.add_argument('--guest', type=int, metavar='VMID', help='start this guest once the card is free')
    parser.add_argument('--no-wake', action='store_true', help='only if the host is on anyway')


def build_parser(*, simulator: bool = True) -> argparse.ArgumentParser:
    """Without ``simulator`` the options of "simulate" are left out: to know them, the whole simulator
    has to be loaded, and every other command would be slower for it."""
    parser = _Parser(
        prog='hostnap', allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter,
        description=textwrap.fill('Lets a Proxmox VE host sleep when nobody uses it, and wakes it on '
                                  'demand. hostnap switches nothing off before you have run a drill and '
                                  'armed it.', 78),
        epilog='Example:\n  hostnap why\n\nTo begin, run "hostnap setup". Without a Proxmox host, try '
               '"hostnap simulate".')
    parser.add_argument('--version', action='version', version=f'hostnap {__version__}')
    _add_common(parser)
    commands = _Commands(parser)
    _add_looking(commands)
    _add_switching(commands)
    _add_holding(commands)
    _add_answering(commands)
    _add_owner(commands, simulator)
    return parser


def _add_looking(commands: _Commands) -> None:
    commands.add('status', status, 'Show the whole state on one screen', 'hostnap status')
    commands.add('why', why, 'Say why the host is on or off', 'hostnap why',
                 'Every reason with its age, and with its end if that is known.')
    one = commands.add('events', events, 'Show what has happened', 'hostnap events --limit 50 --follow')
    one.add_argument('--limit', type=int, default=30, metavar='N', help='how many, up to 500 (default: 30)')
    one.add_argument('--cause', default='', metavar='WORD', help='only this kind, for example drain-failed')
    one.add_argument('--after', type=int, metavar='N', help='only those behind this position')
    one.add_argument('--follow', action='store_true', help='stay and show new ones, until Ctrl-C')
    one = commands.add('report', report, 'Show how long the host slept and what kept it on',
                       'hostnap report --days 30')
    one.add_argument('--days', type=float, default=7, metavar='N', help='how far back, up to 90 (default: 7)')


def _add_switching(commands: _Commands) -> None:
    one = commands.add('wake', wake, 'Wake the host', 'hostnap wake --wait --reason "watch a film"',
                       'It then stays on for the time that "linger" sets. For longer, take a lease too. In a '
                       'script the pause after a failed wake applies; if you type it, it is skipped.')
    _add_reason(one, 'called by hand')
    one.add_argument('--give-up-after', type=_length, metavar='TIME',
                     help='stop trying after this time (default: 1 hour)')
    _add_wait(one, 'the host is ready or could not be woken')
    one = commands.add('sleep', sleep, 'Let the host sleep now', 'hostnap sleep --wait',
                       'This skips only the time without use. It ends with code 1 if the host is in use, and '
                       'waits up to 15 minutes for work that ends by itself.')
    _add_wait(one, 'the host is asleep or stays on')
    one = commands.add('pause', pause, 'Keep the host on for a while', 'hostnap pause 3h --reason "new disk"',
                       'It ends with code 1 if the host is off already, because a pause does not wake it.')
    one.add_argument('length', nargs='?', type=_length, metavar='TIME', help='how long (default: 2h)')
    one.add_argument('--until-resumed', action='store_true', help='no end; hostnap reminds you every day')
    _add_reason(one, 'maintenance')
    commands.add('resume', resume, 'End the pause', 'hostnap resume')
    one = commands.add('drill', drill, 'Switch the host off and on once, to see that it works',
                       'hostnap drill', 'It explains first what will happen, and asks. hostnap can be armed '
                       'only after a drill has passed.')
    _add_confirm(one)
    one = commands.add('arm', arm, 'Let hostnap switch the host off by itself', 'hostnap arm',
                       'It explains first what that means, and asks.')
    _add_confirm(one)
    commands.add('disarm', disarm, 'Go back to only watching', 'hostnap disarm')


def _add_holding(commands: _Commands) -> None:
    lease = commands.group('lease', 'Keep the host on for a time that ends by itself',
                           'hostnap lease acquire 2h --reason "long download"')
    one = lease.add('acquire', lease_acquire, 'Keep the host on',
                    'hostnap lease acquire 2h --reason "download"',
                    'A lease does not wake the host. It ends by itself, after 24 hours at the latest.')
    one.add_argument('length', type=_length, metavar='TIME', help='for example 45m or 2h')
    _add_reason(one)
    one.add_argument('--owner', metavar='NAME', help='whose lease it is (default: you)')
    one = lease.add('renew', lease_renew, 'Make a lease longer', 'hostnap lease renew l-example 2h')
    one.add_argument('id', metavar='ID')
    one.add_argument('length', type=_length, metavar='TIME', help='how long it lasts from now')
    one = lease.add('release', lease_release, 'Give a lease back', 'hostnap lease release l-example')
    one.add_argument('id', metavar='ID')
    lease.add('list', lease_list, 'Show all leases and the pause', 'hostnap lease list')

    claim = commands.group('claim', 'Share the graphics cards of the host',
                           'hostnap claim run --gpu card0 --ttl 2h --reason "render" -- ./render.sh')
    one = claim.add('acquire', claim_acquire, 'Claim a graphics card',
                    'hostnap claim acquire --gpu card0 --ttl 2h --reason "render" --wait',
                    'This wakes the host if it has to. The claim ends by itself.')
    _add_request(one)
    _add_wait(one, 'you have the card or cannot get it')
    one = claim.add('renew', claim_renew, 'Make a claim longer', 'hostnap claim renew c-example 2h')
    one.add_argument('id', metavar='ID')
    one.add_argument('ttl', type=_length, metavar='TIME', help='how long it lasts from now')
    one = claim.add('release', claim_release, 'Give the card back', 'hostnap claim release c-example')
    one.add_argument('id', metavar='ID')
    claim.add('list', claim_list, 'Show who has a card and who waits', 'hostnap claim list')
    one = claim.add('run', claim_run, 'Run a command that has a graphics card',
                    'hostnap claim run --gpu card0 --ttl 1h --reason "render" -- ./render.sh',
                    'The claim is renewed while the command runs and given back afterwards. If it cannot be '
                    'renewed, the command is stopped before the claim ends. The exit code is that of the '
                    'command. There is no --json, because the output belongs to the command.', output=False)
    _add_request(one)
    one.set_defaults(takes_command=True)

    backup = commands.group('backup', 'Look at backup windows and open one', 'hostnap backup status')
    backup.add('status', backup_status, 'Show open windows and the last good backups',
               'hostnap backup status')
    one = backup.add('history', backup_history, 'Show past windows', 'hostnap backup history --limit 10')
    one.add_argument('--limit', type=int, default=30, metavar='N', help='how many, up to 200 (default: 30)')
    one = backup.add('run', backup_run, 'Open a backup window now', 'hostnap backup run nightly --wait')
    one.add_argument('window', metavar='WINDOW', help='its name in the configuration')
    one.add_argument('job', nargs='*', metavar='JOB', help='only these jobs (default: all)')
    _add_wait(one, 'the window has closed')


def _add_answering(commands: _Commands) -> None:
    answer = commands.group('answer', 'Look at the addresses hostnap answers for, and give them back',
                            'hostnap answer status')
    answer.add('status', answer_status, 'Show the addresses hostnap answers for and their state',
               'hostnap answer status',
               'While a machine is proven off, hostnap answers ARP for its address and the fronts '
               'behind it answer in its place. It gives the address back before the owner comes '
               'on, and before any guest that uses it is started.')
    one = answer.add('release', answer_release, 'Give every claimed address back now',
                     'sudo hostnap answer release',
                     'This works while the service is stopped: it takes the addresses and their '
                     'policy rules off the claim interface itself, which needs root. A running '
                     'service does the same when it stops, and answers for the addresses again '
                     'while it runs.',
                     asks_daemon=False)
    _add_config(one)


def _add_owner(commands: _Commands, simulator: bool) -> None:
    one = commands.add('setup', setup, 'Set hostnap up with a few questions', 'sudo hostnap setup',
                       'Nothing is written before the last question.', asks_daemon=False)
    one.add_argument('--answers', metavar='FILE', help='take the answers from this file and ask nothing')
    _add_config(one)
    one = commands.add('check', check, 'Look whether everything is ready for sleeping and waking',
                       'sudo -u hostnap hostnap check', 'It changes nothing and also lists what goes dark '
                       'while the host sleeps. It ends with code 1 if something has to be repaired.')
    _add_config(one)
    power = commands.group('power', 'Check how the host is switched', 'sudo -u hostnap hostnap power check')
    one = power.add('check', power_check, 'Read every power source and the way to wake the host',
                    'sudo -u hostnap hostnap power check', 'It switches nothing.')
    _add_config(one)
    notify = commands.group('notify', 'Check how alerts reach you', 'hostnap notify test')
    notify.add('test', notify_test, 'Send a test message the way alerts are sent', 'hostnap notify test')
    config = commands.group('config', 'Check and show the configuration', 'hostnap config check')
    one = config.add('check', config_check, 'Check the configuration file',
                     'sudo -u hostnap hostnap config check', asks_daemon=False)
    _add_config(one)
    one = config.add('show', config_show, 'Show every setting and where its value comes from',
                     'hostnap config show')
    _add_config(one)
    one.add_argument('--running', action='store_true',
                     help='what the service uses now, which may be older than the file')
    one = commands.add('simulate', simulate, 'Watch hostnap look after a simulated host',
                       'hostnap simulate --days 7 --fault refusing-guest',
                       'You need no Proxmox host for this, and nothing real is touched.', asks_daemon=False)
    if simulator:
        _add_simulate(one)
    one = commands.add('support-bundle', support_bundle, 'Collect what a bug report needs into one file',
                       'hostnap support-bundle --output report.tar.gz',
                       'Names and addresses are replaced, secrets are never in it, and nothing is sent.')
    _add_config(one)
    one.add_argument('--output', type=Path, metavar='FILE', help='where to write it (default: this folder)')
    one.add_argument('--yes', action='store_true', help='write it without a question')


def _add_simulate(parser: argparse.ArgumentParser) -> None:
    from .sim.demo import LONGEST_DAYS, TROUBLES
    parser.add_argument('--days', type=int, metavar='N', help=f'how many, up to {LONGEST_DAYS} (default: 7)')
    parser.add_argument('--config', type=Path, metavar='FILE',
                        help='your own configuration (default: a small cluster)')
    parser.add_argument('--fault', default='', choices=tuple(TROUBLES), metavar='NAME',
                        help='what goes wrong meanwhile: ' + '; '.join(
                            f'{name}: {one.about}' for name, one in TROUBLES.items()))
    parser.add_argument('--serve', action='store_true',
                        help='run the simulated machines behind real ports, to try the real service on them')
    parser.add_argument('--folder', type=Path, metavar='FOLDER',
                        help='with --serve: a new folder for its files, which stays afterwards')


# --- running it -----------------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None, outside: Outside | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    outside = outside or Outside()
    for stream in (outside.out, outside.err, outside.typed):
        if isinstance(stream, io.TextIOWrapper):    # better a "?" than nothing at all
            stream.reconfigure(errors='replace')
    try:
        return _answer(given, outside)
    finally:
        for written in (outside.out, outside.err):
            _let_go(written)


def _answer(given: list[str], outside: Outside) -> int:
    """Runs the command and prints what came out, good or bad. Returns the exit code."""
    own, command = given, None
    if '--' in given:       # behind it stands a command that may have options of its own
        own, command = given[:given.index('--')], given[given.index('--') + 1:]
    as_json = '--json' in own
    try:
        answer = _run(own, command, outside)
        _print_answer(outside.out, as_json, answer)
        return answer.code
    except SystemExit as end:       # --help and --version
        return end.code if isinstance(end.code, int) else DONE
    except BrokenPipeError:
        return FAILED
    except KeyboardInterrupt:
        return _tell_error(outside, as_json, Interrupted('Stopped.'))
    except HostnapError as error:
        return _tell_error(outside, as_json, _before_setup(error))
    except Exception as error:
        return _tell_error(outside, as_json, _mistake(error))


def _run(given: Sequence[str], command: Sequence[str] | None, outside: Outside) -> Answer:
    parser = build_parser(simulator='simulate' in given)
    if not given and command is None:
        return Answer(parser.format_help().rstrip(), None, WRONG)
    options = parser.parse_args(given)
    if getattr(options, 'takes_command', False):
        if options.json:
            raise WrongUse('"hostnap claim run" has no --json, because the output belongs to the command.')
        if not command:
            raise WrongUse('There is no command to run.', 'Write it behind "--": hostnap claim run --gpu '
                                                          'card0 --ttl 1h --reason "render" -- ./render.sh')
    elif command is not None:
        raise WrongUse('Only "hostnap claim run" takes a command behind "--".')
    return options.do(Session(options, command or (), outside))


def _print_answer(out: IO[str], as_json: bool, answer: Answer) -> None:
    if as_json and answer.data is not None:
        _write(out, _json(answer.data, out))
    elif not as_json and answer.text:
        _write(out, answer.text)


def _json(data: Any, out: IO[str]) -> str:
    """Written as it is, or with escapes where the output cannot show every character of it."""
    text = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        text.encode(getattr(out, 'encoding', None) or 'utf-8')
    except UnicodeEncodeError:
        return json.dumps(data, indent=2)
    return text


_CODES: tuple[tuple[type[HostnapError], int, str], ...] = (
    (WrongUse, WRONG, 'wrong_use'), (Refused, WRONG, 'refused'), (BadConfig, WRONG, 'bad_config'),
    (NotReachable, UNREACHABLE, 'unreachable'), (Interrupted, STOPPED, 'interrupted'),
    (HostnapError, FAILED, 'failed'))


def _before_setup(error: HostnapError) -> HostnapError:
    """Nothing answers on a machine where nothing was set up yet: the journal would not tell why."""
    if isinstance(error, NotReachable) and error.code == 'unreachable' and not error.sent \
            and str(error).startswith('The hostnap service') and not CONFIG_FILE.exists():
        hint = (f'hostnap is not set up on this machine yet: there is no {CONFIG_FILE}. '
                'Run "sudo hostnap setup".')
        return NotReachable(str(error), hint, sent=False, code='unreachable')
    return error


def _tell_error(outside: Outside, as_json: bool, error: HostnapError) -> int:
    code, word = next((code, word) for kind, code, word in _CODES if isinstance(error, kind))
    word = getattr(error, 'code', '') or word
    if as_json:
        data = {'error': {'code': word, 'message': str(error), 'hint': error.hint}}
        try:
            print(_json(data, outside.out), file=outside.out, flush=True)
            return code
        except BrokenPipeError:
            return code
        except OSError:
            pass        # a full disk, for example: then in words
    look = _look_of(outside.err, outside.environ)
    with suppress(OSError):
        print(render.flow('\n'.join(part for part in (str(error), error.hint) if part), look),
              file=outside.err, flush=True)
    return code


def _mistake(error: Exception) -> HostnapError:
    """Nobody has thought of this. The person gets a sentence, and the details go into a file, without
    the text of the exception: it may quote anything, also something private."""
    from .daemon import where
    message = f'hostnap has made a mistake that is not yours ({where(error)}).'
    lines = [f'hostnap {__version__}, Python {sys.version.split()[0]}\n',
             'The texts of the errors are left out, because they may contain something private.\n']
    link: BaseException | None = error
    while link is not None:
        lines += [f'\n{type(link).__name__}\n', *traceback.format_tb(link.__traceback__)]
        link = link.__cause__ or link.__context__
    try:
        handle, path = tempfile.mkstemp(prefix='hostnap-error-', suffix='.txt')
        with os.fdopen(handle, 'w', encoding='utf-8') as file:
            file.writelines(lines)
    except OSError:
        return HostnapError(message, f'Please report it with the command you ran: {ISSUES}')
    return HostnapError(message, f'The details are in {path}. Please report it with this file '
                                 f'and the command you ran: {ISSUES}')


def _let_go(stream: IO[str]) -> None:
    """What could not be written is still in the stream. Python would try it once more at its end,
    complain, and change the exit code."""
    try:
        stream.flush()
    except OSError:
        with suppress(OSError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
