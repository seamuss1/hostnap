"""The one client of hostnap's API, and the shape of what the API says.

The dataclasses here are the documented form of every answer: ``api.py`` fills them, ``to_json``
writes them and ``from_json`` reads them back, so both sides cannot drift apart. They are kept
apart from the types inside the daemon on purpose, because those may change and these may only
grow. All times are Unix seconds, all durations are seconds and end in ``_s``. A reader has to
ignore a key it does not know.

``Client`` talks to the daemon over its Unix socket or, with a token, over HTTP. Every call is
bounded in time and says no more than what the daemon answered:

* ``Refused``: understood and turned down, also a missing right or a wrong value;
* ``BadConfig``: the daemon's configuration does not allow it;
* ``Unavailable``: hostnap answered that it cannot do it at the moment;
* ``NotReachable``: nobody answered, or not hostnap. ``sent`` tells whether it may have acted.
"""
from __future__ import annotations

import http.client
import io
import json
import math
import secrets
import socket
import time
import types
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import MISSING, asdict, dataclass, field, fields, is_dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints
from urllib.parse import quote, urlencode, urlsplit

from .claims import ClaimRequest, ClaimStatus
from .config import Shown
from .holds import DemandState, Paused
from .model import (
    BadConfig,
    Demand,
    HostnapError,
    Kind,
    Lease,
    Mode,
    Phase,
    Power,
    Refused,
    Role,
    Unavailable,
)
from .store import Severity

API_VERSION = 1             # changes only if an old client would misread an answer
DEFAULT_SOCKET = Path('/run/hostnap/api.sock')
TIMEOUT_S = 10.0
NOTIFY_TIMEOUT_S = 270.0    # the alert command and the webhook may take two minutes each
CONFIRM_TIMEOUT_S = 60.0    # before a drill and before arming the controller and all guests are looked at
REPORT_TIMEOUT_S = 20.0     # reports are made one after another, and a long history takes a while
CLAIM_WAIT_S = 50.0         # the longest wait for a claim in one request; many proxies end it after 60
MAX_ANSWER_BYTES = 32 * 1024 * 1024

_T = TypeVar('_T')


class NotReachable(Unavailable):
    """No usable answer from the daemon. The command line exits with 3 for this, and only this."""


# --- what the API says --------------------------------------------------------------------------

@dataclass(frozen=True)
class PowerSource:
    """What one source said last. ``reason`` is a short code, such as 'timeout'."""
    source: str
    state: Power
    at: float
    reason: str
    watts: float | None
    changing: bool


@dataclass(frozen=True)
class PowerStatus:
    state: Power
    text: str
    reason: str
    watts: float | None
    proven: tuple[str, ...]         # sources whose "off" a drill has confirmed
    sources: tuple[PowerSource, ...]


@dataclass(frozen=True)
class ReasonLine:
    """One reason why the host is on. ``counts`` is False for a fault that no longer keeps it on."""
    kind: Kind
    key: str
    text: str
    since: float
    until: float | None             # when it ends by itself, if that is known
    counts: bool
    settling: bool                  # a measurement that has only begun, not a finding
    detail: Mapping[str, Any]


@dataclass(frozen=True)
class IdleStatus:
    for_s: float | None             # how long the host has been unused; None while it is used
    needed_s: float
    sleeps_at: float | None         # if nothing changes; None if that cannot be said


@dataclass(frozen=True)
class IdleGuest:
    """What the idle-stop policy measures of one running on-demand guest that it may ask to shut
    down."""
    vmid: int
    name: str
    rate: float | None              # bytes per second, both directions together; None until measured
    idle_s: float | None            # for how long it has not been used; None while unknown
    window_s: float                 # how long that must be before hostnap asks it to shut down
    state: str                      # 'busy', 'idle' or 'asked'
    why: str                        # why it keeps running, as the end of a sentence; empty when quiet


@dataclass(frozen=True)
class WakeTime:
    at: float
    source: str                     # 'schedule:<name>' or 'backup:<name>'


@dataclass(frozen=True)
class GuestStatus:
    vmid: int
    name: str
    role: Role | None               # None: not in the configuration
    status: str


@dataclass(frozen=True)
class FrontLine:
    name: str
    kind: str
    listen: tuple[str, ...]
    ok: bool                        # it is listening
    problem: str                    # why it is not
    state: str | None               # of the service behind it; None for magic packets
    text: str
    open: int
    waiting: int
    ignored: Mapping[str, int]      # requests not acted on, by reason, since hostnap started
    last_ignored: str


@dataclass(frozen=True)
class AlertLine:
    """Trouble that a person was told of and that is not over."""
    key: str
    cause: str
    text: str
    since: float
    told_at: float


@dataclass(frozen=True)
class AnswerLine:
    """One address hostnap answers for while its owner is off. ``state``: 'idle', 'probing',
    'waiting', 'held' or 'backoff'. ``lease_left_s``: how much of the lease is left, None when the
    address is not on the interface. ``guest``: whose address it is; None: the host's own."""
    address: str
    scope: str                    # 'host' or 'guest'
    state: str
    lease_left_s: float | None
    problem: str
    guest: int | None = None


@dataclass(frozen=True)
class SleepStatus:
    """The last "sleep now". ``state``: 'waiting', 'running', 'done', 'refused', 'expired' or
    'cancelled'."""
    state: str
    at: float
    who: str
    note: str


@dataclass(frozen=True)
class DrillStatus:
    """The last drill. ``state``: 'waiting', 'running', 'passed' or 'failed'."""
    state: str
    at: float
    who: str
    round: int
    rounds: int
    note: str
    off_s: float | None             # measured: from the first guest's stop until the host was off
    ready_s: float | None           # and from power-on until everything ran again
    counts: bool                    # it, or one before it, has proven the present power settings


@dataclass(frozen=True)
class BackupRun:
    """One run of one job. ``state``: 'waiting', 'starting', 'running', 'stopping', 'ok', 'failed',
    'skipped' or 'lost'."""
    id: str
    job: str
    kind: str                       # 'vzdump', 'command' or 'unit'
    guest: int | None
    target: str
    state: str
    started_at: float | None
    ended_at: float | None
    seen: str                       # what the last look at it gave, and when
    seen_at: float | None
    outcome: str                    # 'ok', or a short word for what went wrong
    proof: str                      # 'verified' or 'exit-code-only'
    note: str
    log: str                        # a Proxmox task id, or "target:unit"


@dataclass(frozen=True)
class BackupWindow:
    """One opening of a window. ``state``: 'opening', 'working' or 'closed'. ``result``: 'ok',
    'partial', 'failed', 'abandoned' or 'missed', and '' while it is open."""
    id: str
    name: str
    date: str                       # 'YYYY-MM-DD', with '+1', '+2', ... for those started by hand
    opened: float
    lease_until: float
    hard_stop: float
    state: str
    result: str
    runs: tuple[BackupRun, ...]


@dataclass(frozen=True)
class LastGood:
    """When every run of a job last succeeded together. None: not in the windows still known."""
    window: str
    job: str
    at: float | None


@dataclass(frozen=True)
class BackupStatus:
    open: tuple[BackupWindow, ...]  # also closed ones with a run that is still watched
    next_opening: float | None
    last_good: tuple[LastGood, ...]


@dataclass(frozen=True, kw_only=True)
class Status:
    """``GET /v1/status``."""
    api: int                        # ``API_VERSION`` of the daemon
    version: str                    # of hostnap
    now: float                      # hostnap's clock when it answered
    at: float                       # when it last tried to look at the host
    looked_at: float | None         # when it last succeeded, and so the age of nearly all below
    ticking: bool                   # False: that is so long ago that all below may be out of date
    host: str
    headline: str                   # the whole state in one or two sentences
    mode: Mode
    phase: Phase
    step: str                       # what happens now, in words
    cause: str                      # why the host is in this phase: 'idle', 'external', ...
    since: float                    # begin of the phase
    deadline: float | None          # of the present wait
    busy: bool                      # something is in progress
    ready: bool                     # the host is on, answers, and can start guests
    power: PowerStatus
    idle: IdleStatus
    reasons: tuple[ReasonLine, ...]     # the strongest first
    next_wake: WakeTime | None
    guests: tuple[GuestStatus, ...]
    idle_guests: tuple[IdleGuest, ...] = ()     # guests with an idle_stop that run; older daemons send none
    demands: tuple[Demand, ...]
    leases: tuple[Lease, ...]           # and the pause, whose ``kind`` is 'pause'
    claims: tuple[ClaimStatus, ...]
    backup: BackupStatus
    fronts: tuple[FrontLine, ...]
    answer: tuple[AnswerLine, ...] = ()      # the addresses answered for; older daemons send none
    alerts: tuple[AlertLine, ...]
    virtual_sleep: float | None     # in observe mode: since when the host would have been asleep
    last_failure: str               # of the present or last operation; kept until one succeeds
    last_asleep: float | None
    last_awake: float | None
    sleeps_today: int               # within the last 24 hours
    sleep_request: SleepStatus | None
    drill: DrillStatus | None
    problem: str                    # of hostnap itself, such as a full disk
    failing: bool = False           # the last look failed, so ``looked_at`` is older than ``at``
    refused_connections: int = 0    # to the API since its start, because too many were open


@dataclass(frozen=True)
class EventLine:
    seq: int
    at: float
    cause: str
    severity: Severity
    text: str
    detail: Mapping[str, Any]


@dataclass(frozen=True)
class EventPage:
    """Events, oldest first. ``next`` is the position to ask for next; ``more`` says that there is
    something behind it already."""
    events: tuple[EventLine, ...]
    next: int
    more: bool


@dataclass(frozen=True)
class TrafficLine:
    """The traffic of one guest in bytes per second. ``suggested`` is a limit that would fit, given
    only if the present one is too low for the guest's quietest time."""
    vmid: int
    name: str
    limit: int
    rate: float | None
    quietest: float | None
    suggested: int | None


@dataclass(frozen=True)
class DayLine:
    """One local day of the report: hours off, on and unlogged, and the reasons of the on time,
    by reason key without ids. ``unlogged_s`` is the time in which hostnapd did not run, or did
    not know whether the host was on."""
    day: str
    off_s: float
    on_s: float
    unlogged_s: float
    reasons: Mapping[str, float]


@dataclass(frozen=True)
class UsageReport:
    since: float
    until: float
    phases_s: Mapping[str, float]   # by phase; 'virtual-sleep' for sleeps in observe mode
    awake_for_s: Mapping[str, float]    # by the key of the strongest reason, without ids; '' is unused
    sleeps: int
    would_sleeps: int
    used_early: int                 # sleeps that somebody ended within 15 minutes
    traffic: tuple[TrafficLine, ...]
    days: tuple[DayLine, ...] = ()        # one row per local day; empty from an older daemon


# --- JSON and back ------------------------------------------------------------------------------

def to_json(value: Any) -> Any:
    """Dataclasses to what ``json`` can write."""
    if is_dataclass(value) and not isinstance(value, type):
        return {one.name: to_json(getattr(value, one.name)) for one in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): to_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [to_json(item) for item in value]
    return value


def from_json(kind: Any, value: Any) -> Any:
    """The reverse, by the type hints of the dataclass ``kind``. Raises ValueError if it does not
    fit. Keys that are not known are passed over: a newer daemon may say more."""
    if kind is Any:
        return value
    origin = get_origin(kind)
    if origin in (Union, types.UnionType):
        inner = next(one for one in get_args(kind) if one is not type(None))
        return None if value is None else from_json(inner, value)
    if origin is tuple:
        return tuple(from_json(get_args(kind)[0], item) for item in _checked(list, value))
    if origin is Mapping:
        return {key: from_json(get_args(kind)[1], item) for key, item in _checked(dict, value).items()}
    if is_dataclass(kind):
        return _object(kind, _checked(dict, value))
    if issubclass(kind, Enum):
        return kind(value)
    if kind is float and type(value) is int:
        return float(value)
    return _checked(kind, value)


def _checked(kind: type[_T], value: Any) -> _T:
    if type(value) is not kind:
        raise ValueError(f'expected {kind.__name__}, got {type(value).__name__}')
    return value


def _object(kind: Any, value: Mapping[str, Any]) -> Any:
    hints, found = get_type_hints(kind), {}
    for one in fields(kind):
        if one.name in value:
            found[one.name] = from_json(hints[one.name], value[one.name])
        elif one.default is MISSING and one.default_factory is MISSING:
            raise ValueError(f'{kind.__name__} has no {one.name}')
    return kind(**found)


# --- the client ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Resumed:
    resumed: bool


@dataclass(frozen=True)
class _Opened:
    window_id: str


@dataclass(frozen=True)
class _Leases:
    leases: tuple[Lease, ...]


@dataclass(frozen=True)
class _Claims:
    claims: tuple[ClaimStatus, ...]


@dataclass(frozen=True)
class _Windows:
    windows: tuple[BackupWindow, ...]


@dataclass(frozen=True)
class _Settings:
    settings: tuple[Shown, ...]


@dataclass(frozen=True)
class _Answer:
    status: int
    body: bytes = field(repr=False)


class Client:
    """The daemon. Each call opens a connection of its own, so one client serves several threads.

    ``server`` is the path of the Unix socket, or 'http://192.0.2.10:8787' or an 'https://' address
    together with a ``token``. Over plain HTTP the token can be read on the network, so outside of
    this machine use a TLS proxy or a network you trust.

    It also is the ``claim_run.ClaimClient``: ``acquire``, ``find``, ``renew`` and ``release``.
    """

    def __init__(self, server: str | Path = DEFAULT_SOCKET, token: str = '', *,
                 timeout_s: float = TIMEOUT_S) -> None:
        self._server = str(server)
        self._timeout_s = timeout_s
        self._headers = {'Accept': 'application/json', 'User-Agent': 'hostnap'}
        if token:
            if not (token.isascii() and token.isprintable()) or ' ' in token:
                raise BadConfig('The token contains characters that no token has.',
                                'Look for a space or a line break in the file it comes from.')
            self._headers['Authorization'] = f'Bearer {token}'
        self._url = _parse_url(self._server) if '://' in self._server else None

    def __repr__(self) -> str:
        return f'Client({self._server!r})'

    # -- looking --

    def status(self) -> Status:
        return self._get('/v1/status', Status)

    def events(self, after: int | None = None, limit: int = 100, cause: str = '') -> EventPage:
        """Oldest first. Without ``after`` these are the latest ones."""
        return self._get('/v1/events', EventPage, {'after': after, 'limit': limit, 'cause': cause or None})

    def report(self, days: float = 7) -> UsageReport:
        answer = self._ask('GET', '/v1/report', query={'days': days}, extra_s=REPORT_TIMEOUT_S)
        return self._read(UsageReport, answer)

    def config(self) -> tuple[Shown, ...]:
        """Every setting of the daemon with its value and origin; secrets are hidden."""
        return self._get('/v1/config', _Settings).settings

    def metrics(self) -> str:
        return self._ask('GET', '/metrics').body.decode('utf-8', 'replace')

    def healthy(self) -> bool:
        """Does the engine still look at the host? False also stands for a daemon that hangs."""
        return self._request('GET', '/healthz', None, self._timeout_s).status == 200

    # -- waking and sleeping --

    def wake(self, reason: str, for_s: float | None = None, *, person: bool = False) -> DemandState:
        """Ask for the host to be on. Returns at once; follow it with ``demand``. ``person``: somebody
        asks by hand at this moment, so a pause after a failed wake is skipped."""
        return self._post('/v1/wake', DemandState, {'reason': reason, 'for_s': for_s, 'person': person})

    def demand(self, demand_id: str) -> DemandState:
        """How a wake went: 'waiting', 'met', 'expired' or 'withdrawn', and why it failed so far."""
        return self._get(f'/v1/demands/{_segment(demand_id)}', DemandState)

    def sleep(self) -> SleepStatus:
        """Do not wait for the idle time. Follow it in ``Status.sleep_request``."""
        return self._post('/v1/sleep', SleepStatus)

    def pause(self, reason: str, for_s: float | None = None, *, until_resumed: bool = False) -> Paused:
        """No sleep for ``for_s``, by default two hours, or until ``resume``."""
        return self._post('/v1/pause', Paused,
                          {'reason': reason, 'for_s': for_s, 'until_resumed': until_resumed})

    def resume(self) -> bool:
        """End the pause. False if there was none."""
        return self._post('/v1/resume', _Resumed).resumed

    def drill(self, confirm: str, *, other_machine: bool = False) -> DrillStatus:
        """``confirm`` is the host's name, typed by a person. ``other_machine``: this person also knows that
        hostnap does not run on the host, in case hostnap cannot tell. Follow it in ``Status.drill``."""
        return self._read(DrillStatus, self._confirmed('/v1/drill', confirm, other_machine))

    def arm(self, confirm: str, *, other_machine: bool = False) -> None:
        """As for ``drill``."""
        self._confirmed('/v1/arm', confirm, other_machine)

    def _confirmed(self, path: str, confirm: str, other_machine: bool) -> _Answer:
        return self._ask('POST', path, {'confirm': confirm, 'other_machine': other_machine},
                         extra_s=CONFIRM_TIMEOUT_S)

    def disarm(self) -> None:
        self._ask('POST', '/v1/disarm', {})

    # -- leases --

    def leases(self) -> tuple[Lease, ...]:
        return self._get('/v1/leases', _Leases).leases

    def acquire_lease(self, owner: str, reason: str, for_s: float) -> Lease:
        return self._post('/v1/leases', Lease, {'owner': owner, 'reason': reason, 'for_s': for_s})

    def renew_lease(self, lease_id: str, for_s: float) -> Lease:
        return self._post(f'/v1/leases/{_segment(lease_id)}/renew', Lease, {'for_s': for_s})

    def release_lease(self, lease_id: str) -> Lease:
        return self._read(Lease, self._ask('DELETE', f'/v1/leases/{_segment(lease_id)}'))

    # -- claims --

    def claims(self) -> tuple[ClaimStatus, ...]:
        """The live ones: those that have their cards, then the queue in its order."""
        return self._get('/v1/claims', _Claims).claims

    def acquire(self, request: ClaimRequest) -> ClaimStatus:
        """Ask for cards. Returns at once, usually before they are granted; follow it with ``find``.
        To repeat a call whose answer was lost, repeat it with the same ``op_id``."""
        if not request.op_id:
            request = replace(request, op_id=f'client-{secrets.token_hex(12)}')
        return self._post('/v1/claims', ClaimStatus, asdict(request))

    def find(self, claim_id: str, wait_s: float = 0.0) -> ClaimStatus:
        """With ``wait_s`` the answer comes when a claim that still waits changes its state, or after
        this time, but never later than after 50 seconds."""
        path, wait_s = f'/v1/claims/{_segment(claim_id)}', min(max(0.0, wait_s), CLAIM_WAIT_S)
        answer = self._ask('GET', path, query={'wait_s': wait_s or None}, extra_s=wait_s)
        return self._read(ClaimStatus, answer)

    def renew(self, claim_id: str, ttl_s: float) -> ClaimStatus:
        return self._post(f'/v1/claims/{_segment(claim_id)}/renew', ClaimStatus, {'ttl_s': ttl_s})

    def release(self, claim_id: str) -> ClaimStatus:
        return self._read(ClaimStatus, self._ask('DELETE', f'/v1/claims/{_segment(claim_id)}'))

    # -- backups and alerts --

    def backup_windows(self, limit: int = 30) -> tuple[BackupWindow, ...]:
        """The latest first, open ones included."""
        return self._get('/v1/backup/windows', _Windows, {'limit': limit}).windows

    def backup_run(self, window: str, jobs: Sequence[str] = ()) -> str:
        """Open a window now, with all its enabled jobs or only these. Returns the window's id."""
        return self._post('/v1/backup/run', _Opened, {'window': window, 'jobs': list(jobs)}).window_id

    def notify_test(self) -> None:
        """Send a test message on the way that alerts take. Takes as long as that does."""
        self._ask('POST', '/v1/notify/test', {}, extra_s=NOTIFY_TIMEOUT_S)

    # -- one exchange --

    def _get(self, path: str, kind: type[_T], query: Mapping[str, Any] | None = None) -> _T:
        return self._read(kind, self._ask('GET', path, query=query))

    def _post(self, path: str, kind: type[_T], body: Mapping[str, Any] | None = None) -> _T:
        return self._read(kind, self._ask('POST', path, body or {}))

    def _read(self, kind: type[_T], answer: _Answer) -> _T:
        try:
            return from_json(kind, _parse(answer.body))
        except ValueError:
            raise self._strange('something that this version of the hostnap command does not '
                                'understand') from None

    def _ask(self, method: str, path: str, body: Mapping[str, Any] | None = None, *,
             query: Mapping[str, Any] | None = None, extra_s: float = 0.0) -> _Answer:
        given = {key: value for key, value in (query or {}).items() if value is not None}
        target = f'{path}?{urlencode(given)}' if given else path
        answer = self._request(method, target, body, self._timeout_s + extra_s)
        if answer.status == 200:
            return answer
        raise self._error(answer)

    def _request(self, method: str, target: str, body: Mapping[str, Any] | None,
                 timeout_s: float) -> _Answer:
        headers, data = dict(self._headers), None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = _dump({key: value for key, value in body.items() if value is not None})
        ends_at = time.monotonic() + timeout_s
        connection = self._connection(timeout_s)
        try:
            try:
                connection.connect()
            except OSError as error:
                raise self._unreachable(error) from None
            connection.sock = _BoundedSocket(connection.sock, ends_at)
            try:
                # A daemon that turns a request away does not wait for the rest of it. Its answer is there
                # already when sending fails.
                with suppress(BrokenPipeError, ConnectionResetError):
                    connection.request(method, target, data, headers)
                answer = connection.getresponse()
                content = answer.read(MAX_ANSWER_BYTES + 1)
            except TimeoutError:
                raise NotReachable(f'hostnap did not answer within {timeout_s:.0f} seconds.',
                                   'It may be stuck. Look at "systemctl status hostnapd".',
                                   code='timeout') from None
            except (OSError, http.client.HTTPException):
                raise NotReachable('hostnap ended the connection without an answer.',
                                   'It may have been restarted. Try again in a moment.',
                                   code='closed') from None
        finally:
            connection.close()
        if len(content) > MAX_ANSWER_BYTES:
            raise self._strange('more than any real answer')
        return _Answer(answer.status, content)

    def _connection(self, timeout_s: float) -> http.client.HTTPConnection:
        if self._url is None:
            return _UnixConnection(self._server, timeout_s)
        secure, host, port = self._url
        if secure:
            return http.client.HTTPSConnection(host, port, timeout=timeout_s)
        return http.client.HTTPConnection(host, port, timeout=timeout_s)

    def _unreachable(self, error: OSError) -> NotReachable:
        if self._url is not None:
            return NotReachable(f'hostnap cannot be reached at {self._server}.',
                                'Check the address, and that the hostnapd service runs there.', sent=False,
                                code='timeout' if isinstance(error, TimeoutError) else 'unreachable')
        if isinstance(error, PermissionError):
            return NotReachable(f'You may not use the socket of hostnap, {self._server}.',
                                'Use sudo, or let an administrator add you to the group "hostnap" and log '
                                'in again.', sent=False, code='not_allowed')
        return NotReachable('The hostnap service does not answer.',
                            'If it was just started or restarted, try again in a moment. Otherwise start it '
                            'with "systemctl start hostnapd"; "journalctl -u hostnapd" shows why it stopped.',
                            sent=False, code='unreachable')

    def _error(self, answer: _Answer) -> HostnapError:
        """What the daemon said went wrong, as the exception it began as."""
        try:
            error = _parse(answer.body)['error']
            code, message, hint = (str(error[name]) for name in ('code', 'message', 'hint'))
        except (ValueError, KeyError, TypeError):
            return self._strange(f'HTTP status {answer.status} without an explanation')
        if code == 'bad_config':
            return BadConfig(message, hint)
        if answer.status < 500:
            return Refused(message, hint)
        return Unavailable(message, hint, sent=code != 'busy', code=code)     # a busy daemon did nothing

    def _strange(self, what: str) -> NotReachable:
        return NotReachable(f'What answers at {self._server} said {what}.',
                            'Check that the address leads to hostnap, and that the command and the service '
                            'have the same version.', code='bad_answer')


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout_s: float) -> None:
        super().__init__('localhost', timeout=timeout_s)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class _BoundedSocket:
    """A connected socket as ``http.client`` uses it, with one end for everything together: a limit
    for each read would let an answer that trickles in take for ever."""

    def __init__(self, sock: socket.socket, ends_at: float) -> None:
        self._sock = sock
        self._ends_at = ends_at

    def sendall(self, data: bytes) -> None:
        self.limit()
        self._sock.sendall(data)

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(_Reader(self, self._sock.makefile('rb', buffering=0)))

    def close(self) -> None:
        self._sock.close()

    def limit(self) -> None:
        """For the next step: no more than what is left."""
        left_s = self._ends_at - time.monotonic()
        if left_s <= 0:
            raise TimeoutError
        self._sock.settimeout(left_s)


class _Reader(io.RawIOBase):
    def __init__(self, sock: _BoundedSocket, raw: socket.SocketIO) -> None:
        self._sock = sock
        self._raw = raw         # keeps the connection open until the whole answer has been read

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.limit()
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


def _parse_url(url: str) -> tuple[bool, str, int]:
    hint = 'Write it like http://192.0.2.10:8787, or give the path of the socket.'
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise BadConfig('This is not the address of a hostnap service.', hint) from None
    if '@' in parts.netloc:
        raise BadConfig('The address of hostnap must not contain a login.', 'The token goes into a file.')
    if parts.scheme not in ('http', 'https') or not host or parts.path not in ('', '/') or parts.query \
            or parts.fragment:
        raise BadConfig('This is not the address of a hostnap service.', hint)
    return parts.scheme == 'https', host, port or (443 if parts.scheme == 'https' else 80)


def _segment(name: str) -> str:
    """An id as one part of a path, so that none can lead to a different request."""
    return quote(name, safe='')


def _dump(body: Mapping[str, Any]) -> bytes:
    if any(isinstance(value, float) and not math.isfinite(value) for value in body.values()):
        raise Refused('A number in this request is not finite.')
    return json.dumps(body).encode()


def _parse(data: bytes) -> Any:
    """Raises ValueError for anything but one JSON document."""
    try:
        return json.loads(data)
    except RecursionError:
        raise ValueError('nested too deeply') from None
