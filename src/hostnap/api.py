"""The HTTP API of the daemon: on a Unix socket for this machine, and with tokens over TCP.

Nothing here decides anything about the host. Every request is checked, handed to the function that
owns the matter, and followed by a nudge, so the engine sees it at once. What the answers look like
is written down in ``client.py``.

Three things are the business of this module alone:

* **Who asks.** The kernel says which user is at the other end of the socket; over TCP it is the
  name of the token. It is recorded with whatever the request changed.
* **What they may see.** The id of a lease or claim is the key to it. Whoever may only read gets a
  stand-in that is good for telling two of them apart and for nothing else.
* **That no client can hold up another, or the engine.** Every connection has a thread of its own,
  one request, a limit for each size and an end in time. The socket and the TCP address have
  separate places, also for requests that wait or take long, and within them each user or address
  has only its share, so the command line works whatever happens on the network. The database serves
  one at a time, so nothing here may keep it busy: see ``Api._read_report``.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import http
import json
import logging
import os
import pwd
import re
import select
import socket
import stat
import struct
import threading
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import tzinfo
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, unquote

from . import __version__, claims, holds
from .backup import Attempt, State, Window, last_attempts
from .claims import ClaimRequest
from .client import (
    API_VERSION,
    CLAIM_WAIT_S,
    AlertLine,
    AnswerLine,
    BackupRun,
    BackupStatus,
    BackupWindow,
    DayLine,
    DrillStatus,
    EventLine,
    EventPage,
    FrontLine,
    GuestStatus,
    IdleGuest,
    IdleStatus,
    LastGood,
    PowerSource,
    PowerStatus,
    ReasonLine,
    SleepStatus,
    Status,
    TrafficLine,
    UsageReport,
    WakeTime,
    from_json,
    to_json,
)
from .config import RIGHTS, ApiConfig, ApiToken, Config, HostPort, describe
from .doctor import Level, same_machine
from .engine import DayHours, Drill, Report, SleepRequest, Snapshot, day_hours, report
from .fronts import FrontStatus
from .fronts.limits import Deadline
from .fronts.message import CONTINUE, END, BadRequest, parse_request
from .fronts.message import Request as Head
from .fronts.relay import end_softly, left_within, tune
from .holds import WakeLimits
from .idle_stop import GuestIdle
from .model import BadConfig, HostnapError, Phase, Power, Refused
from .ports import Clock
from .probes import GuestTraffic
from .store import DAY_S, EVENT_KEEP_S, Event, Store, StoreError, Tx
from .web.metrics import METRICS_TYPE, metrics
from .web.page import headline, page
from .wiring import Ports

log = logging.getLogger('hostnap.api')

EVENTS_AT_ONCE = 500
SEARCHED_AT_ONCE = 5000     # events looked through for one request that wants a single cause
WINDOWS_AT_ONCE = 200
GOOD_WITHIN = 60            # windows searched for the last good backup of a job
REBIND_S = 60.0
STOP_S = 5.0                # for all clients together; one may wait for the alert command
_HOLD_KEYS = ('demand', 'lease', 'claim', 'backup', 'backup-silent', 'backup-window')


# --- what the API needs from the daemon; ``wiring.App`` fits --------------------------------------

class EngineLike(Protocol):
    snapshot: Snapshot

    def nudge(self) -> None: ...
    def sleep_now(self, who: str) -> SleepRequest: ...
    def start_drill(self, who: str) -> Drill: ...
    def arm(self, who: str) -> None: ...
    def disarm(self, who: str) -> None: ...
    def refusal(self, what: Literal['drill', 'arm']) -> Refused | None: ...


class PanelLike(Protocol):
    @property
    def fingerprint(self) -> str: ...


class BackupLike(Protocol):
    def run_now(self, window: str, jobs: Sequence[str] = (), *, who: str = '') -> str: ...
    def current(self) -> list[Window]: ...
    def history(self, limit: int = 30, window: str | None = None) -> list[Window]: ...
    def next_opening(self, now: float) -> float | None: ...


class FrontsLike(Protocol):
    def status(self) -> tuple[FrontStatus, ...]: ...


class AnsweredStatus(Protocol):
    """One address the answerer answers for, as ``answer.manager.ClaimStatus`` has it."""
    address: str
    scope: str
    state: str
    lease_left_s: float | None
    problem: str
    guest: int | None


class AnswererLike(Protocol):
    def status(self) -> tuple[AnsweredStatus, ...]: ...


class IdleStopsLike(Protocol):
    @property
    def idle(self) -> tuple[GuestIdle, ...]: ...


class EpisodeLike(Protocol):
    @property
    def key(self) -> str: ...
    @property
    def cause(self) -> str: ...
    @property
    def text(self) -> str: ...
    @property
    def since(self) -> float: ...
    @property
    def told_at(self) -> float: ...


class AlertsLike(Protocol):
    def open(self) -> Sequence[EpisodeLike]: ...
    def send_test(self, who: str) -> None: ...


class ProbesLike(Protocol):
    traffic: tuple[GuestTraffic, ...]


class AppLike(Protocol):
    @property
    def config(self) -> Config: ...
    @property
    def clock(self) -> Clock: ...
    @property
    def store(self) -> Store: ...
    @property
    def engine(self) -> EngineLike: ...
    @property
    def panel(self) -> PanelLike: ...
    @property
    def probes(self) -> ProbesLike: ...
    @property
    def backup(self) -> BackupLike: ...
    @property
    def fronts(self) -> FrontsLike: ...
    @property
    def answer(self) -> AnswererLike: ...
    @property
    def idle_stops(self) -> IdleStopsLike: ...
    @property
    def alerts(self) -> AlertsLike: ...
    @property
    def ports(self) -> Ports: ...
    @property
    def limits(self) -> WakeLimits: ...
    @property
    def tick_limit_s(self) -> float: ...


@dataclass(frozen=True)
class ApiLimits:
    """None of these is a setting: they bound what a slow, broken or hostile client can hold."""
    head_bytes: int = 16 * 1024
    headers: int = 50
    body_bytes: int = 64 * 1024
    request_s: float = 10.0         # for the whole request to arrive
    answer_s: float = 10.0          # for the whole answer to be taken
    parting_s: float = 1.0          # for the client to close
    connections: int = 64           # at a time, on the socket and on the TCP address each
    connections_each: int = 16      # of these for one user or address
    waiting: int = 32               # requests that wait for a claim
    waiting_each: int = 8
    wait_s: float = CLAIM_WAIT_S    # the longest such wait
    look_every_s: float = 1.0       # how often a waiting request looks at its claim
    status_s: float = 1.0           # one status serves everybody who asks within this time
    reports: int = 3                # usage reports that are being made or wait for their turn
    reports_each: int = 1


# --- requests and answers -------------------------------------------------------------------------

@dataclass(frozen=True)
class Caller:
    who: str                    # for events: a user's name, or 'api:<token>'
    source: str                 # for demands: 'cli:<user>' or 'api:<token>'
    rights: frozenset[str]
    place: Place                # whose share of everything that is limited this takes


Headers = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    content_type: str
    headers: Headers = ()

    def encode(self, *, head_only: bool) -> bytes:
        lines = [f'HTTP/1.1 {self.status} {http.HTTPStatus(self.status).phrase}',
                 f'Content-Type: {self.content_type}', f'Content-Length: {len(self.body)}',
                 'Cache-Control: no-store', 'X-Content-Type-Options: nosniff',
                 'Cross-Origin-Resource-Policy: same-origin',
                 *(f'{name}: {value}' for name, value in self.headers), 'Connection: close']
        head = '\r\n'.join(lines).encode('latin-1') + END
        return head if head_only else head + self.body


class ApiError(HostnapError):
    """A request that never reached the part of hostnap it was meant for."""

    def __init__(self, status: int, code: str, message: str, hint: str = '',
                 headers: Headers = ()) -> None:
        super().__init__(message, hint)
        self.status = status
        self.code = code
        self.headers = headers


class _ClientGone(Exception):
    """Nobody is left to answer."""


def _wrong(message: str, hint: str = '') -> ApiError:
    return ApiError(400, 'bad_request', message, hint)


def _not_found(message: str, hint: str = '') -> ApiError:
    return ApiError(404, 'not_found', message, hint)


def _json(value: Any, status: int = 200, headers: Headers = ()) -> Reply:
    return Reply(status, json.dumps(value, allow_nan=False).encode() + b'\n', 'application/json', headers)


def _failure(error: Exception) -> Reply:
    status, code, message = 500, 'mistake', 'hostnap made a mistake in this request.'
    hint, headers = 'Please report it, with the log of hostnapd.', Headers()
    if isinstance(error, BadRequest):
        status, code, message, hint = error.status, 'bad_request', str(error), ''
    elif isinstance(error, HostnapError):
        message, hint = str(error), error.hint
        if isinstance(error, ApiError):
            status, code, headers = error.status, error.code, error.headers
        elif isinstance(error, Refused):
            status, code = 409, 'refused'
        else:
            status, code = 503, 'bad_config' if isinstance(error, BadConfig) else 'unavailable'
    else:
        # The text of an unknown error may quote what the client sent, so only its kind and place are kept.
        place = traceback.extract_tb(error.__traceback__)[-1]
        log.error('A request failed: %s in %s, line %s.', type(error).__name__, place.name, place.lineno)
    return _json({'error': {'code': code, 'message': message, 'hint': hint}}, status, headers)


class Fields:
    """The values that came with a request, taken out one by one. Whatever is left over at the end was
    not understood, and a misspelt wish must not be passed over."""

    def __init__(self, values: Mapping[str, Any]) -> None:
        self._values = dict(values)

    def text(self, name: str, default: str | None = None) -> str:
        value = self._values.pop(name, None)
        if value is None:
            if default is None:
                raise _wrong(f'"{name}" is missing.')
            return default
        if not isinstance(value, str):
            raise _wrong(f'"{name}" must be a text.')
        return value

    def number(self, name: str) -> float | None:
        """Its range is judged by whoever uses it."""
        value = self._values.pop(name, None)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int | float)):
            raise _wrong(f'"{name}" must be a number.')
        return value

    def seconds(self, name: str) -> float:
        value = self.number(name)
        if value is None:
            raise _wrong(f'"{name}" is missing.', 'It is a number of seconds.')
        return value

    def whole(self, name: str) -> int | None:
        value = self.number(name)
        if value is not None and not isinstance(value, int):
            raise _wrong(f'"{name}" must be a whole number.')
        return value

    def flag(self, name: str, default: bool) -> bool:
        value = self._values.pop(name, None)
        if value is not None and not isinstance(value, bool):
            raise _wrong(f'"{name}" must be true or false.')
        return default if value is None else value

    def names(self, name: str) -> tuple[str, ...]:
        value = self._values.pop(name, None)
        if value is None:
            return ()
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise _wrong(f'"{name}" must be a list of names.')
        return tuple(value)

    def end(self) -> None:
        if self._values:
            raise _wrong(f'"{min(self._values)[:60]}" is not known here.', 'Look for a typing error.')


@dataclass(frozen=True)
class Request:
    caller: Caller
    names: tuple[str, ...]          # what stands in the path for '<id>'
    query: Mapping[str, str]
    body: Mapping[str, Any]
    gone: Callable[[float], bool]   # wait so long; True as soon as the client has left
    room: Room

    @property
    def fields(self) -> Fields:
        return Fields(self.body)

    def no_query(self) -> None:
        self.numbers()

    def numbers(self, **limits: tuple[float, float, float]) -> dict[str, float]:
        """The numbers in the address, each with its default, least and most. Nothing else may be there."""
        found = {name: default for name, (default, _, _) in limits.items()}
        for name, value in self.query.items():
            if name not in limits:
                raise _wrong(f'"{name[:60]}" is not known in this address.', 'Look for a typing error.')
            _, low, high = limits[name]
            if not re.fullmatch(r'[0-9]{1,20}(\.[0-9]{1,30})?(e[+-]?[0-9]{1,3})?', value, re.ASCII) \
                    or not low <= float(value) <= high:
                raise _wrong(f'"{name}" must be a number from {low:g} to {high:g}.')
            found[name] = int(value) if value.isdigit() else float(value)
        return found


# --- ids that entitle -----------------------------------------------------------------------------

_KEYS = re.compile(r'([lc])-[0-9a-f]{24}')
_OPENS = {'l': 'lease', 'c': 'claim'}


def hide_ids(value: Any, rights: Iterable[str]) -> Any:
    """The same JSON for somebody with these rights. Ids of leases and claims turn up in keys of
    reasons, in events and in sentences, so everything is searched and not only the fields named
    "id"."""
    hidden = {letter for letter, right in _OPENS.items() if right not in rights}

    def stand_in(found: re.Match[str]) -> str:
        if found[1] not in hidden:
            return found[0]
        return f'hidden-{hashlib.sha256(found[0].encode()).hexdigest()[:8]}'

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return _KEYS.sub(stand_in, item)
        if isinstance(item, dict):
            return {walk(key): walk(inner) for key, inner in item.items()}
        return [walk(inner) for inner in item] if isinstance(item, list) else item
    return walk(value) if hidden else value


# --- the status -----------------------------------------------------------------------------------

def is_ticking(app: AppLike) -> bool:
    """Has the engine looked at the host lately? A clock that was set counts as "no" until the next
    look, which is a minute away at most."""
    age_s = abs(app.clock.now() - app.engine.snapshot.at)
    return age_s <= app.config.controller.check_every_s + app.tick_limit_s


def build_status(app: AppLike, version: str, problem: str = '', refused: int = 0,
                 seen: Snapshot | None = None) -> Status:
    """``problem`` and ``refused``: of the API itself. If the database cannot be read there is still the
    last look of the engine, and that is worth more than an error."""
    seen = app.engine.snapshot if seen is None else seen
    now = app.clock.now()
    demands, leases = seen.demands, seen.leases
    live: tuple[claims.ClaimStatus, ...] = ()
    alerts: tuple[AlertLine, ...] = ()
    backup = BackupStatus((), app.backup.next_opening(now), ())
    problems = [seen.problem, problem]
    mode, idle, virtual_sleep = seen.mode, IdleStatus(seen.idle_s, seen.idle_needed_s, seen.sleeps_at), \
        seen.virtual_sleep
    try:
        with app.store.read() as tx:
            mode = tx.mode()
            demands, leases, live = holds.live_demands(tx), holds.live_leases(tx), claims.live(tx)
        alerts = tuple(AlertLine(one.key, one.cause, one.text, one.since, one.told_at)
                       for one in app.alerts.open())
        backup = replace(backup, open=tuple(_window(one) for one in app.backup.current()),
                         last_good=_last_good(app))
    except StoreError as error:
        problems.append(str(error))
    if mode is not seen.mode:       # changed a moment ago; what follows from it comes with the next look
        idle, virtual_sleep = IdleStatus(None, seen.idle_needed_s, None), None
    status = Status(
        api=API_VERSION, version=version, now=now, at=seen.at, looked_at=seen.looked_at,
        ticking=is_ticking(app), failing=seen.failing, host=seen.host,
        headline='', mode=mode, phase=seen.phase, step=seen.step, cause=seen.cause, since=seen.since,
        deadline=seen.deadline, busy=seen.busy, ready=seen.ready,
        power=_power(seen),
        idle=idle,
        reasons=tuple(ReasonLine(one.kind, one.key, one.text, one.since, one.until, one.counts, one.settling,
                                 one.detail) for one in seen.reasons),
        next_wake=None if seen.next_wake is None else WakeTime(seen.next_wake.at, seen.next_wake.source),
        guests=tuple(GuestStatus(one.vmid, one.name, one.role, one.status) for one in seen.guests),
        idle_guests=tuple(_idle(one) for one in app.idle_stops.idle),
        demands=demands, leases=leases, claims=live, backup=backup,
        fronts=tuple(_front(one) for one in app.fronts.status()),
        answer=tuple(_answer_line(one) for one in app.answer.status()), alerts=alerts,
        refused_connections=refused,
        virtual_sleep=virtual_sleep, last_failure=seen.last_failure, last_asleep=seen.last_asleep,
        last_awake=seen.last_awake, sleeps_today=seen.sleeps_today,
        sleep_request=None if seen.sleep_request is None else _sleep_request(seen.sleep_request),
        drill=None if seen.drill is None else _drill(app, seen.drill),
        problem=' '.join(dict.fromkeys(one for one in problems if one)))
    return replace(status, headline=headline(status, _zone(app)))


def _zone(app: AppLike) -> tzinfo | None:
    return app.config.controller.time_zone


def _grouped(reasons: Mapping[str, float]) -> Counter[str]:
    """The reasons of a report: ids taken out, and the kinds of holds counted together."""
    found: Counter[str] = Counter()
    for key, seconds in reasons.items():
        kind = key.partition(':')[0]
        found[kind if kind in _HOLD_KEYS else key] += seconds       # type: ignore[assignment]
    return found


def _power(seen: Snapshot) -> PowerStatus:
    sources = tuple(PowerSource(one.source, one.power, one.at, one.reason, one.watts, one.changing)
                    for one in seen.power_sources)
    return PowerStatus(seen.power, seen.power_text, seen.power_reason, seen.watts, tuple(seen.power_proven),
                       sources)


def _sleep_request(one: SleepRequest) -> SleepStatus:
    return SleepStatus(one.state, one.at, one.who, one.note)


def _drill(app: AppLike, one: Drill) -> DrillStatus:
    return DrillStatus(one.state, one.at, one.who, one.round, one.rounds, one.note, one.off_s, one.ready_s,
                       one.proves(app.panel.fingerprint))


def _idle(one: GuestIdle) -> IdleGuest:
    return IdleGuest(one.vmid, one.name, one.rate, one.idle_s, one.window_s, one.state, one.why)


def _front(one: FrontStatus) -> FrontLine:
    return FrontLine(one.name, one.kind, tuple(one.listen), one.ok, one.problem,
                     None if one.state is None else one.state.value, one.text, one.open, one.waiting,
                     dict(one.ignored), one.last_ignored)


def _answer_line(one: AnsweredStatus) -> AnswerLine:
    return AnswerLine(one.address, one.scope, one.state, one.lease_left_s, one.problem, one.guest)


def _window(one: Window) -> BackupWindow:
    return BackupWindow(one.id, one.name, one.local_date, one.opened, one.lease_until, one.hard_stop,
                        one.state.value, one.result, tuple(_run(run) for run in one.attempts))


def _run(one: Attempt) -> BackupRun:
    """Not its command, which may tell a secret, nor what identifies the run."""
    return BackupRun(one.id, one.job, one.plan.kind, one.plan.guest, one.plan.target, one.state.value,
                     one.started_at, one.ended_at, str(one.seen), one.seen_at, one.outcome, one.proof,
                     one.note, one.run_key)


def _last_good(app: AppLike) -> tuple[LastGood, ...]:
    """For each job that belongs to its window today. A job with several guests is good only if the
    backup of each of them was made."""
    found = []
    for window in app.config.backup.windows:
        history = app.backup.history(GOOD_WITHIN, window.name)
        for job in (one.name for one in window.jobs if one.enabled):
            of_job = ([run for run in last_attempts(past.attempts) if run.job == job] for past in history)
            good = next((runs for runs in of_job if runs and all(run.state is State.OK for run in runs)), [])
            found.append(LastGood(window.name, job, max((run.ended_at or 0.0 for run in good), default=None)))
    return tuple(found)


# --- the requests ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    method: str
    path: str                       # '<id>' stands for any one part
    right: str                      # '' for none
    answer: Callable[[Request], Reply]
    for_neighbours: bool = False    # also without a token from this machine

    def match(self, parts: Sequence[str]) -> tuple[str, ...] | None:
        own = self.path.split('/')[1:]
        if len(own) != len(parts) or any(mine not in ('<id>', given)
                                         for mine, given in zip(own, parts, strict=True)):
            return None
        return tuple(given for mine, given in zip(own, parts, strict=True) if mine == '<id>')


class Api:
    """What each request does. Knows nothing about connections."""

    def __init__(self, app: AppLike, version: str, limits: ApiLimits,
                 problem: Callable[[], str] = lambda: '', refused: Callable[[], int] = lambda: 0) -> None:
        self._app = app
        self._version = version
        self._limits = limits
        self._problem = problem
        self._refused = refused
        self._reporting = threading.Lock()
        self._next_report = Deadline(app.clock, 0.0)
        self._testing = threading.Lock()
        self._status_lock = threading.Lock()
        self._status: tuple[float, Snapshot, Status] | None = None
        self.routes = (
            Route('GET', '/', 'read', self._page, True),
            Route('GET', '/healthz', '', self._healthz),
            Route('GET', '/metrics', 'read', self._metrics, True),
            Route('GET', '/v1/status', 'read', self._get_status),
            Route('GET', '/v1/events', 'read', self._events),
            Route('GET', '/v1/report', 'read', self._report),
            Route('GET', '/v1/config', 'read', self._config),
            Route('POST', '/v1/wake', 'wake', self._wake),
            Route('GET', '/v1/demands/<id>', 'wake', self._demand),
            Route('POST', '/v1/sleep', 'operate', self._sleep),
            Route('POST', '/v1/pause', 'operate', self._pause),
            Route('POST', '/v1/resume', 'operate', self._resume),
            Route('POST', '/v1/drill', 'operate', self._start_drill),
            Route('POST', '/v1/arm', 'operate', self._arm),
            Route('POST', '/v1/disarm', 'operate', self._disarm),
            Route('POST', '/v1/notify/test', 'operate', self._notify_test),
            Route('GET', '/v1/leases', 'read', self._leases),
            Route('POST', '/v1/leases', 'lease', self._acquire_lease),
            Route('POST', '/v1/leases/<id>/renew', 'lease', self._renew_lease),
            Route('DELETE', '/v1/leases/<id>', 'lease', self._release_lease),
            Route('GET', '/v1/claims', 'read', self._claims),
            Route('POST', '/v1/claims', 'claim', self._acquire_claim),
            Route('GET', '/v1/claims/<id>', 'claim', self._claim),
            Route('POST', '/v1/claims/<id>/renew', 'claim', self._renew_claim),
            Route('DELETE', '/v1/claims/<id>', 'claim', self._release_claim),
            Route('GET', '/v1/backup/windows', 'read', self._windows),
            Route('POST', '/v1/backup/run', 'operate', self._backup_run),
        )

    def find(self, method: str, path: str) -> tuple[Route, tuple[str, ...]]:
        parts = [unquote(part, errors='replace') for part in path.split('/')[1:]]
        found = [(route, names) for route in self.routes if (names := route.match(parts)) is not None]
        if not found:
            raise _not_found('There is nothing at this address.', 'The requests are listed in the manual.')
        for route, names in found:
            if route.method == method:
                return route, names
        allowed = ', '.join(sorted({route.method for route, _ in found}))
        raise ApiError(405, 'bad_request', f'This address does not understand {method}.',
                       f'It understands {allowed}.', (('Allow', allowed),))

    # -- helpers --

    def _tell(self, request: Request, value: Any) -> Reply:
        return _json(hide_ids(to_json(value), request.caller.rights))

    @contextmanager
    def _change(self, caller: Caller) -> Iterator[Tx]:
        """A transaction whose events also say who asked, and a tick right after it."""
        with self._app.store.tx() as tx:
            before = tx.last_seq()
            yield tx
            tx.execute("UPDATE events SET detail = json_set(detail, '$.by', ?) WHERE seq > ?",
                       caller.who, before)
        self._acted()

    def _acted(self) -> None:
        with self._status_lock:
            self._status = None
        self._app.engine.nudge()

    def _current(self) -> tuple[Snapshot, Status]:
        """One look at the database serves everybody who asks at the same time."""
        with self._status_lock:
            now = self._app.clock.monotonic()
            if self._status is None or not 0 <= now - self._status[0] < self._limits.status_s:
                seen = self._app.engine.snapshot
                self._status = now, seen, build_status(self._app, self._version, self._problem(),
                                                       self._refused(), seen=seen)
            return self._status[1], self._status[2]

    def current(self) -> Status:
        return self._current()[1]

    # -- looking --

    def _healthz(self, request: Request) -> Reply:
        """For anybody, so it tells nothing about the host."""
        request.no_query()
        ticking = is_ticking(self._app)
        return _json({'ok': ticking}, 200 if ticking else 503)

    def _get_status(self, request: Request) -> Reply:
        request.no_query()
        return self._tell(request, self.current())

    def _page(self, request: Request) -> Reply:
        """It may stand open on a screen that others can see, so it never shows an id."""
        request.no_query()
        body, headers = page(from_json(Status, hide_ids(to_json(self.current()), ())), _zone(self._app))
        return Reply(200, body, 'text/html; charset=utf-8', headers)

    def _metrics(self, request: Request) -> Reply:
        request.no_query()
        seen, status = self._current()
        return Reply(200, metrics(status, seen).encode(), METRICS_TYPE)

    def _events(self, request: Request) -> Reply:
        query = dict(request.query)
        cause = query.pop('cause', '')
        given = replace(request, query=query).numbers(after=(-1, 0, 2**62), limit=(100, 1, EVENTS_AT_ONCE))
        after, limit = int(given['after']), int(given['limit'])
        if after < 0:
            with self._app.store.read() as tx:
                latest, position = tx.latest_events(limit, cause or None), tx.last_seq()
            return self._tell(request, EventPage(tuple(map(_event, reversed(latest))), position, False))
        return self._tell(request, self._events_after(after, limit, cause))

    def _events_after(self, after: int, limit: int, cause: str) -> EventPage:
        found: list[Event] = []
        for _ in range(SEARCHED_AT_ONCE // EVENTS_AT_ONCE):
            with self._app.store.read() as tx:
                if after > tx.last_seq():       # the numbers began anew: see ``Tx.events_after``
                    after = 0
                batch = tx.events_after(after, EVENTS_AT_ONCE)
            for event in batch:
                if len(found) == limit:
                    return EventPage(tuple(map(_event, found)), after, True)
                after = event.seq
                if cause in ('', event.cause):
                    found.append(event)
            if len(batch) < EVENTS_AT_ONCE:
                return EventPage(tuple(map(_event, found)), after, False)
        return EventPage(tuple(map(_event, found)), after, True)

    def _report(self, request: Request) -> Reply:
        days = request.numbers(days=(7, 0.01, EVENT_KEEP_S / DAY_S))['days']
        with request.room.reports.one(request.caller.place, 'Too many reports are being made already.',
                                      'Try again when the last one is there.'):
            made, hours = self._read_report(request, days)
        awake = _grouped(made.awake_for)
        by_day = tuple(DayLine(one.day, one.off_s, one.on_s, one.unlogged_s, _grouped(one.reasons))
                       for one in hours)
        traffic = tuple(TrafficLine(one.vmid, one.name, one.limit, one.rate, one.quietest, one.suggested)
                        for one in self._app.probes.traffic)
        return self._tell(request, UsageReport(made.since, made.until, made.seconds, awake, made.sleeps,
                                               made.would_sleeps, made.used_early, traffic, by_day))

    def _read_report(self, request: Request, days: float) -> tuple[Report, tuple[DayHours, ...]]:
        """A long history takes a second or more, and the engine cannot use the database meanwhile. So
        reports are made one after another, and after each the database is left to the others for as
        long as it was taken from them. The day view reads the same transaction and writes nothing."""
        with self._reporting:
            if request.gone(self._next_report.left()):
                raise _ClientGone
            with self._app.store.read() as tx:
                began = self._app.clock.monotonic()
                window = tx.now - days * DAY_S
                made = report(tx, window)
                hours = day_hours(tx, window, self._app.config.controller.time_zone)
            self._next_report = Deadline(self._app.clock, self._app.clock.monotonic() - began)
            return made, hours

    def _config(self, request: Request) -> Reply:
        request.no_query()
        config = self._app.config
        return self._tell(request, {'source': config.source, 'settings': describe(config)})

    # -- waking and sleeping --

    def _wake(self, request: Request) -> Reply:
        fields = request.fields
        reason, for_s, person = fields.text('reason'), fields.number('for_s'), fields.flag('person', False)
        fields.end()
        with self._change(request.caller) as tx:
            state = holds.demand(tx, request.caller.source, reason, explicit=True, person=person, ttl_s=for_s,
                                 limits=self._app.limits)
        return self._tell(request, state)

    def _demand(self, request: Request) -> Reply:
        request.no_query()
        with self._app.store.read() as tx, _missing_is_404():
            return self._tell(request, holds.find_demand(tx, request.names[0]))

    def _sleep(self, request: Request) -> Reply:
        request.fields.end()
        answer = self._app.engine.sleep_now(request.caller.who)
        self._acted()
        return self._tell(request, _sleep_request(answer))

    def _pause(self, request: Request) -> Reply:
        fields = request.fields
        reason, for_s = fields.text('reason'), fields.number('for_s')
        endless = fields.flag('until_resumed', False)
        fields.end()
        if endless and for_s is not None:
            raise _wrong('"for_s" and "until_resumed" exclude each other.')
        ttl_s = None if endless else holds.PAUSE_S if for_s is None else for_s
        with self._change(request.caller) as tx:
            paused = holds.pause(tx, request.caller.who, reason, ttl_s)
        return self._tell(request, paused)

    def _resume(self, request: Request) -> Reply:
        request.fields.end()
        with self._change(request.caller) as tx:
            resumed = holds.resume(tx)
        return self._tell(request, {'resumed': resumed})

    def _confirmed(self, request: Request) -> bool:
        """Switching the host off for the first time is not done by accident. Returns whether the owner is
        sure that hostnap runs on another machine."""
        fields = request.fields
        confirm, other = fields.text('confirm'), fields.flag('other_machine', False)
        fields.end()
        if confirm != self._app.config.host.name:
            raise Refused("This is not the host's name, so nothing was done.",
                          'Type the name of the host as "hostnap status" shows it.')
        return other

    def _require_other_machine(self, request: Request, sure: bool) -> None:
        """Never may a hostnap switch the host off that would go off with it. The owner can overrule only
        the doubt, not a clear sign."""
        seen = self._app.engine.snapshot
        if seen.power is Power.OFF and seen.power_reason != 'presumed_off':
            return          # it was off while this process ran: there is no better proof
        place = same_machine(self._app.config, self._app.ports)
        if place.level is Level.FAIL:
            raise Refused(f'{place.text} Nothing was done.', place.remedy)
        if place.level is Level.WARN and not sure:
            # While the host is asleep there is always a doubt. To wake it is the answer to that one, and
            # nobody should learn to overrule this check every evening.
            overrule = ('' if seen.phase is not Phase.AWAKE else ' Or, if you are sure that it is another '
                        'machine, add --confirm-other-machine to the command ("other_machine": true in a '
                        'request).')
            raise Refused(f'{place.text} Nothing was done.', f'{place.remedy}{overrule}')
        if request.gone(0.0):       # that took a while, and whoever gave up meanwhile counts on it
            raise _ClientGone

    def _require_all(self, request: Request, what: Literal['drill', 'arm']) -> None:
        """What the engine would refuse comes first. The look at this machine takes a while, and cannot
        succeed while the host is off; it would then give a reason that is not the real one."""
        sure = self._confirmed(request)
        refusal = self._app.engine.refusal(what)
        if refusal is not None:
            raise refusal
        self._require_other_machine(request, sure)

    def _start_drill(self, request: Request) -> Reply:
        self._require_all(request, 'drill')
        drill = self._app.engine.start_drill(request.caller.who)
        self._acted()
        return self._tell(request, _drill(self._app, drill))

    def _arm(self, request: Request) -> Reply:
        self._require_all(request, 'arm')
        self._app.engine.arm(request.caller.who)
        self._acted()
        return self._tell(request, {'mode': 'armed'})

    def _disarm(self, request: Request) -> Reply:
        request.fields.end()
        self._app.engine.disarm(request.caller.who)
        self._acted()
        return self._tell(request, {'mode': 'observe'})

    def _notify_test(self, request: Request) -> Reply:
        request.fields.end()
        if not self._testing.acquire(blocking=False):
            raise Refused('A test message is being sent already.', 'Wait until it has arrived or failed.')
        try:
            self._app.alerts.send_test(request.caller.who)
        finally:
            self._testing.release()
        return self._tell(request, {'sent': True})

    # -- leases --

    def _leases(self, request: Request) -> Reply:
        request.no_query()
        with self._app.store.read() as tx:
            return self._tell(request, {'leases': holds.live_leases(tx)})

    def _acquire_lease(self, request: Request) -> Reply:
        fields = request.fields
        owner, reason, for_s = fields.text('owner'), fields.text('reason'), fields.seconds('for_s')
        fields.end()
        with self._change(request.caller) as tx:
            lease = holds.acquire(tx, owner, reason, for_s)
        return self._tell(request, lease)

    def _renew_lease(self, request: Request) -> Reply:
        fields = request.fields
        for_s = fields.seconds('for_s')
        fields.end()
        with self._change(request.caller) as tx:
            lease = holds.renew(tx, request.names[0], for_s)
        return self._tell(request, lease)

    def _release_lease(self, request: Request) -> Reply:
        request.fields.end()
        with self._change(request.caller) as tx:
            lease = holds.release(tx, request.names[0])
        return self._tell(request, lease)

    # -- claims --

    def _claims(self, request: Request) -> Reply:
        request.no_query()
        with self._app.store.read() as tx:
            return self._tell(request, {'claims': claims.live(tx)})

    def _acquire_claim(self, request: Request) -> Reply:
        fields = request.fields
        wait_s, priority = fields.number('wait_s'), fields.whole('priority')
        wanted = ClaimRequest(
            fields.names('gpus'), fields.text('owner'), fields.text('reason'), fields.seconds('ttl_s'),
            claims.WAIT_S if wait_s is None else wait_s, priority or 0, fields.whole('guest'),
            fields.flag('wake', True), fields.text('op_id'))
        fields.end()
        if not wanted.op_id:
            raise _wrong('"op_id" is empty.', 'Choose a new one for each claim; it makes repeating safe.')
        with self._change(request.caller) as tx:
            status = claims.acquire(tx, wanted, self._app.config.host)
        return self._tell(request, status)

    def _claim(self, request: Request) -> Reply:
        """Waits only while the claim itself waits: what comes after "granted" is its owner's business."""
        wait_s = min(request.numbers(wait_s=(0, 0, DAY_S))['wait_s'], self._limits.wait_s)
        status = first = self._look_at_claim(request.names[0])
        if not wait_s or not _waits(first):
            return self._tell(request, status)
        with request.room.waiting.one(request.caller.place,
                                      'Too many requests are waiting for a claim already.',
                                      'Ask without "wait_s", every few seconds.'):
            left = Deadline(self._app.clock, wait_s)
            while left.left() and _waits(status) and status.claim.state == first.claim.state:
                if request.gone(min(self._limits.look_every_s, left.left())):
                    raise _ClientGone
                status = self._look_at_claim(request.names[0])
        return self._tell(request, status)

    def _look_at_claim(self, claim_id: str) -> claims.ClaimStatus:
        with self._app.store.read() as tx, _missing_is_404():
            return claims.find(tx, claim_id)

    def _renew_claim(self, request: Request) -> Reply:
        fields = request.fields
        ttl_s = fields.seconds('ttl_s')
        fields.end()
        with self._change(request.caller) as tx:
            status = claims.renew(tx, request.names[0], ttl_s)
        return self._tell(request, status)

    def _release_claim(self, request: Request) -> Reply:
        request.fields.end()
        with self._change(request.caller) as tx, _missing_is_404():
            before = claims.pieces(tx, request.names[0])
            status = claims.release(tx, request.names[0])
            given = claims.given_back(tx, before, self._app.config.host)
        return self._tell(request, replace(status, given=given))

    # -- backups --

    def _windows(self, request: Request) -> Reply:
        limit = int(request.numbers(limit=(30, 1, WINDOWS_AT_ONCE))['limit'])
        return self._tell(request, {'windows': [_window(one) for one in self._app.backup.history(limit)]})

    def _backup_run(self, request: Request) -> Reply:
        fields = request.fields
        window, jobs = fields.text('window'), fields.names('jobs')
        fields.end()
        window_id = self._app.backup.run_now(window, jobs, who=request.caller.who)
        self._acted()
        return self._tell(request, {'window_id': window_id})


@contextmanager
def _missing_is_404() -> Iterator[None]:
    """Around calls that refuse for one reason only: there is nothing with this id."""
    try:
        yield
    except Refused as refusal:
        raise _not_found(str(refusal), refusal.hint) from None


def _waits(status: claims.ClaimStatus) -> bool:
    return status.claim.state in ('queued', 'preparing')


def _event(one: Event) -> EventLine:
    return EventLine(one.seq, one.at, one.cause, one.severity, one.text, one.detail)


# --- connections ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Place:
    """Who takes a share: a user of this machine or an address."""
    who: str
    network: str = ''           # of an IPv6 address: the first half of it


class Shares:
    """Places that are limited in all, and for each who takes them. One machine can have a whole IPv6
    network to itself, but usually shares it with all its neighbours. So the addresses of one network
    are limited together as well, only not to the share of a single one."""

    def __init__(self, total: int, each: int) -> None:
        self._total = total
        self._each = each
        self._network = max(each, total - each)
        self._taken: Counter[Place] = Counter()
        self._lock = threading.Lock()

    def take(self, whose: Place) -> bool:
        with self._lock:
            of_network = sum(count for place, count in self._taken.items() if place.network == whose.network)
            if self._taken.total() >= self._total or self._taken[whose] >= self._each \
                    or (whose.network and of_network >= self._network):
                return False
            self._taken[whose] += 1
            return True

    def give_back(self, whose: Place) -> None:
        with self._lock:
            self._taken[whose] -= 1
            self._taken = +self._taken      # forget those that have none

    @contextmanager
    def one(self, whose: Place, message: str, hint: str) -> Iterator[None]:
        if not self.take(whose):
            raise ApiError(503, 'busy', message, hint, (('Retry-After', '5'),))
        try:
            yield
        finally:
            self.give_back(whose)


class Room:
    """What the clients of one door may take of everything that is limited. Each door has its own, so
    that nobody on the network can take the places of the command line."""

    def __init__(self, limits: ApiLimits) -> None:
        self.connections = Shares(limits.connections, limits.connections_each)
        self.waiting = Shares(limits.waiting, limits.waiting_each)
        self.reports = Shares(limits.reports, limits.reports_each)


class Door:
    """One address that clients connect to: a thread that lets them in, and who they are."""

    def __init__(self, clock: Clock, limits: ApiLimits, serve: Serve) -> None:
        self.problem = ''
        self.refused = 0            # connections that found no place, since the start
        self.room = Room(limits)
        self._clock = clock
        self._limits = limits
        self._serve = serve
        self._sock: socket.socket | None = None
        self._clients: dict[socket.socket, threading.Thread] = {}
        self._clients_lock = threading.Lock()
        self._stopping = threading.Event()
        # Closing a socket does not wake a thread that waits for it; a byte in this one does.
        self._bell, self._ear = socket.socketpair()
        self._thread = threading.Thread(target=self._run, name='api', daemon=True)

    # -- what differs --

    def _open(self) -> socket.socket:
        raise NotImplementedError

    def _place_of(self, client: socket.socket) -> Place:
        """Whose share a client takes."""
        raise NotImplementedError

    def caller(self, place: Place, head: Head, route: Route) -> Caller:
        """Raises ApiError if this one may not do that."""
        raise NotImplementedError

    def check_host(self, head: Head) -> None:
        """Raises ApiError if the client believes that it talks to somebody else."""

    # -- the same for both --

    def start(self) -> None:
        self._sock = self._open()
        self._thread.start()

    def stop(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        self._bell.send(b'x')
        if self._thread.is_alive():
            self._thread.join()
        with self._clients_lock:
            clients = dict(self._clients)
            for client in clients:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)       # ends whatever its thread waits for
        end = Deadline(self._clock, STOP_S)
        for thread in clients.values():
            thread.join(end.left())
        self._bell.close()
        self._ear.close()

    def _run(self) -> None:
        while not self._stopping.is_set():
            if self._sock is None:
                self._stopping.wait(REBIND_S)
                self._open_again()
            else:
                self._accept(self._sock)
        if self._sock is not None:
            self._sock.close()

    def _open_again(self) -> None:
        """Only for a door that may be shut for a while; the other one stays open once it is."""

    def _accept(self, sock: socket.socket) -> None:
        poll = select.poll()
        for one in (self._ear, sock):
            poll.register(one, select.POLLIN)
        if any(number == self._ear.fileno() for number, _ in poll.poll()):
            return
        try:
            client, _ = sock.accept()
        except OSError as error:
            if error.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                self._stopping.wait(1.0)        # until others have let go
            return
        try:
            place = self._place_of(client)
        except OSError:                         # it has left already
            client.close()
            return
        if not self.room.connections.take(place):
            self._refuse(client)
        elif not self._attend(client, place):
            self.room.connections.give_back(place)
            self._refuse(client)

    def _refuse(self, client: socket.socket) -> None:
        self.refused += 1
        _turn_away(client)

    def _attend(self, client: socket.socket, place: Place) -> bool:
        thread = threading.Thread(target=self._visit, args=(client, place), name='api-visit', daemon=True)
        with self._clients_lock:
            self._clients[client] = thread
        try:
            thread.start()
        except RuntimeError:                    # the system has no thread left
            self._forget(client)
            return False
        return True

    def _visit(self, client: socket.socket, place: Place) -> None:
        try:
            client.setblocking(True)
            self._serve(self, client, place)
        except (OSError, _ClientGone):
            pass                                # nobody is left to be told
        finally:
            self._forget(client)
            client.close()
            self.room.connections.give_back(place)

    def _forget(self, client: socket.socket) -> None:
        with self._clients_lock:
            self._clients.pop(client, None)


Serve = Callable[[Door, socket.socket, Place], None]        # one client, in a thread of its own


def _turn_away(client: socket.socket) -> None:
    """Without waiting: whoever has too many connections open must not hold up the door."""
    reply = _failure(ApiError(503, 'busy', 'Too many connections are open.', 'Try again in a moment.',
                              (('Retry-After', '1'),)))
    with suppress(OSError):
        client.setblocking(False)
        client.send(reply.encode(head_only=False))
    client.close()


class SocketDoor(Door):
    """The Unix socket. Its file says who may connect, and the kernel who did; they may do all."""

    def __init__(self, path: Path, clock: Clock, limits: ApiLimits, serve: Serve) -> None:
        super().__init__(clock, limits, serve)
        self._path = path
        self._own: tuple[int, int] | None = None

    def _open(self) -> socket.socket:
        """The new socket is made beside the old one and takes its place in one step, when its rights
        are set and it can answer."""
        self._check_old()
        draft = self._path.with_name(f'.{self._path.name}.{os.getpid()}')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            draft.unlink(missing_ok=True)
            sock.bind(str(draft))
            os.chmod(draft, 0o660)
            sock.listen(self._limits.connections)
            sock.setblocking(False)
            found = os.stat(draft)
            self._own = found.st_dev, found.st_ino
            os.rename(draft, self._path)
        except OSError as error:
            sock.close()
            with suppress(OSError):
                draft.unlink(missing_ok=True)
            raise BadConfig(f'The socket {self._path} cannot be created: {error.strerror or error}.',
                            'Its directory must exist and belong to the user that hostnapd runs as.',
                            ) from None
        return sock

    def _check_old(self) -> None:
        try:
            found = os.lstat(self._path)
        except OSError:
            return              # nothing there, or creating the new one tells what is wrong
        if not stat.S_ISSOCK(found.st_mode):
            raise BadConfig(f'{self._path} exists and is not a socket, so hostnap leaves it alone.',
                            'Remove it, or set another path in api.socket.')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            try:
                probe.connect(str(self._path))
            except (ConnectionRefusedError, FileNotFoundError):
                return          # left behind by a hostnapd that did not end in good order
            except OSError:
                pass            # somebody is there, only too busy to answer
        raise Refused(f'Another hostnapd is running already and answers at {self._path}.',
                      'Look at "systemctl status hostnapd". Two of them must never run for one host.')

    def stop(self) -> None:
        super().stop()
        with suppress(OSError):
            found = os.lstat(self._path)
            if self._own == (found.st_dev, found.st_ino):       # and not that of a successor
                os.unlink(self._path)

    def _place_of(self, client: socket.socket) -> Place:
        size = struct.calcsize('3i')
        _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
        return Place(f'uid-{uid}')

    def caller(self, place: Place, head: Head, route: Route) -> Caller:
        name = _user_name(place.who)
        return Caller(name, f'cli:{name}', frozenset(RIGHTS), place)


def _user_name(uid: str) -> str:
    """As it can stand in an event. A name that ``holds`` would refuse is replaced by the number."""
    try:
        name = pwd.getpwuid(int(uid.removeprefix('uid-'))).pw_name
    except KeyError:
        return uid
    return name if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._@+-]{0,59}', name, re.ASCII) else uid


class NetworkDoor(Door):
    """The optional TCP address. What a client may do depends on its token."""

    def __init__(self, listen: HostPort, tokens: Sequence[ApiToken], clock: Clock, limits: ApiLimits,
                 serve: Serve) -> None:
        super().__init__(clock, limits, serve)
        self._listen = listen
        self._tokens = tuple(tokens)
        self._names = {'localhost', '127.0.0.1', '[::1]', str(HostPort(listen.host, 0)).rpartition(':')[0]}

    @property
    def address(self) -> HostPort | None:
        """What it really listens on."""
        return None if self._sock is None else HostPort(*self._sock.getsockname()[:2])

    def start(self) -> None:
        """An address that is not there yet, for example during the boot, must not keep hostnap from
        starting."""
        self._open_again()
        self._thread.start()

    def _open_again(self) -> None:
        try:
            self._sock = self._open()
        except OSError as error:
            problem = f'The API cannot listen on {self._listen}: {error.strerror or error}.'
            if problem != self.problem:
                log.warning('%s It is tried again every minute.', problem)
            self.problem = problem
        else:
            self.problem = ''

    def _open(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET6 if ':' in self._listen.host else socket.AF_INET)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self._listen.host, self._listen.port))
            sock.listen(self._limits.connections)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        return sock

    def _place_of(self, client: socket.socket) -> Place:
        address = ip_address(str(client.getpeername()[0]).partition('%')[0])
        tune(client)
        if isinstance(address, IPv6Address) and not address.is_loopback:
            return Place(str(address), address.exploded[:19])
        return Place(str(address))

    def check_host(self, head: Head) -> None:
        """A page of another site can point its own name at 127.0.0.1 and then read what a program there
        says. Its requests still carry that name."""
        if ip_address(self._listen.host).is_loopback \
                and re.sub(r':[0-9]*\Z', '', head.get('host').lower()) not in self._names:
            raise ApiError(421, 'wrong_host', 'This address of hostnap only answers to its own name.',
                           'Use http://localhost with the port. A proxy in front must send that as "Host".')

    def caller(self, place: Place, head: Head, route: Route) -> Caller:
        kind, _, secret = head.get('authorization').partition(' ')
        if kind.lower() == 'basic' and route.path == '/':
            secret = _basic_password(secret)        # the only way in which a browser asks a person
        elif kind and kind.lower() != 'bearer':
            secret = ''
        if kind:
            token = self._token(secret.strip())
            if token is None:
                raise self._unknown(route, 'This token is not known.')
            return Caller(f'api:{token.name}', f'api:{token.name}', frozenset(token.rights), place)
        if not route.right or (route.for_neighbours and not self._tokens and _is_neighbour(place, head)):
            return Caller('anybody', 'anybody', frozenset(['read']) if route.right else frozenset(), place)
        raise self._unknown(route, 'This request needs a token.')

    def _token(self, secret: str) -> ApiToken | None:
        """All are compared, in constant time, so that the time tells nothing."""
        digest = hashlib.sha256(secret.encode('latin-1', 'replace')).hexdigest()
        return next((token for token, same in [(one, hmac.compare_digest(one.sha256, digest))
                                               for one in self._tokens] if same), None)

    def _unknown(self, route: Route, message: str) -> ApiError:
        asks = 'Basic realm="hostnap", charset="UTF-8"' if route.path == '/' else 'Bearer realm="hostnap"'
        hint = 'Enter the token as the password; the name does not matter.' if route.path == '/' else \
            'Send it as "Authorization: Bearer ...". Tokens are set in [[api.token]].'
        return ApiError(401, 'unauthorised', message, hint, (('WWW-Authenticate', asks),))


def _is_neighbour(place: Place, head: Head) -> bool:
    """A client on this machine, and not a proxy that speaks for one elsewhere. Not every proxy says so.
    That is why this counts only as long as there is no token at all: whoever has made one means it."""
    proxied = any(name.lower() in ('forwarded', 'via', 'x-real-ip') or name.lower().startswith('x-forwarded-')
                  for name, _ in head.headers)
    return not proxied and ip_address(place.who).is_loopback


def _basic_password(value: str) -> str:
    try:
        return base64.b64decode(value, validate=True).decode('latin-1').partition(':')[2]
    except ValueError:
        return ''


# --- the server -----------------------------------------------------------------------------------

class ApiServer:
    """Both addresses. ``start`` returns when they answer; ``stop`` ends every connection."""

    def __init__(self, app: AppLike, api: ApiConfig, version: str = __version__,
                 limits: ApiLimits = ApiLimits()) -> None:
        self._clock = app.clock
        self._limits = limits
        self._api = Api(app, version, limits, lambda: self.problem, lambda: self.refused)
        self._socket = SocketDoor(api.socket, app.clock, limits, self._serve)
        self._network = None if api.listen is None else NetworkDoor(
            api.listen, api.tokens, app.clock, limits, self._serve)

    @property
    def address(self) -> HostPort | None:
        """Where it listens for HTTP at the moment."""
        return None if self._network is None else self._network.address

    @property
    def problem(self) -> str:
        """Why the HTTP address is out of service, or ''. The socket is not affected by that."""
        return '' if self._network is None else self._network.problem

    @property
    def refused(self) -> int:
        """How many connections were turned away since the start, because too many were open."""
        return self._socket.refused + (0 if self._network is None else self._network.refused)

    def start(self) -> None:
        """Raises Refused if another hostnapd is running, and BadConfig if there can be no socket. Then
        nothing of it is left."""
        try:
            self._socket.start()
        except HostnapError:
            self.stop()
            raise
        if self._network is not None:
            self._network.start()

    def stop(self) -> None:
        if self._network is not None:
            self._network.stop()
        self._socket.stop()

    def _serve(self, door: Door, client: socket.socket, place: Place) -> None:
        """One request and its answer, in the client's own thread."""
        method = ''
        try:
            head, body = self._receive(client)
            method = head.method
            reply = self._answer(door, client, place, head, body)
        except (OSError, _ClientGone):
            raise
        except Exception as error:
            reply = _failure(error)
        client.settimeout(self._limits.answer_s)
        client.sendall(reply.encode(head_only=method == 'HEAD'))
        end_softly(client, self._clock, self._limits.parting_s)

    def _receive(self, client: socket.socket) -> tuple[Head, bytes]:
        deadline, limits = Deadline(self._clock, self._limits.request_s), self._limits
        data = b''
        while END not in data:
            if len(data) > limits.head_bytes:
                raise ApiError(431, 'too_large', 'The head of the request is too long.')
            data += _read(client, deadline)
        raw, _, body = data.partition(END)
        if len(raw) > limits.head_bytes or raw.count(b'\r\n') > limits.headers:
            raise ApiError(431, 'too_large', 'The request has too many or too long headers.')
        head = parse_request(raw + END)
        if head.length is None:
            raise ApiError(411, 'bad_request', 'The length of the request is missing.',
                           'Send it with "Content-Length", not in chunks.')
        if head.length > limits.body_bytes:
            raise ApiError(413, 'too_large', f'The request is longer than {limits.body_bytes // 1024} KiB.')
        if head.expects_continue and len(body) < head.length:
            client.sendall(CONTINUE)
        while len(body) < head.length:
            body += _read(client, deadline)
        return head, body[:head.length]

    def _answer(self, door: Door, client: socket.socket, place: Place, head: Head, body: bytes) -> Reply:
        door.check_host(head)
        method = 'GET' if head.method == 'HEAD' else head.method
        if method != 'GET' and any(name.lower() == 'origin' for name, _ in head.headers):
            raise ApiError(403, 'foreign', 'Requests that a web page sends may only read.',
                           'Use the hostnap command, or a program that sends no "Origin".')
        route, names = self._api.find(method, head.path)
        caller = door.caller(place, head, route)
        if route.right and route.right not in caller.rights:
            raise ApiError(403, 'forbidden', f'This token does not have the right "{route.right}".',
                           'Rights are given in [[api.token]] in the configuration.')
        request = Request(caller, names, _query(head.target), _body(body) if method != 'GET' else {},
                          lambda seconds: left_within(client, seconds), door.room)
        reply = route.answer(request)
        if method != 'GET':
            # The pattern and not the path, which may contain an id that entitles.
            log.info('%s: %s %s', caller.who, method, route.path)
        return reply


def _read(client: socket.socket, deadline: Deadline) -> bytes:
    """The time is for the whole request: a limit for each read would let a client send one byte at a
    time for ever."""
    try:
        if not deadline.left():
            raise TimeoutError
        client.settimeout(deadline.left())
        data = client.recv(16 * 1024)
    except TimeoutError:
        raise ApiError(408, 'too_slow', 'The request did not arrive in time.') from None
    if not data:
        raise _ClientGone
    return data


def _query(target: str) -> dict[str, str]:
    given = target.partition('?')[2]
    try:
        pairs = parse_qsl(given, keep_blank_values=True, max_num_fields=10) if given else []
    except ValueError:
        raise _wrong('The part of the address after "?" cannot be understood.') from None
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _wrong('The address gives the same value twice.')
    return found


def _body(data: bytes) -> dict[str, Any]:
    """An empty body stands for an empty object."""
    if not data.strip():
        return {}
    try:
        value = json.loads(data, object_pairs_hook=_no_repeats, parse_constant=_no_constants)
    except (ValueError, RecursionError):
        raise _wrong('The body of the request is not usable JSON.') from None
    if not isinstance(value, dict):
        raise _wrong('The body of the request must be a JSON object.')
    return value


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError('a name occurs twice')
    return found


def _no_constants(name: str) -> Any:
    raise ValueError(f'{name} is not JSON')
