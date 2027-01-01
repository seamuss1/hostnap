"""GPU claims: one owner has one or more cards until a certain moment.

One row is the whole claim. Its state is ``queued``, ``preparing`` or ``granted`` while it lives and
``released``, ``expired`` or ``failed`` afterwards. ``expires`` is the end of the wait until the claim
is granted, and the end of the claim from then on. Both are decided on every read, so a claim that
nobody looks after ends all the same.

The functions work inside a transaction of the caller, like those of ``holds``. ``Claims`` is the
engine's part: it prepares claims step by step while the host is on. Before each request to Proxmox
the claim is read again and what is about to happen is saved with it; whether it happened is only
ever learned from the guests themselves. After a crash the same steps simply go on.

A claim that has ended is tidied up after. An on-demand guest that it started keeps the host on, so
it is asked to shut down once nobody uses it; otherwise a lost caller would cost far more than the
claim's time. Guests that gave up their card are started again when no other claim wants it. Neither
is given up after one failure: it is tried again, with growing pauses, for about a day.

Several claims may be for one guest at the same time, each with some of its cards. The first one
starts the guest and the others join it; it is asked to shut down after the last one. A guest takes
all its cards when it starts, so it also needs those that no claim names.

hostnap lends cards; it cannot see or stop what runs inside a guest.
"""
from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from enum import Enum
from typing import Any

from . import holds
from .config import BackupConfig, GpuConfig, HostConfig, VzdumpJob, format_bytes
from .holds import (
    MAX_HOLD_S,
    MIN_HOLD_S,
    WakeLimits,
    checked_length,
    checked_name,
    checked_reason,
    new_id,
)
from .hooks import HookFailed, HookPassed, HookRunner
from .model import (
    KEEP_AWAKE_TAG,
    Blocker,
    Claim,
    GuestState,
    HookMoment,
    HostnapError,
    Kind,
    Mode,
    Phase,
    Refused,
    Role,
    Unavailable,
)
from .parts import GuestAnswer, Look
from .pve import PveClient, PveView, Rejected
from .store import FINAL_CLAIMS, Store, StoreError, Tx, decode, encode

WAIT_S = 3600.0             # how long a claim may wait for its cards if nothing else is said
MAX_PRIORITY = 100
RECLAIM_QUIET_S = 60.0      # without traffic, before a guest is asked to give up its card
GOODBYE_QUIET_S = 300.0     # the same for a guest whose claim has ended: somebody may still sit there
STOP_MARGIN_S = 30.0        # beyond the time a guest has to shut down, until hostnap gives up on it
REPEAT_S = 60.0             # until a start is asked for again; the longest a request can be on its way
START_TRIES = 3
LATE_START_S = 120.0        # a start that was asked for may still show this long after
LATE_STOP_S = 600.0         # a guest that was asked to stop may still do so this long after
UNSENT_S = 20.0             # until a request that could not even be sent is tried again
# A guest with a passed-through device needs memory beyond the memory it is configured with, and the
# node keeps some for itself. A start without room for both is refused, never tried.
START_OVERHEAD_GIB = 1.0
START_MARGIN_GIB = 1.5
# The node's figure is read before its guests are, so a guest that has just stopped may still be in
# it. A shortage refuses a start only once it has been seen this long.
ROOM_S = 30.0
# Pauses between the attempts to tidy up after a claim. When they are used up, a person has to do it.
RETRY_S = (60.0, 300.0, 900.0, *(3600.0,) * 24)
SAME_START_S = 15.0         # beyond the time of the reads: one slow answer, and rounding
SAME_BOOT_S = 45.0          # two measurements of one boot of the host differ by less

_NOT_WOKEN = 'The host is off, and this claim was not to wake it.'
_ROWS = 'SELECT rowid AS number, * FROM claims'     # the number tells who came first
_LIVE = "state IN ('queued', 'preparing', 'granted') AND expires > ?"
_WORK = 'claim:'            # prefix of the meta key that holds a claim's ``_Work``
_START_TASKS = frozenset({'qmstart', 'vzstart', 'hastart'})
_STOP_TASKS = frozenset({'qmshutdown', 'vzshutdown', 'qmstop', 'vzstop', 'hastop'})
_ADDRESS = re.compile(r'(?:([0-9a-f]{4}):)?([0-9a-f]{2}:[0-9a-f]{2})(?:\.[0-7])?')
_GPU_FILE = re.compile(r'/dev/(?:dri/|nvidia|kfd|accel)')


@dataclass(frozen=True)
class ClaimRequest:
    gpus: tuple[str, ...]           # names from the configuration
    owner: str
    reason: str
    ttl_s: float                    # counted from the moment the claim is granted
    wait_s: float = WAIT_S          # give up if it is not granted by then
    priority: int = 0               # a higher one is served first; nobody is ever evicted for it
    guest: int | None = None        # start this guest once the cards are free
    wake: bool = True               # False: only if the host is on anyway
    op_id: str = ''                 # chosen by the caller; repeating a request with it is safe


@dataclass(frozen=True)
class ClaimStatus:
    """A claim as it is now. ``left_s`` is the time to ``claim.expires`` by hostnap's own clock, for
    callers that measure time themselves. ``given`` comes with a release and says, for each piece
    the claim held, what became of it."""
    claim: Claim
    note: str                       # what it waits for, or why it ended
    left_s: float
    granted_at: float | None        # only while it is granted
    given: tuple[Effect, ...] = ()


@dataclass(frozen=True)
class Effect:
    """One piece a claim held, and what became of it when the claim ended. ``effect`` is 'demand'
    or 'guest:' and the vmid. ``state`` is what the store says: 'withdrawn' or 'ended' for the
    demand. For a guest it is what the engine owes it from now on, not what has happened: 'starts
    again' for one that gave up a card, once that card is free; 'stops when idle' or 'keeps running'
    for the guest the claim started; 'untouched' for a guest it never started. 'unconfirmed' means
    the store cannot say, and then nobody may treat the piece as given back."""
    effect: str
    state: str


@dataclass(frozen=True)
class Pieces:
    """What a claim held, read from it before it ends: the demand that asked for the host, the
    guests that gave up a card, and whether the claim's own guest was started. ``guest`` is the
    guest the claim named, when it named one."""
    demand: str = ''
    stopped: tuple[int, ...] = ()
    started: bool = False
    guest: int | None = None


@dataclass(frozen=True)
class _Work:
    """What hostnap did for a claim and has to undo. It holds no times, because those would not move
    with the clock. ``began`` tells the start of the guest from a later one by somebody else: see the
    function of that name."""
    demand: str = ''
    stopped: tuple[int, ...] = ()   # guests asked to give up their card
    started: bool = False           # the claim's guest was asked to start
    began: tuple[float, float] | None = None
    reported: tuple[int, ...] = ()  # guests of which somebody was told that this went wrong

    @property
    def undone(self) -> bool:
        return not self.stopped and not self.started


# -- for the API and the command line --

def acquire(tx: Tx, request: ClaimRequest, host: HostConfig) -> ClaimStatus:
    """Ask for cards. Returns at once; the claim is granted later or fails (``find``). A repeated
    ``op_id`` returns the claim it made the first time, even if that has ended since."""
    gpus = _wanted_cards(request, host)
    owner = checked_name(request.owner, 'owner')
    reason = checked_reason(request.reason)
    ttl_s = checked_length(request.ttl_s, MAX_HOLD_S)
    wait_s = checked_length(request.wait_s, MAX_HOLD_S)
    priority = request.priority
    if not isinstance(priority, int) or isinstance(priority, bool) or abs(priority) > MAX_PRIORITY:
        raise Refused(f'The priority must be a whole number between -{MAX_PRIORITY} and {MAX_PRIORITY}.')
    if request.op_id:
        known = tx.query_one(f'{_ROWS} WHERE op_id = ?', checked_name(request.op_id, 'request'))
        if known is not None:
            if (_gpus(known), known['owner'], known['guest']) != (gpus, owner, request.guest):
                raise Refused('This request id was already used for a different claim.',
                              'Use a new one for each claim.')
            return _status(tx, known)
    if request.wake:
        _refuse_before_waking(tx, owner, gpus, wait_s, request.guest, host)
    else:
        _check_on(tx)
    claim_id = new_id('c')
    # Also without a wake: the engine looks at the demands in the transaction in which it decides to
    # switch off, so from this moment on that cannot happen any more.
    demand = holds.demand(tx, f'claim:{claim_id}', reason, explicit=True, ttl_s=wait_s)
    tx.execute(
        """INSERT INTO claims (id, op_id, gpus, owner, reason, priority, guest, wake, created, expires, ttl)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        claim_id, request.op_id or None, encode(gpus), owner, reason, priority, request.guest,
        request.wake, tx.now, tx.now + wait_s, ttl_s)
    _save_work(tx, claim_id, _Work(demand.demand.id))
    _settle(tx)
    status = find(tx, claim_id)
    if status.claim.state == 'queued':
        tx.event('claim-queued', f'{owner} waits for {_and(gpus)}: {reason}')
    return status


def find(tx: Tx, claim_id: str) -> ClaimStatus:
    return _status(tx, _row(tx, claim_id))


def live(tx: Tx) -> tuple[ClaimStatus, ...]:
    """All claims that have not ended: those that have their cards, then the queue in its order."""
    return tuple(_status(tx, row) for row in _live_rows(tx))


def renew(tx: Tx, claim_id: str, ttl_s: float) -> ClaimStatus:
    """Let a granted claim last at least ``ttl_s`` from now. Never shortens it, and never brings back
    one that has ended: the cards may already be somebody else's."""
    ttl_s = checked_length(ttl_s, MAX_HOLD_S)
    row = _row(tx, claim_id)
    state = _state(tx, row)
    if state in FINAL_CLAIMS:
        raise Refused('This claim has ended and cannot be renewed.', 'Make a new claim.')
    if state != 'granted':
        raise Refused('This claim still waits for its cards.', 'Its time begins when it is granted.')
    until = tx.now + ttl_s
    if until > row['expires']:
        # Keeps "expires minus ttl" at the moment of the grant.
        tx.execute('UPDATE claims SET expires = ?, ttl = ttl + ? WHERE id = ?',
                   until, until - row['expires'], claim_id)
        tx.event('claim-renewed', f'{row["owner"]} keeps {_and(_gpus(row))} for longer: {row["reason"]}',
                 {'expires': until})
    return find(tx, claim_id)


def release(tx: Tx, claim_id: str) -> ClaimStatus:
    """End a claim, at any moment of its life. Repeating it is harmless: a claim that has already
    ended is returned as it is."""
    _settle(tx)
    row = _row(tx, claim_id)
    if row['state'] not in FINAL_CLAIMS:
        _end(tx, row, 'released', '')
        _settle(tx)
    return find(tx, claim_id)


def pieces(tx: Tx, claim_id: str) -> Pieces:
    """What a claim holds, as the store says before it ends. Empty when the record is gone: the
    engine has seen to every piece already. Read before the release, because the record of a
    claim that holds nothing goes with its end."""
    if not tx.get(_WORK + claim_id):
        return Pieces()
    row = _row(tx, claim_id)
    work = _load_work(tx, claim_id)
    guest = None if row['guest'] is None else int(row['guest'])
    return Pieces(work.demand, work.stopped, work.started, guest)


def given_back(tx: Tx, before: Pieces, host: HostConfig) -> tuple[Effect, ...]:
    """What became of each piece a claim held, as the store says it now. ``before`` is read from
    the claim before it ends. The demand is withdrawn with the end, and the guests are owed to the
    engine, which sees to them on its next tick. A piece the store cannot speak of is
    'unconfirmed'."""
    found: list[Effect] = []
    if before.demand:
        found.append(_demand_effect(tx, before.demand))
    for vmid in before.stopped:
        found.append(Effect(f'guest:{vmid}', 'starts again'))
    if before.guest is not None:
        found.append(Effect(f'guest:{before.guest}', _guest_effect(tx, before.guest, before.started, host)))
    return tuple(found)


def _guest_effect(tx: Tx, vmid: int, started: bool, host: HostConfig) -> str:
    """Another claim may have started the guest, or may still be for it. The last one to end decides
    that the guest stops, whichever of them started it."""
    if not started and not any(job.work.started and job.claim.guest == vmid for job in _jobs(tx)[1]):
        return 'untouched'
    config = host.guest(vmid)
    if config is None or config.role is not Role.ON_DEMAND:
        return 'keeps running' if started else 'untouched'
    if any(status.claim.guest == vmid and status.claim.state != 'queued' for status in live(tx)):
        return 'keeps running' if started else 'untouched'
    return 'stops when idle'


def _demand_effect(tx: Tx, demand_id: str) -> Effect:
    try:
        demand = holds.find_demand(tx, demand_id)
    except Refused:
        return Effect('demand', 'unconfirmed')
    if demand.state == 'withdrawn':
        return Effect('demand', 'withdrawn')
    if demand.state == 'expired' or demand.demand.expires <= tx.now:
        return Effect('demand', 'ended')
    return Effect('demand', 'unconfirmed')


def blockers(tx: Tx) -> list[Blocker]:
    """Every live claim keeps the host on, also one that still waits."""
    found = []
    for status in live(tx):
        claim, cards = status.claim, _and(status.claim.gpus)
        has = 'has' if claim.state == 'granted' else 'waits for'
        found.append(Blocker(
            Kind.IN_USE, f'claim:{claim.id}', f'{claim.owner} {has} {cards}: {claim.reason}',
            {'owner': claim.owner, 'gpus': list(claim.gpus), 'state': claim.state, 'guest': claim.guest},
            claim.expires))
    return found


def _wanted_cards(request: ClaimRequest, host: HostConfig) -> tuple[str, ...]:
    """The cards in the order of the configuration, so that one wish has one spelling."""
    known = [card.name for card in host.gpus]
    if not known:
        raise Refused('No graphics card is configured.', 'Add a [[host.gpu]] table for each card.')
    unknown = [name for name in request.gpus if name not in known]
    if unknown or not request.gpus:
        raise Refused(f'There is no card named {_and(unknown)}.' if unknown else 'A claim needs a card.',
                      f'The configured cards are {_and(known)}.')
    if request.guest is not None:
        if host.guest(request.guest) is None:
            raise Refused(f'Guest {request.guest} is not in the configuration.',
                          'Add a [[host.guest]] table for it.')
        its_own = _listed(request.guest, host)
        if its_own and not its_own & set(request.gpus):
            raise Refused(f'Guest {request.guest} does not use {_and(request.gpus)}.',
                          f'Its cards are {_and(name for name in known if name in its_own)}.')
    return tuple(name for name in known if name in request.gpus)


def _listed(vmid: int | None, host: HostConfig) -> frozenset[str]:
    """The cards that the configuration gives to this guest."""
    return frozenset(card.name for card in host.gpus if vmid in card.guests)


def _check_on(tx: Tx) -> None:
    if tx.operation().phase in (Phase.UNKNOWN, Phase.POWERING_OFF, Phase.ASLEEP) and not holds.waiting(tx):
        raise Refused('The host is not on, and this claim was not to wake it.',
                      'Ask again without that restriction, or run "hostnap wake" first.')


def _refuse_before_waking(tx: Tx, owner: str, gpus: tuple[str, ...], wait_s: float,
                          guest: int | None, host: HostConfig) -> None:
    """The host is off, so this claim would spend power on a wake. When a granted claim of another
    owner holds one of the cards past this claim's wait, the queue cannot serve this claim inside
    its wait: refuse before the demand is made, so that no power is spent. The same goes for a card
    that the claim does not name but its guest uses, unless the other claim is for that guest too."""
    if tx.operation().phase not in (Phase.ASLEEP, Phase.POWERING_OFF):
        return
    for row in _live_rows(tx):
        if row['state'] != 'granted' or row['owner'] == owner:
            continue
        needed = set(gpus) if row['guest'] == guest else _listed(guest, host).union(gpus)
        shared = [name for name in _gpus(row) if name in needed]
        if shared and row['expires'] > tx.now + wait_s:
            raise Refused(f'The host is off, and {row["owner"]} has {_and(shared)} for another '
                          f'{_minutes(row["expires"] - tx.now)}. This claim may wait for '
                          f'{_minutes(wait_s)}.',
                          'Ask again with a longer wait, or when "hostnap claim list" shows the '
                          'cards free.')


def _minutes(seconds: float) -> str:
    whole = math.ceil(seconds / 60)
    return '1 minute' if whole == 1 else f'{whole} minutes'


# -- rows --

def _row(tx: Tx, claim_id: str) -> sqlite3.Row:
    row = tx.query_one(f'{_ROWS} WHERE id = ?', claim_id)
    if row is None:
        raise Refused('There is no claim with this id.', '"hostnap claim list" shows the live ones.')
    return row


def _live_rows(tx: Tx) -> list[sqlite3.Row]:
    """The order of the queue is that of the row numbers: times can be corrected later."""
    return tx.query(f"{_ROWS} WHERE {_LIVE} ORDER BY state = 'queued', priority DESC, rowid", tx.now)


def _gpus(row: sqlite3.Row) -> tuple[str, ...]:
    return tuple(decode(row['gpus']))


def _state(tx: Tx, row: sqlite3.Row) -> str:
    """The state now, even if nobody has recorded the end yet."""
    if row['state'] in FINAL_CLAIMS or row['expires'] > tx.now:
        return str(row['state'])
    return 'expired' if row['state'] == 'granted' else 'failed'


def _status(tx: Tx, row: sqlite3.Row) -> ClaimStatus:
    state = _state(tx, row)
    note = row['note'] if row['state'] in FINAL_CLAIMS else _waiting_note(tx, row)
    if state == 'failed' and row['state'] != state:
        note = f'It was not granted in time. {note}'.rstrip()
    claim = Claim(row['id'], _gpus(row), row['owner'], row['reason'], row['priority'], row['created'],
                  row['expires'], row['guest'], state)
    left_s = 0.0 if state in FINAL_CLAIMS else row['expires'] - tx.now
    return ClaimStatus(claim, note, left_s, row['expires'] - row['ttl'] if state == 'granted' else None)


def _waiting_note(tx: Tx, row: sqlite3.Row) -> str:
    """What the claim waits for, or waited for when its time was over."""
    if row['state'] == 'queued':
        return _queue_note(tx, row)
    demand = _load_work(tx, row['id']).demand       # its note says why the host did not wake
    return (holds.find_demand(tx, demand).note if demand else '') or str(row['note'])


def _queue_note(tx: Tx, row: sqlite3.Row) -> str:
    for other in _live_rows(tx):
        queued = other['state'] == 'queued'
        if queued and (-other['priority'], other['number']) >= (-row['priority'], row['number']):
            continue        # the claim itself, or one behind it
        if shared := [name for name in _gpus(row) if name in _gpus(other)]:
            place = 'is ahead in the queue for' if queued else 'has'
            return f'{other["owner"]} {place} {_and(shared)}: {other["reason"]}'
    return ''


def _load_work(tx: Tx, claim_id: str) -> _Work:
    saved: dict[str, Any] = {name: tuple(value) if isinstance(value, list) else value
                             for name, value in tx.get(_WORK + claim_id, {}).items()}
    return _Work(**saved)


def _save_work(tx: Tx, claim_id: str, work: _Work) -> None:
    tx.put(_WORK + claim_id, asdict(work))


def _needs_settling(tx: Tx) -> bool:
    """A cheap look, so that a tick without news writes nothing."""
    ended = tx.query_one(f'SELECT 1 FROM claims WHERE state NOT IN {FINAL_CLAIMS} AND expires <= ?', tx.now)
    return ended is not None or bool(_next_in_queue(tx))


def _settle(tx: Tx) -> None:
    """Record the claims that have ended, and let those move up whose cards are free."""
    for row in tx.query(f'{_ROWS} WHERE state NOT IN {FINAL_CLAIMS} AND expires <= ?', tx.now):
        status = _status(tx, row)
        _end(tx, row, status.claim.state, status.note)
    for row in _next_in_queue(tx):
        tx.execute("UPDATE claims SET state = 'preparing' WHERE id = ?", row['id'])
        tx.event('claim-preparing', f'hostnap prepares {_and(_gpus(row))} for {row["owner"]}: '
                 f'{row["reason"]}')


def _next_in_queue(tx: Tx) -> list[sqlite3.Row]:
    """The queued claims whose turn it is. A waiting claim reserves all its cards against those behind
    it; otherwise one that needs two cards could wait for ever while others take turns."""
    taken: set[str] = set()
    ready = []
    for row in _live_rows(tx):
        gpus = _gpus(row)
        if row['state'] == 'queued' and not taken & set(gpus):
            ready.append(row)
        taken.update(gpus)
    return ready


def _end(tx: Tx, row: sqlite3.Row, state: str, note: str) -> None:
    tx.execute('UPDATE claims SET state = ?, note = ?, expires = min(expires, ?) WHERE id = ?',
               state, note, tx.now, row['id'])
    work = _load_work(tx, row['id'])
    if work.demand:
        holds.withdraw(tx, work.demand)
    if work.undone:
        tx.delete(_WORK + row['id'])
    who, cards = row['owner'], _and(_gpus(row))
    if state == 'released':
        tx.event('claim-released', f'{who} gave {cards} back: {row["reason"]}')
    elif state == 'expired':
        tx.event('claim-expired', f'The claim of {who} on {cards} has ended: {row["reason"]}')
    else:
        tx.event('claim-failed', f'{who} did not get {cards}. {note}')


def _without_host(tx: Tx) -> list[sqlite3.Row]:
    """Claims that wait although nothing wakes the host for them any more. Their demand was met once,
    and then the host went off all the same. One that must not wake the host is only told so."""
    return [row for row in _live_rows(tx) if row['state'] != 'granted'
            and (row['wake'] or row['note'] != _NOT_WOKEN)
            and holds.find_demand(tx, _load_work(tx, row['id']).demand).state != 'waiting']


def _wake_again(tx: Tx, limits: WakeLimits) -> None:
    """Nobody asks for this at the moment, so it counts as an automatic wake: a host that goes off again
    and again must not be switched on without a pause for as long as a claim waits."""
    for row in _without_host(tx):
        note = _NOT_WOKEN
        if row['wake']:
            work = _load_work(tx, row['id'])
            try:
                demand = holds.demand(tx, f'claim:{row["id"]}', row['reason'], explicit=False, limits=limits,
                                      ttl_s=max(MIN_HOLD_S, row['expires'] - tx.now))
            except Refused as error:
                note = f'The host went off. {error}'
            else:
                note = 'The host went off and is woken again.'
                holds.withdraw(tx, work.demand)
                _save_work(tx, row['id'], replace(work, demand=demand.demand.id))
        tx.execute('UPDATE claims SET note = ? WHERE id = ?', note, row['id'])


def _and(names: Iterable[object]) -> str:
    return ' and '.join(map(str, names))


# -- for the engine --

class _Progress(Enum):
    IDLE = 'idle'       # nothing to do before the next ordinary tick
    SOON = 'soon'       # something is on its way
    ACTED = 'acted'     # the one side effect of this tick is used up


@dataclass(frozen=True)
class _Job:
    """A claim that is being prepared, or one that has ended and is tidied up after."""
    claim: Claim
    note: str
    work: _Work


def _in_turn(tx: Tx) -> tuple[Claim, ...]:
    """The live claims, each behind those it has to give way to: first those that have their cards, then
    those that have asked their guest to start, then the others as in the queue. A start cannot be
    taken back, so not even a claim with a higher priority goes before it."""
    def rank(claim: Claim) -> int:
        if claim.state == 'granted':
            return 0
        return 1 if claim.state == 'preparing' and _load_work(tx, claim.id).started else 2
    return tuple(sorted((status.claim for status in live(tx)), key=rank))


@dataclass(frozen=True)
class _Tick:
    """What one step decides from."""
    look: Look
    guests: Mapping[int, GuestState]
    live: tuple[Claim, ...]                 # as ``_in_turn`` orders them
    lingering: frozenset[int]               # guests started for claims that have ended
    owed: frozenset[int]                    # guests that gave their card to one and shall run again
    in_backup: frozenset[int] | None        # guests a backup job works in; None: it could be any
    booting: bool                           # Proxmox may still start guests by itself

    def task_runs(self, types: Collection[str], vmid: int) -> bool:
        return any(task['type'] in types and task['id'] == str(vmid) for task in self.look.view.tasks or ())

    def ahead_of(self, mine: Claim) -> tuple[Claim, ...]:
        """The claims that ``mine``, which is being prepared, has to give way to: those that have their
        cards and those that began earlier. Queued ones come last in ``live``: they have no right yet, or
        they would hold up those in front of them."""
        return self.live[:self.live.index(mine)]

    def user_of(self, vmid: int, mine: Claim) -> Claim | None:
        """The claim ahead of ``mine`` that this guest runs for. The guest must not be shut down for
        ``mine`` then."""
        return next((claim for claim in self.ahead_of(mine) if claim.guest == vmid), None)


@dataclass(frozen=True)
class _Asked:
    """A request of this process. Kept in memory: after a restart it is looked up or repeated."""
    at: float           # monotonic
    task: str | None
    times: int = 1


@dataclass(frozen=True)
class _Pause:
    until: float        # monotonic
    failures: int       # so far; a request that never left does not count


@dataclass(frozen=True)
class _Traffic:
    at: float           # monotonic
    total: int | None
    quiet_since: float | None
    busy: bool = False  # more than the guest's limit since the look before


@dataclass(frozen=True)
class _Held:
    """The cards a guest holds. ``possible`` ones cannot be ruled out from what Proxmox says."""
    certain: frozenset[str] = frozenset()
    possible: frozenset[str] = frozenset()

    @property
    def cards(self) -> frozenset[str]:
        return self.certain | self.possible


class Claims:
    """The engine's part (``parts.Part``). Only the engine's thread may call it."""

    name = 'claims'

    def __init__(self, store: Store, pve: PveClient, host: HostConfig, backup: BackupConfig,
                 visited: Callable[[int], bool] = lambda vmid: False,
                 hooks: HookRunner | None = None, answer: GuestAnswer | None = None) -> None:
        """``visited``: is a connection open to this guest through a wake front? One that is silent
        does not show in the guest's traffic. ``hooks``: the owner's own programs at the fixed
        moments; without them the claim starts and stops without asking. ``answer``: the
        answerer's start gate for guests whose address is claimed."""
        self._store = store
        self._pve = pve
        self._host = host
        self._visited = visited
        self._hooks = hooks
        self._answer = answer
        self._limits = WakeLimits(host.wake.linger_s, host.wake.cooldown_s, host.wake.automatic_per_day,
                                  host.wake.quiet_s)
        self._guests_of_jobs = guests_of_jobs(backup)
        self._asked: dict[tuple[str, str], _Asked] = {}     # (claim, 'start:4001')
        self._pauses: dict[tuple[str, str], _Pause] = {}    # the same keys
        self._since: dict[tuple[str, str], float] = {}      # (claim, what is so), monotonic
        self._traffic: dict[int, _Traffic] = {}
        self._booted: float | None = None                   # the host, on the monotonic clock
        self._autostart_seen = False                        # in this boot
        self._booting = True                                # Proxmox may still start guests by itself

    def blockers(self, look: Look) -> list[Blocker]:
        """Nothing outside is touched. But while the host is not awake this is all that the engine
        calls, so the ends of claims are recorded here then, and a lost host is asked for again."""
        self._booting = self._is_booting(look)
        try:
            if look.phase is not Phase.AWAKE:
                self._keep_books(look)
            with self._store.read() as tx:
                return blockers(tx)
        except StoreError as error:
            return [Blocker(Kind.FAULT, 'claims-unread', f'The GPU claims could not be read: {error}')]

    def step(self, look: Look) -> bool:
        if not self._store.durable:
            return False        # nothing may be stopped or started that could be forgotten
        self._keep_books(look)
        with self._store.read() as tx:
            preparing, ended = _jobs(tx)
            tick = _Tick(look, {guest.vmid: guest for guest in look.view.guests or ()},
                         _in_turn(tx),
                         frozenset(job.claim.guest for job in ended
                                   if job.work.started and job.claim.guest is not None),
                         frozenset(vmid for job in ended for vmid in job.work.stopped),
                         self._in_backup(tx), self._booting)
        self._forget_what_is_over({job.claim.id for job in (*preparing, *ended)}, tick)
        if not preparing and not ended:
            self._traffic.clear()
            return False
        self._watch_traffic(look)
        problem = _unreadable(look)
        soon = bool(preparing)
        for job in ended if not problem else ():
            progress = self._tidy_up(job, tick)
            if progress is _Progress.ACTED:
                return True
            soon |= progress is _Progress.SOON
        for job in preparing:
            if problem:
                self._wait(job, problem)
            elif self._prepare(job, tick) is _Progress.ACTED:
                return True
        return soon

    def _keep_books(self, look: Look) -> None:
        """Writes only if there is something new."""
        off = look.phase in (Phase.ASLEEP, Phase.UNKNOWN) and not look.view.api
        with self._store.read() as tx:
            due = _needs_settling(tx) or (off and bool(_without_host(tx)))
        if due:
            with self._store.tx() as tx:
                _settle(tx)
                if off:
                    _wake_again(tx, self._limits)

    def _is_booting(self, look: Look) -> bool:
        """After a boot Proxmox starts guests itself, but not at once: for a while nothing shows that it
        still will. Until its list was seen and has ended, or the time for it is over, no card is free."""
        view = look.view
        if view.booted_at is None:
            return True
        up_s = view.at - view.booted_at
        booted = look.mono - up_s
        if self._booted is None or abs(booted - self._booted) > SAME_BOOT_S:
            # What was asked of a guest before is void, and a new boot is a new chance.
            self._asked.clear()
            self._pauses.clear()
            self._since.clear()
            self._autostart_seen = False
        self._booted = booted
        if any(task['type'] == 'startall' for task in view.tasks or ()):
            self._autostart_seen = True
            return True
        return up_s < self._host.wake.autostart_grace_s and not self._autostart_seen

    # -- preparing --

    def _prepare(self, job: _Job, tick: _Tick) -> _Progress:
        claim = job.claim
        own = None
        if claim.guest is not None:
            own = tick.guests.get(claim.guest)
            if own is None:
                return self._fail(job, f'There is no guest {claim.guest} on {self._host.name}.')
        if tick.booting or any(tick.task_runs(_START_TASKS, vmid)
                               for vmid in tick.guests if vmid != claim.guest):
            return self._wait(job, 'Other guests are still starting.')
        needed = frozenset(claim.gpus)
        try:
            held = self._held(own) if own else _Held()
            if own and own.status != 'running':
                needed |= held.certain      # it starts with all its cards or not at all
            waits = self._gives_way(claim, own, held, needed, tick)
            holders = self._holders(claim, needed, tick)
        except HostnapError as error:
            return self._wait(job, str(error))
        if own and held.certain and not held.certain & set(claim.gpus):
            return self._fail(job, f'{self._called(own)} does not use {_and(claim.gpus)}. It uses '
                                   f'{_and(sorted(held.certain))}.')
        if waits:
            return self._wait(job, waits)
        if holders:
            return self._free(job, holders, needed, tick)
        if own is None:
            return self._grant(job, own, tick)
        for other in tick.ahead_of(claim):
            if other.guest != claim.guest and (shared := held.possible & set(other.gpus)):
                return self._wait(job, f'{self._called(own)} may also use {_and(sorted(shared))}, which '
                                       f'{other.owner} has claimed.')
        if own.status != 'running':
            return self._start_own(job, own, tick)
        if self._is_going_down(own, tick):
            return self._wait(job, f'{self._called(own)} is still shutting down and is started again then.')
        return self._grant(job, own, tick)

    def _gives_way(self, claim: Claim, own: GuestState | None, held: _Held, needed: Collection[str],
                   tick: _Tick) -> str:
        """Why the claims ahead leave no room for this one, although it has the turn for its own cards: a
        guest takes all its cards, also those that its claim does not name. Claims for one guest do not
        stand in each other's way, but only the first of them starts it."""
        for other in tick.ahead_of(claim):
            if own and other.guest == own.vmid:
                if other.state == 'preparing' and own.status != 'running':
                    return f'{self._called(own)} is started for the claim of {other.owner}: {other.reason}'
                continue
            if own and (shared := held.certain & set(other.gpus)):
                return (f'{self._called(own)} also uses {_and(sorted(shared))}, and {other.owner} has '
                        f'claimed that: {other.reason}')
            guest = tick.guests.get(other.guest) if other.guest is not None else None
            if other.state == 'preparing' and guest and (shared := self._held(guest).certain & set(needed)):
                return (f'{self._called(guest)} also uses {_and(sorted(shared))} and is started for the '
                        f'claim of {other.owner}: {other.reason}')
        return ''

    def _holders(self, claim: Claim, needed: Collection[str], tick: _Tick) -> dict[int, _Held]:
        """The other guests that have a needed card. One that does not say it is stopped may."""
        found = {}
        for guest in tick.guests.values():
            if guest.vmid != claim.guest and guest.status != 'stopped':
                held = self._held(guest)
                if held.cards & set(needed):
                    found[guest.vmid] = held
        return found

    def _held(self, guest: GuestState) -> _Held:
        """The configuration knows best. Only for a guest it does not name with any card are devices
        that cannot be told apart taken for the claimed card."""
        listed = _listed(guest.vmid, self._host)
        devices = self._pve.guest_config(guest.vmid, guest.type).devices
        seen = [_cards_of(device, self._host.gpus) for device in devices]
        certain = listed.union(*(held.certain for held in seen))
        return _Held(certain, frozenset() if listed else
                     frozenset().union(*(held.possible for held in seen)) - certain)

    def _free(self, job: _Job, holders: Mapping[int, _Held], needed: Collection[str],
              tick: _Tick) -> _Progress:
        """Get the cards from other guests. If one of them may not be asked, none is."""
        asked = []
        waits = ''
        for vmid, held in holders.items():
            guest, config = tick.guests[vmid], self._host.guest(vmid)
            who = self._called(guest)
            if guest.status != 'running':
                waits = waits or f'{who} uses the card or may do so: its state is "{guest.status}".'
            elif user := tick.user_of(vmid, job.claim):
                waits = waits or (f'{who} uses the card or may do so, and it runs for the claim of '
                                  f'{user.owner}: {user.reason}')
            elif vmid in tick.lingering:
                waits = waits or f'{who} still uses the card after its claim has ended.'
            elif config is None or not config.reclaimable:
                return self._fail(job, f'{who} {_why_not_free(held, needed)}')
            elif tick.look.mode is not Mode.ARMED:
                return self._fail(job, f'{who} uses the card, and hostnap shuts nothing down before it is '
                                       'armed.')
            elif guest.paused:
                return self._fail(job, f'{who} is paused, so an ACPI shutdown will not reach it and its '
                                       'cards stay pinned. Resume it in Proxmox, then ask again.')
            else:
                asked.append(guest)
        if waits:
            return self._wait(job, waits)
        for guest in asked:
            if self._is_stopping(job, guest, tick):
                if self._took_too_long(job, guest, tick):
                    return self._fail(job, f'{self._called(guest)} was asked to give up the card, but did '
                                           'not shut down in time.')
                return self._wait(job, f'{self._called(guest)} is shutting down to give up the card.')
        for guest in asked:
            if self._is_paused(job, f'stop:{guest.vmid}', tick):
                return self._wait(job, f'{self._called(guest)} could not be asked yet to give up the card.')
            if busy := self._why_busy(guest, RECLAIM_QUIET_S, tick):
                return self._wait(job, busy)
        return self._reclaim(job, min(asked, key=self._stop_order), tick)

    def _stop_order(self, guest: GuestState) -> tuple[int, int]:
        config = self._host.guest(guest.vmid)
        return config.stop_order if config else 0, guest.vmid

    def _reclaim(self, job: _Job, guest: GuestState, tick: _Tick) -> _Progress:
        work = replace(job.work, stopped=tuple(dict.fromkeys((*job.work.stopped, guest.vmid))))
        if not self._save_intent(job, work):
            return _Progress.SOON
        self._wait(job, f'{self._called(guest)} is shutting down to give up the card.')
        if problem := self._shut_down(job, guest, tick):
            return self._fail(job, problem)
        return _Progress.ACTED

    def _start_own(self, job: _Job, guest: GuestState, tick: _Tick) -> _Progress:
        if guest.status != 'stopped' or guest.lock:
            return self._wait(job, f'{self._called(guest)} {_not_startable(guest)}')
        if not job.work.started:
            # Only before the first request: after it, the memory that is missing is the guest's own.
            short = (job.claim.id, f'short:{guest.vmid}')
            if problem := self._no_room(guest, tick):
                if self._is_so(job, short[1], ROOM_S, tick):
                    return self._fail(job, problem)
                return self._wait(job, problem)
            self._since.pop(short, None)
            if not self._save_intent(job, replace(job.work, started=True)):
                return _Progress.SOON
        self._wait(job, f'{self._called(guest)} is starting.')
        progress, problem = self._start(job, guest, tick)
        return self._fail(job, problem) if problem else progress

    def _no_room(self, guest: GuestState, tick: _Tick) -> str:
        """A guest with a passed-through device must fit in the memory the node can give: the memory
        it is configured with, some for the device, and some the node keeps for itself. A figure
        that cannot be read never refuses a start."""
        view = tick.look.view
        room = view.memory_available if isinstance(view, PveView) else None
        if room is None:
            return ''
        try:
            config = self._pve.guest_config(guest.vmid, guest.type)
        except HostnapError:
            return ''
        if config.memory is None or not config.devices:
            return ''
        need = (config.memory + round((START_OVERHEAD_GIB + START_MARGIN_GIB) * 1024)) * 1024 * 1024
        if need <= room:
            return ''
        return (f'{self._called(guest)} would not fit in the memory of {self._host.name}: it needs '
                f'{format_bytes(need)} and only {format_bytes(room)} is available.')

    def _grant(self, job: _Job, own: GuestState | None, tick: _Tick) -> _Progress:
        """From here on the time of the claim counts."""
        claim = job.claim
        with self._store.tx() as tx:
            row = _row(tx, claim.id)
            if _state(tx, row) != 'preparing':
                return _Progress.ACTED
            tx.execute("UPDATE claims SET state = 'granted', note = '', expires = ? WHERE id = ?",
                       tx.now + row['ttl'], claim.id)
            holds.withdraw(tx, job.work.demand)
            when = began(tick.look, own) if own is not None and job.work.started else None
            _save_work(tx, claim.id, replace(job.work, demand='', began=when))
            tx.event('claim-granted', f'{claim.owner} has {_and(claim.gpus)}: {claim.reason}',
                     {'expires': tx.now + row['ttl']})
        return _Progress.ACTED

    def _save_intent(self, job: _Job, work: _Work) -> bool:
        """Save what is about to happen. False if the claim has ended meanwhile: then it must not."""
        with self._store.tx() as tx:
            if _state(tx, _row(tx, job.claim.id)) != 'preparing':
                return False
            _save_work(tx, job.claim.id, work)
        return True

    def _wait(self, job: _Job, note: str) -> _Progress:
        if note != job.note:
            with self._store.tx() as tx:
                tx.execute(f'UPDATE claims SET note = ? WHERE id = ? AND {_LIVE}', note, job.claim.id, tx.now)
        return _Progress.SOON

    def _fail(self, job: _Job, note: str) -> _Progress:
        with self._store.tx() as tx:
            row = _row(tx, job.claim.id)
            if _state(tx, row) == 'preparing':
                _end(tx, row, 'failed', note)
                _settle(tx)
        return _Progress.ACTED

    # -- after a claim has ended --

    def _tidy_up(self, job: _Job, tick: _Tick) -> _Progress:
        if job.work.started:
            return self._say_goodbye(job, tick)
        for vmid in job.work.stopped:
            if (progress := self._bring_back(job, vmid, tick)) is not _Progress.IDLE:
                return progress
        return _Progress.IDLE

    def _say_goodbye(self, job: _Job, tick: _Tick) -> _Progress:
        """Shut the claim's guest down if this claim started it and nobody uses it any more. Only an
        on-demand guest: the others do not keep the host on, and are meant to run."""
        vmid = job.claim.guest
        guest = None if vmid is None else tick.guests.get(vmid)
        config = None if vmid is None else self._host.guest(vmid)
        if guest is None or config is None or config.role is not Role.ON_DEMAND or guest.vmid in tick.owed:
            return self._goodbye_said(job)
        if guest.status == 'stopped':
            if job.work.began is None and not self._is_so(job, 'stopped', LATE_START_S, tick):
                return _Progress.SOON           # the request to start it may still be on its way
            return self._goodbye_said(job)
        if guest.status != 'running':
            return _Progress.IDLE
        if job.work.began is not None and not is_same_start(job.work.began, began(tick.look, guest)):
            return self._goodbye_said(job)      # somebody has started it anew
        if self._is_stopping(job, guest, tick):
            if not self._took_too_long(job, guest, tick):
                return _Progress.SOON
            return self._goodbye_failed(job, guest, f'{self._called(guest)} was asked to, but did not shut '
                                        'down.', tick)
        if tick.look.mode is not Mode.ARMED or self._is_paused(job, f'stop:{vmid}', tick) \
                or self._why_busy(guest, GOODBYE_QUIET_S, tick) or self._is_wanted_now(guest):
            return _Progress.IDLE       # nothing is ever shut down before hostnap is armed
        if problem := self._shut_down(job, guest, tick):
            return self._goodbye_failed(job, guest, problem, tick)
        return _Progress.ACTED

    def _is_wanted_now(self, guest: GuestState) -> bool:
        """Is there a claim for this guest whose turn it is? Read again, so that one is seen as well that
        came since this tick began. One that waits for a claim on another card of the guest has to
        let it go: that claim waits for the guest to stop, and both would wait for ever."""
        with self._store.read() as tx:
            found = _in_turn(tx)
        try:
            cards = self._held(guest).cards
        except HostnapError:
            return True
        return any(claim.guest == guest.vmid and (claim.state == 'granted' or (
                       claim.state == 'preparing'
                       and not any(other.guest != guest.vmid and cards & set(other.gpus)
                                   for other in found[:place])))
                   for place, claim in enumerate(found))

    def _goodbye_failed(self, job: _Job, guest: GuestState, problem: str, tick: _Tick) -> _Progress:
        given_up = self._failed(job, f'stop:{guest.vmid}', guest.vmid, 'guest-stop-failed',
                                f'{problem} It was started for a claim that has ended.', tick)
        return self._goodbye_said(job, given_up=True) if given_up else _Progress.ACTED

    def _goodbye_said(self, job: _Job, *, given_up: bool = False) -> _Progress:
        """Nothing is left to do about the guest. Somebody who was told of trouble hears that it is over."""
        vmid = job.claim.guest
        with self._store.tx() as tx:
            self._undone(tx, job, replace(job.work, started=False, began=None))
            if vmid is not None and vmid in job.work.reported and not given_up:
                tx.event('fault-cleared', f'This is over: {self._called(vmid)} did not shut down after its '
                         'claim.', {'key': stop_key(vmid)})
        return _Progress.ACTED

    def _bring_back(self, job: _Job, vmid: int, tick: _Tick) -> _Progress:
        """Start a guest again that gave up its card."""
        guest, what = tick.guests.get(vmid), f'start:{vmid}'
        if guest is None:
            return self._brought_back(job, vmid)
        if guest.status == 'running':
            if (job.claim.id, what) in self._asked or vmid in job.work.reported:
                return self._brought_back(job, vmid, runs_again=True)
            if self._is_so(job, f'running:{vmid}', LATE_STOP_S, tick):
                return self._brought_back(job, vmid)
            return _Progress.IDLE           # it was asked to stop, and may still do so
        if guest.status != 'stopped' or guest.lock or self._is_paused(job, what, tick):
            return _Progress.IDLE
        try:
            if self._has_lost_its_card(guest, tick):
                return _Progress.IDLE       # it gets it back afterwards
        except HostnapError:
            return _Progress.IDLE           # what cannot be read is not free
        progress, problem = self._start(job, guest, tick)
        if problem and self._failed(job, what, vmid, 'guest-start-failed', f'{problem} It gave up its card '
                                    'for a claim that has ended, and should run again.', tick):
            return self._brought_back(job, vmid)
        return progress

    def _has_lost_its_card(self, guest: GuestState, tick: _Tick) -> bool:
        """Does any card of this guest, not only the one it gave up, belong to a claim by now, or to the
        guest of one? Or is it still with a guest that hostnap is about to shut down?"""
        cards = self._held(guest).cards
        if any(claim.guest == guest.vmid or cards & set(claim.gpus) for claim in tick.live):
            return True
        lent = {claim.guest for claim in tick.live if claim.guest is not None}
        if any(cards & self._held(tick.guests[vmid]).certain for vmid in lent if vmid in tick.guests):
            return True
        others = (tick.guests[vmid] for vmid in tick.lingering - {guest.vmid} if vmid in tick.guests)
        return any(other.status != 'stopped' and cards & self._held(other).cards for other in others)

    def _brought_back(self, job: _Job, vmid: int, *, runs_again: bool = False) -> _Progress:
        with self._store.tx() as tx:
            left = tuple(other for other in job.work.stopped if other != vmid)
            self._undone(tx, job, replace(job.work, stopped=left))
            if runs_again:
                tx.event('guest-started', f'{self._called(vmid)} runs again after it gave up its card for '
                         'a claim.', {'guest': vmid})
        return _Progress.ACTED

    def _undone(self, tx: Tx, job: _Job, work: _Work) -> None:
        if work.undone:
            tx.delete(_WORK + job.claim.id)
            if self._hooks is not None:      # the claim has ended; its hook records go with it
                self._hooks.forget(tx, None, f'claim:{job.claim.id}')
        else:
            _save_work(tx, job.claim.id, work)

    def _failed(self, job: _Job, what: str, vmid: int, cause: str, problem: str, tick: _Tick) -> bool:
        """Something went wrong while tidying up. The cause may be brief, so it is tried again later.
        Somebody is told at once, and again when hostnap gives up: only then this returns True."""
        key = job.claim.id, what
        self._asked.pop(key, None)
        failures = self._pauses[key].failures + 1 if key in self._pauses else 1
        given_up = failures > len(RETRY_S)
        if not given_up:
            self._pauses[key] = _Pause(tick.look.mono + RETRY_S[failures - 1], failures)
        if given_up or vmid not in job.work.reported:
            what_next = 'hostnap leaves it to you now.' if given_up else 'hostnap tries again later.'
            with self._store.tx() as tx:
                _save_work(tx, job.claim.id, replace(job.work, reported=(*job.work.reported, vmid)))
                detail: dict[str, Any] = {'guest': vmid, 'final': given_up}
                if cause == 'guest-stop-failed':    # or it would hide that the same guest does not start
                    detail['key'] = stop_key(vmid)
                tx.event(cause, f'{problem} {what_next}', detail)
        return given_up

    # -- one guest --

    def _start(self, job: _Job, guest: GuestState, tick: _Tick) -> tuple[_Progress, str]:
        """Bring a stopped guest up, over several ticks. The text says why that is not possible."""
        key = (job.claim.id, f'start:{guest.vmid}')
        if tick.booting or tick.task_runs(_START_TASKS, guest.vmid) or self._is_paused(job, key[1], tick):
            return _Progress.SOON, ''
        last = self._asked.get(key)
        try:
            if last is not None and last.task is not None and (why := self._why_failed(last.task, guest)):
                return _Progress.ACTED, f'{self._called(guest)} could not be started: {why}.'
        except HostnapError:
            return _Progress.SOON, ''
        if last is not None and tick.look.mono - last.at < REPEAT_S:
            return _Progress.SOON, ''
        times = last.times + 1 if last else 1
        if times > START_TRIES:
            return _Progress.ACTED, f'{self._called(guest)} was started {START_TRIES} times and does not run.'
        if self._hooks is not None:
            verdict = self._hooks.step(HookMoment.BEFORE_START, guest.vmid, f'claim:{job.claim.id}', times)
            if isinstance(verdict, HookFailed):
                return _Progress.ACTED, verdict.reason      # as a request that Proxmox refused
            if not isinstance(verdict, HookPassed) or verdict.ran:
                return _Progress.SOON, ''                   # one program ran: the start is next tick
        if self._answer is not None and not self._answer.before_start(guest.vmid):
            # The claimed address is still on the interface: the start waits for the next tick.
            return _Progress.SOON, ''
        upid = None
        try:
            upid = self._pve.start_guest(guest.vmid, guest.type)
        except Rejected as error:
            if self._answer is not None:
                # A start Proxmox refused certainly failed: the hold may lift for newer evidence.
                self._answer.finish_start(guest.vmid, True)
            return _Progress.ACTED, str(error)
        except Unavailable as error:
            if not error.sent:
                self._put_off(key, tick)
                return _Progress.ACTED, ''
        self._asked[key] = _Asked(tick.look.mono, upid, times)
        return _Progress.ACTED, ''

    def _why_failed(self, upid: str, guest: GuestState) -> str:
        """Empty if the start has not failed. It also fails when somebody else was faster; then the
        guest runs all the same."""
        task = self._pve.task(upid)
        if task is None or task.running or task.ok or self._pve.guest(guest.vmid, guest.type).running:
            return ''
        return 'the task was cut off' if task.lost else task.result

    def _shut_down(self, job: _Job, guest: GuestState, tick: _Tick) -> str:
        """Ask once. The text says why that is not possible."""
        key = (job.claim.id, f'stop:{guest.vmid}')
        if self._hooks is not None:
            verdict = self._hooks.step(HookMoment.BEFORE_STOP, guest.vmid, f'claim:{job.claim.id}')
            if isinstance(verdict, HookFailed):
                return verdict.reason        # as a request that Proxmox refused
            if not isinstance(verdict, HookPassed) or verdict.ran:
                return ''                    # one program ran: the request is next tick
        try:
            self._pve.shutdown_guest(guest.vmid, guest.type, self._stop_timeout(guest))
        except Rejected as error:
            return str(error)
        except Unavailable as error:
            if not error.sent:
                self._put_off(key, tick)
                return ''
        self._asked[key] = _Asked(tick.look.mono, None)
        return ''

    def _put_off(self, key: tuple[str, str], tick: _Tick) -> None:
        """The request did not leave this machine. The pause gives the other claims their turn."""
        failures = self._pauses[key].failures if key in self._pauses else 0
        self._pauses[key] = _Pause(tick.look.mono + UNSENT_S, failures)

    def _is_paused(self, job: _Job, what: str, tick: _Tick) -> bool:
        pause = self._pauses.get((job.claim.id, what))
        return pause is not None and tick.look.mono < pause.until

    def _is_stopping(self, job: _Job, guest: GuestState, tick: _Tick) -> bool:
        """Also true for a request from before a restart, which only Proxmox remembers."""
        key = (job.claim.id, f'stop:{guest.vmid}')
        if key not in self._asked and tick.task_runs(_STOP_TASKS, guest.vmid):
            self._asked[key] = _Asked(tick.look.mono, None)
        return key in self._asked

    def _took_too_long(self, job: _Job, guest: GuestState, tick: _Tick) -> bool:
        asked = self._asked[job.claim.id, f'stop:{guest.vmid}']
        return tick.look.mono - asked.at > self._stop_timeout(guest) + STOP_MARGIN_S

    def _is_going_down(self, guest: GuestState, tick: _Tick) -> bool:
        """It still runs, but was asked to stop, no matter by whom or for which claim."""
        limit_s = self._stop_timeout(guest) + STOP_MARGIN_S
        return tick.task_runs(_STOP_TASKS, guest.vmid) or any(
            what == f'stop:{guest.vmid}' and tick.look.mono - asked.at <= limit_s
            for (_, what), asked in self._asked.items())

    def _stop_timeout(self, guest: GuestState) -> float:
        config = self._host.guest(guest.vmid)
        return config.stop_timeout_s if config else self._host.sleep.guest_stop_timeout_s

    def _why_busy(self, guest: GuestState, quiet_s: float, tick: _Tick) -> str:
        """Why a guest that may be shut down must not be yet. Empty if nothing speaks against it."""
        who = f'{self._called(guest)} uses the card'
        if guest.lock:
            return f'{who} and is locked by Proxmox ({guest.lock}).'
        if tick.in_backup is None or guest.vmid in tick.in_backup:
            return f'{who}, and a backup job may be at work in it.'
        if any(task['id'] == str(guest.vmid) for task in tick.look.view.tasks or ()):
            return f'{who}, and a console or a Proxmox task is open for it.'
        if KEEP_AWAKE_TAG in (tag.lower() for tag in guest.tags):
            return f'{who} and has the tag "{KEEP_AWAKE_TAG}" in Proxmox.'
        if self._visited(guest.vmid):
            return f'{who}, and a connection to it is open through a wake front.'
        config = self._host.guest(guest.vmid)
        if config is not None and config.role is Role.IGNORE:
            return ''
        traffic = self._traffic.get(guest.vmid)
        if traffic is not None and traffic.busy:
            return f'{who}, and its network traffic says that it may be in use.'
        if traffic is not None and traffic.total is None:
            return f'{who}, and Proxmox does not say how much network traffic it has, so it may be in use.'
        if traffic is None or traffic.quiet_since is None or tick.look.mono - traffic.quiet_since < quiet_s:
            return f'{who}. hostnap measures its network traffic first, to see whether it is in use.'
        return ''

    def _called(self, guest: GuestState | int) -> str:
        vmid = guest if isinstance(guest, int) else guest.vmid
        config = self._host.guest(vmid)
        name = (config.name if config else '') or ('' if isinstance(guest, int) else guest.name)
        return f'Guest {vmid} ({name})' if name else f'Guest {vmid}'

    # -- memory of this process --

    def _watch_traffic(self, look: Look) -> None:
        seen = {}
        for guest in look.view.guests or ():
            if guest.running:
                total = None if guest.netin is None or guest.netout is None else guest.netin + guest.netout
                seen[guest.vmid] = self._measured(guest.vmid, total, look.mono)
        if look.view.guests is not None:
            self._traffic = seen

    def _measured(self, vmid: int, total: int | None, mono: float) -> _Traffic:
        """It is quiet for as long as the traffic has been below the guest's limit, without a gap in the
        samples."""
        last = self._traffic.get(vmid)
        if last is None or last.total is None or total is None:
            return _Traffic(mono, total, None)
        passed_s = mono - last.at
        config = self._host.guest(vmid)
        limit = config.traffic_limit if config else self._host.sleep.traffic_limit
        busy = total - last.total > limit * passed_s
        if busy or passed_s > self._host.sleep.sample_max_age_s or total < last.total:
            return _Traffic(mono, total, None, busy)
        return _Traffic(mono, total, last.at if last.quiet_since is None else last.quiet_since)

    def _is_so(self, job: _Job, what: str, seconds: float, tick: _Tick) -> bool:
        """Has this been seen for so long? The clock starts with the first call."""
        return tick.look.mono - self._since.setdefault((job.claim.id, what), tick.look.mono) >= seconds

    def _forget_what_is_over(self, claims: Collection[str], tick: _Tick) -> None:
        """A guest that has stopped has done what it was asked; if it runs again, that is news."""
        done = {f'stop:{guest.vmid}' for guest in tick.guests.values() if guest.status == 'stopped'}
        self._asked = {key: value for key, value in self._asked.items()
                       if key[0] in claims and key[1] not in done}
        self._pauses = {key: value for key, value in self._pauses.items() if key[0] in claims}
        self._since = {key: value for key, value in self._since.items() if key[0] in claims}

    def _in_backup(self, tx: Tx) -> frozenset[int] | None:
        return guests_in_backup(tx, self._guests_of_jobs)


def _jobs(tx: Tx) -> tuple[list[_Job], list[_Job]]:
    """Claims in preparation, and ended ones that something is left of."""
    preparing = [_Job(status.claim, _row(tx, status.claim.id)['note'], _load_work(tx, status.claim.id))
                 for status in live(tx) if status.claim.state == 'preparing']
    ended = [_Job(_status(tx, row).claim, '', _load_work(tx, row['id'])) for row in tx.query(
        f"""SELECT claims.rowid AS number, claims.* FROM claims JOIN meta ON meta.key = '{_WORK}' || claims.id
            WHERE state IN {FINAL_CLAIMS} ORDER BY claims.rowid""")]
    return preparing, ended


def guests_in_backup(tx: Tx, guests_of_jobs: dict[str, frozenset[int]]) -> frozenset[int] | None:
    """Guests in which a backup attempt runs or may run. One of a job that is no longer configured
    could be anywhere."""
    found: set[int] = set()
    for row in tx.query('SELECT job FROM attempts WHERE intent_at IS NOT NULL AND ended_at IS NULL'):
        guests = guests_of_jobs.get(row['job'])
        if guests is None:
            return None
        found |= guests
    return frozenset(found)


def guests_of_jobs(backup: BackupConfig) -> dict[str, frozenset[int]]:
    found: dict[str, frozenset[int]] = {}
    for window in backup.windows:
        for job in window.jobs:
            if isinstance(job, VzdumpJob):
                guests = frozenset(job.guests)
            else:
                target = backup.target(job.target)
                guests = frozenset({target.guest} if target and target.guest is not None else ())
            found[job.name] = found.get(job.name, frozenset()) | guests
    return found


def stop_key(vmid: int) -> str:
    """Names the trouble with a guest that does not shut down, for the alerts."""
    return f'guest-stop:{vmid}'


def _unreadable(look: Look) -> str:
    """Why nothing can be decided from this look."""
    if look.view.guests is None or look.view.tasks is None:
        return 'The host does not say which guests and tasks are running.'
    if look.view.quorate is False:
        return 'The host is not part of its cluster, so no guest can be started.'
    return ''


def began(look: Look, guest: GuestState) -> tuple[float, float]:
    """How long the host had been up when this guest began to run. Unlike a time, this stays the same
    when a clock is corrected. Reading all guests may take long, and nobody knows when in that time this
    one gave its uptime, so the answer is the earliest and the latest that is possible."""
    when = (look.view.booted_at or look.view.at) + (guest.uptime_s or 0)
    return look.view.at - when, look.now - when


def is_same_start(one: tuple[float, float], other: tuple[float, float]) -> bool:
    return one[0] - SAME_START_S <= other[1] and other[0] - SAME_START_S <= one[1]


def _not_startable(guest: GuestState) -> str:
    why = f'is locked by Proxmox ({guest.lock})' if guest.lock else f'is in the state "{guest.status}"'
    return f'{why} and cannot be started yet.'


def _why_not_free(held: _Held, needed: Collection[str]) -> str:
    if certain := sorted(held.certain & set(needed)):
        return f'is running and uses {_and(certain)}.'
    return (f'is running with a device that may be {_and(sorted(held.possible & set(needed)))}. '
            'Name this guest in the "guests" of the [[host.gpu]] that it really uses. If it uses none, give '
            'the claimed card by its PCI address.')


def _cards_of(device: str, cards: Collection[GpuConfig]) -> _Held:
    """Which configured cards one device of a guest is: the value of a ``hostpciN`` of a VM or of a
    ``devN`` of a container. Proxmox does not tell what a mapping or a device file stands for."""
    options = [option.strip() for option in device.split(',')]
    if '/dev/' in device:
        path = options[0].removeprefix('path=')
        if not _GPU_FILE.match(path):
            return _Held()
        if '/by-path/pci-' in path:
            return _by_address(path.partition('/by-path/pci-')[2], cards)
        return _Held(possible=frozenset(card.name for card in cards))
    certain: set[str] = set()
    possible: set[str] = set()
    for option in options:
        key, _, value = option.rpartition('=')
        if not value:
            continue        # damaged: it names no device
        if key == 'mapping':
            named = {card.name for card in cards if card.mapping == value}
            certain |= named
            possible |= set() if named else {card.name for card in cards if card.mapping is None}
        elif key in ('', 'host'):
            for address in filter(None, value.split(';')):
                held = _by_address(address, cards)
                certain |= held.certain
                possible |= held.possible
    return _Held(frozenset(certain), frozenset(possible))


def _by_address(address: str, cards: Collection[GpuConfig]) -> _Held:
    """All functions of a device are one card, for example picture and sound."""
    slot = _slot(address)
    named = frozenset(card.name for card in cards if card.pci is not None and _slot(card.pci) == slot)
    return _Held(named) if named else _Held(
        possible=frozenset(card.name for card in cards if card.pci is None))


def _slot(address: str) -> str:
    found = _ADDRESS.match(address.lower())
    return f'{found[1] or "0000"}:{found[2]}' if found else address
