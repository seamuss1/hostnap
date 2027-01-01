"""Demands, leases and the operator's pause: who wants the host on, and until when.

Every function works inside a transaction of the caller, so that a window, a claim or a phase
can be saved together with the hold that belongs to it. That also closes the race with the
engine: it looks for blockers and saves "the power-off was asked for" in one transaction, and a
hold taken here is either seen by it or refused because it came too late.

Whether a hold is alive is decided by comparing its end with the present on every read.
``tidy`` only cleans up and writes the events; if it never ran, nothing would live longer.
"""
from __future__ import annotations

import math
import re
import secrets
import sqlite3
from dataclasses import dataclass

from .model import Blocker, Demand, Kind, Lease, Phase, Refused
from .store import DAY_S, Tx

MIN_HOLD_S = 60.0
MAX_HOLD_S = DAY_S           # a lease or a demand
MAX_PAUSE_S = 7 * DAY_S      # a pause with an end; longer ones have none and are reminded of
DEMAND_S = 3600.0          # how long a demand waits for the host if nothing else is said
PAUSE_S = 7200.0
REASON_LIMIT = 200

_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._@:+-]{0,63}')
_ON = (Phase.AWAKE, Phase.DRAINING, Phase.RESTORING)
_OFF = (Phase.POWERING_OFF, Phase.ASLEEP)


@dataclass(frozen=True)
class WakeLimits:
    """Guards of ``demand``. They bind only wakes that no person asked for."""
    linger_s: float = 900.0       # how long the host stays on after it became ready
    cooldown_s: float = 300.0     # between the last wake, or its failure, and the next one
    automatic_per_day: int = 12
    quiet_s: float = 0.0          # after the host went to sleep unused


@dataclass(frozen=True)
class DemandState:
    """A demand and how it went: 'waiting', 'met', 'expired' or 'withdrawn'."""
    demand: Demand
    state: str
    note: str                     # why the last attempt to wake the host failed, if it did
    joined: bool = False          # from ``demand``: somebody had already begun this wake


@dataclass(frozen=True)
class Paused:
    lease: Lease
    too_late: bool                # the host is off or on its way there; the pause counts later


# -- demands --

def demand(tx: Tx, source: str, reason: str, *, explicit: bool, person: bool = False,
           ttl_s: float | None = None, limits: WakeLimits = WakeLimits()) -> DemandState:
    """Ask for the host to be on. The only way to wake it.

    ``explicit`` means that a person asked, or the owner's schedule or backup window did: such a
    demand is never held back. Packets and connections are not explicit: they wait for the
    cooldown and the quiet time after a sleep, and share the daily budget. Refusals raise
    ``Refused`` and leave no trace, so a caller that may be flooded counts them itself.

    ``person`` means that somebody is asking at this moment, by hand. After a failure the host is
    then tried again at once (``asked_since``). A program that repeats its demand must not say
    this, or a broken host would be switched on again and again without a pause.

    ``ttl_s`` is the longest the demand can last, waiting and lingering together. Without it
    there is an hour to wake the host and then the whole linger time.

    One source has one demand at a time. Asking again joins it, and so does everybody who asks
    while a wake is under way: however many ask, the host is woken once. A machine that joins a
    wake which has already failed ends with it: any number of them, taking turns, must not keep a
    broken wake alive past the cooldown and the budget.
    """
    if person and not explicit:
        raise ValueError('a demand of a person is always explicit')
    source = checked_name(source, 'source')
    reason = checked_reason(reason)
    if ttl_s is None:
        ttl_s = min(DEMAND_S + limits.linger_s, MAX_HOLD_S)
    ttl_s = checked_length(ttl_s, MAX_HOLD_S)
    phase = tx.operation().phase
    on = phase in _ON
    others = _waiting_rows(tx)
    under_way = bool(others) or (phase is Phase.WAKING and not _given_up(tx))

    own = tx.query_one(
        """SELECT * FROM demands WHERE source = ? AND expires > ?
               AND (state = 'waiting' OR (state = 'met' AND ?)) ORDER BY created DESC LIMIT 1""",
        source, tx.now, on)
    if own is not None:
        return _join(tx, own, ttl_s, limits, explicit=explicit, person=person)

    wakes = not on and not under_way
    if wakes and not explicit:
        _guard(tx, limits)
    until, note, failed_at = tx.now + ttl_s, '', None
    failures = [row for row in others if row['failed_at'] is not None]
    if failures and not explicit and not on:
        until = min(until, max(row['expires'] for row in others))
        note, failed_at = failures[-1]['note'], failures[-1]['failed_at']
    demand_id = new_id('d')
    tx.execute(
        """INSERT INTO demands (id, source, reason, created, expires, note, automatic, wakes,
                                asked_at, failed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        demand_id, source, reason, tx.now, until, note, not explicit, wakes,
        tx.now if person else None, failed_at)
    tx.event('demand', f'{shown(source)} asked for the host: {reason}', {'wakes': wakes})
    if wakes and not explicit and _automatic_wakes(tx) == limits.automatic_per_day:
        tx.event('wake-budget',
                 f'This was automatic wake number {limits.automatic_per_day} within 24 hours. '
                 'Until the oldest of them is a day old, only a person, the schedule or a backup '
                 'can wake the host. Something on the network may be waking it needlessly.')
    return _demand_state(tx, demand_id, joined=under_way)


def _join(tx: Tx, own: sqlite3.Row, ttl_s: float, limits: WakeLimits, *, explicit: bool,
          person: bool) -> DemandState:
    if own['state'] == 'met':
        until = tx.now + min(ttl_s, limits.linger_s)
    elif own['failed_at'] is not None and not explicit:
        until = own['expires']    # a machine that keeps asking must not keep a broken wake alive
    else:
        until = tx.now + ttl_s
    tx.execute('UPDATE demands SET expires = max(expires, ?), asked_at = coalesce(?, asked_at) '
               'WHERE id = ?', until, tx.now if person else None, own['id'])
    return _demand_state(tx, own['id'], joined=True)


def _guard(tx: Tx, limits: WakeLimits) -> None:
    """Hold back a wake nobody asked for. Marks in the future come from a wrong clock and are
    ignored: a guard must not lock anybody out for longer than it says."""
    hint = 'Run "hostnap wake" to wake the host now.'
    last = tx.query("""SELECT max(at) AS at FROM (SELECT created AS at FROM demands WHERE wakes
                                                 UNION ALL SELECT failed_at FROM demands)
                       WHERE at <= ?""", tx.now)[0]['at']
    if last is not None and tx.now - last < limits.cooldown_s:
        left = math.ceil(limits.cooldown_s - (tx.now - last))
        raise Refused(f'The host was woken a moment ago. Automatic wakes are held back for another '
                      f'{left} seconds.', hint)
    if (left := _quiet_left(tx, limits)) > 0:
        raise Refused(f'The host has just gone to sleep because nobody used it. Automatic wakes are held '
                      f'back for another {math.ceil(left)} seconds.', hint)
    if _automatic_wakes(tx) >= limits.automatic_per_day:
        raise Refused(f'The host has already been woken automatically {limits.automatic_per_day} '
                      'times within 24 hours, which is the limit.', hint)


def _quiet_left(tx: Tx, limits: WakeLimits) -> float:
    """How much is left of the quiet time. It counts from the moment the host was off; until then it
    is there in full. Only hostnap's own sleep of an unused host has one."""
    operation = tx.operation()
    if operation.phase not in _OFF or operation.cause != 'idle' or operation.started > tx.now:
        return 0.0
    since = tx.now - operation.started if operation.phase is Phase.ASLEEP else 0.0
    return limits.quiet_s - since


def budget_spent(tx: Tx, limits: WakeLimits) -> bool:
    """Are the automatic wakes of the last 24 hours used up? A caller that was refused can tell the
    daily limit, which lasts for hours, from the cooldown, which is over in minutes."""
    return _automatic_wakes(tx) >= limits.automatic_per_day


def _given_up(tx: Tx) -> bool:
    """Did the last wake fail? With nobody left who waits for it, whoever asks now begins a new
    one, even if the engine has not left the phase yet."""
    return tx.query_one("""SELECT 1 FROM demands WHERE state != 'met' AND failed_at >=
                               (SELECT max(created) FROM demands WHERE wakes)""") is not None


def _automatic_wakes(tx: Tx) -> int:
    return int(tx.query('SELECT count(*) FROM demands WHERE wakes AND automatic '
                        'AND created > ? AND created <= ?', tx.now - DAY_S, tx.now)[0][0])


def find_demand(tx: Tx, demand_id: str) -> DemandState:
    """How a demand went, for callers that wait for it."""
    return _demand_state(tx, demand_id)


def live_demands(tx: Tx) -> tuple[Demand, ...]:
    """All that keep the host on: those waiting for it and those lingering after a wake."""
    return tuple(_demand(row) for row in tx.query(
        "SELECT * FROM demands WHERE state IN ('waiting', 'met') AND expires > ? ORDER BY created",
        tx.now))


def waiting(tx: Tx) -> tuple[Demand, ...]:
    """Those the host must be woken for. A demand that was met does not wake it again: if
    somebody switches the host off by hand a minute later, it stays off."""
    return tuple(_demand(row) for row in _waiting_rows(tx))


def _waiting_rows(tx: Tx) -> list[sqlite3.Row]:
    return tx.query("SELECT * FROM demands WHERE state = 'waiting' AND expires > ? ORDER BY created",
                    tx.now)


def met(tx: Tx, limits: WakeLimits = WakeLimits()) -> int:
    """The host is ready: every waiting demand ends after the linger time, or at its own end if
    that comes first. The engine calls this on every tick in which the host is ready."""
    return tx.execute(
        "UPDATE demands SET state = 'met', note = '', expires = min(expires, ?) "
        "WHERE state = 'waiting' AND expires > ?", tx.now + limits.linger_s, tx.now)


def wake_failed(tx: Tx, why: str) -> None:
    """An attempt to wake the host has definitely failed. The demands keep waiting for the next
    attempt until they end; the note tells their callers what is wrong."""
    tx.execute("UPDATE demands SET failed_at = ?, note = ? WHERE state = 'waiting' AND expires > ?",
               tx.now, checked_reason(why), tx.now)


def asked_since(tx: Tx, since: float) -> bool:
    """Did a person ask for the host after ``since``, the time of a failure? Then the engine
    tries again at once instead of waiting for its backoff."""
    return any(tx.age(row['asked_at']) < tx.age(since) for row in _waiting_rows(tx)
               if row['asked_at'] is not None)


def withdraw(tx: Tx, demand_id: str) -> None:
    """Whoever asked no longer needs the host. Does nothing if the demand is already over."""
    changed = tx.execute("UPDATE demands SET state = 'withdrawn' WHERE id = ? AND expires > ? "
                         "AND state IN ('waiting', 'met')", demand_id, tx.now)
    if changed:
        source = _demand_state(tx, demand_id).demand.source
        tx.event('demand-withdrawn', f'{shown(source)} no longer needs the host.')


# -- leases --

def acquire(tx: Tx, owner: str, reason: str, ttl_s: float) -> Lease:
    """Keep the host on for a while. During a drain this cancels it. Refused when the host is
    off or can no longer be stopped from going off, unless somebody has asked for a wake."""
    owner = checked_name(owner, 'owner')
    reason = checked_reason(reason)
    ttl_s = checked_length(ttl_s, MAX_HOLD_S)
    phase = tx.operation().phase
    if phase in _OFF and not waiting(tx):
        if phase is Phase.POWERING_OFF:
            raise Refused('Too late: the host is already shutting down.',
                          'Run "hostnap wake"; it comes back as soon as it is off.')
        raise Refused('The host is asleep, and a lease only keeps a running host on.',
                      'Run "hostnap wake" first.')
    lease = Lease(new_id('l'), owner, reason, tx.now, tx.now + ttl_s)
    _save_lease(tx, lease)
    tx.event('lease-acquired', f'{owner} keeps the host on: {reason}',
             {'expires': lease.expires})
    return lease


def renew(tx: Tx, lease_id: str, ttl_s: float) -> Lease:
    """Let a live lease last at least ``ttl_s`` from now. Never shortens it, and never brings
    back one that has ended: somebody may have relied on its end."""
    ttl_s = checked_length(ttl_s, MAX_HOLD_S)
    lease = _live_lease(tx, lease_id)
    until = tx.now + ttl_s
    if lease.expires is not None and until > lease.expires:
        tx.execute('UPDATE leases SET expires = ? WHERE id = ?', until, lease.id)
        tx.event('lease-renewed', f'{lease.owner} keeps the host on for longer: {lease.reason}',
                 {'expires': until})
    return _live_lease(tx, lease_id)


def release(tx: Tx, lease_id: str) -> Lease:
    """End a lease early. Only its id does that; the owner's name is a label, not a key."""
    lease = _live_lease(tx, lease_id)
    tx.execute('DELETE FROM leases WHERE id = ?', lease.id)
    tx.event('lease-released', f'{lease.owner} released the host: {lease.reason}')
    return lease


def live_leases(tx: Tx) -> tuple[Lease, ...]:
    """Leases and the pause, oldest first."""
    return tuple(_lease(row) for row in tx.query(
        'SELECT * FROM leases WHERE expires IS NULL OR expires > ? ORDER BY created', tx.now))


# -- the operator's pause --

def pause(tx: Tx, owner: str, reason: str = 'maintenance', ttl_s: float | None = PAUSE_S) -> Paused:
    """The operator wants no sleep, for ``ttl_s`` or, with None, until ``resume``. There is one
    pause; a new one replaces it and may end earlier. It does not wake a sleeping host."""
    owner = checked_name(owner, 'owner')
    reason = checked_reason(reason)
    until = None if ttl_s is None else tx.now + checked_length(ttl_s, MAX_PAUSE_S)
    tx.execute("DELETE FROM leases WHERE kind = 'pause'")
    lease = Lease(new_id('p'), owner, reason, tx.now, until, 'pause')
    _save_lease(tx, lease)
    tx.event('paused', f'{owner} paused sleeping{" until it is resumed" if until is None else ""}: '
             f'{reason}', {'expires': until})
    return Paused(lease, too_late=tx.operation().phase in _OFF)


def resume(tx: Tx) -> bool:
    """End the pause. False if there was none. Leases stay."""
    live = any(lease.kind == 'pause' for lease in live_leases(tx))
    tx.execute("DELETE FROM leases WHERE kind = 'pause'")
    if live:
        tx.event('resumed', 'Sleeping is allowed again. A full idle interval begins.')
    return live


# -- for the engine --

def blockers(tx: Tx) -> list[Blocker]:
    """One reason to stay awake for every live demand, lease and pause."""
    found = [Blocker(Kind.IN_USE, f'demand:{one.id}', f'{shown(one.source)} asked for the host: {one.reason}',
                     {'source': shown(one.source)}, one.expires) for one in live_demands(tx)]
    for lease in live_leases(tx):
        if lease.kind == 'pause':
            end = ' until it is resumed' if lease.expires is None else ''
            found.append(Blocker(Kind.IN_USE, 'pause', f'{lease.owner} paused sleeping{end}: '
                                 f'{lease.reason}', {'owner': lease.owner}, lease.expires))
        else:
            found.append(Blocker(Kind.IN_USE, f'lease:{lease.id}',
                                 f'{lease.owner} keeps the host on: {lease.reason}',
                                 {'owner': lease.owner}, lease.expires))
    return found


def tidy(tx: Tx) -> None:
    """Record what has ended and remind of a pause without an end once a day. The engine calls
    this on every tick; no decision depends on it."""
    for row in tx.query("SELECT * FROM demands WHERE state = 'waiting' AND expires <= ?", tx.now):
        tx.execute("UPDATE demands SET state = 'expired' WHERE id = ?", row['id'])
        why = f' The last attempt failed: {row["note"]}' if row['note'] else ''
        tx.event('demand-expired', f'{shown(row["source"])} waited for the host in vain.{why}')
    for row in tx.query('SELECT * FROM leases WHERE expires <= ?', tx.now):
        tx.execute('DELETE FROM leases WHERE id = ?', row['id'])
        if row['kind'] == 'pause':
            tx.event('pause-ended', 'The pause has ended; sleeping is allowed again.')
        else:
            tx.event('lease-expired', f'The lease of {row["owner"]} has ended: {row["reason"]}')
    for row in tx.query("SELECT * FROM leases WHERE kind = 'pause' AND expires IS NULL"):
        age = tx.age(row['created'])
        quiet = min([age, *(tx.now - event.at for event in tx.latest_events(1, 'pause-reminder')
                            if event.at <= tx.now)])
        if quiet >= DAY_S:
            days = int(age // DAY_S)
            tx.event('pause-reminder', f'{row["owner"]} paused sleeping {days} '
                     f'{"day" if days == 1 else "days"} ago and it is still paused: {row["reason"]}. '
                     'Run "hostnap resume" when it is no longer needed.')


# -- shared with the claims --

def shown(source: str) -> str:
    """The source of a demand for events, alerts and reasons, which many people read. A claim has its id
    in it, and whoever knows that id can give the claim back."""
    return 'claim' if source.startswith('claim:') else source


def new_id(kind: str) -> str:
    # Long and random: the id is what entitles somebody to renew and release.
    return f'{kind}-{secrets.token_hex(12)}'


def checked_name(value: str, what: str) -> str:
    if not _NAME.fullmatch(value):
        raise Refused(f'This {what} name cannot be used.',
                      'Use 1 to 64 letters, digits or . _ @ : + - and begin with a letter or digit.')
    return value


def checked_reason(value: str) -> str:
    text = ' '.join(''.join(c if c.isprintable() else ' ' for c in value).split())
    if not text:
        raise Refused('A reason is needed, so that others can see why the host is on.')
    return text[:REASON_LIMIT]


def checked_length(value: float, most: float) -> float:
    usable = isinstance(value, int | float) and not isinstance(value, bool)
    if not usable or not MIN_HOLD_S <= value <= most:     # NaN fails this comparison too
        raise Refused(f'The duration must be between 1 minute and {most / 3600:.0f} hours.')
    return float(value)


# -- helpers --

def _live_lease(tx: Tx, lease_id: str) -> Lease:
    row = tx.query_one("SELECT * FROM leases WHERE id = ? AND kind = 'lease' AND expires > ?",
                       lease_id, tx.now)
    if row is None:
        raise Refused('There is no live lease with this id. It may have ended or been released.',
                      '"hostnap lease list" shows the live ones; take a new one if you need it.')
    return _lease(row)


def _save_lease(tx: Tx, lease: Lease) -> None:
    tx.execute('INSERT INTO leases (id, owner, reason, created, expires, kind) '
               'VALUES (?, ?, ?, ?, ?, ?)',
               lease.id, lease.owner, lease.reason, lease.created, lease.expires, lease.kind)


def _lease(row: sqlite3.Row) -> Lease:
    return Lease(row['id'], row['owner'], row['reason'], row['created'], row['expires'], row['kind'])


def _demand(row: sqlite3.Row) -> Demand:
    return Demand(row['id'], row['source'], row['reason'], row['created'], row['expires'])


def _demand_state(tx: Tx, demand_id: str, *, joined: bool = False) -> DemandState:
    row = tx.query_one('SELECT * FROM demands WHERE id = ?', demand_id)
    if row is None:
        raise Refused('There is no request for the host with this id.')
    ended = row['state'] == 'waiting' and row['expires'] <= tx.now
    return DemandState(_demand(row), 'expired' if ended else row['state'], row['note'], joined)
