"""Everything hostnap remembers, in one SQLite file.

All state is read and changed through ``with store.tx() as tx:``. A transaction holds the
only write lock, so a decision and the row that records it can never be separated by another
thread, and an event is saved together with the state it describes or not at all.

Three things are handled here so that no other module has to think of them:

* **The clock.** Times are wall clock, because they must survive a reboot of the controller.
  When the wall clock is set, every saved time that still matters moves with it.
* **A damaged file.** It is set aside, never deleted, and a new one starts in phase
  ``unknown`` and mode ``observe``.
* **A disk that cannot be written.** hostnap goes on from memory in mode ``observe``: it can
  still wake the host, but never puts it to sleep. Every minute it tries the disk again.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .model import HostnapError, Mode, Phase, Refused
from .ports import Clock

DAY_S = 86_400.0
CLOCK_JUMP_S = 5.0           # wall against monotonic clock; less than this is ordinary drift
LOCK_WAIT_S = 20.0           # how long a thread waits for another thread's transaction
BUSY_WAIT_S = 5.0            # the same for another process that has the file open
DISK_RETRY_S = 60.0          # how often a store in memory tries the disk again
EVENT_KEEP_S = 90 * DAY_S
EVENT_KEEP_ROWS = 100_000
BACKUP_KEEP_S = 365 * DAY_S
MAX_GAP_S = 300.0           # a silence longer than this between two ticks ends the run
RUN_NOTE_S = 60.0           # a run's newest tick is written this often, to spare the disk
PRUNE_EVERY = 500            # events between two clean-ups
FAULT_GAP_S = 600.0          # a fault unseen for longer starts its clock again
TEXT_LIMIT = 500
FINAL_CLAIMS = ('released', 'expired', 'failed')


class StoreError(HostnapError):
    """The store could not do what was asked. Nothing of the transaction was saved."""


class StoreBusy(StoreError):
    """Somebody else holds the store for longer than is normal. Trying again is safe."""


class Severity(StrEnum):
    INFO = 'info'      # the ordinary course of things
    NOTICE = 'notice'  # worth reading, nobody has to act
    ALERT = 'alert'    # a person should be told


# The one list of event causes. A module that records something new adds its cause here.
# ``alerts.py`` decides by severity, so a new alert needs no change there.
CAUSES: dict[str, Severity] = {
    # engine: sleeping
    'drain-started': Severity.INFO,
    'guest-stopped': Severity.INFO,
    'drain-cancelled': Severity.INFO,
    'drain-failed': Severity.ALERT,
    'power-off-asked': Severity.INFO,
    'power-off-lost': Severity.NOTICE,
    'power-off-slow': Severity.ALERT,
    'asleep': Severity.INFO,
    'would-sleep': Severity.INFO,
    'would-wake': Severity.INFO,
    'sleep-limit': Severity.ALERT,
    # engine: waking and staying awake
    'wake-started': Severity.INFO,
    'wake-retry': Severity.NOTICE,
    'wake-failed': Severity.ALERT,
    'awake': Severity.INFO,
    'external-on': Severity.INFO,
    'external-off': Severity.NOTICE,
    'unexpected-off': Severity.ALERT,
    'not-joined': Severity.ALERT,
    'guest-started': Severity.INFO,
    'guest-start-failed': Severity.ALERT,
    'restored': Severity.INFO,
    'awake-long': Severity.ALERT,
    'hold-long': Severity.ALERT,
    # cluster watch
    'cluster-short': Severity.ALERT,
    # hooks: the owner's own programs at fixed moments
    'hook-failed': Severity.ALERT,
    # engine: faults, drill, mode
    'fault-tolerated': Severity.ALERT,
    'fault-cleared': Severity.NOTICE,
    'power-unknown': Severity.ALERT,
    'tick-failed': Severity.ALERT,
    'drill-started': Severity.INFO,
    'drill-passed': Severity.NOTICE,
    'drill-failed': Severity.ALERT,
    'armed': Severity.NOTICE,
    'disarmed': Severity.NOTICE,
    # holds
    'demand': Severity.INFO,
    'demand-expired': Severity.NOTICE,
    'demand-withdrawn': Severity.INFO,
    'wake-budget': Severity.ALERT,
    'lease-acquired': Severity.INFO,
    'lease-renewed': Severity.INFO,
    'lease-released': Severity.INFO,
    'lease-expired': Severity.INFO,
    'paused': Severity.NOTICE,
    'resumed': Severity.NOTICE,
    'pause-ended': Severity.NOTICE,
    'pause-reminder': Severity.ALERT,
    # claims
    'claim-queued': Severity.INFO,
    'claim-preparing': Severity.INFO,
    'claim-granted': Severity.INFO,
    'claim-renewed': Severity.INFO,
    'claim-released': Severity.INFO,
    'claim-expired': Severity.NOTICE,
    'claim-failed': Severity.NOTICE,
    'guest-stop-failed': Severity.ALERT,
    # the answerer: answering for the addresses of sleeping machines
    'address-claimed': Severity.INFO,
    'address-released': Severity.INFO,
    'address-conflict': Severity.NOTICE,
    'answer-failed': Severity.ALERT,
    # idle stops
    'guest-idle-stop': Severity.INFO,
    'would-idle-stop': Severity.INFO,
    # backup window
    'window-opened': Severity.INFO,
    'window-closed': Severity.INFO,
    'window-partial': Severity.ALERT,
    'window-failed': Severity.ALERT,
    'window-abandoned': Severity.ALERT,
    'window-missed': Severity.ALERT,
    'job-started': Severity.INFO,
    'job-stopping': Severity.NOTICE,
    'job-ok': Severity.INFO,
    'job-failed': Severity.NOTICE,
    'job-skipped': Severity.NOTICE,
    'job-lost': Severity.ALERT,
    'job-settled': Severity.NOTICE,
    # fronts, alerts, daemon
    'front-disabled': Severity.ALERT,
    'front-ignored': Severity.INFO,
    'notify-failed': Severity.NOTICE,
    'schedule-missed': Severity.ALERT,
    'clock-unsynchronised': Severity.NOTICE,
    'clock-waits': Severity.ALERT,
    'controller-started': Severity.INFO,
    'controller-stopped': Severity.INFO,
    # the store itself
    'store-created': Severity.NOTICE,
    'store-replaced': Severity.ALERT,
    'store-unwritable': Severity.ALERT,
    'store-recovered': Severity.NOTICE,
    'record-corrected': Severity.NOTICE,
    'clock-jump': Severity.NOTICE,
}


def severity(cause: str) -> Severity:
    """A cause this version does not know is worth a look, but never a reason to fail."""
    return CAUSES.get(cause, Severity.NOTICE)


@dataclass(frozen=True)
class Event:
    seq: int
    at: float
    cause: str
    text: str
    detail: Mapping[str, Any]

    @property
    def severity(self) -> Severity:
        return severity(self.cause)


@dataclass(frozen=True)
class Fault:
    """Something broken that a check keeps finding."""
    key: str
    reason: str
    first_seen: float
    last_seen: float
    tolerated_at: float | None
    detail: Mapping[str, Any]


@dataclass(frozen=True)
class Sample:
    """From ``at`` until the next sample the host was in ``state`` because of ``reason_key``."""
    at: float
    state: str
    reason_key: str


@dataclass(frozen=True)
class Run:
    """One stretch in which hostnapd ran: ``began`` its first tick, ``last`` its newest."""
    began: float
    last: float


@dataclass(frozen=True)
class Operation:
    """The journal: where the host is in its life and what was under way.

    Change it with ``dataclasses.replace`` and save it before the effect it announces.
    ``intents`` and ``sent`` map the name of an effect ('power-off', 'start:4001') to the time
    it was decided and the time its request is known to have left.
    """
    id: str = ''
    phase: Phase = Phase.UNKNOWN
    step: str = ''
    cause: str = ''
    started: float = 0.0
    deadline: float | None = None
    guests: tuple[int, ...] = ()      # ran before the drain
    boot_time: float | None = None    # of the host, before the drain
    boot_id: str = ''
    intents: Mapping[str, float] = field(default_factory=dict)
    sent: Mapping[str, float] = field(default_factory=dict)
    attempts: int = 0
    last_error: str = ''
    drill: bool = False

    def times(self) -> list[float]:
        single = [t for t in (self.started, self.deadline, self.boot_time) if t]
        return [*single, *self.intents.values(), *self.sent.values()]

    def moved(self, move: Callable[[float], float]) -> Operation:
        """The same journal with every time passed through ``move``."""
        values = asdict(self)
        for name in ('started', 'deadline', 'boot_time'):
            if values[name]:
                values[name] = move(values[name])
        for name in ('intents', 'sent'):
            values[name] = {key: move(at) for key, at in values[name].items()}
        return Operation(**values)

    @staticmethod
    def parse(value: Any) -> Operation:
        """Raises ValueError, TypeError or KeyError for anything but a saved journal."""
        known = {name: value[name] for name in Operation.__dataclass_fields__ if name in value}
        known['phase'] = Phase(value['phase'])
        known['guests'] = tuple(int(vmid) for vmid in value.get('guests', ()))
        known['intents'] = dict(value.get('intents', {}))
        known['sent'] = dict(value.get('sent', {}))
        operation = Operation(**known)
        for at in operation.times():
            _number(at)
        return operation


def encode(value: Any) -> str:
    """JSON for a column. Refuses NaN and infinity, which would make a deadline endless."""
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(',', ':'))


def decode(text: str) -> Any:
    """The reverse of ``encode``, with the same refusal: '1e999' is valid JSON and infinite."""
    value = json.loads(text)
    _refuse_endless(value)
    return value


def _refuse_endless(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('a number is not finite')
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list | tuple):
        for item in value:
            _refuse_endless(item)


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f'{value!r} is not a usable time')
    return float(value)


# One entry per schema version, each a list of statements. Never change an entry that was
# released: add the next one.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        'CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT',
        # automatic: no person asked. wakes: this demand began a wake (the budget counts both).
        # asked_at: when a person last asked. failed_at: when a wake for it last failed.
        """CREATE TABLE demands (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, reason TEXT NOT NULL,
            created REAL NOT NULL, expires REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'waiting', note TEXT NOT NULL DEFAULT '',
            automatic INTEGER NOT NULL DEFAULT 0, wakes INTEGER NOT NULL DEFAULT 0,
            asked_at REAL, failed_at REAL) STRICT""",
        """CREATE TABLE leases (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, reason TEXT NOT NULL,
            created REAL NOT NULL, expires REAL,
            kind TEXT NOT NULL DEFAULT 'lease' CHECK (kind IN ('lease', 'pause')),
            CHECK (kind = 'pause' OR expires IS NOT NULL)) STRICT""",
        """CREATE TABLE claims (
            id TEXT PRIMARY KEY, op_id TEXT UNIQUE, gpus TEXT NOT NULL, owner TEXT NOT NULL,
            reason TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, guest INTEGER,
            wake INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, expires REAL NOT NULL,
            ttl REAL NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
            note TEXT NOT NULL DEFAULT '') STRICT""",
        """CREATE TABLE faults (
            key TEXT PRIMARY KEY, reason TEXT NOT NULL, first_seen REAL NOT NULL,
            last_seen REAL NOT NULL, tolerated_at REAL,
            detail TEXT NOT NULL DEFAULT '{}') STRICT""",
        """CREATE TABLE windows (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, local_date TEXT NOT NULL,
            opened REAL NOT NULL, lease_until REAL NOT NULL, hard_stop REAL NOT NULL,
            state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',
            UNIQUE (name, local_date)) STRICT""",
        """CREATE TABLE attempts (
            id TEXT PRIMARY KEY,
            window_id TEXT NOT NULL REFERENCES windows (id) ON DELETE CASCADE,
            job TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'waiting', handle TEXT,
            intent_at REAL, started_at REAL, ended_at REAL, seen_at REAL,
            seen TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '',
            proof TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '') STRICT""",
        'CREATE INDEX attempts_window ON attempts (window_id)',
        # AUTOINCREMENT: a reader's position stays valid when old events are deleted.
        """CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, cause TEXT NOT NULL,
            text TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}') STRICT""",
        """CREATE TABLE samples (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, state TEXT NOT NULL,
            reason_key TEXT NOT NULL) STRICT""",
    ),
    (
        # One row per stretch in which hostnapd ran, for the day report: ``began`` its first tick,
        # ``last`` its newest. A silence longer than MAX_GAP_S between two ticks begins a new row;
        # the time between two rows has no evidence and counts as unlogged, never into a state.
        'CREATE TABLE runs (began REAL NOT NULL, last REAL NOT NULL) STRICT',
    ),
)

# Rows whose times are still compared with the present, and those times. Not only ends: the
# age of a request or a fault is judged as well, and a boot is compared with an intent.
_LIVE_TIMES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ('demands', 'id', '1', ('created', 'expires', 'asked_at', 'failed_at')),
    ('leases', 'id', '1', ('created', 'expires')),
    ('claims', 'id', f'state NOT IN {FINAL_CLAIMS}', ('created', 'expires')),
    ('faults', 'key', '1', ('first_seen', 'last_seen', 'tolerated_at')),
    ('windows', 'id', "state != 'closed'", ('opened', 'lease_until', 'hard_stop')),
    ('attempts', 'id', 'ended_at IS NULL', ('intent_at', 'started_at', 'seen_at')),
)

# Ends, where each began, and the longest any of them may lie ahead.
_ENDS: tuple[tuple[str, str, str, float], ...] = (
    ('demands', 'created', 'expires', DAY_S),
    ('leases', 'created', 'expires', 7 * DAY_S),
    ('claims', 'created', 'expires', DAY_S),
    ('windows', 'opened', 'lease_until', 7 * DAY_S),
    ('windows', 'opened', 'hard_stop', 7 * DAY_S),
)
_LEASE_LIMIT_S = DAY_S       # a lease; the longer limit above is for a timed pause

# What somebody asked for to keep the host on until a set time: a lease, a pause, a card that was granted.
_PROMISES: tuple[tuple[str, str], ...] = (('leases', '1'), ('claims', "state = 'granted'"))

_DAMAGED = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
_UNWRITABLE = {sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_READONLY,
               sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM}
_BUSY = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


@dataclass(frozen=True)
class _Kept:
    """An end that was replaced by ``until`` for as long as the clock is not checked."""
    table: str
    key: str
    end: float
    until: float


class _Damaged(sqlite3.DatabaseError):
    """The file opened, but SQLite's own check found it inconsistent."""


def _code(error: BaseException) -> int:
    return getattr(error, 'sqlite_errorcode', 0) & 0xFF


def _is_damaged(error: BaseException) -> bool:
    return isinstance(error, _Damaged) or _code(error) in _DAMAGED


class Tx:
    """One transaction. Valid only inside its ``with`` block."""

    def __init__(self, db: sqlite3.Connection, now: float, *, writable: bool, durable: bool,
                 synchronised: Callable[[], bool], boot_seen: float,
                 from_earlier: Collection[float], unreadable: set[tuple[str, int]]) -> None:
        self.now = now    # one moment for the whole transaction, read after the lock was won
        self._db = db
        self._writable = writable
        self._durable = durable
        self._synchronised = synchronised
        self._boot_seen = boot_seen
        self._from_earlier = from_earlier
        self._unreadable = unreadable
        self._newest = 0  # the last event of this transaction
        self._open = True

    def age(self, at: float) -> float:
        """How long ago something happened, at least. Every rule of the kind "ten minutes later"
        must ask this and not subtract: a time saved before the controller rebooted can lie in the
        future for as long as the clock is wrong. It is then as old as the present boot, and
        grows. Not for ends: those are never too far ahead and are compared with ``now``."""
        age = self.now - at
        if at > self.now or at in self._from_earlier:
            return max(age, self.now - self._boot_seen)
        return age

    # -- plain SQL, for the modules that own a table --

    def query(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        self._check(params)
        return self._db.execute(sql, params).fetchall()

    def query_one(self, sql: str, *params: Any) -> sqlite3.Row | None:
        rows = self.query(sql, *params)
        return rows[0] if rows else None

    def execute(self, sql: str, *params: Any) -> int:
        """Run one changing statement and return how many rows it touched."""
        if not self._writable:
            raise RuntimeError('this transaction only reads; use store.tx() to change something')
        self._check(params)
        return self._db.execute(sql, params).rowcount

    def _check(self, params: Collection[Any]) -> None:
        if not self._open:
            raise RuntimeError('this transaction has already ended')
        for value in params:
            # SQLite stores NaN as NULL, and NULL can mean "without an end".
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError('a number to be saved is not finite')

    # -- meta --

    def get(self, key: str, default: Any = None) -> Any:
        row = self.query_one('SELECT value FROM meta WHERE key = ?', key)
        return default if row is None else decode(row['value'])

    def put(self, key: str, value: Any) -> None:
        """Save a JSON value. Times inside it do not follow a clock that is set: keep a
        deadline in the journal or in a table instead."""
        self.execute('INSERT INTO meta VALUES (?, ?) '
                     'ON CONFLICT (key) DO UPDATE SET value = excluded.value', key, encode(value))

    def delete(self, key: str) -> None:
        self.execute('DELETE FROM meta WHERE key = ?', key)

    # -- mode and journal --

    def mode(self) -> Mode:
        return Mode(self.get('mode', Mode.OBSERVE))

    def set_mode(self, mode: Mode) -> None:
        if mode is Mode.ARMED and not self._durable:
            raise Refused('hostnap cannot be armed while it cannot write to its disk.',
                          'Free some space or repair the disk; "hostnap status" shows the problem.')
        self.put('mode', mode)
        self.delete(_MODE_ON_DISK)

    def operation(self) -> Operation:
        """The journal; phase ``unknown`` when nothing was ever recorded."""
        value = self.get('operation')
        return Operation() if value is None else Operation.parse(value)

    def save_operation(self, operation: Operation) -> None:
        self.put('operation', asdict(operation))

    # -- events --

    def event(self, cause: str, text: str, detail: Mapping[str, Any] | None = None) -> int:
        """Record what happened, together with the state change of this transaction. Returns
        its sequence number. ``text`` is one sentence for a person. Never pass a secret."""
        self.execute('INSERT INTO events (at, cause, text, detail) VALUES (?, ?, ?, ?)',
                     self.now, cause, _capped(text), encode(dict(detail or {})))
        self._newest = int(self.query('SELECT last_insert_rowid()')[0][0])
        if self._newest % PRUNE_EVERY == 0:
            self.prune()
        return self._newest

    def events_after(self, seq: int, limit: int = 500) -> list[Event]:
        """The next events after ``seq``, oldest first. For readers that keep their position. The
        events of a file that replaces a lost one follow on from it. Only if the clock was wrong
        at that moment can ``last_seq`` lie below a position: then read again from 0."""
        return self._events(self.query('SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?',
                                       seq, limit))

    def latest_events(self, limit: int = 50, cause: str | None = None) -> list[Event]:
        """The newest events, newest first, of one cause if given."""
        return self._events(self.query('SELECT * FROM events WHERE ? IS NULL OR cause = ? '
                                       'ORDER BY seq DESC LIMIT ?', cause, cause, limit))

    def last_seq(self) -> int:
        """The position of the newest event, even if that one was deleted for its age."""
        return int(self.query("SELECT seq FROM sqlite_sequence WHERE name = 'events'")[0][0])

    def _events(self, rows: list[sqlite3.Row]) -> list[Event]:
        return [Event(row['seq'], row['at'], row['cause'], row['text'],
                      self._detail('events', row['seq'], row['detail'])) for row in rows]

    def _detail(self, table: str, row_number: int, text: str) -> Mapping[str, Any]:
        """The details of a row. They only explain it: damage there must not hide what the row says, or
        end a tick that would have woken the host. It is read as empty, and ``Store.tx`` puts it right."""
        try:
            found = decode(text)
            if isinstance(found, dict):
                return found
        except (ValueError, RecursionError):
            pass
        self._unreadable.add((table, row_number))
        return {}

    # -- fault ledger --

    def fault_seen(self, key: str, reason: str, detail: Mapping[str, Any] | None = None) -> Fault:
        """A check found this fault now. Its clock runs from the first sighting and starts
        again after a long gap, unless the fault was already tolerated."""
        self.execute(
            """INSERT INTO faults VALUES (?1, ?2, ?3, ?3, NULL, ?4)
               ON CONFLICT (key) DO UPDATE SET reason = ?2, last_seen = ?3, detail = ?4,
                   first_seen = CASE WHEN tolerated_at IS NULL AND last_seen < ?5
                                     THEN ?3 ELSE first_seen END""",
            key, _capped(reason), self.now, encode(dict(detail or {})), self.now - FAULT_GAP_S)
        return self._fault(self.query('SELECT rowid AS number, * FROM faults WHERE key = ?', key)[0])

    def fault_tolerated(self, key: str) -> None:
        """From now on this fault is reported but no longer keeps the host awake."""
        self.execute('UPDATE faults SET tolerated_at = ? WHERE key = ? AND tolerated_at IS NULL',
                     self.now, key)

    def settle_faults(self, found: Collection[str]) -> list[Fault]:
        """After a complete round of checks: forget what is over. ``found`` are the keys seen in
        this round. A fault counts as repaired when it was not found for the length of the gap:
        one that flickers is waited out only once, and somebody is told about it only once.
        Returns the repaired ones that had been tolerated."""
        gone = [fault for fault in self.faults()
                if fault.key not in found and fault.last_seen < self.now - FAULT_GAP_S]
        for fault in gone:
            self.execute('DELETE FROM faults WHERE key = ?', fault.key)
        return [fault for fault in gone if fault.tolerated_at is not None]

    def faults(self) -> list[Fault]:
        return [self._fault(row) for row in self.query(
            'SELECT rowid AS number, * FROM faults ORDER BY first_seen, key')]

    def _fault(self, row: sqlite3.Row) -> Fault:
        return Fault(row['key'], row['reason'], row['first_seen'], row['last_seen'],
                     row['tolerated_at'], self._detail('faults', row['number'], row['detail']))

    # -- samples for the report --

    def sample(self, state: str, reason_key: str = '') -> None:
        """Note what the host does and why. Only a change makes a row."""
        last = self.query_one('SELECT state, reason_key FROM samples ORDER BY seq DESC LIMIT 1')
        if last is None or tuple(last) != (state, reason_key):
            self.execute('INSERT INTO samples (at, state, reason_key) VALUES (?, ?, ?)',
                         self.now, state, reason_key)

    def samples(self, since: float) -> list[Sample]:
        """Changes since then, oldest first, led by the one that was in force at that time."""
        rows = self.query(
            """SELECT at, state, reason_key FROM samples WHERE seq >= coalesce(
                   (SELECT max(seq) FROM samples WHERE at <= ?), 0) ORDER BY seq""", since)
        return [Sample(*row) for row in rows]

    # -- runs of hostnapd, for the report --

    def run(self) -> None:
        """Note that hostnapd ran: one row per stretch of ticks. A silence longer than
        ``MAX_GAP_S`` begins a new row; the time between two rows has no evidence. The row is
        written once in ``RUN_NOTE_S`` and not at every tick, so that a quiet tick still writes
        nothing; whoever reads the rows takes the newest one to reach the present while it is
        younger than ``MAX_GAP_S``. A clock that lies a little behind the last tick moves no row
        backwards. A row far in the future is left by a clock that was wrong once: a new row
        begins, or nothing would be noted until the clock had caught up with it."""
        newest = self.query_one('SELECT last FROM runs ORDER BY rowid DESC LIMIT 1')
        if newest is None or abs(self.now - newest['last']) > MAX_GAP_S:
            self.execute('INSERT INTO runs (began, last) VALUES (?, ?)', self.now, self.now)
        elif self.now - newest['last'] >= RUN_NOTE_S:
            self.execute('UPDATE runs SET last = ? WHERE rowid = (SELECT max(rowid) FROM runs)', self.now)

    def runs(self, since: float) -> list[Run]:
        """The runs that reach into ``since`` and after it, oldest first."""
        rows = self.query('SELECT began, last FROM runs WHERE last >= ? ORDER BY began', since)
        return [Run(*row) for row in rows]

    # -- retention --

    def history_bytes(self) -> int:
        """Space used by SQLite pages, excluding free pages that can be reused."""
        pages = self.query_one('PRAGMA page_count')
        free = self.query_one('PRAGMA freelist_count')
        size = self.query_one('PRAGMA page_size')
        if pages is None or free is None or size is None:
            return 0
        return int((pages[0] - free[0]) * size[0])

    def prune(self) -> None:
        """Drop old history. Runs by itself every few hundred events. By age only while the
        clock can be trusted: a wrong date must not erase the history."""
        for table in ('events', 'samples'):
            self.execute(f'DELETE FROM {table} WHERE seq <= (SELECT max(seq) FROM {table}) - ?',
                         EVENT_KEEP_ROWS)
        if not self._synchronised():
            return
        old = self.now - EVENT_KEEP_S
        self.execute('DELETE FROM events WHERE at < ?', old)
        self.execute('DELETE FROM samples WHERE at < ? AND seq < (SELECT max(seq) FROM samples)', old)
        # Runs go by age only, never by row count: any report window must keep its liveness record.
        self.execute('DELETE FROM runs WHERE last < ?', old)
        self.execute('DELETE FROM demands WHERE expires < ?', old)
        self.execute(f'DELETE FROM claims WHERE state IN {FINAL_CLAIMS} AND created < ?', old)
        # An attempt without an end is still watched, however old its window is.
        self.execute("""DELETE FROM windows WHERE state = 'closed' AND opened < ? AND id NOT IN
                            (SELECT window_id FROM attempts WHERE ended_at IS NULL)""",
                     self.now - BACKUP_KEEP_S)


_MODE_ON_DISK = 'mode_on_disk'   # the owner's mode while the store in memory only observes


class Store:
    """The open file. Safe to use from several threads, one transaction at a time."""

    def __init__(self, path: str | os.PathLike[str], clock: Clock) -> None:
        """Opens or creates the file and brings it up to date. Raises only when the file was
        written by a newer hostnap: every other trouble has a way to go on."""
        self._path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._owner: int | None = None
        self._offset = 0.0                       # wall minus monotonic clock
        self._from_earlier: frozenset[float] = frozenset()   # times saved before this boot
        self._kept: tuple[_Kept, ...] = ()       # ends that wait for a clock that somebody has checked
        self._boot_seen = clock.now()            # when hostnap first ran in this boot
        self._unreadable: set[tuple[str, int]] = set()   # rows whose details turned out to be damaged
        self._newest = 0                         # the highest event number seen so far
        self._memory_is_newer = False            # the disk holds nothing the memory lacks
        self._retry_at = 0.0
        self.problem = ''                        # why the store is in memory, '' when it is not
        try:
            self._start()
        except BaseException:
            with suppress(AttributeError):      # it may have failed before there was a connection
                self._db.close()
            raise

    @property
    def durable(self) -> bool:
        """False while nothing can be written to the disk. Then only effects that may be
        repeated without a record (turning the host on) are allowed: no job may start and
        nothing may be shut down."""
        return not self.problem

    def close(self) -> None:
        with self._locked():
            self._db.close()

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        """Read and change state. Saved, and safe from a power cut, when the block ends;
        nothing is saved if it raises. Do not wait for anything inside, and do not nest."""
        with self._locked(), self._translated():
            self._return_to_disk()
            self._follow_clock()
            with self._transaction() as tx:
                self._empty_unreadable(tx)
                yield tx

    @contextmanager
    def read(self) -> Iterator[Tx]:
        """The same without the right to change anything, and without a write to the disk."""
        with self._locked(), self._translated():
            self._follow_clock()
            with self._transaction(writable=False) as tx:
                yield tx

    # -- what drills have proven (power.panel.ProofStore) --

    def load_proofs(self) -> Mapping[str, Any]:
        with self.read() as tx:
            return tx.get('power_proofs', {})

    def save_proofs(self, proofs: Mapping[str, Any]) -> None:
        with self.tx() as tx:
            tx.put('power_proofs', dict(proofs))

    # -- transactions --

    @contextmanager
    def _locked(self) -> Iterator[None]:
        me = threading.get_ident()
        if self._owner == me:
            raise RuntimeError('a store transaction was opened inside another one; pass tx along')
        if not self._lock.acquire(timeout=LOCK_WAIT_S):
            raise StoreBusy('Another part of hostnap has held its database for too long.',
                            'Try again in a moment.')
        self._owner = me
        try:
            yield
        finally:
            self._owner = None
            self._lock.release()

    @contextmanager
    def _transaction(self, *, writable: bool = True) -> Iterator[Tx]:
        db = self._db
        db.execute('BEGIN IMMEDIATE' if writable else 'BEGIN')
        tx = self._new_tx(db, writable=writable)
        try:
            yield tx
            tx._open = False
            if writable:
                self._commit(db)
            else:
                db.execute('COMMIT')
            self._newest = max(self._newest, tx._newest)
        except BaseException:
            tx._open = False
            with suppress(sqlite3.Error):   # SQLite may have rolled back by itself already
                if db.in_transaction:
                    db.execute('ROLLBACK')
            raise

    def _new_tx(self, db: sqlite3.Connection, *, writable: bool = True) -> Tx:
        return Tx(db, _number(self._clock.now()), writable=writable, durable=self.durable,
                  synchronised=self._clock.synchronised, boot_seen=self._boot_seen,
                  from_earlier=self._from_earlier, unreadable=self._unreadable)

    def _empty_unreadable(self, tx: Tx) -> None:
        """Say once that details were damaged, and save them as empty, so that nobody finds them again."""
        if not self._unreadable:
            return
        for table, number in self._unreadable:
            tx.execute(f"UPDATE {table} SET detail = '{{}}' WHERE rowid = ?", number)
        tx.event('record-corrected', 'The details of some records could not be read and were left out. If '
                 'that happens again, the disk of this machine may be failing.',
                 {'tables': sorted({table for table, _ in self._unreadable})})
        self._unreadable.clear()

    def _commit(self, db: sqlite3.Connection) -> None:
        """Everything that hostnap saves goes through here; the simulator cuts the power around it."""
        db.execute('COMMIT')

    @contextmanager
    def _translated(self) -> Iterator[None]:
        """Turn a failure of the disk into a sentence, after making the next call work."""
        try:
            yield
        except sqlite3.Error as error:
            if _code(error) in _BUSY:
                raise StoreBusy('Another program has locked the hostnap database.',
                                'Close it and try again.') from error
            if _is_damaged(error):
                self._replace_damaged()
            elif _code(error) in _UNWRITABLE and self.durable:
                self._leave_disk(error)
            else:
                raise
            raise StoreError('hostnap could not use its database just now, so nothing was saved.',
                             'Try again; "hostnap events" says what happened.') from error

    # -- opening --

    def _start(self) -> None:
        try:
            self._db = self._open_disk()[0]
        except (OSError, sqlite3.Error) as error:
            self._db, self._memory_is_newer = self._copy_from_disk()
            self._go_on_in_memory(error)
        try:
            self._take_over()
        except sqlite3.Error as error:
            if not self.durable:
                raise
            self._leave_disk(error)
            self._take_over()

    def _open_disk(self) -> tuple[sqlite3.Connection, bool]:
        """The file, checked and migrated, and whether it is new. A damaged one is set aside."""
        try:
            return self._connect()
        except sqlite3.Error as error:
            if not _is_damaged(error):
                raise
        self._set_aside()
        return self._connect()

    def _connect(self) -> tuple[sqlite3.Connection, bool]:
        os.close(os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600))
        db = _open(str(self._path))
        try:
            db.execute('PRAGMA journal_mode = WAL')
            db.execute('PRAGMA synchronous = FULL')
            _check_whole(db)
            return db, self._migrate(db, note=True)
        except BaseException:
            db.close()
            raise

    def _migrate(self, db: sqlite3.Connection, *, note: bool = False) -> bool:
        """Bring the schema up to date in one transaction, with an event about a new file if
        ``note`` is set. True if the file was empty."""
        version = int(db.execute('PRAGMA user_version').fetchone()[0])
        if version > len(MIGRATIONS):
            raise StoreError('The hostnap database was written by a newer version of hostnap.',
                             f'Install that version again, or move {self._path} away to start '
                             'afresh.')
        if version == len(MIGRATIONS):
            return False
        db.execute('BEGIN IMMEDIATE')
        try:
            for statements in MIGRATIONS[version:]:
                for statement in statements:
                    db.execute(statement)
            db.execute(f'PRAGMA user_version = {len(MIGRATIONS)}')
            if version == 0:
                # A file that was lost took its numbers along. The present time in milliseconds
                # is higher than any of them if the clock is right: nothing records a thousand
                # events a second.
                first = max(self._newest, int(self._clock.now() * 1000))
                db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('events', ?)", (first,))
            if version == 0 and note:
                self._note_new_file(self._new_tx(db))
            self._commit(db)
        except BaseException:
            with suppress(sqlite3.Error):
                db.execute('ROLLBACK')
            raise
        return version == 0

    def _note_new_file(self, tx: Tx) -> None:
        # Looking for the files, not remembering that one was just set aside, also covers a
        # power cut between setting it aside and creating the new one.
        damaged = sorted(self._path.parent.glob(f'{self._path.name}.damaged-*'))
        if damaged:
            tx.event('store-replaced',
                     'The hostnap database was damaged and was set aside. hostnap started a new '
                     'one: it watches only and will not put the host to sleep until you arm it '
                     'again.', {'set_aside': damaged[-1].name})
        else:
            tx.event('store-created', 'hostnap started with an empty database.')

    def _set_aside(self) -> None:
        """Rename the damaged file. It is evidence and may hold history worth rescuing. The
        main file goes first: SQLite ignores a journal left beside an empty file."""
        stamp = datetime.fromtimestamp(self._clock.now(), UTC).strftime('%Y%m%dT%H%M%SZ')
        target = Path(f'{self._path}.damaged-{stamp}')
        number = 1
        while target.exists():
            number += 1
            target = Path(f'{self._path}.damaged-{stamp}-{number}')
        os.replace(self._path, target)
        for suffix in ('-wal', '-shm'):
            with suppress(FileNotFoundError):
                os.replace(f'{self._path}{suffix}', f'{target}{suffix}')

    def _take_over(self) -> None:
        """Make what an earlier run left behind safe to use: clock first, then the ends."""
        with self._transaction() as tx:
            if self.durable:
                _restore_mode(tx)
                _tell_of_recovery(tx)
            _repair_records(tx)
        saved = self._saved_clock()
        same_boot = saved is not None and saved['boot'] == self._clock.boot_id()
        if saved is not None and same_boot:
            self._offset = saved['offset']
            self._boot_seen = saved['seen']
            self._from_earlier = frozenset(saved['earlier'])
            self._kept = saved['kept']
            self._follow_clock()
        with self._transaction() as tx:
            earlier = _live_times(tx)
            _clamp_ends(tx)
            self._newest = max(self._newest, tx.last_seq())
            if not same_boot:
                _clamp_faults(tx)
                self._offset = self._clock.now() - self._clock.monotonic()
                unchecked = not self._clock.synchronised()
                self._kept = _keep_promises(tx) if unchecked else ()
                self._from_earlier = earlier & _live_times(tx) if unchecked else frozenset()
            self._save_clock(tx)

    # -- the clock --

    def _saved_clock(self) -> dict[str, Any] | None:
        with self._transaction(writable=False) as tx:
            saved = tx.get('clock')
        try:
            return {'boot': str(saved['boot']), 'offset': _number(saved['offset']),
                    'seen': _number(saved['seen']),
                    'earlier': [_number(at) for at in saved['earlier']],
                    'kept': tuple(_Kept(str(table), str(key), _number(end), _number(until))
                                  for table, key, end, until in saved.get('kept', ()))}
        except (ValueError, TypeError, KeyError):
            return None

    def _save_clock(self, tx: Tx) -> None:
        tx.put('clock', {'boot': self._clock.boot_id(), 'offset': self._offset,
                         'seen': self._boot_seen, 'earlier': sorted(self._from_earlier),
                         'kept': [[one.table, one.key, one.end, one.until] for one in self._kept]})

    def _follow_clock(self) -> None:
        """If the wall clock was set, move the saved times by the same amount, so that ten
        minutes stay ten minutes and a boot is still older than the request it answered.

        A small controller often boots with a wrong clock and is corrected a little later.
        Times saved before that boot were right all along, so they stay as they are until the
        clock has been synchronised once. From then on the ends that were kept alive meanwhile
        are the true ones again."""
        offset = self._clock.now() - self._clock.monotonic()
        jump = offset - self._offset
        jumped = abs(jump) > CLOCK_JUMP_S
        settled = bool(self._from_earlier or self._kept) and self._clock.synchronised()
        if not jumped and not settled:
            return
        before = self._offset, self._boot_seen, self._from_earlier, self._kept
        try:
            with self._transaction() as tx:
                if jumped:
                    _move_times(tx, jump, self._from_earlier)
                    self._offset = offset
                    self._boot_seen += jump
                    self._kept = tuple(replace(one, until=one.until + jump) for one in self._kept)
                    tx.event('clock-jump', f'The clock of this machine was set {abs(jump):.0f} '
                             f'seconds {"forward" if jump > 0 else "back"}. Saved times moved '
                             'with it.', {'seconds': round(jump, 1)})
                if settled:
                    for one in self._kept:      # unless somebody has changed it since
                        tx.execute(f'UPDATE {one.table} SET expires = ? WHERE id = ? AND expires = ?',
                                   one.end, one.key, one.until)
                    self._from_earlier, self._kept = frozenset(), ()
                self._save_clock(tx)
        except BaseException:
            self._offset, self._boot_seen, self._from_earlier, self._kept = before
            raise

    # -- a damaged file, or a disk that cannot be written --

    def _replace_damaged(self) -> None:
        """SQLite stumbled over damage while in use. A new check might not find it, so the file
        is set aside in any case."""
        self._db.close()
        try:
            self._set_aside()
        except OSError as error:
            self._db, self._memory_is_newer = self._new_memory(), False
            self._go_on_in_memory(error)
        else:
            self._start()

    def _leave_disk(self, error: sqlite3.Error) -> None:
        old = self._db
        memory = _open(':memory:')
        try:
            old.backup(memory)
            _check_whole(memory)
            self._db, self._memory_is_newer = memory, True
        except sqlite3.Error:
            memory.close()
            self._db, self._memory_is_newer = self._new_memory(), False
        with suppress(sqlite3.Error):
            old.close()
        self._go_on_in_memory(error)

    def _go_on_in_memory(self, error: Exception) -> None:
        self.problem = f'hostnap cannot write to {self._path} ({error}).'
        self._retry_at = self._clock.monotonic() + DISK_RETRY_S
        with self._transaction() as tx:
            _repair_records(tx)
            mode = tx.mode()
            tx.set_mode(Mode.OBSERVE)
            tx.put(_MODE_ON_DISK, mode)
            tx.event('store-unwritable',
                     f'{self.problem} It goes on from memory: it can still wake the host but will '
                     'not put it to sleep or start a backup. Free some space, repair the disk, or let '
                     'the user of hostnapd write there; hostnap tries again every minute.')

    def _copy_from_disk(self) -> tuple[sqlite3.Connection, bool]:
        """What the disk last knew, in memory, and whether that worked."""
        wal = Path(f'{self._path}-wal')
        memory = _open(':memory:')
        try:
            # Without a journal to replay the file is complete, and reading it as immutable
            # works even where SQLite may not create its helper files.
            pending = wal.exists() and wal.stat().st_size > 0
            uri = f'file:{quote(str(self._path))}?{"mode=ro" if pending else "immutable=1"}'
            disk = sqlite3.connect(uri, uri=True)
            try:
                disk.backup(memory)
            finally:
                disk.close()
            _check_whole(memory)
            self._migrate(memory)
            return memory, True
        except (OSError, sqlite3.Error):
            memory.close()
            return self._new_memory(), False

    def _new_memory(self) -> sqlite3.Connection:
        memory = _open(':memory:')
        self._migrate(memory)
        return memory

    def _return_to_disk(self) -> None:
        """Leave the memory again as soon as the disk takes a write."""
        if self.durable or self._clock.monotonic() < self._retry_at:
            return
        self._retry_at = self._clock.monotonic() + DISK_RETRY_S
        try:
            disk, new_file = self._open_disk()
        except (OSError, sqlite3.Error, StoreError):
            return
        try:
            if new_file and not self._memory_is_newer:
                with self._transaction() as tx:     # what the old file knew is gone: say so
                    self._note_new_file(tx)
                self._memory_is_newer = True
            if self._memory_is_newer:
                self._db.backup(disk)
            self._change_over(disk)
        except BaseException as error:
            disk.close()
            if not isinstance(error, sqlite3.Error):
                raise

    def _change_over(self, disk: sqlite3.Connection) -> None:
        """Use the disk from now on. Its first commit is the proof that it can be written."""
        with self._transaction(writable=False) as tx:
            mode_was_changed = tx.get(_MODE_ON_DISK) is None
            promises = [] if self._memory_is_newer else [
                (table, tx.query(f'SELECT * FROM {table}'))
                for table in ('demands', 'leases', 'claims', 'events')]
        memory, problem = self._db, self.problem
        self._db, self.problem = disk, ''
        try:
            with self._transaction() as tx:
                # The disk may be older than the memory: what was promised meanwhile still holds,
                # and what was recorded goes on from the higher numbers.
                for table, rows in promises:
                    for row in rows:
                        tx.execute(f'INSERT OR IGNORE INTO {table} '
                                   f'VALUES ({", ".join("?" * len(row))})', *row)
                if mode_was_changed:
                    tx.set_mode(Mode.OBSERVE)
                _restore_mode(tx)
            self._take_over()
        except BaseException:
            self._db, self.problem = memory, problem
            raise
        memory.close()


def _capped(text: str) -> str:
    """One sentence for a person. A longer one ends in dots, so that nobody takes it for whole."""
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT - 3] + '...'


def _open(path: str) -> sqlite3.Connection:
    # isolation_level=None: transactions begin and end where this module says so.
    db = sqlite3.connect(path, timeout=BUSY_WAIT_S, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    return db


def _check_whole(db: sqlite3.Connection) -> None:
    answer = db.execute('PRAGMA quick_check(1)').fetchone()[0]
    if answer != 'ok':
        raise _Damaged('the file is inconsistent')


def _restore_mode(tx: Tx) -> None:
    """Give the owner's mode back after a time in memory. If the owner changed the mode
    meanwhile, ``set_mode`` has already forgotten the old one."""
    mode = tx.get(_MODE_ON_DISK)
    if mode is not None:
        tx.put('mode', mode)
        tx.delete(_MODE_ON_DISK)


def _tell_of_recovery(tx: Tx) -> None:
    """The end of a time in memory. Also after a power cut in the middle of the way back to the disk:
    otherwise its alert would stay open for ever."""
    last = tx.query_one("""SELECT cause FROM events WHERE cause IN ('store-unwritable', 'store-recovered')
                           ORDER BY seq DESC LIMIT 1""")
    if last is not None and last['cause'] == 'store-unwritable':
        tx.event('store-recovered', 'hostnap can write to its disk again.')


def _repair_records(tx: Tx) -> None:
    """Drop what cannot be read, so that one bad record costs that record and nothing else.
    Without a readable mode or journal hostnap only observes."""
    bad = []
    for row in tx.query('SELECT key, value FROM meta'):
        try:
            value = decode(row['value'])
            if row['key'] in ('mode', _MODE_ON_DISK):
                Mode(value)
            elif row['key'] == 'operation':
                Operation.parse(value)
        except (ValueError, TypeError, KeyError):
            bad.append(row['key'])
            tx.delete(row['key'])
    if {'mode', _MODE_ON_DISK, 'operation'} & set(bad):
        tx.delete(_MODE_ON_DISK)
        tx.put('mode', Mode.OBSERVE)
    if bad:
        tx.event('store-replaced', 'Part of the hostnap database could not be read and was dropped: '
                 f'{", ".join(sorted(bad))}. Check "hostnap status" and arm hostnap again if '
                 'needed.', {'keys': sorted(bad)})


def _clamp_ends(tx: Tx) -> None:
    """No end may lie further ahead than its own length and the longest one allowed, whatever
    the clock did while hostnap was not running."""
    corrected = []
    for table, start, end, limit in _ENDS:
        for row in tx.query(f'SELECT rowid, * FROM {table} WHERE {end} > ?', tx.now):
            most = _LEASE_LIMIT_S if table == 'leases' and row['kind'] == 'lease' else limit
            latest = tx.now + max(0.0, min(most, row[end] - row[start]))
            if row[end] > latest + CLOCK_JUMP_S:
                tx.execute(f'UPDATE {table} SET {end} = ? WHERE rowid = ?', latest, row['rowid'])
                corrected.append(table)
    operation = tx.operation()
    if operation.deadline is not None:
        latest = tx.now + min(DAY_S, max(0.0, operation.deadline - operation.started))
        if operation.deadline > latest + CLOCK_JUMP_S:
            tx.save_operation(replace(operation, deadline=latest))
            corrected.append('operation')
    if corrected:
        tx.event('record-corrected', 'Some saved times lay too far in the future. They were shortened.',
                 {'records': sorted(set(corrected))})


def _keep_promises(tx: Tx) -> tuple[_Kept, ...]:
    """After a boot of the controller, before anybody has checked its clock, a lease, a pause or a
    granted card that this clock calls ended is kept: a clock that runs ahead ends them all
    at once. Each keeps the time it had left when hostnap last wrote something down, counted
    from now. When the clock has been synchronised, the true end counts again."""
    newest = [tx.query_one(f'SELECT max({column}) FROM {table}')
              for table, column in (('events', 'at'), ('samples', 'at'), ('faults', 'last_seen'))]
    last = max((row[0] for row in newest if row is not None and row[0] is not None), default=None)
    if last is None:
        return ()
    kept = []
    for table, live in _PROMISES:
        for row in tx.query(f'SELECT id, created, expires FROM {table} WHERE {live} AND expires > ? '
                            'AND expires <= ?', last, tx.now):
            until = tx.now + min(row['expires'] - last, max(0.0, row['expires'] - row['created']))
            tx.execute(f'UPDATE {table} SET expires = ? WHERE id = ?', until, row['id'])
            kept.append(_Kept(table, row['id'], row['expires'], until))
    if kept:
        tx.event('record-corrected', 'The clock of this machine has not been synchronised since it '
                 'started. What has ended by this clock keeps the time it had left, until '
                 'the clock is right.', {'records': sorted({one.table for one in kept})})
    return tuple(kept)


def _clamp_faults(tx: Tx) -> None:
    """After a reboot with an early clock a fault would seem to come from the future, and nobody
    would wait it out. Its clock then starts with this boot. Unlike the times of a request it is
    compared with nothing but the present, so nothing is lost."""
    for column in ('first_seen', 'last_seen', 'tolerated_at'):
        tx.execute(f'UPDATE faults SET {column} = ? WHERE {column} > ?', tx.now, tx.now)


def _live_times(tx: Tx) -> frozenset[float]:
    found = set(tx.operation().times())
    for table, _, live, columns in _LIVE_TIMES:
        for row in tx.query(f'SELECT {", ".join(columns)} FROM {table} WHERE {live}'):
            found.update(at for at in row if at is not None)
    return frozenset(found)


def _move_times(tx: Tx, seconds: float, keep: Collection[float]) -> None:
    """``keep`` are times from before this boot of the controller, which were right. Only a fault that was
    found again since moves as a whole: it would otherwise become older by the time in which nobody
    looked, and be passed over too early."""
    def move(at: float) -> float:
        return at if at in keep else at + seconds

    tx.save_operation(tx.operation().moved(move))
    for table, key, live, columns in _LIVE_TIMES:
        assignments = ', '.join(f'{column} = ?' for column in columns)
        for row in tx.query(f'SELECT {key}, {", ".join(columns)} FROM {table} WHERE {live}'):
            whole = table == 'faults' and row['last_seen'] not in keep
            times = [None if row[column] is None else row[column] + seconds if whole else move(row[column])
                     for column in columns]
            tx.execute(f'UPDATE {table} SET {assignments} WHERE {key} = ?', *times, row[key])
