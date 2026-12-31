"""The state machine: when the host sleeps, how it goes down, and how it comes back.

One thread calls ``Engine.tick()``. A tick looks, asks every part for reasons to stay on, and
moves the host at most one step along; whatever has to be waited for is a phase with a deadline in
the journal. The phases and their edges are the table in DESIGN section 4, one method each.

Three habits keep it safe against a power cut between any two instructions:

* The intent is saved before the effect, and only an observation moves the phase on. After a
  restart the next tick finds the journal and simply continues.
* What must not be overlooked is looked at again in the transaction that commits a step: whoever
  asks for the host in the meantime is either seen there or told that it is too late.
* No news is no news. Only a proven Off, a later boot, a guest's own word or a deadline ends a wait.

Everything else, an API call or a packet, writes a row and calls ``nudge()``.
"""
from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import tzinfo
from enum import Enum, auto
from typing import Any, Literal, TypeVar, cast

from . import holds
from .config import Config, GuestConfig, WakeSchedule
from .hooks import HookFailed, HookPassed, HookRunner, event_key
from .model import (
    Blocker,
    Demand,
    GuestState,
    HookMoment,
    HostnapError,
    HostView,
    Kind,
    Lease,
    Mode,
    Phase,
    Power,
    Refused,
    Role,
    Unavailable,
)
from .parts import GuestAnswer, Look, Part
from .ports import Clock, Reading
from .power import ApiAnswer, PowerPanel, PowerView
from .power.panel import LOGIN_FAILURES, LOGIN_PAUSE_S, NETWORK, SAME_BOOT_S
from .probes import WAKE_UNPROVEN
from .pve import PveClient, PveView
from .remote import RemoteHost
from .schedule import Occurrence, split_by_day
from .store import DAY_S, MAX_GAP_S, Operation, Sample, Store, Tx

log = logging.getLogger('hostnap')

STOP_MARGIN_S = 30.0        # Proxmox reports a guest that took too long a little after its limit
STALL_S = 180.0             # how long a drain waits for answers before it is given up
ASK_AGAIN_S = 60.0          # a request without a visible effect is repeated after this
LATE_STOP_S = 900.0         # a guest that was asked to stop may still do so this much later
START_LIMIT_S = 300.0       # for all guests to run again
START_ROUNDS = 3            # tries to bring a guest back before it is left to the owner
LOCKED_ROUNDS = 36          # the same while Proxmox holds the guest locked, for a backup for example
SLOW_OFF_S = 3600.0         # the wait for a host that hangs in its shutdown is renewed this often
ON_CONFIRM_S = 10.0         # a sleeping host counts as switched on after two looks this far apart
DRILL_OFF_S = 60.0          # a drill leaves the host off this long, to see that it stays off
REQUEST_S = 900.0           # "sleep now" waits this long for the host to be free
DRILL_WAIT_S = 1200.0       # so does a drill; whoever wakes the host for it holds it for the first 15 minutes
NOT_JOINED_S = 600.0
CLOCK_WAIT_S = 3600.0               # set times may wait this long for the clock before the owner is told
EARLY_S = 900.0             # use this soon after a sleep began: the host was not really idle
WAKE_RETRY_S = (60.0, 300.0, 900.0, 1800.0)    # pauses between attempts, the last one repeating
TELL_AFTER = 3              # so many sleeps undone in a row are a pattern, and no longer chance
BRIEF_S = 180.0             # a failure that two looks in a row find at most, and never longer than this

DRAIN_FAILURES, SLEEP_REQUEST, DRILL = 'drain_failures', 'sleep_request', 'drill'
COUNTDOWN, VIRTUAL, WATCH, MARKS = 'countdown', 'virtual_sleep', 'watch', 'schedule_marks'
HOOK_ATTEMPT = 'hook-attempt'    # the attempt of the before-drain moment, kept in the meta table
LIMITS = frozenset({'wake-soon', 'sleep-limit', 'drain-backoff'})
LEASE_KEYS = ('lease:', 'claim:')
UNSEEN = 'host-unseen'
RESTORED_ROLES = (Role.SERVICE, Role.IGNORE)
VIRTUAL_STATE = 'virtual-sleep'


# --- what others see ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Reason:
    """A blocker with its history. ``counts`` is False for a fault that has been tolerated."""
    kind: Kind
    key: str
    text: str
    since: float
    counts: bool
    until: float | None       # when it stops keeping the host awake by itself, if that is known
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def settling(self) -> bool:
        """Not yet a finding: a measurement that has only begun."""
        return bool(self.detail.get('settling'))


@dataclass(frozen=True)
class GuestLine:
    vmid: int
    name: str
    role: Role | None         # None: not in the configuration
    status: str


@dataclass(frozen=True)
class NextWake:
    at: float
    source: str               # 'schedule:<name>' or 'backup:<name>'


@dataclass(frozen=True)
class SleepRequest:
    """"hostnap sleep". ``state``: 'waiting', 'running', 'done', 'refused', 'expired', 'cancelled'."""
    state: str
    at: float
    who: str
    note: str = ''


@dataclass(frozen=True)
class Drill:
    """The last drill. ``state``: 'waiting', 'running', 'passed' or 'failed'. It counts only for the
    power configuration with this ``fingerprint``. One that ends before it was to switch the host off
    has shown nothing, so ``earlier`` keeps the configuration of the drill that passed before it."""
    state: str
    at: float
    who: str
    fingerprint: str
    rounds: int = 1
    round: int = 1
    note: str = ''
    demand: str = ''          # what wakes the host again
    off_s: float | None = None      # measured in the last round: from the first stop to Off
    ready_s: float | None = None    # and from power-on until everything ran again
    earlier: str = ''

    def proves(self, fingerprint: str) -> bool:
        """Whether a drill has shown that the host wakes again with this power configuration."""
        return fingerprint == {'passed': self.fingerprint, 'failed': self.earlier}.get(self.state)


@dataclass(frozen=True)
class Snapshot:
    """The state after the last tick, for the API, the command line and the fronts. Never changed;
    each tick replaces it."""
    at: float                 # when the last tick ended; an old one means that the engine hangs
    host: str
    mode: Mode
    phase: Phase
    step: str                 # what happens now, in words
    cause: str                # why the host is in this phase: 'idle', 'external', 'schedule:evening'
    since: float              # begin of this phase
    deadline: float | None    # of the present wait
    busy: bool                # something is in progress: power sources should be read often
    ready: bool               # the host is on, answers, and can start guests
    power: Power
    power_text: str
    power_reason: str
    power_sources: tuple[Reading, ...] = ()
    power_proven: tuple[str, ...] = ()
    watts: float | None = None
    guests: tuple[GuestLine, ...] = ()
    reasons: tuple[Reason, ...] = ()
    idle_s: float | None = None         # how long the host has been unused; None while it is used
    idle_needed_s: float = 0.0
    sleeps_at: float | None = None      # when it will go to sleep if nothing changes
    next_wake: NextWake | None = None
    demands: tuple[Demand, ...] = ()
    leases: tuple[Lease, ...] = ()
    virtual_sleep: float | None = None  # since when it would have been asleep, in observe mode
    last_failure: str = ''              # of the present or last operation; kept until one succeeds
    last_asleep: float | None = None
    last_awake: float | None = None
    sleeps_today: int = 0
    sleep_request: SleepRequest | None = None
    drill: Drill | None = None
    problem: str = ''                   # hostnap itself: its disk, or a tick that failed
    looked_at: float | None = None      # when a look last succeeded; ``at`` also moves with a failed one

    @property
    def failing(self) -> bool:
        """Whether the last look came to nothing, so that what is said here is older than ``at``."""
        return self.problem != '' and self.looked_at != self.at


@dataclass(frozen=True)
class Report:
    """What became of the time since ``since``. Hours per state, and why the host was awake."""
    since: float
    until: float
    seconds: Mapping[str, float]          # by phase; 'virtual-sleep' for sleeps in observe mode
    awake_for: Mapping[str, float]        # by the strongest reason, without ids; '' is unused
    sleeps: int
    would_sleeps: int
    used_early: int     # how many of either ended within 15 minutes: the idle time may be too short


@dataclass(frozen=True)
class DayHours:
    """One local day of the report: hours off, on and unlogged, and the reasons of the on time.
    ``unlogged_s`` is the time in which hostnapd did not run, or ran and did not know whether the
    host was on; it is never guessed into a state."""
    day: str
    off_s: float
    on_s: float
    unlogged_s: float
    reasons: Mapping[str, float]     # by reason key, without ids; '' is time nobody used the host


@dataclass(frozen=True)
class _Failures:
    """Sleeps in a row that began and came to nothing."""
    at: float                 # when the last one was given up
    count: int
    guests: list[int]         # what it was to stop, sorted
    why: str


@dataclass(frozen=True)
class _Virtual:
    """A sleep of observe mode."""
    at: float


def report(tx: Tx, since: float) -> Report:
    seconds: dict[str, float] = {}
    awake_for: dict[str, float] = {}
    for start, end, sample in _sample_spans(tx, since):
        if sample is None:
            continue
        lasted = end - start
        seconds[sample.state] = seconds.get(sample.state, 0.0) + lasted
        if sample.state == Phase.AWAKE:
            awake_for[sample.reason_key] = awake_for.get(sample.reason_key, 0.0) + lasted

    def count(cause: str) -> int:
        return int(tx.query('SELECT count(*) FROM events WHERE cause = ? AND at >= ?', cause, since)[0][0])
    early = tx.query("""SELECT count(*) FROM events WHERE cause IN ('wake-started', 'would-wake')
                            AND at >= ? AND json_valid(detail) AND json_extract(detail, '$.early')""",
                     since)
    return Report(since, tx.now, seconds, awake_for, count('asleep'), count('would-sleep'), int(early[0][0]))


def day_hours(tx: Tx, since: float, zone: tzinfo | None) -> tuple[DayHours, ...]:
    """What each local day held: off, on and unlogged hours, and why the host was on. Only the time
    inside a run of hostnapd counts as a state, and a sample counts until the next one; the time
    between two runs has no evidence and is unlogged, never guessed. So is the time in which the
    power state was not known. The newest run reaches the present while its last note is younger
    than ``MAX_GAP_S``: the notes are written once a minute, and whoever answers this is the daemon
    itself. ``zone`` None is the zone of this machine. The view only reads: nothing it says changes
    the store."""
    spans = _sample_spans(tx, since)
    found: list[DayHours] = []
    index = 0
    for day, first, last in split_by_day(since, tx.now, zone):
        off = on = unlogged = 0.0
        reasons: dict[str, float] = {}
        while index < len(spans) and spans[index][1] <= first:
            index += 1
        for start, end, sample in spans[index:]:
            if start >= last:
                break
            lasted = min(end, last) - max(start, first)
            if sample is None or sample.state == Phase.UNKNOWN:
                unlogged += lasted
            elif sample.state == Phase.ASLEEP:
                off += lasted
            else:
                on += lasted
                reasons[sample.reason_key] = reasons.get(sample.reason_key, 0.0) + lasted
        found.append(DayHours(day.isoformat(), round(off, 2), round(on, 2), round(unlogged, 2),
                              {key: round(seconds, 2) for key, seconds in reasons.items()}))
    return tuple(found)


def _sample_spans(tx: Tx, since: float) -> list[tuple[float, float, Sample | None]]:
    """Tile the report window with samples inside daemon runs and gaps between runs."""
    now = tx.now
    if now <= since:
        return []
    samples = sorted((one for one in tx.samples(since) if one.at <= now), key=lambda one: one.at)
    logged: list[tuple[float, float]] = []
    for run in tx.runs(since):
        last = now if 0 <= now - run.last <= MAX_GAP_S else run.last
        start, end = max(run.began, since), min(last, now)
        if end > start:
            if logged and start <= logged[-1][1]:
                logged[-1] = (logged[-1][0], max(end, logged[-1][1]))
            else:
                logged.append((start, end))

    points = sorted({since, now, *(start for start, _ in logged), *(end for _, end in logged),
                     *(sample.at for sample in samples)})
    spans: list[tuple[float, float, Sample | None]] = []
    cursor, li, si = since, 0, 0
    for point in points:
        if point <= cursor:
            continue
        while li < len(logged) and logged[li][1] <= cursor:
            li += 1
        while si < len(samples) and samples[si].at <= cursor:
            si += 1
        covered = li < len(logged) and logged[li][0] <= cursor
        spans.append((cursor, point, samples[si - 1] if si and covered else None))
        cursor = point
    return spans


def drilled(store: Store, panel: PowerPanel) -> bool:
    """Whether a drill has passed for the present power configuration (``Probes`` asks this)."""
    with store.read() as tx:
        drill = _drill(tx)
    return drill is not None and drill.proves(panel.fingerprint)


# --- the engine ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Now:
    """What a tick knows when it decides."""
    look: Look
    op: Operation
    power: PowerView
    ready: bool
    reasons: tuple[Reason, ...]
    seq: int            # the last event these reasons take into account
    stale: bool         # somebody recorded something while they were collected

    @property
    def view(self) -> HostView:
        return self.look.view

    @property
    def standing(self) -> list[Reason]:
        return [reason for reason in self.reasons if reason.counts]

    @property
    def off(self) -> bool:
        return self.view.power is Power.OFF


class _End(Enum):
    """What ended a sleep that had begun. Only for somebody who wants the host this may happen any
    number of times; all else is counted, waited out for longer each time, and told to the owner."""
    WANTED = auto()
    JOB = auto()        # work in the background; the idle time goes on
    UNDONE = auto()     # a guest or the host runs again, or sleeping became unsafe: perhaps just once
    FAILED = auto()     # certainly something wrong, so it is told at once


class Engine:
    """Owns the phase of one host. ``tick`` belongs to one thread; all else may be called from any."""

    def __init__(self, config: Config, store: Store, clock: Clock, pve: PveClient, panel: PowerPanel,
                 parts: Sequence[Part], *, ssh: RemoteHost | None = None, hooks: HookRunner) -> None:
        """``ssh`` reads the host's boot identity and shutdown state. ``hooks`` runs the owner's own
        programs at the four fixed moments."""
        self._config = config
        self._host = config.host
        self._sleep = config.host.sleep
        self._wake = config.host.wake
        self._store = store
        self._clock = clock
        self._pve = pve
        self._panel = panel
        self._parts = tuple(parts)
        # The answerer, when there is one: a guest whose address is claimed hands it back before
        # its start is asked for. It is found among the parts, which the wiring builds in order.
        self._answering: GuestAnswer | None = cast(
            GuestAnswer | None,
            next((part for part in self._parts if getattr(part, 'name', '') == 'answer'), None))
        self._ssh = ssh
        self._hooks = hooks
        self._step_s = config.controller.step_every_s
        self._check_s = config.controller.check_every_s
        self._linger = holds.WakeLimits(self._wake.linger_s, self._wake.cooldown_s,
                                        self._wake.automatic_per_day)
        # A backup window wakes the host by itself; here it only counts as a wake that is coming.
        self._wakes = {**{f'schedule:{one.name}': one.schedule for one in self._wake.schedules},
                       **{f'backup:{one.name}': one.schedule for one in config.backup.windows}}
        self._handlers: dict[Phase, Callable[[_Now], float]] = {
            Phase.UNKNOWN: self._unknown, Phase.AWAKE: self._awake, Phase.DRAINING: self._draining,
            Phase.POWERING_OFF: self._powering_off, Phase.ASLEEP: self._asleep,
            Phase.WAKING: self._waking, Phase.RESTORING: self._restoring}
        # In memory on purpose: after a restart a full idle interval has to pass (monotonic times).
        self._quiet_since: float | None = None
        self._looked_at: float | None = None
        self._gave_time = False             # since the last absence, to what was going on
        self._boot: float | None = None
        self._mode: Mode | None = None
        self._first_seen: dict[str, float] = {}
        self._on_since: float | None = None
        self._seen_at = clock.monotonic()
        self._guests_seen: tuple[frozenset[int], frozenset[int]] | None = None     # all, running
        self._own_doing_until = 0.0
        self._no_power_on_before = 0.0
        self._told_unsynchronised = False
        self._nudged = threading.Event()
        # In memory on purpose: after a restart the first _begin_drain is a new attempt of the
        # before-drain hooks, and a verdict of an older attempt is no verdict.
        self._tick_no = 0
        self._drain_tick: int | None = None
        with store.read() as tx:
            op = tx.operation()
            self.snapshot = Snapshot(
                clock.now(), self._host.name, tx.mode(), op.phase, 'hostnap has just started', op.cause,
                op.started, op.deadline, True, False, Power.UNKNOWN, 'The host has not been looked at yet.',
                'not_read', idle_needed_s=self._sleep.idle_s, last_failure=op.last_error)

    # --- for other threads ------------------------------------------------------------------

    def nudge(self) -> None:
        """Something was written that the engine should see now."""
        self._nudged.set()

    def wait(self, seconds: float) -> None:
        """Pause between two ticks, cut short by a nudge."""
        self._nudged.wait(seconds)
        self._nudged.clear()

    def sleep_now(self, who: str) -> SleepRequest:
        """Ask for a sleep without waiting for the idle time. Everything else that keeps the host
        awake still does. Follow the answer in ``Snapshot.sleep_request``."""
        with self._store.tx() as tx:
            if tx.mode() is not Mode.ARMED:
                raise Refused('hostnap only observes, so it does not switch the host off.',
                              'Run "hostnap drill", then "hostnap arm".')
            self._require_awake(tx)
            request = SleepRequest('waiting', tx.now, who)
            _remember(tx, SLEEP_REQUEST, request)
        self.nudge()
        return request

    def start_drill(self, who: str) -> Drill:
        """Ask for a drill: the host goes down, stays off for a minute and is woken, once or, with
        Wake-on-LAN, twice. It works in both modes and changes neither."""
        with self._store.tx() as tx:
            self._may_drill(tx)
            last = _drill(tx)
            earlier = '' if last is None else last.fingerprint if last.state == 'passed' else last.earlier
            # Many cards wake the host only once: the second time shows whether it lasts.
            rounds = 2 if self._panel.driver.name == 'wol' else 1
            drill = Drill('waiting', tx.now, who, self._panel.fingerprint, rounds, earlier=earlier)
            _remember(tx, DRILL, drill)
            tx.event('drill-started', f'{who} started a drill: {self._host.name} goes off and is woken again'
                     f'{", twice" if rounds == 2 else ""}.')
        self.nudge()
        return drill

    def arm(self, who: str) -> None:
        """Allow hostnap to put the host to sleep. A full idle interval follows."""
        with self._store.tx() as tx:
            self._may_arm(tx)
            tx.set_mode(Mode.ARMED)
            tx.event('armed', f'{who} armed hostnap: from now on it puts {self._host.name} to sleep.')
        self.nudge()

    def disarm(self, who: str) -> None:
        """Only observe from now on. Cancels a drain as a demand does, also that of a drill. A drill that
        has asked the host to shut down goes on, because its second half wakes the host again."""
        with self._store.tx() as tx:
            tx.set_mode(Mode.OBSERVE)
            tx.event('disarmed', f'{who} disarmed hostnap: it only observes now.')
            drill = _drill(tx)
            if drill is not None and (drill.state == 'waiting' or tx.operation().phase is Phase.DRAINING):
                self._drill_failed(tx, f'{who} stopped it by disarming hostnap.')
        self.nudge()

    def refusal(self, what: Literal['drill', 'arm']) -> Refused | None:
        """What ``start_drill`` or ``arm`` would raise at this moment, or None if it may be. For callers
        that have more to check, so that the owner hears the engine's reason first."""
        try:
            with self._store.read() as tx:
                (self._may_drill if what == 'drill' else self._may_arm)(tx)
        except Refused as reason:
            return reason
        return None

    def _may_drill(self, tx: Tx) -> None:
        self._require_disk()
        drill = _drill(tx)
        if drill is not None and drill.state in ('waiting', 'running'):
            raise Refused('A drill is under way already.', '"hostnap status" shows how far it is.')
        self._require_awake(tx)

    def _may_arm(self, tx: Tx) -> None:
        self._require_disk()
        drill = _drill(tx)
        if drill is None or not drill.proves(self._panel.fingerprint):
            if drill is not None and (drill.state == 'passed' or drill.earlier):
                raise Refused('The power settings have changed since the last drill that passed.',
                              'Run "hostnap drill" again.')
            raise Refused('hostnap is armed only after a drill has passed: nobody has seen yet that '
                          f'{self._host.name} goes off and comes back.', 'Run "hostnap drill".')
        if tx.get(COUNTDOWN) is None:
            raise Refused(f'{self._host.name} has not been idle long enough even once, so there is no '
                          'sign yet that it would ever sleep.',
                          '"hostnap why" shows what keeps it awake. Leave hostnap observing until its '
                          'report shows a sleep.')

    def _require_disk(self) -> None:
        if not self._store.durable:
            raise Refused('hostnap cannot write to its disk, so it does not switch the host off.',
                          'Free some space or repair the disk first; "hostnap status" shows the problem.')

    def _require_awake(self, tx: Tx) -> None:
        if tx.operation().phase is not Phase.AWAKE:
            raise Refused(f'{self._host.name} is not awake, or something is in progress already.',
                          '"hostnap status" shows what happens at the moment.')

    # --- one tick ---------------------------------------------------------------------------

    def tick(self) -> float:
        """Look, decide, take one step. Returns the seconds until the next tick. Never raises: a
        failure is reported and the next tick tries again."""
        try:
            return self._one_tick()
        except Exception as error:
            self._tick_failed(error)
            return self._step_s

    def _one_tick(self) -> float:
        self._tick_no += 1
        self._hooks.begin_tick()    # one hook program runs in one tick, in the whole of hostnap
        with self._store.read() as tx:
            op, mode, seq = tx.operation(), tx.mode(), tx.last_seq()
            # Whoever wants the host back need not wait for the checks, which can take a minute.
            wanted = op.phase is Phase.DRAINING and bool(holds.blockers(tx))
        view, power = self._observe(op)
        look = Look(view, op.phase, self._clock.now(), self._clock.monotonic(), mode)
        found, complete = ([], False) if wanted else self._ask_parts(look)
        now = self._weigh(look, op, power, found, seq, complete)
        if view.power is not Power.UNKNOWN:
            self._seen_at = look.mono
        self._follow_idleness(now)
        delay_s = self._handlers[op.phase](now)
        self._gave_time = self._gave_time and not self._was_looking(now)
        self._looked_at = look.mono
        self._guests_seen = _guests_seen(view) or self._guests_seen
        self._publish(now)
        if self.snapshot.next_wake is not None:
            delay_s = min(delay_s, max(1.0, self.snapshot.next_wake.at - self._clock.now()))
        return delay_s

    def _observe(self, op: Operation) -> tuple[PveView, PowerView]:
        off_since = _off_asked(op)
        if op.phase is not Phase.AWAKE:
            # Asking a host that is off costs many seconds, just when somebody waits for the wake.
            power = self._panel.read(shutdown_accepted_at=off_since, drill=op.drill)
            if power.power is Power.OFF:
                return PveView(self._clock.now(), Power.OFF, False, watts=power.watts), power
        configs = frozenset(guest.vmid for guest in self._host.guests if guest.expected_onboot is not None)
        view = self._pve.view(configs=configs) if configs and op.phase is Phase.AWAKE else self._pve.view()
        answer = ApiAnswer(view.at, view.booted_at) if view.api else None
        power = self._panel.read(answer, shutdown_accepted_at=off_since, drill=op.drill)
        return replace(view, power=Power.ON if view.api else power.power, watts=power.watts), power

    def _ask_parts(self, look: Look) -> tuple[list[Blocker], bool]:
        """What the parts find, and whether that was a complete round of checks."""
        found, complete = [], look.phase is Phase.AWAKE and look.view.api
        for part in self._parts:
            try:
                found += part.blockers(look)
            except Exception as error:
                mistake = self._mistake(f'part:{part.name}', error)
                if mistake.key not in self._first_seen:
                    log.error('%s', mistake.reason)
                found.append(mistake)
                complete = False
        return found, complete

    def _mistake(self, key: str, error: Exception) -> Blocker:
        """A failure inside hostnap. The text of an unknown error may quote anything, so only its kind
        and place are shown."""
        if isinstance(error, HostnapError):
            return Blocker(Kind.FAULT, key, str(error))
        return Blocker(Kind.FAULT, key, f'hostnap made a mistake in {key} ({type(error).__name__} at '
                       f'{_place(error)}). Please report it.')

    def _tick_failed(self, error: Exception) -> None:
        self._quiet_since = None
        mistake = self._mistake('tick', error)
        self._report_mistake(mistake)
        self.snapshot = replace(self.snapshot, at=self._clock.now(), problem=mistake.reason, idle_s=None,
                                sleeps_at=None)

    def _report_mistake(self, mistake: Blocker) -> None:
        """Once until it is over. It keeps nobody awake by itself: what could not be done does."""
        try:
            with self._store.tx() as tx:
                if tx.fault_seen(mistake.key, mistake.reason).tolerated_at is None:
                    log.error('%s', mistake.reason)
                    tx.fault_tolerated(mistake.key)
                    tx.event('tick-failed', f'hostnap could not finish its work and keeps trying. '
                             f'{mistake.reason}', {'key': mistake.key})
        except HostnapError as trouble:
            log.error('a failure could not be recorded: %s', trouble)

    # --- reasons ----------------------------------------------------------------------------

    def _weigh(self, look: Look, op: Operation, power: PowerView, found: list[Blocker], seq: int,
               complete: bool) -> _Now:
        """Everything of a quiet tick that is written, in one transaction."""
        ready = look.view.api and isinstance(look.view, PveView) and look.view.joined is True
        with self._store.tx() as tx:
            stale = tx.last_seq() != seq
            holds.tidy(tx)
            self._follow_schedules(tx)
            self._expire_requests(tx, op)
            if ready and (op.phase in (Phase.AWAKE, Phase.RESTORING) or op.step == 'guests'):
                holds.met(tx, self._linger)
            # The hook blocker is asked in every phase the host is on, also during the drain: the
            # fault must stay on the ledger until the before-drain hook passes again.
            blockers = {one.key: one for one in reversed(
                [*holds.blockers(tx), *found, *self._own_blockers(tx, look, op),
                 *self._hook_blockers(tx, look)])}
            dark = UNSEEN in blockers
            reasons = tuple(sorted((self._reason(tx, look, one, dark) for one in blockers.values()),
                                   key=lambda one: (not one.counts, list(Kind).index(one.kind), one.since)))
            self._forget_repaired(tx, reasons, complete)
            self._note_recovered(tx, look.view, op)
            now = _Now(look, op, power, ready, reasons, tx.last_seq(), stale)
            self._watch(tx, now)
            state = VIRTUAL_STATE if _recall(tx, VIRTUAL, _Virtual) else str(op.phase)
            tx.sample(state, next((_without_id(one) for one in reasons if one.counts), ''))
            tx.run()      # proof that hostnapd ran, for the day report; written once a minute
            return replace(now, seq=tx.last_seq())

    def _reason(self, tx: Tx, look: Look, blocker: Blocker, dark: bool) -> Reason:
        first = self._first_seen.setdefault(blocker.key, look.mono)
        since, counts, until = look.now - (look.mono - first), True, blocker.until
        if blocker.kind is Kind.FAULT:
            fault = tx.fault_seen(blocker.key, blocker.reason, blocker.detail)
            tolerance_s = blocker.fault_tolerance_s
            if tolerance_s is None:
                tolerance_s = self._sleep.fault_tolerance_s
            since, until = fault.first_seen, fault.first_seen + tolerance_s
            counts = fault.tolerated_at is None and tx.now < until
            if fault.tolerated_at is None and not counts:
                tx.fault_tolerated(blocker.key)
                # What cannot be read may hide a guest or a backup: the host stays on for that reason.
                still = dark and blocker.key.startswith('unread:')
                what_now = (f'. {self._host.name} stays on until hostnap can see what runs on it.' if still
                            else f', so it no longer keeps {self._host.name} awake.')
                tx.event('fault-tolerated', f'{blocker.reason} This has lasted for '
                         f'{_span(tx.now - since)}{what_now}', {'key': blocker.key})
            until = until if counts else None
        return Reason(blocker.kind, blocker.key, blocker.reason, since, counts, until, blocker.detail)

    def _forget_repaired(self, tx: Tx, reasons: Collection[Reason], complete: bool) -> None:
        keys = {reason.key for reason in reasons}
        for key in self._first_seen.keys() - keys:
            del self._first_seen[key]
        if not complete:
            # Most checks need the host. Only what is looked at in every tick can be called repaired.
            # The cluster watch looks while the host sleeps, so its fault is over when it is not found.
            keys |= {fault.key for fault in tx.faults()
                     if not fault.key.startswith(('power-', 'tick', 'cluster-watch', 'history-budget'))}
        for fault in tx.settle_faults(keys):
            tx.event('fault-cleared', f'This is over: {fault.reason}', {'key': fault.key})

    def _own_blockers(self, tx: Tx, look: Look, op: Operation) -> list[Blocker]:
        """What only the engine knows. The limits on how often to sleep delay it and leave the idle
        time alone; they are no use."""
        name, found = self._host.name, []
        budget = self._config.controller.history_budget
        if budget is not None and self._store.durable:
            used = tx.history_bytes()
            if used * 5 >= budget * 4:
                found.append(Blocker(Kind.FAULT, 'history-budget',
                                     f'The database uses {used / budget:.0%} of its history budget.',
                                     fault_tolerance_s=0.0))
        if op.phase not in (Phase.AWAKE, Phase.UNKNOWN) or look.view.power is Power.OFF:
            return found
        unseen = self._unseen(look.view)
        if unseen:
            why = f' {look.view.errors[0]}' if look.view.errors else ''
            found.append(Blocker(Kind.UNSAFE, UNSEEN, f'hostnap cannot see {unseen}, so it could not '
                                 f'shut {name} down properly.{why}'))
        if op.phase is Phase.UNKNOWN:
            return found
        if not self._store.durable:
            found.append(Blocker(Kind.UNSAFE, 'store', self._store.problem))
        wake = self._next_wake(tx.now)
        if wake is not None and wake.at - tx.now < self._sleep.skip_before_wake_s:
            found.append(Blocker(Kind.JOB, 'wake-soon', f'{wake.source} needs {name} in '
                                 f'{_span(wake.at - tx.now)}, so sleeping is not worth it.', until=wake.at))
        found += self._sleep_limit(tx)
        return found + self._drain_backoff(tx, look, op)

    def _hook_blockers(self, tx: Tx, look: Look) -> list[Blocker]:
        """A before-drain hook whose last verdict is a failure is a fault with a stable key. Like any
        other fault it keeps the drain from beginning until it has been seen for the tolerance, and
        is then reported and passed over. It is looked for in every phase the host is on, not only
        in AWAKE, and whatever the attempt, so the fault stays on the ledger until the hook passes
        again and is not called repaired during the drain. The other moments act on their failure
        themselves."""
        if look.view.power is Power.OFF:
            return []
        return [Blocker(Kind.FAULT, event_key(failed.name, failed.guest),
                        f'Your hook "{failed.name}" failed before the drain began. The host stays '
                        'awake until it runs well again.')
                for failed in self._hooks.failures(tx, HookMoment.BEFORE_DRAIN, None, '')]

    def _hook_gate(self, now: _Now, moment: HookMoment, guest: int | None = None) -> float | None:
        """One of the owner's programs at a fixed moment, and what its failure does there. ``None``
        only when no program ran in this call and the step may go on; otherwise the delay until the
        next tick, which looks again with fresh eyes before it acts, or acts on the failure.

        A failure of ``before-drain`` keeps the drain from beginning, as a fault does, until it has
        been tolerated; one of ``before-stop`` cancels the drain, because stopping the guest is the
        drain's one irreversible act; one of ``before-start`` refuses the start of that guest and
        lets the others go; one of ``after-wake`` changes nothing, because the wake is decided by
        the host alone."""
        op = '' if moment is HookMoment.BEFORE_DRAIN else now.op.id
        attempt = (self._drain_attempt() if moment is HookMoment.BEFORE_DRAIN
                   else now.op.attempts if moment is HookMoment.BEFORE_START else 0)
        verdict = self._hooks.step(moment, guest, op, attempt)
        if not isinstance(verdict, HookFailed):
            if isinstance(verdict, HookPassed):
                return self._step_s if verdict.ran else None
            return self._step_s       # HookAgain: one hook ran, the rest come in the next tick
        if moment is HookMoment.BEFORE_DRAIN:
            tolerated = self._hook_tolerated(verdict.hook.name, guest)
            return None if tolerated and not verdict.ran else self._step_s
        if moment is HookMoment.BEFORE_STOP:
            return self._cancel(now, verdict.reason, _End.FAILED, guest=guest)
        if moment is HookMoment.BEFORE_START:
            return self._start_hook_refused(now, guest, verdict.reason)
        return self._step_s if verdict.ran else None

    def _hook_tolerated(self, name: str, guest: int | None = None) -> bool:
        """Whether the fault of this hook has been seen for the tolerance, and no longer aborts the
        drain, like any other fault."""
        with self._store.read() as tx:
            fault = next((one for one in tx.faults() if one.key == event_key(name, guest)), None)
        return fault is not None and fault.tolerated_at is not None

    def _drain_attempt(self) -> int:
        """The attempt of the before-drain moment, and one more when hostnap is about to go to
        sleep and the previous tick was not about to. The number lives in the ``meta`` table; the
        memory of the last tick is empty after a restart, so then the first ``_begin_drain`` is a
        new attempt and the hook runs again."""
        last, self._drain_tick = self._drain_tick, self._tick_no
        if last in (self._tick_no, self._tick_no - 1):
            with self._store.read() as tx:
                return int(tx.get(HOOK_ATTEMPT, 0))
        with self._store.tx() as tx:
            attempt = int(tx.get(HOOK_ATTEMPT, 0)) + 1
            tx.put(HOOK_ATTEMPT, attempt)
        return attempt

    def _start_hook_refused(self, now: _Now, guest: int | None, why: str) -> float:
        """The before-start hook of one guest failed. The intent of the start is saved with the time
        of now, and no request is sent: ``_next_to_start`` passes this guest over for a while, so the
        other guests are started, and the hook runs again in the next round."""
        with self._store.tx() as tx:
            op = now.op if guest is None else _intend(now.op, _starting(guest), tx.now)
            tx.save_operation(replace(op, last_error=why))
        return self._step_s

    def _unseen(self, view: HostView) -> str:
        if not view.api or view.booted_at is None or view.guests is None:
            return f'which guests run on {self._host.name}'
        unknown = [str(guest.vmid) for guest in view.guests if guest.status == 'unknown']
        if unknown:
            return f'whether guest {", ".join(unknown)} runs'
        return f'whether a backup or another task runs on {self._host.name}' if view.tasks is None else ''

    def _sleep_limit(self, tx: Tx) -> list[Blocker]:
        sleeps = _sleeps(tx)
        if len(sleeps) < self._sleep.max_per_day:
            return []
        until = sleeps[-self._sleep.max_per_day] + DAY_S
        text = (f'{self._host.name} has slept {len(sleeps)} times within 24 hours, which is the limit. It '
                'stays on for now.')
        told = tx.latest_events(1, 'sleep-limit')
        if not told or told[0].seq < tx.latest_events(1, 'asleep')[0].seq:
            tx.event('sleep-limit', f'{text} Something may be waking it needlessly, or the idle time is too '
                     'short.')
        return [Blocker(Kind.JOB, 'sleep-limit', text, until=until)]

    def _drain_backoff(self, tx: Tx, look: Look, op: Operation) -> list[Blocker]:
        failures = _recall(tx, DRAIN_FAILURES, _Failures)
        if failures is None or look.view.guests is None:
            return []
        unclear = {guest.vmid for guest in look.view.guests if guest.status not in ('running', 'stopped')}
        if ({*failures.guests} ^ {*_running(look.view), *op.guests}) - unclear:
            tx.delete(DRAIN_FAILURES)       # another set of guests is another chance
            return []
        pauses = self._sleep.drain_retry_s
        left = pauses[min(failures.count, len(pauses)) - 1] - tx.age(failures.at)
        if left <= 0:
            return []
        return [Blocker(Kind.JOB, 'drain-backoff', f'The last sleep came to nothing: {failures.why} hostnap '
                        f'tries again in {_span(left)}.', until=tx.now + left)]

    def _watch(self, tx: Tx, now: _Now) -> None:
        """Conditions that are normal for a while and an alert once they last. Added up is only the time
        between looks: an outage, or a clock that is set, is not a night in which nobody slept."""
        op, view = now.op, now.view
        used = [one for one in now.standing if one.kind is Kind.IN_USE and not one.settling]
        # A host that hangs in its shutdown is reported as such, and one that may be off as unknown.
        up = op.phase not in (Phase.ASLEEP, Phase.POWERING_OFF) and view.power is not Power.OFF \
            and not (op.phase is Phase.UNKNOWN and view.power is Power.UNKNOWN)
        virtual = _recall(tx, VIRTUAL, _Virtual) is not None
        # The guest that a claim is for runs because of the claim.
        lent = {f'guest-on-demand:{one.detail.get("guest")}' for one in used if one.key.startswith('claim:')}
        held = bool(used) and all(one.key.startswith(LEASE_KEYS) or one.key in lent for one in used)
        # Only hostnap's own limits keep it on, or sleeps that fail. The owner has heard of those already.
        limited = {one.key for one in now.standing} <= LIMITS and (
            bool(now.standing) or tx.get(DRAIN_FAILURES) is not None)
        scheduled_backup = any(one.key.startswith('backup-window:') for one in now.standing) and all(
            one.key.startswith(('backup-window:', 'backup:', 'task:vzdump')) for one in now.standing)
        conditions = {
            'awake-long': (up and not used and not virtual and not scheduled_backup,
                           self._sleep.awake_alert_s),
            'hold-long': (held, self._sleep.lease_alert_s),
            'not-joined': (view.api and isinstance(view, PveView) and view.joined is False, NOT_JOINED_S),
            'power-unknown': (view.power is Power.UNKNOWN and not now.power.findings
                              and op.phase in (Phase.ASLEEP, Phase.UNKNOWN), self._sleep.fault_tolerance_s),
            'clock-waits': (bool(self._wakes) and not self._clock.synchronised(), CLOCK_WAIT_S),
        }
        passed_s = 0.0 if self._looked_at is None else now.look.mono - self._looked_at
        if passed_s > self._sleep.sample_max_age_s:
            passed_s = 0.0
        watch = _watched(tx.get(WATCH))
        kept = {}
        for cause, (holds_true, limit_s) in conditions.items():
            lasted_s, told = watch.get(cause, (0.0, ''))
            if holds_true:
                lasted_s = round(lasted_s + passed_s, 1) if cause in watch else 0.0
                if not told and lasted_s >= limit_s and not (cause == 'awake-long' and limited):
                    told = self._alarm(cause, now, lasted_s)
                    tx.event(cause, told, {'key': cause,
                                           'reasons': [_without_id(one) for one in now.standing]})
                kept[cause] = [lasted_s, told]
            elif told:
                tx.event('fault-cleared', f'This is over: {told}', {'key': cause})
        if kept != watch:
            tx.put(WATCH, kept)

    def _alarm(self, cause: str, now: _Now, lasted_s: float) -> str:
        name = self._host.name
        because = ' '.join(one.text for one in now.standing[:3]) or 'Nothing keeps it on at the moment.'
        return {
            'awake-long': f'{name} has been on for {_span(lasted_s)} without being used. {because}',
            'hold-long': f'{name} has been kept on for {_span(lasted_s)} by nothing but this: {because}',
            'not-joined': f'{name} is on, but for {_span(lasted_s)} it has not been a working member of its '
                          'cluster, so it cannot start guests.',
            'power-unknown': f'For {_span(lasted_s)} hostnap has not known whether {name} is on or off. '
                             f'{now.power.text}',
            'clock-waits': f'The clock of the machine that hostnap runs on has not been synchronised for '
                           f'{_span(lasted_s)}. Scheduled wakes and backup windows wait until it is. '
                           '"timedatectl" on that machine shows why.',
        }[cause]

    def _note_recovered(self, tx: Tx, view: HostView, op: Operation) -> None:
        """A guest that somebody reported as not starting: that is over once it runs, whoever started it,
        or once hostnap no longer has to do with it. The events are searched only after a change."""
        seen = _guests_seen(view)
        if seen is None or seen == self._guests_seen:
            return
        present, running = seen
        rows = tx.query("""SELECT json_extract(detail, '$.guest') AS guest, cause, max(seq) FROM events
                           WHERE cause IN ('guest-start-failed', 'guest-started', 'fault-cleared')
                               AND json_valid(detail) GROUP BY guest""")
        for vmid in [row['guest'] for row in rows if row['cause'] == 'guest-start-failed']:
            detail = {'key': f'guest:{vmid}', 'guest': vmid}
            if vmid not in present or self._host.guest(vmid) is None:
                tx.event('fault-cleared', f'{self._name_of(vmid)} is no longer a guest of '
                         f'{self._host.name} that hostnap knows.', detail)
            elif vmid in running and _starting(vmid) not in op.intents:     # else it is noted there
                tx.event('guest-started', f'{self._name_of(vmid)} runs again.', detail)

    # --- schedules --------------------------------------------------------------------------

    def _follow_schedules(self, tx: Tx) -> None:
        """Turn each scheduled wake that is due into a demand, once per occurrence."""
        if not self._wakes:
            return
        if not self._clock.synchronised():
            if not self._told_unsynchronised:
                tx.event('clock-unsynchronised', 'The clock of this machine is not synchronised. Scheduled '
                         'wakes and backup windows wait until it is; waking by hand works.')
            self._told_unsynchronised = True
            return
        self._told_unsynchronised = False
        marks = tx.get(MARKS, {})
        kept = {}
        for one in self._wake.schedules:
            mark = marks.get(one.name)
            latest = one.schedule.latest(tx.now)
            due = one.schedule.due(tx.now, one.catch_up_s, () if mark is None else (mark,))
            if due is not None:
                self._demand_for(tx, one, due)
            elif mark is not None and latest.id > mark:
                tx.event('schedule-missed', f'The scheduled wake "{one.name}" was missed: this machine was '
                         f'off or its clock was wrong for more than {_span(one.catch_up_s)}.',
                         {'source': f'schedule:{one.name}', 'date': latest.id})
            kept[one.name] = latest.id
        if kept != marks:
            tx.put(MARKS, kept)

    def _demand_for(self, tx: Tx, one: WakeSchedule, due: Occurrence) -> None:
        source = f'schedule:{one.name}'
        ttl_s = max(holds.DEMAND_S, one.catch_up_s) + self._wake.linger_s
        holds.demand(tx, source, 'scheduled wake', explicit=True, ttl_s=min(ttl_s, holds.MAX_HOLD_S),
                     limits=self._linger)
        stay_s = due.end - tx.now
        if stay_s >= holds.MIN_HOLD_S:
            # A demand ends soon after the host is ready; the lease lasts for as long as the owner said.
            holds.acquire(tx, source, 'the schedule keeps the host on until its end',
                          min(stay_s, holds.MAX_HOLD_S))

    def _next_wake(self, at: float) -> NextWake | None:
        coming = [NextWake(schedule.next_after(at).start, source) for source, schedule in self._wakes.items()]
        return min(coming, key=lambda wake: wake.at, default=None)

    # --- unknown ----------------------------------------------------------------------------

    def _unknown(self, now: _Now) -> float:
        name = self._host.name
        if now.view.api:
            with self._store.tx() as tx:
                self._save_awake(tx, now.op, 'found')
                tx.event('awake', f'hostnap found {name} running.')
            return self._step_s
        if now.off:
            with self._store.tx() as tx:
                tx.save_operation(replace(now.op, phase=Phase.ASLEEP, step='', cause='found', started=tx.now,
                                          deadline=None))
                tx.event('external-off', f'hostnap found {name} switched off.')
            return 0.0
        woken = self._wake_if_asked(now)
        return self._check_s if woken is None else woken

    @property
    def _out_of_sight_s(self) -> float:
        """For how long nothing has shown whether the host is on."""
        return self._clock.monotonic() - self._seen_at

    def _lost_sight(self, now: _Now) -> float:
        """The host neither answers nor shows whether it has power. Without a power sensor that is all
        there is to see after a power cut. The phase must say so: from ``unknown`` a demand still wakes."""
        op, name = now.op, self._host.name
        self._quiet_since = None
        with self._store.tx() as tx:
            tx.save_operation(replace(op, phase=Phase.UNKNOWN, step='', cause='external', started=tx.now,
                                      deadline=None, attempts=0, last_error='', drill=False,
                                      sent=_without_power(op.sent), intents=_without_power(op.intents)))
            self._forget_virtual_sleep(tx, f'{name} no longer answers.')
            tx.event('external-off', f'{name} no longer answers, and nothing shows whether it is on or off.',
                     {'proven': False})
            if op.drill:
                self._drill_failed(tx, f'{name} no longer answers.')
            self._answer_for(tx, op, 'cancelled', f'{name} no longer answers.')
        return 0.0

    # --- awake ------------------------------------------------------------------------------

    def _follow_idleness(self, now: _Now) -> None:
        """The idle clock. It starts again after every use, every boot, a change of the mode and any
        time in which nobody looked. A drain that a job interrupts does not touch it, nor does a read
        that failed once or twice: nobody used the host because of that."""
        look, looked = now.look, self._was_looking(now)
        booted = look.view.booted_at
        same_boot = booted is None or (self._boot is not None and abs(booted - self._boot) <= SAME_BOOT_S)
        same_mode = look.mode is self._mode
        self._boot, self._mode = booted if booted is not None else self._boot, look.mode
        if look.phase is not Phase.AWAKE:
            return
        # After a job has cancelled a drain, measuring begins anew only because hostnap itself has
        # started the guests again.
        own_doing = look.mono < self._own_doing_until
        if any(one.kind is not Kind.JOB and not one.detail.get('preserve_idle')
               and not (one.settling and own_doing) and not self._is_brief(one, look)
               for one in now.standing):
            self._quiet_since = None
        elif self._quiet_since is None or not (looked and same_boot and same_mode):
            self._quiet_since = look.mono

    def _is_brief(self, one: Reason, look: Look) -> bool:
        """A failure that no more than two looks in a row have found. It delays the sleep, because no
        sleep begins in a tick that finds it, and otherwise says nothing yet."""
        lasted_s = look.mono - self._first_seen[one.key]
        return (one.kind is Kind.FAULT or one.key == UNSEEN) and lasted_s < min(2 * self._check_s, BRIEF_S)

    def _idle_s(self) -> float:
        return 0.0 if self._quiet_since is None else self._clock.monotonic() - self._quiet_since

    def _awake(self, now: _Now) -> float:
        if now.off:
            return self._went_off(now)
        if self._out_of_sight_s >= STALL_S:
            return self._lost_sight(now)
        # Only a wake that just ended begins the after-wake moment; the ticks that follow run its next
        # hook. A host that is merely awake runs none of them.
        if self._hooks.begun(HookMoment.AFTER_WAKE, now.op.id):
            delay = self._hook_gate(now, HookMoment.AFTER_WAKE)
            if delay is not None:
                return delay
        if now.op.guests and self._bring_back_later(now):
            return 0.0
        busy = self._run_parts(now.look)
        with self._store.read() as tx:
            drill, request, virtual = _drill(tx), _sleep_request(tx), _recall(tx, VIRTUAL, _Virtual)
        pause_s = self._step_s if busy else self._check_s
        if drill is not None and drill.state == 'waiting':
            return self._try_drill(now, drill)
        if virtual is not None:
            self._end_virtual_sleep(now)
        elif request is not None and request.state == 'waiting':
            return self._try_request(now, request)
        elif not now.standing and self._idle_s() >= self._sleep.idle_s:
            if now.look.mode is Mode.ARMED:
                return self._begin_drain(now, 'idle')
            self._begin_virtual_sleep(now)
        return pause_s

    def _run_parts(self, look: Look) -> bool:
        if not self._store.durable:
            return False    # nothing may be started that could not be recorded
        busy = False
        for part in self._parts:
            try:
                busy = part.step(look) or busy
            except Exception as error:
                self._report_mistake(self._mistake(f'step:{part.name}', error))
        return busy

    def _bring_back_later(self, now: _Now) -> bool:
        """Guests that ran before a drain and are still missing: some could not be started, others
        stopped only after hostnap had given up waiting for that."""
        op, view = now.op, now.view
        if not now.ready or view.guests is None:
            return False
        with self._store.tx() as tx:
            missing, late = self._missing(tx, op, view, LATE_STOP_S)
            due = op.deadline is None or tx.now >= op.deadline
            if missing and due and self._autostart_is_over(tx, view):
                tx.save_operation(replace(op, phase=Phase.RESTORING, step='', started=tx.now,
                                          deadline=tx.now + START_LIMIT_S, attempts=op.attempts + 1))
                return True
            for vmid in set(op.guests) - {*missing, *late}:
                if _starting(vmid) in op.intents:
                    self._note_started(tx, view, vmid)
            if {*missing, *late} != set(op.guests):
                tx.save_operation(replace(op, guests=_only(op.guests, {*missing, *late})))
        return False

    # --- observe mode -----------------------------------------------------------------------

    def _begin_virtual_sleep(self, now: _Now) -> None:
        if not self._store.durable:
            return
        with self._store.tx() as tx:
            tx.put(COUNTDOWN, tx.now)
            _remember(tx, VIRTUAL, _Virtual(tx.now))
            tx.event('would-sleep', f'{self._host.name} would have gone to sleep now. hostnap only observes, '
                     'so nothing was switched off.', {'idle_s': round(self._idle_s())})

    def _end_virtual_sleep(self, now: _Now) -> None:
        """What breaks or works in the background would have been off as well. Only use ends it, or arming
        hostnap. The idle time has begun anew for either of them already."""
        used = [one for one in now.standing if one.kind is Kind.IN_USE and not one.settling]
        if not used and now.look.mode is Mode.OBSERVE:
            return
        with self._store.tx() as tx:
            self._forget_virtual_sleep(tx, used[0].text if used else 'Now hostnap is armed.',
                                       woken=bool(used))

    def _forget_virtual_sleep(self, tx: Tx, why: str, *, woken: bool = False) -> None:
        """``woken``: by use. Then a sleep that was short means that the idle time may be too short."""
        virtual = _recall(tx, VIRTUAL, _Virtual)
        if virtual is not None:
            slept_s = tx.age(virtual.at)
            tx.delete(VIRTUAL)
            would = f'been woken after {_span(slept_s)}' if woken else f'slept for {_span(slept_s)} until now'
            tx.event('would-wake', f'{self._host.name} would have {would}. {why}',
                     {'slept_s': round(slept_s), 'early': woken and slept_s < EARLY_S})

    # --- requests of the operator -----------------------------------------------------------

    def _expire_requests(self, tx: Tx, op: Operation) -> None:
        """No request waits for ever, whatever becomes of the host, and none outlives the operation that
        it began: a damaged database can lose one of the two."""
        request, drill = _sleep_request(tx), _drill(tx)
        if request is not None:
            if request.state == 'waiting' and tx.age(request.at) > REQUEST_S:
                self._answer(tx, request, 'expired', request.note)
            elif request.state == 'running' and op.cause != 'request':
                self._answer(tx, request, 'cancelled', request.note)
        if drill is not None:
            if drill.state == 'waiting' and tx.age(drill.at) > DRILL_WAIT_S:
                self._drill_failed(tx, f'{self._host.name} was not free. {drill.note}'.strip())
            elif drill.state == 'running' and not op.drill:
                self._drill_failed(tx, 'hostnap lost track of it.')

    def _try_request(self, now: _Now, request: SleepRequest) -> float:
        """"Sleep now" skips the idle time and hostnap's own limits, and nothing else. Use and danger
        refuse it, so that it does not come true long after the person has gone."""
        standing = [one for one in now.standing if one.key not in LIMITS]
        against = [one for one in standing if one.kind in (Kind.IN_USE, Kind.UNSAFE) and not one.settling]
        if now.look.mode is not Mode.ARMED:
            verdict = 'refused', 'hostnap was disarmed.'
        elif against:
            verdict = 'refused', against[0].text
        elif not standing:
            return self._begin_drain(now, 'request')
        else:
            verdict = 'waiting', standing[0].text
        with self._store.tx() as tx:
            self._answer(tx, request, *verdict)
        return self._step_s

    def _try_drill(self, now: _Now, drill: Drill) -> float:
        """A drill waits a while for everything that keeps the host on. The one thing it passes over is
        the missing proof, because it is the cure."""
        standing = [one for one in now.standing if one.key not in LIMITS and one.key != WAKE_UNPROVEN]
        with self._store.tx() as tx:
            note = standing[0].text if standing else ''
            if note != drill.note:
                _remember(tx, DRILL, replace(drill, note=note))
        if standing or not now.ready:
            return self._step_s
        truthful = self._panel.testify(Power.ON)
        if not truthful and set(self._panel.names) - {NETWORK}:
            with self._store.tx() as tx:
                self._drill_failed(tx, f'{self._host.name} is on, but nothing that measures its power says '
                                   f'so. Check it with "hostnap power check". {now.power.text}')
            return self._step_s
        return self._begin_drain(now, 'drill')

    def _answer(self, tx: Tx, request: SleepRequest, state: str, note: str) -> None:
        if (state, note) != (request.state, request.note):
            _remember(tx, SLEEP_REQUEST, replace(request, state=state, note=note))

    def _answer_for(self, tx: Tx, op: Operation, state: str, note: str = '') -> None:
        """The operation that a request began has come to an end."""
        request = _sleep_request(tx)
        if op.cause == 'request' and request is not None and request.state == 'running':
            self._answer(tx, request, state, note)

    def _drill_failed(self, tx: Tx, why: str) -> None:
        drill = _drill(tx)
        if drill is not None and drill.state in ('waiting', 'running'):
            _remember(tx, DRILL, replace(drill, state='failed', note=why))
            tx.event('drill-failed', f'The drill failed: {why}')

    def _drill_round_passed(self, tx: Tx, op: Operation) -> None:
        drill = _drill(tx)
        if drill is None or drill.state != 'running':
            return
        ready_s = round(tx.age(op.started), 1)
        if drill.round < drill.rounds:
            _remember(tx, DRILL, replace(drill, state='waiting', round=drill.round + 1, at=tx.now, note='',
                                          demand='', ready_s=ready_s))
            return
        _remember(tx, DRILL, replace(drill, state='passed', note='', demand='', ready_s=ready_s))
        off = 'unknown time' if drill.off_s is None else _span(drill.off_s)
        tx.event('drill-passed', f'The drill passed: {self._host.name} was off after {off} and back with its '
                 f'guests {_span(ready_s)} after it was switched on.')

    # --- draining ---------------------------------------------------------------------------

    def _may_commit(self, tx: Tx, now: _Now, *, drill: bool) -> bool:
        """The last look before a step towards Off, in the transaction that commits it. Any event since
        the reasons were collected, also the loss of the disk, means that they may be out of date."""
        return (not now.stale and tx.last_seq() == now.seq and not holds.blockers(tx)
                and (drill or tx.mode() is Mode.ARMED))

    def _look_again(self, now: _Now) -> float:
        """A commit was not possible, because something has just changed. The next tick sees what it is;
        if that never ends, the drain does."""
        if now.op.deadline is not None and now.look.now < now.op.deadline:
            return self._step_s
        return self._cancel(now, 'Something kept changing while the guests were shut down.', _End.UNDONE)

    def _begin_drain(self, now: _Now, cause: str) -> float:
        delay = self._hook_gate(now, HookMoment.BEFORE_DRAIN)
        if delay is not None:
            return delay
        view, drill = now.view, cause == 'drill'
        boot_id = self._boot_id()
        with self._store.tx() as tx:
            if not self._may_commit(tx, now, drill=drill):
                return self._step_s
            # The before-drain records stay where they are: a failed one keeps the fault on the
            # ledger until the hook passes in a later attempt. The records of the old operation
            # go, for the new drain makes them of no use any more.
            self._hooks.forget(tx, None, now.op.id)
            running = _running(view)
            # What still has to come back after the last sleep comes back after this one.
            owed, _ = self._missing(tx, now.op, view, None)
            tried = {_owed(vmid): tx.now for vmid in owed}
            tx.save_operation(Operation(
                id=f'o-{secrets.token_hex(6)}', phase=Phase.DRAINING, cause=cause, started=tx.now,
                deadline=tx.now + STALL_S, guests=tuple(self._in_stop_order({*running, *owed})),
                boot_time=view.booted_at, boot_id=boot_id, intents=tried, drill=drill))
            self._forget_virtual_sleep(tx, 'Now it goes off for a drill.' if drill
                                       else 'Now it goes to sleep for real.')
            request, trial = _sleep_request(tx), _drill(tx)
            who = trial.who if drill and trial else request.who if cause == 'request' and request else ''
            text = {'idle': f'has been unused for {_span(self._idle_s())} and goes to sleep.',
                    'drill': f'goes off for the drill that {who} started.',
                    'request': f'goes to sleep because {who} asked for it.'}[cause]
            tx.event('drain-started', f'{self._host.name} {text}',
                     {'cause': cause, 'guests': running, 'who': who})
            if cause == 'request' and request is not None:
                self._answer(tx, request, 'running', '')
            if drill and trial is not None:
                _remember(tx, DRILL, replace(trial, state='running', note=''))
        return 0.0

    def _draining(self, now: _Now) -> float:
        op, view = now.op, now.view
        if now.off:
            return self._went_off(now)
        late = op.deadline is None or now.look.now >= op.deadline
        if late and self._was_away(now):
            return self._give_time_again(op, STALL_S)
        if not view.api or view.guests is None:
            return self._cancel(now, f'{self._host.name} stopped answering.', _End.FAILED) if late \
                else self._step_s
        if self._is_later_boot(op, view):
            return self._cancel(now, f'{self._host.name} was restarted meanwhile.', _End.UNDONE)
        against = self._why_not(now)
        if against is not None:
            return self._cancel(now, *against)
        left = {guest.vmid: guest for guest in view.guests if guest.status != 'stopped'}
        unsure = [one.text for one in self._relevant(now) if one.kind is Kind.FAULT or one.settling]
        unsure += [f'It is not known whether {self._label(guest)} has stopped.'
                   for guest in left.values() if not guest.running]
        if view.tasks is None:
            unsure.append(f'It is not known whether a backup or another task runs on {self._host.name}.')
        current = left.get(_current(op) or 0)
        if late and current is not None and (_stopping(current.vmid) in op.sent or op.attempts):
            return self._cancel(now, f'{self._label(current)} did not shut down in time.', _End.FAILED,
                                guest=current.vmid)
        if unsure:
            return self._cancel(now, unsure[0], _End.FAILED) if late else self._step_s
        for vmid in op.guests:
            if vmid in left:
                return self._stop_guest(now, left[vmid])
        return self._commit_power_off(now)

    def _relevant(self, now: _Now) -> list[Reason]:
        """What counts during a drain. A guest that was asked to stop is busy with exactly that: its
        traffic and its state no longer speak for anybody."""
        asked = {name.partition(':')[2] for name in now.op.intents if name.startswith('stop:')}
        passed = {WAKE_UNPROVEN} if now.op.drill else set()
        return [one for one in now.standing if one.key not in passed and not (
            one.key.startswith(('traffic', 'guest-')) and one.key.rpartition(':')[2] in asked)]

    def _why_not(self, now: _Now) -> tuple[str, _End] | None:
        """The first reason to give up a sleep that has begun, and what kind of end that is."""
        op, view = now.op, now.view
        for one in self._relevant(now):
            if one.kind is not Kind.FAULT and not one.settling:
                return one.text, {Kind.IN_USE: _End.WANTED, Kind.JOB: _End.JOB}.get(one.kind, _End.UNDONE)
        if not op.drill and now.look.mode is not Mode.ARMED:
            return 'hostnap was disarmed.', _End.WANTED
        if op.drill and self._drill_was_stopped():
            return 'The drill was stopped.', _End.WANTED
        if not self._store.durable:
            return self._store.problem, _End.WANTED
        current = _current(op)
        done = op.guests[:op.guests.index(current)] if current in op.guests else ()
        for guest in view.guests or ():
            if guest.running and (guest.vmid not in op.guests or guest.vmid in done
                                  or op.phase is Phase.POWERING_OFF):
                return f'{self._label(guest)} was started meanwhile.', _End.UNDONE
        return None

    def _drill_was_stopped(self) -> bool:
        with self._store.read() as tx:
            drill = _drill(tx)
        return drill is not None and drill.state != 'running'

    def _stop_guest(self, now: _Now, guest: GuestState) -> float:
        """Ask one guest to shut down, or ask again if nothing shows that the first request left. If the
        controller was away for longer than the guest's time, that time begins once more."""
        delay = self._hook_gate(now, HookMoment.BEFORE_STOP, guest.vmid)
        if delay is not None:
            return delay
        name = _stopping(guest.vmid)
        limit_s = self._stop_limit_s(guest.vmid)
        op = now.op
        asked = op.intents.get(name)
        if asked is not None:
            if name in op.sent or self._age(asked) < ASK_AGAIN_S:
                return self._step_s
            # The first request may never have arrived. Then what the guest does is not its shutdown.
            use = next((one for one in now.standing if one.kind is Kind.IN_USE and not one.settling
                        and one.key.rpartition(':')[2] == str(guest.vmid)), None)
            if use is not None:
                return self._cancel(now, use.text, _End.WANTED)
        with self._store.tx() as tx:
            commit = self._may_commit(tx, now, drill=op.drill)
            if not commit:
                pass
            elif asked is None:
                self._note_stopped(tx, op)
                op = replace(op, step=name, attempts=0, deadline=tx.now + limit_s + STOP_MARGIN_S)
            elif op.deadline is None or tx.now >= op.deadline:
                op = replace(op, attempts=1, deadline=tx.now + limit_s + STOP_MARGIN_S)
            if commit:
                op = _intend(op, name, tx.now)
                tx.save_operation(op)
        if not commit:
            return self._look_again(now)
        return self._ask(op, name, lambda: self._pve.shutdown_guest(guest.vmid, guest.type, limit_s),
                         refused=lambda why: self._cancel(
                             replace(now, op=op), f'{self._label(guest)} could not be shut down. {why}',
                             _End.FAILED, guest=guest.vmid))

    def _ask(self, op: Operation, name: str, send: Callable[[], object], *,
             refused: Callable[[str], float]) -> float:
        """Send a request whose intent is saved, and record whether it left. An answer that got lost
        proves nothing: the next looks show what happened."""
        if name.startswith('start:'):
            vmid = int(name.partition(':')[2])
            if self._answering is not None and not self._answering.before_start(vmid):
                return refused(f'Guest {vmid} still has its address on the claim interface; the '
                               'start is withheld until the address is handed back.')
        error: HostnapError | None = None
        try:
            send()
        except Unavailable as problem:
            error = problem
        except HostnapError as problem:
            return refused(str(problem))
        with self._store.tx() as tx:
            if error is None:
                tx.save_operation(replace(op, sent={**op.sent, name: tx.now}))
            else:
                tx.save_operation(replace(op, last_error=str(error)))
        return self._step_s

    def _note_stopped(self, tx: Tx, op: Operation) -> None:
        vmid = _current(op)
        if vmid is not None:
            tx.event('guest-stopped', f'{self._name_of(vmid)} has shut down.', {'guest': vmid})

    def _cancel(self, now: _Now, why: str, end: _End, *, guest: int | None = None) -> float:
        """Give up the sleep and start the guests again."""
        op, name = now.op, self._host.name
        if end is _End.JOB:
            self._own_doing_until = now.look.mono + self._sleep.drain_retry_s[0]
        else:
            self._quiet_since = None
        with self._store.tx() as tx:
            count = 0 if end is _End.WANTED else self._count_failure(tx, op, why)
            failed = end is _End.FAILED or count >= TELL_AFTER
            asked = [self._stop_limit_s(vmid) for vmid in op.guests if _stopping(vmid) in op.intents]
            tx.save_operation(replace(
                op, phase=Phase.RESTORING, step='', started=tx.now, attempts=1, drill=False,
                last_error=why if failed else '', sent=_without_power(op.sent),
                intents=_without_power(op.intents),
                deadline=tx.now + max(asked, default=0.0) + self._wake.autostart_grace_s + START_LIMIT_S))
            if failed:
                again = f' That makes {count} sleeps in a row that came to nothing.' if count > 1 else ''
                tx.event('drain-failed', f'{name} could not go to sleep: {why}{again} Its guests are started '
                         'again.', {'key': f'drain:{guest}' if guest else 'drain', 'guest': guest})
            else:
                tx.event('drain-cancelled', f'{name} stays on: {why}')
            if op.drill:
                self._drill_failed(tx, why)
            self._answer_for(tx, op, 'cancelled', why)
        return 0.0

    def _count_failure(self, tx: Tx, op: Operation, why: str) -> int:
        """How many sleeps in a row came to nothing with the same guests, this one included."""
        before, guests = _recall(tx, DRAIN_FAILURES, _Failures), sorted(op.guests)
        count = before.count + 1 if before is not None and before.guests == guests else 1
        _remember(tx, DRAIN_FAILURES, _Failures(tx.now, count, guests, why))
        return count

    # --- powering off -----------------------------------------------------------------------

    def _commit_power_off(self, now: _Now) -> float:
        """Every guest has said itself that it is stopped. From this transaction on it is too late to
        cancel: whoever asks now gets the host back after it was off."""
        op = now.op
        with self._store.tx() as tx:
            commit = self._may_commit(tx, now, drill=op.drill)
            if commit:
                self._note_stopped(tx, op)
                op = replace(op, phase=Phase.POWERING_OFF, step='asking', attempts=0, last_error='',
                             deadline=tx.now + self._sleep.off_timeout_s,
                             intents={**op.intents, 'power-off': tx.now, 'ask-off': tx.now})
                tx.save_operation(op)
                if op.drill and (drill := _drill(tx)) is not None:
                    _remember(tx, DRILL, replace(drill, earlier=''))    # from here on this one decides
        return self._send_power_off(replace(now, op=op), first=True) if commit else self._look_again(now)

    def _ask_power_off_again(self, now: _Now) -> float:
        first = now.op.step == 'not-sent'
        with self._store.tx() as tx:
            op = _intend(replace(now.op, step='asking', deadline=tx.now + self._sleep.off_timeout_s),
                         'ask-off', tx.now)     # the host has its time from the request that reaches it
            tx.save_operation(op)
        return self._send_power_off(replace(now, op=op), first=first)

    def _send_power_off(self, now: _Now, *, first: bool) -> float:
        """``first``: no earlier request can have left. Otherwise the host may be going down already, and
        the failure of this request, even a refusal, says nothing about that one."""
        op = now.op
        try:
            if self._host.power.soft_off == 'bmc':
                self._panel.soft_off()
            else:
                self._pve.shutdown_host()
        except HostnapError as problem:
            if first and not isinstance(problem, Unavailable):
                return self._cancel(now, f'It could not be asked to shut down. {problem}', _End.FAILED)
            never_left = first and isinstance(problem, Unavailable) and not problem.sent
            with self._store.tx() as tx:
                tx.save_operation(replace(op, step='not-sent' if never_left else 'asking',
                                          last_error=str(problem)))
            return self._step_s
        with self._store.tx() as tx:
            tx.save_operation(replace(op, step='asked', sent={**op.sent, 'power-off': tx.now}))
            tx.event('power-off-asked', f'{self._host.name} was asked to shut down.')
        return self._step_s

    def _powering_off(self, now: _Now) -> float:
        op, view, name = now.op, now.view, self._host.name
        if now.off:
            return self._fell_asleep(now)
        late = op.deadline is None or now.look.now >= op.deadline
        asked = op.sent.get('power-off', op.intents.get('power-off'))
        if view.api and asked is not None:
            if view.booted_at is not None and view.booted_at > asked and self._is_later_boot(op, view):
                return self._cancel(now, f'{name} went down and is on again already.', _End.UNDONE)
            against = self._why_not(now)
            if op.step == 'not-sent' and against is not None:
                return self._cancel(now, *against)      # nothing has left, so it is not too late
            if self._age(asked) >= self._sleep.lost_after_s:
                if self._can_settle_off(now):
                    return self._lost_request(now)
                return self._check_s
            if against is None and not late and self._may_ask_again(now):
                return self._ask_power_off_again(now)
        elif not view.api and self._out_of_sight_s >= STALL_S:
            if op.step == 'not-sent':
                return self._lost_sight(now)
            # Nothing can show that it is off. Once it has had its time, turning it on does no harm. Not
            # the deadline counts: that is renewed for an hour while the last reading was still fresh.
            if asked is not None and self._age(asked) >= self._sleep.off_timeout_s \
                    and (woken := self._wake_if_asked(now)) is not None:
                return woken
        if op.attempts == 0 and self._was_away(now):
            # Silence, or two looks at an instrument, have to be observed anew before it counts as off.
            return self._give_time_again(op, self._sleep.off_timeout_s)
        if late:
            self._note_slow(now)
        return self._step_s if op.attempts == 0 else self._check_s

    def _may_ask_again(self, now: _Now) -> bool:
        """The answer to the request was lost, or the controller died before or after it. If the same
        boot still answers a minute later with every guest stopped, the request did not arrive. Should
        it be on its way after all, a second one changes nothing."""
        op, guests = now.op, now.view.guests
        if 'power-off' in op.sent or guests is None or any(guest.status != 'stopped' for guest in guests):
            return False
        if any(one.kind is Kind.FAULT or one.settling for one in self._relevant(now)):
            return False
        last = op.intents.get('ask-off', op.intents.get('power-off'))
        return op.step == 'not-sent' or (last is not None and self._age(last) >= ASK_AGAIN_S)

    def _can_settle_off(self, now: _Now) -> bool:
        """An old request may still be in flight. Look for a working Proxmox node and respect
        any direct evidence that the operating system is still changing state."""
        view = now.view
        if not now.ready or view.tasks is None or view.guests is None or any(
                guest.status not in ('running', 'stopped') for guest in view.guests):
            return False
        if self._ssh is None:
            return True
        try:
            state = self._ssh.ask('systemctl is-system-running').out.strip()
        except HostnapError:
            return True
        return state not in ('initializing', 'starting', 'maintenance', 'stopping', 'offline', 'unknown')

    def _lost_request(self, now: _Now) -> float:
        """If hostnap ended before it knew how its request went, the host has refused nothing. Then this is a
        failure only if nobody wants the host and it happens again and again."""
        with self._store.tx() as tx:
            tx.event('power-off-lost', f'{self._host.name} still runs {_span(self._sleep.lost_after_s)} '
                     'after it was to shut down, so the request was lost.')
        if 'power-off' in now.op.sent or now.op.last_error:
            return self._cancel(now, 'It did not follow the request to shut down.', _End.FAILED)
        why, end = self._why_not(now) or (
            'hostnap was interrupted while it asked it to shut down, and the request did not arrive.',
            _End.UNDONE)
        return self._cancel(now, why, end)

    def _note_slow(self, now: _Now) -> None:
        op, name = now.op, self._host.name
        if now.view.api:        # it does not even shut down; the request will soon count as lost
            with self._store.tx() as tx:
                tx.save_operation(replace(op, deadline=tx.now + self._sleep.lost_after_s))
            return
        with self._store.tx() as tx:
            if op.attempts == 0:
                lasted = _span(tx.age(op.intents.get('power-off', op.started)))
                tx.event('power-off-slow', f'{name} is still not off {lasted} after it was to shut down. '
                         f'hostnap never cuts the power; it keeps waiting. Look at the screen of {name}. '
                         f'{now.power.text}')
            tx.save_operation(replace(op, attempts=op.attempts + 1, deadline=tx.now + SLOW_OFF_S))

    def _fell_asleep(self, now: _Now) -> float:
        """Off after hostnap's own request is a finished sleep, however late it is noticed."""
        op, name = now.op, self._host.name
        if op.drill:
            self._panel.testify(Power.OFF)
        self._quiet_since = None
        with self._store.tx() as tx:
            took_s = tx.age(op.started)
            tx.save_operation(replace(op, phase=Phase.ASLEEP, step='', started=tx.now, deadline=None,
                                      attempts=0, last_error=''))
            tx.delete(DRAIN_FAILURES)
            presumed = ' It is presumed to be off, because nothing here can measure it.' \
                if now.power.presumed_off else ''
            tx.event('asleep', f'{name} is off after {_span(took_s)}.{presumed}',
                     {'cause': op.cause, 'took_s': round(took_s), 'presumed': now.power.presumed_off})
            self._answer_for(tx, op, 'done')
            drill = _drill(tx)
            if op.drill and drill is not None:
                _remember(tx, DRILL, replace(drill, off_s=round(took_s, 1)))
        return 0.0

    def _went_off(self, now: _Now) -> float:
        """Off without hostnap's doing: a power cut, or a person. The guests of an interrupted drain stay
        in the journal, so that the next wake brings them back."""
        op, name = now.op, self._host.name
        self._quiet_since = None
        with self._store.tx() as tx:
            # A sleep that had failed before is no failed wake.
            tx.save_operation(replace(op, phase=Phase.ASLEEP, step='', cause='external', started=tx.now,
                                      deadline=None, attempts=0, last_error='', drill=False,
                                      sent=_without_power(op.sent), intents=_without_power(op.intents)))
            self._forget_virtual_sleep(tx, f'{name} was switched off.')
            tx.event('unexpected-off', f'{name} is off, and hostnap did not switch it off.')
            if op.drill:
                self._drill_failed(tx, f'{name} went off by itself.')
            self._answer_for(tx, op, 'cancelled', f'{name} went off by itself.')
        return 0.0

    # --- asleep -----------------------------------------------------------------------------

    def _asleep(self, now: _Now) -> float:
        woken = self._wake_if_asked(now)
        if woken is not None:
            return woken
        if now.view.power is not Power.ON:
            self._on_since = None
            if now.op.drill:
                return self._drill_wake(now)
            return self._check_s
        if self._on_since is None:
            self._on_since = now.look.mono
        if not now.view.api and now.look.mono - self._on_since < ON_CONFIRM_S:
            return self._step_s     # one odd reading is not yet a machine that runs
        self._on_since = None
        with self._store.tx() as tx:
            if now.op.drill:
                self._drill_failed(tx, f'{self._host.name} switched itself on again. Its network card may '
                                   'wake on more than a magic packet; let it wake on that only (ethtool: '
                                   '"wol g").')
            self._save_awake(tx, now.op, 'external')
            tx.event('external-on', f'{self._host.name} was switched on, and not by hostnap.')
        return self._step_s

    def _drill_wake(self, now: _Now) -> float:
        with self._store.tx() as tx:
            drill = _drill(tx)
            if drill is None or drill.state != 'running':
                tx.save_operation(replace(now.op, drill=False))     # now it is an ordinary sleep
            elif tx.age(now.op.started) >= DRILL_OFF_S:
                asked = holds.demand(tx, 'drill', 'the second half of the drill', explicit=True,
                                     limits=self._linger)
                _remember(tx, DRILL, replace(drill, demand=asked.demand.id))
                return 0.0
        return self._step_s

    def _wake_if_asked(self, now: _Now) -> float | None:
        with self._store.tx() as tx:
            waiting = holds.waiting(tx)
            if not waiting:
                return None
            op, source = now.op, holds.shown(waiting[0].source)
            slept_s = tx.age(op.started) if op.phase is Phase.ASLEEP and op.cause != 'external' else None
            tx.save_operation(replace(
                op, phase=Phase.WAKING, step='power-on', cause=source, started=tx.now,
                deadline=tx.now + self._wake.ready_timeout_s, attempts=1, last_error='',
                sent={}, intents={name: at for name, at in op.intents.items()
                                  if name == 'power-off' or name.startswith('owed:')}))
            tx.event('wake-started', f'{source} wakes {self._host.name}: {waiting[0].reason}',
                     {'source': source, 'slept_s': slept_s and round(slept_s),
                      'early': slept_s is not None and not op.drill and slept_s < EARLY_S})
        return 0.0

    # --- waking -----------------------------------------------------------------------------

    def _waking(self, now: _Now) -> float:
        op, view = now.op, now.view
        if op.step == 'guests':
            return self._bring_back(now)
        if now.ready and self._is_new_boot(op, view):
            with self._store.tx() as tx:
                holds.met(tx, self._linger)
                tx.save_operation(replace(op, step='guests', last_error='', deadline=tx.now
                                          + self._wake.autostart_grace_s + START_LIMIT_S))
            return 0.0
        if op.step == 'backoff':
            return self._retry_wake(now)
        if op.deadline is None or now.look.now >= op.deadline:
            return self._give_time_again(op, self._wake.ready_timeout_s) if self._was_away(now) \
                else self._wake_failed(now)
        asked = op.intents.get('power-on')
        if view.power is Power.ON or now.look.mono < self._no_power_on_before \
                or (asked is not None and self._age(asked) < self._wake.repeat_s):
            return self._step_s
        if self._answering is not None and not self._answering.before_power_on():
            # An address the answerer claims belongs to the host or to a guest that is about to
            # come on with it: it is given back before the power goes, and the power waits when
            # the kernel will not let it go.
            return self._step_s
        return self._turn_on(op)

    def _was_looking(self, now: _Now) -> bool:
        """False in the first look after a start of hostnap, or after it has stood still."""
        return self._looked_at is not None and now.look.mono - self._looked_at <= self._sleep.sample_max_age_s

    def _was_away(self, now: _Now) -> bool:
        """Only once after each absence: where every look takes very long, the waits have to end too."""
        return not self._was_looking(now) and not self._gave_time

    def _give_time_again(self, op: Operation, limit_s: float) -> float:
        """Time ran out, or passed unseen, while hostnap was away. It may have ended before it could switch
        the host on, or start a guest, and what it measures only begins again. So this attempt gets some
        time once more before anybody is told that it failed."""
        self._gave_time = True
        with self._store.tx() as tx:
            tx.save_operation(replace(op, deadline=tx.now + limit_s))
        return 0.0

    def _turn_on(self, op: Operation) -> float:
        """Safe to repeat, so a lost answer needs no thought: the next look shows whether it worked."""
        with self._store.tx() as tx:
            op = _intend(op, 'power-on', tx.now)
            tx.save_operation(op)
        error = ''
        try:
            self._panel.turn_on()
        except HostnapError as problem:
            error = str(problem)
            if isinstance(problem, Unavailable) and problem.code in LOGIN_FAILURES:
                self._no_power_on_before = self._clock.monotonic() + LOGIN_PAUSE_S
        with self._store.tx() as tx:
            tx.save_operation(replace(op, last_error=error,
                                      sent=op.sent if error else {**op.sent, 'power-on': tx.now}))
        return self._step_s

    def _wake_failed(self, now: _Now) -> float:
        op, view, name = now.op, now.view, self._host.name
        if view.api:
            why = f'{name} is on, but it is not a working member of its cluster.'
        elif view.power is Power.ON:
            why = f'{name} has power, but Proxmox does not answer.'
        else:
            why = op.last_error or f'{name} did not switch on.'
        with self._store.tx() as tx:
            tx.event('wake-failed', f'{name} did not wake up within '
                     f'{_span(self._wake.ready_timeout_s)}. {why}',
                     {'key': 'wake', 'attempt': op.attempts})
            holds.wake_failed(tx, why)
            if op.drill:
                self._drill_failed(tx, f'{why} Switch {name} on by hand if it stays off.')
            op = _intend(replace(op, last_error=why, drill=False), 'wake-failed', tx.now)
            if view.api:
                self._save_awake(tx, op, op.cause)      # it is on; the demands are met once it has joined
            elif holds.waiting(tx):
                pause_s = WAKE_RETRY_S[min(op.attempts, len(WAKE_RETRY_S)) - 1]
                tx.save_operation(replace(op, step='backoff', deadline=tx.now + pause_s))
            else:
                self._give_up_waking(tx, op, now)
        return self._step_s

    def _retry_wake(self, now: _Now) -> float:
        op = now.op
        with self._store.tx() as tx:
            if not holds.waiting(tx):
                self._give_up_waking(tx, op, now)
                return self._step_s
            due = op.deadline is None or tx.now >= op.deadline
            if due or holds.asked_since(tx, op.intents['wake-failed']):
                tx.save_operation(replace(op, step='power-on', started=tx.now, attempts=op.attempts + 1,
                                          deadline=tx.now + self._wake.ready_timeout_s))
                tx.event('wake-retry', f'hostnap tries again to wake {self._host.name}, attempt '
                         f'{op.attempts + 1}.')
        return self._step_s

    def _give_up_waking(self, tx: Tx, op: Operation, now: _Now) -> None:
        """Nobody waits any more. The failure stays visible until something succeeds."""
        phase = Phase.ASLEEP if now.off else Phase.UNKNOWN
        tx.save_operation(replace(op, phase=phase, step='', started=tx.now, deadline=None, attempts=0))

    # --- guests come back -------------------------------------------------------------------

    def _restoring(self, now: _Now) -> float:
        return self._bring_back(now)

    def _bring_back(self, now: _Now) -> float:
        """Start the guests that ran before the drain, and see each of them run. One that does not start
        never keeps the others waiting, nor the host from being called awake."""
        op, view = now.op, now.view
        if now.off:
            return self._went_off(now)
        if self._out_of_sight_s >= STALL_S:
            return self._lost_sight(now)
        late = op.deadline is None or now.look.now >= op.deadline
        if late and self._was_away(now):
            return self._give_time_again(op, self._wake.autostart_grace_s + START_LIMIT_S)
        if not now.ready or view.guests is None:
            return self._all_back(now) if late else self._step_s
        with self._store.tx() as tx:
            missing, stopping = self._missing(tx, op, view, None)
            done = late or not (missing or stopping)
            guest = None if done else self._next_to_start(tx, op, view, missing)
        if done:
            return self._all_back(now)
        if guest is None:
            return self._step_s
        # The hook runs before the intent of the start is saved: the guest is asked to start only
        # once the owner's program has said that it may.
        delay = self._hook_gate(now, HookMoment.BEFORE_START, guest.vmid)
        if delay is not None:
            return delay
        with self._store.tx() as tx:
            op = _intend(op, _starting(guest.vmid), tx.now)
            tx.save_operation(op)
        vmid, kind = guest.vmid, guest.type
        return self._ask(op, _starting(vmid), lambda: self._pve.start_guest(vmid, kind),
                         refused=lambda why: self._start_refused(op, why))

    def _next_to_start(self, tx: Tx, op: Operation, view: HostView,
                       missing: Collection[int]) -> GuestState | None:
        """The last one stopped is the first one started. One whose start shows no effect after a while
        is asked for again."""
        if not self._autostart_is_over(tx, view):
            return None
        stopped = {guest.vmid: guest for guest in view.guests or () if guest.status != 'unknown'}
        for vmid in reversed(op.guests):
            asked = op.intents.get(_starting(vmid))
            if vmid in missing and vmid in stopped and (asked is None or tx.age(asked) >= ASK_AGAIN_S):
                return stopped[vmid]
        return None

    def _start_refused(self, op: Operation, why: str) -> float:
        with self._store.tx() as tx:
            tx.save_operation(replace(op, last_error=why))
        return self._step_s

    def _all_back(self, now: _Now) -> float:
        """The end of ``waking`` or ``restoring``. What is still missing stays in the journal of the
        awake host, for a later try."""
        op, view, name = now.op, now.view, self._host.name
        with self._store.tx() as tx:
            rounds = op.attempts if op.phase is Phase.RESTORING else 1
            missing: tuple[int, ...] = op.guests
            stopping: tuple[int, ...] = ()
            if now.ready and view.guests is not None:
                missing, stopping = self._missing(tx, op, view, LATE_STOP_S)
            for vmid in op.guests:
                if _starting(vmid) in op.intents and vmid not in missing:
                    self._note_started(tx, view, vmid)
            # One that failed before the last sleep as well has had its chances. One that Proxmox holds
            # locked cannot start before its backup, snapshot or move is over, which may take hours.
            locked = {guest.vmid for guest in view.guests or () if guest.lock}
            given_up = {
                vmid for vmid in missing if now.ready and (
                    rounds >= LOCKED_ROUNDS if vmid in locked
                    else rounds >= START_ROUNDS or _owed(vmid) in op.intents)}
            if now.ready:
                for vmid in missing:
                    final = vmid in given_up
                    if vmid in locked and not final and rounds > 1:
                        continue        # said once; the tries go on quietly
                    what_next = 'hostnap leaves it to you now.' if final else 'hostnap tries again later.'
                    tx.event('guest-start-failed', f'{self._name_of(vmid)} ran before the sleep and did not '
                             f'start again. {op.last_error} {what_next}'.replace('  ', ' '),
                             {'key': f'guest:{vmid}', 'guest': vmid, 'final': final})
            else:
                rounds -= 1     # it was the host that could not, not the guests
            self._save_awake(tx, op, op.cause, owed={*missing, *stopping} - given_up, rounds=max(0, rounds),
                             pause_s=START_LIMIT_S if missing else None)
            if op.phase is Phase.WAKING:
                tx.event('awake', f'{name} is awake {_span(tx.age(op.started))} after it was called.',
                         {'source': op.cause, 'took_s': round(tx.age(op.started))})
            else:
                tx.event('restored', f'The guests of {name} run again.' if not missing else
                         f'{name} is on, but not all of its guests run.')
            drill = _drill(tx)
            if op.phase is Phase.WAKING and drill is not None and drill.demand:
                # The host is back, which was all it asked for. If the drill has failed, the owner wants to
                # try again, and not to wait until nobody lingers any more.
                holds.withdraw(tx, drill.demand)
            if op.drill and op.phase is Phase.WAKING:
                if missing:
                    self._drill_failed(tx, f'{name} came back without {self._name_of(min(missing))}.')
                else:
                    self._drill_round_passed(tx, op)
        # The wake is decided; what follows it cannot fail it. One after-wake hook runs in this tick,
        # the rest in the ticks of the awake host.
        delay = self._hook_gate(now, HookMoment.AFTER_WAKE)
        return self._step_s if delay is None else delay

    def _missing(self, tx: Tx, op: Operation, view: HostView,
                 patience_s: float | None) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """Of the guests that ran before the drain: those that do not run, and those that still run but
        were asked to stop and may yet do it. For the latter ``patience_s`` counts from the request; None
        is the guest's own limit. Guests that left the host, or have another role by now, are let go."""
        missing, stopping = [], []
        for guest in view.guests or ():
            config = self._host.guest(guest.vmid)
            if guest.vmid not in op.guests or config is None or config.role not in RESTORED_ROLES:
                continue
            if not guest.running:
                missing.append(guest.vmid)
                continue
            asked = op.intents.get(_stopping(guest.vmid))
            limit_s = self._stop_limit_s(guest.vmid) + STOP_MARGIN_S if patience_s is None else patience_s
            if asked is not None and tx.age(asked) < limit_s and (
                    guest.uptime_s is None or guest.uptime_s >= tx.age(asked)):
                stopping.append(guest.vmid)
        return tuple(missing), tuple(stopping)

    def _autostart_is_over(self, tx: Tx, view: HostView) -> bool:
        """After a boot Proxmox starts guests itself; hostnap must not get in its way."""
        return view.booted_at is not None and tx.now - view.booted_at >= self._wake.autostart_grace_s

    def _save_awake(self, tx: Tx, op: Operation, cause: str, *, owed: Collection[int] | None = None,
                    rounds: int = 0, pause_s: float | None = None) -> None:
        guests = _only(op.guests, op.guests if owed is None else owed)
        names = {f'{what}:{vmid}' for what in ('stop', 'start') for vmid in guests}
        tx.save_operation(Operation(
            id=op.id, phase=Phase.AWAKE, cause=cause, started=tx.now, guests=guests, attempts=rounds,
            deadline=None if pause_s is None else tx.now + pause_s, last_error=op.last_error,
            intents={name: at for name, at in op.intents.items() if name in names}))

    def _note_started(self, tx: Tx, view: HostView, vmid: int) -> None:
        if any(guest.vmid == vmid and guest.running for guest in view.guests or ()):
            tx.event('guest-started', f'{self._name_of(vmid)} was started again.',
                     {'key': f'guest:{vmid}', 'guest': vmid})

    # --- which boot is it -------------------------------------------------------------------

    def _boot_id(self, *, reject_invalid: bool = False) -> str:
        """Return '' if SSH is unavailable. When checking a restart, a malformed answer can be
        rejected instead of falling back to the boot time."""
        if self._ssh is None:
            return ''
        try:
            return self._ssh.boot_id()
        except HostnapError as error:
            if reject_invalid and isinstance(error, Unavailable) and error.code == 'bad_boot_id':
                raise
            log.warning('the boot id of %s cannot be read: %s', self._host.name, error)
            return ''

    def _is_later_boot(self, op: Operation, view: HostView) -> bool:
        """Has the host started again since the drain began? The boot ids decide if both are known."""
        if op.boot_time is None or view.booted_at is None or view.booted_at <= op.boot_time + SAME_BOOT_S:
            return False
        try:
            boot_id = self._boot_id(reject_invalid=True) if op.boot_id else ''
        except Unavailable:
            return False
        return boot_id != op.boot_id if boot_id else True

    def _is_new_boot(self, op: Operation, view: HostView) -> bool:
        """For a wake: not the last answer of a host that is just going down. A boot that still answers
        long after the request never went down, and is as good as a new one."""
        asked = op.intents.get('power-off')
        return op.boot_time is None or self._is_later_boot(op, view) \
            or asked is None or self._age(asked) >= self._sleep.lost_after_s

    # --- small helpers ----------------------------------------------------------------------

    def _age(self, at: float) -> float:
        with self._store.read() as tx:
            return tx.age(at)

    def _stop_limit_s(self, vmid: int) -> float:
        config = self._host.guest(vmid)
        return self._sleep.guest_stop_timeout_s if config is None else config.stop_timeout_s

    def _in_stop_order(self, vmids: Iterable[int]) -> list[int]:
        def key(vmid: int) -> tuple[int, int]:
            config: GuestConfig | None = self._host.guest(vmid)
            return (config.stop_order if config else 0, vmid)
        return sorted(vmids, key=key)

    def _name_of(self, vmid: int) -> str:
        config = self._host.guest(vmid)
        return f'{config.name} ({vmid})' if config and config.name else f'Guest {vmid}'

    def _label(self, guest: GuestState) -> str:
        config = self._host.guest(guest.vmid)
        return f'{(config.name if config else "") or guest.name} ({guest.vmid})'

    # --- the snapshot -----------------------------------------------------------------------

    def _publish(self, now: _Now) -> None:
        with self._store.read() as tx:
            op, mode = tx.operation(), tx.mode()
            asleep, awake = tx.latest_events(1, 'asleep'), tx.latest_events(1, 'awake')
            view, power = now.view, now.power
            idle_s = self._idle_s() if op.phase is Phase.AWAKE and self._quiet_since is not None else None
            drill, virtual = _drill(tx), _recall(tx, VIRTUAL, _Virtual)
            self.snapshot = Snapshot(
                at=tx.now, host=self._host.name, mode=mode, phase=op.phase, step=self._words(op, drill),
                cause=op.cause, since=op.started, deadline=op.deadline,
                busy=op.phase not in (Phase.AWAKE, Phase.ASLEEP, Phase.UNKNOWN) or op.drill
                or (drill is not None and drill.state in ('waiting', 'running')),
                ready=now.ready, power=view.power, power_text=power.text, power_reason=power.reason,
                power_sources=power.readings, power_proven=self._panel.proven, watts=power.watts,
                guests=self._guest_lines(view), reasons=now.reasons, idle_s=idle_s,
                idle_needed_s=self._sleep.idle_s, sleeps_at=self._sleeps_at(tx.now, op, now, idle_s),
                next_wake=self._next_wake(tx.now), demands=holds.live_demands(tx),
                leases=holds.live_leases(tx), virtual_sleep=virtual.at if virtual else None,
                last_failure=op.last_error,
                last_asleep=asleep[0].at if asleep else None, last_awake=awake[0].at if awake else None,
                sleeps_today=len(_sleeps(tx)), sleep_request=_sleep_request(tx), drill=drill,
                problem=self._store.problem, looked_at=tx.now)

    def _guest_lines(self, view: HostView) -> tuple[GuestLine, ...]:
        if view.guests is None:
            return ()
        lines = []
        for guest in view.guests:
            config = self._host.guest(guest.vmid)
            lines.append(GuestLine(guest.vmid, (config.name if config else '') or guest.name,
                                   config.role if config else None, guest.status))
        return tuple(lines)

    def _sleeps_at(self, at: float, op: Operation, now: _Now, idle_s: float | None) -> float | None:
        """Only if every present reason has a known end."""
        if op.phase is not Phase.AWAKE:
            return None
        free = at + self._sleep.idle_s - (idle_s or 0.0)
        for one in now.standing:
            if one.until is None:
                return None
            free = max(free, one.until if one.kind is Kind.JOB else one.until + self._sleep.idle_s)
        return free

    def _words(self, op: Operation, drill: Drill | None) -> str:
        name, vmid = self._host.name, _current(op)
        if op.phase is Phase.UNKNOWN:
            return f'hostnap does not know the state of {name}. {op.last_error}'.strip()
        if op.phase is Phase.AWAKE:
            if drill is not None and drill.state == 'waiting':
                return f'The drill begins as soon as {name} is free. {drill.note}'.strip()
            return f'{name} is on.'
        if op.phase is Phase.DRAINING:
            return f'Waiting for {self._name_of(vmid)} to shut down.' if vmid else 'The guests are shut down.'
        if op.phase is Phase.POWERING_OFF:
            return {'asked': f'Waiting for {name} to switch off.',
                    'not-sent': f'{name} could not be asked to shut down yet.'}.get(
                        op.step, f'{name} is asked to shut down.')
        if op.phase is Phase.ASLEEP:
            if op.last_error:
                return f'{name} is off. The last wake failed: {op.last_error}'
            return f'{name} is off.' + (' The drill wakes it in a moment.' if op.drill else '')
        if op.phase is Phase.RESTORING or op.step == 'guests':
            return f'The guests of {name} are started again.'
        if op.step == 'backoff':
            return f'The last attempt to wake {name} failed: {op.last_error} hostnap tries again soon.'
        return f'Waiting for {name} to start.'


# --- helpers without state ----------------------------------------------------------------------

def _without_id(reason: Reason) -> str:
    """The key for the history: who it was, not which lease. An id would entitle every reader to end
    the lease, and a new one each time would tear the report into pieces."""
    what, _, name = reason.key.partition(':')
    if what in ('lease', 'claim'):
        name = str(reason.detail.get('owner', ''))
    elif what == 'demand':
        name = str(reason.detail.get('source', ''))
    elif what.startswith('backup'):
        what, name = 'backup', ''
    return f'{what}:{name}' if name else what


def _off_asked(op: Operation) -> float | None:
    """When the host accepted hostnap's shutdown, for as long as nothing switched it on since. A lost
    answer counts as accepted: if the host then falls silent, it was. Otherwise a host without any
    power sensor could never be seen to be off after a power cut of the controller."""
    if 'power-on' in op.intents or op.step == 'not-sent':
        return None
    return op.sent.get('power-off', op.intents.get('power-off'))


def _without_power(times: Mapping[str, float]) -> dict[str, float]:
    return {name: at for name, at in times.items() if ':' in name}


def _stopping(vmid: int) -> str:
    """The name under which the journal keeps the request to a guest to shut down."""
    return f'stop:{vmid}'


def _starting(vmid: int) -> str:
    return f'start:{vmid}'


def _owed(vmid: int) -> str:
    """Marks a guest that was still missing when the sleep began."""
    return f'owed:{vmid}'


def _intend(op: Operation, name: str, at: float) -> Operation:
    """Note that an effect is about to be asked for, once more perhaps."""
    return replace(op, intents={**op.intents, name: at},
                   sent={key: value for key, value in op.sent.items() if key != name})


def _current(op: Operation) -> int | None:
    """The guest that a drain has asked last."""
    kind, _, vmid = op.step.partition(':')
    return int(vmid) if kind == 'stop' else None


def _running(view: HostView) -> list[int]:
    return sorted(guest.vmid for guest in view.guests or () if guest.running)


def _watched(saved: Any) -> dict[str, list[Any]]:
    """How long each condition has lasted, and what the owner was told. Without anything that this version
    of hostnap cannot read."""
    return {} if not isinstance(saved, dict) else {
        cause: values for cause, values in saved.items()
        if isinstance(values, list) and [type(value) for value in values] == [float, str]}


def _guests_seen(view: HostView) -> tuple[frozenset[int], frozenset[int]] | None:
    """All guests of the host, and those that run."""
    if view.guests is None:
        return None
    return frozenset(guest.vmid for guest in view.guests), frozenset(_running(view))


def _only(guests: Iterable[int], wanted: Collection[int]) -> tuple[int, ...]:
    return tuple(vmid for vmid in guests if vmid in wanted)


def _sleeps(tx: Tx) -> list[float]:
    """When the host fell asleep within the last 24 hours, oldest first."""
    return [row['at'] for row in tx.query(
        "SELECT at FROM events WHERE cause = 'asleep' AND at > ? AND at <= ? ORDER BY at",
        tx.now - DAY_S, tx.now)]


_Record = TypeVar('_Record', SleepRequest, Drill, _Failures, _Virtual)


def _remember(tx: Tx, key: str, record: _Record) -> None:
    """Save a record with the time ``at``. The store moves the times in its tables when the clock is set,
    but not those in meta. So the state of the clock is saved with it, and ``_recall`` can catch up."""
    clock = tx.get('clock') or {}
    tx.put(key, {**vars(record), 'clock': [clock.get('boot'), clock.get('offset')]})


def _recall(tx: Tx, key: str, kind: type[_Record]) -> _Record | None:
    """What was saved, with its time as the clock shows it now. None if there is nothing, or nothing that
    this version of hostnap can read."""
    saved, clock = tx.get(key), tx.get('clock') or {}
    try:
        record = kind(**{one.name: saved[one.name] for one in fields(kind) if one.name in saved})
        boot, offset = saved.get('clock', (None, None))
        # A time from before the controller booted was right, whatever its clock says since.
        moved_s = clock['offset'] - offset if boot is not None and boot == clock.get('boot') else 0.0
        return replace(record, at=record.at + moved_s)
    except (TypeError, ValueError, AttributeError):
        return None


def _drill(tx: Tx) -> Drill | None:
    return _recall(tx, DRILL, Drill)


def _sleep_request(tx: Tx) -> SleepRequest | None:
    return _recall(tx, SLEEP_REQUEST, SleepRequest)


def _place(error: BaseException) -> str:
    """File and line where an exception came from."""
    trace, place = error.__traceback__, 'unknown place'
    while trace is not None:
        code = trace.tb_frame.f_code
        place = f'{code.co_filename.replace(chr(92), "/").rpartition("/")[2]}:{trace.tb_lineno}'
        trace = trace.tb_next
    return place


def _span(seconds: float) -> str:
    """A length of time as people say it."""
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f'{seconds:.0f} seconds'
    if seconds < 90 * 60:
        return f'{seconds / 60:.0f} minutes'
    return f'{seconds / 3600:.1f} hours'.replace('.0 ', ' ')
