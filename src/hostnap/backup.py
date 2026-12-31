"""The backup window: wake the host, run the jobs, record what really happened, let go again.

Three limits that are never merged into one:

- **The window's hold on the host ends by time**: an hour after the last movement, and at the
  hard stop. Whatever is broken, it does not keep the host on. A run that goes on is movement, also
  for the jobs that wait behind it; one whose machine stays silent for that hour is given up, and
  the next job gets its turn.
- **A run is over only on evidence** from where it ran. When the window stops waiting, the
  attempt is ``lost`` and stays watched. Elapsed time never becomes a result.
- **The host is never switched off over a run.** One that still works keeps the host on even
  after its window has closed.

Every attempt is one run: a vzdump job with three guests is three attempts. An attempt is saved
as ``starting`` before anything is asked for, so that after a lost answer or a crash the run is
looked up and never started again.

``blockers`` does all the looking and all the bookkeeping, because the engine calls it in every
phase: a window has to open while the host sleeps, and a run has to be noticed during a drain. It
changes nothing but hostnap's own store. ``step`` does the one thing that is due next.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from . import holds
from .config import BackupConfig, CommandJob, UnitJob, VzdumpJob, WindowConfig, format_duration
from .model import Blocker, GuestState, HostnapError, Kind, Phase, Refused, Unavailable
from .parts import Look
from .ports import Clock, Runner
from .pve import CLOCK_ERROR_S, PveClient, Rejected
from .remote import Handle, RemoteHost, Run, RunState, SshTarget, unit_name
from .schedule import Occurrence
from .store import DAY_S, Store, StoreError, Tx, decode, encode

ON_TIME_S = 300.0           # ticks are up to a minute apart, and one of them can take long
LOOK_AGAIN_S = 60.0         # nothing found twice, this far apart, means that nothing is there
PROOF_S = 600.0             # for a new backup to show up in the storage after its task has ended
SETTLE_S = 300.0            # after hostnap has started: time to hear from everybody before giving up
TARGET_DOWN_S = 900.0       # a guest that is stopped for so long will not run its job
VERIFY_S = 1800.0           # for "verify"; the hard stop leaves this much after the last job
RETRY_S = 30.0              # until something that did not answer is asked again
SEEN_EVERY_S = 60.0         # how exactly "last seen running" and the lease are kept
WATCH_S = 7 * DAY_S         # a lost run whose machine never answers again is watched so long
TIDY_S = DAY_S              # how long to try to remove the remains of a run
_LIMITS = holds.WakeLimits()
WAKES = 2                   # per window: at its opening, and once more if the host goes off in it

OK = 'ok'                   # the one outcome that is a success
VERIFIED = 'verified'       # proof: a new file in the storage, or the owner's "verify" succeeded
EXIT_ONLY = 'exit-code-only'
# The only outcomes a retry may follow. A stop, a timeout, a failed proof, a reboot or a cut-off
# is not one of them.
_TRANSIENT = ('busy', 'exit_code')

_PROXMOX = 'Proxmox'        # what answers for vzdump, beside the names of the SSH targets
_UNREADABLE = 'its machine'     # for an attempt whose record is damaged


class State(StrEnum):
    WAITING = 'waiting'
    STARTING = 'starting'       # saved before the start; it is not known yet whether it arrived
    RUNNING = 'running'
    STOPPING = 'stopping'       # over its limit and asked to stop
    OK = 'ok'
    FAILED = 'failed'
    SKIPPED = 'skipped'         # a job that it needs did not succeed
    LOST = 'lost'               # the window stopped waiting; watched until the run has ended


class WindowState(StrEnum):
    OPENING = 'opening'         # waits for the host
    WORKING = 'working'
    CLOSED = 'closed'           # the store relies on this word


class Seen(StrEnum):
    """What the last look at a run gave. The time beside it says since when, and for ``running``
    when that was last so."""
    RUNNING = 'running'
    ABSENT = 'absent'           # nobody knows such a run
    UNPROVEN = 'unproven'       # its task ended well, but there is no new backup yet
    SILENT = 'silent'           # no usable answer; says nothing about the run
    ENDED = 'ended'             # its remains are still to be removed
    TIDIED = 'tidied'


# How long a look must keep giving the same before it is believed.
_PATIENCE = {Seen.ABSENT: LOOK_AGAIN_S, Seen.UNPROVEN: PROOF_S, Seen.SILENT: WATCH_S}
RELEASE_S = 600.0           # a job that never started is released when its target has been silent
                            # this long, so that it does not hold the window to its lease
HEARD_S = 300.0             # a silence lasts while it is heard at least this often; one that nobody
                            # listened to is not known to have been one
_STARTED = (State.STARTING, State.RUNNING, State.STOPPING)
_NOT_OK = (State.FAILED, State.SKIPPED, State.LOST)


@dataclass(frozen=True)
class Plan:
    """What an attempt is to do, frozen when the window opens: a changed configuration counts for
    the next one. How to log in to a target is not frozen, so that it can be repaired."""
    kind: str = ''
    guest: int | None = None        # vzdump
    storage: str = ''
    mode: str = ''
    compress: str = ''
    target: str = ''                # command and unit
    command: tuple[str, ...] = field(default=(), repr=False)    # may tell a secret
    service: str = ''
    verify: tuple[str, ...] = field(default=(), repr=False)
    max_runtime_s: float = 0.0
    stop_timeout_s: float = 0.0
    start_deadline_s: float = 0.0
    lease_s: float = 0.0
    retries: int = 0
    retry_backoff_s: float = 0.0
    slot: str = ''
    needs: tuple[str, ...] = ()

    @staticmethod
    def parse(values: Mapping[str, Any]) -> Plan:
        lists = {name: tuple(values.get(name, ())) for name in ('command', 'verify', 'needs')}
        return Plan(**{**values, **lists})

    def without_commands(self) -> Plan:
        """For the history, where nobody needs them any more and they might tell a secret."""
        return replace(self, command=(), verify=())


@dataclass(frozen=True)
class Attempt:
    """One run of one job, as saved."""
    id: str
    window_id: str
    window: str                     # name of the window
    job: str
    state: State
    plan: Plan
    run: Mapping[str, Any]          # what identifies the run; only its ``Worker`` reads it
    intent_at: float | None         # of the last thing decided: to start, to verify or to stop
    started_at: float | None
    ended_at: float | None
    seen: str
    seen_at: float | None
    outcome: str                    # 'ok', or a short word for what went wrong
    proof: str
    note: str                       # a sentence: why it waits, or how it ended

    @property
    def place(self) -> str:
        """Who can say something about it."""
        return self.plan.target or (_UNREADABLE if self.plan.guest is None else _PROXMOX)

    @property
    def what(self) -> str:
        if self.plan.guest is not None:
            return f'the backup of guest {self.plan.guest} ("{self.job}")'
        return f'the backup job "{self.job}" on {self.plan.target}'

    @property
    def run_key(self) -> str:
        """Where to look for its log: a Proxmox task id, or "target:unit". Empty if not known."""
        unit = self.run.get('unit')
        return str(self.run.get('upid', '')) or (f'{self.plan.target}:{unit}' if unit else '')


@dataclass(frozen=True)
class Window:
    """One opening of a configured window, with its attempts."""
    id: str
    name: str
    local_date: str                 # 'YYYY-MM-DD'; one started by hand has '+1', '+2', ... behind it
    opened: float
    lease_until: float
    hard_stop: float
    state: WindowState
    result: str                     # 'ok', 'partial', 'failed', 'abandoned', 'missed'; '' while open
    attempts: tuple[Attempt, ...] = ()


@dataclass(frozen=True)
class Sight:
    """One look at one run. ``outcome`` and ``text`` say how it ended, or how it is to be recorded
    if the looks go on like this for too long."""
    seen: Seen
    run: Mapping[str, Any]
    outcome: str = ''
    text: str = ''
    proof: str = ''


class NotReady(HostnapError):
    """The job cannot start now; nothing was started. Trying again later may help."""


class Worker(Protocol):
    """One kind of job. Only ``start``, ``verify``, ``stop`` and ``clean_up`` change something.
    ``start`` raises ``Unavailable(sent=True)`` when it is not known whether the run began."""

    def prepare(self, one: Attempt) -> dict[str, Any]:
        """Look around before the start and return what is needed to find the run again."""

    def start(self, one: Attempt) -> dict[str, Any]: ...

    def look(self, one: Attempt) -> Sight:
        """Find the run, if that is still open, and see how it is. Raises if nobody answers."""

    def verify(self, one: Attempt) -> dict[str, Any]:
        """Start the owner's check of the finished backup. May be repeated."""

    def stop(self, one: Attempt) -> None:
        """Ask, do not wait, never kill. May be repeated."""

    def clean_up(self, one: Attempt) -> None:
        """Remove what is left of a run whose outcome is saved. May be repeated."""


class GuestBackups:
    """vzdump through the Proxmox API, one task per guest."""

    def __init__(self, pve: PveClient, clock: Clock) -> None:
        self._pve = pve
        self._clock = clock

    def prepare(self, one: Attempt) -> dict[str, Any]:
        """Remembers all tasks and backups that exist before the start. A task found later that is
        not among them is ours, whatever the clocks of the two machines say; so is a backup."""
        guest = _guest(one)
        since = self._clock.now() - CLOCK_ERROR_S
        known: list[str] = []
        try:
            while (task := self._pve.find_task('vzdump', guest, since, ignore=known)) is not None:
                known.append(task.upid)
            before = [volume.volid for volume in self._pve.volumes(one.plan.storage, guest)]
        except Rejected as refusal:
            if refusal.code == 'server_error':      # may pass: a network storage is still connecting
                raise NotReady(str(refusal), refusal.hint) from refusal
            raise
        return {'known': known, 'before': before}

    def start(self, one: Attempt) -> dict[str, Any]:
        return {'upid': self._pve.vzdump(_guest(one), one.plan.storage, mode=one.plan.mode,
                                         compress=one.plan.compress)}

    def look(self, one: Attempt) -> Sight:
        upid = one.run.get('upid')
        if upid:
            task = self._pve.task(upid)
        else:
            task = self._pve.find_task('vzdump', _guest(one), one.intent_at or 0.0,
                                       ignore=one.run.get('known', ()))
        if task is None and upid:
            return Sight(Seen.ABSENT, one.run, 'outcome_unknown', 'Proxmox no longer knows the task.')
        if task is None:
            return Sight(Seen.ABSENT, one.run, 'never_started', _NEVER_STARTED)
        run = {**one.run, 'upid': task.upid}
        if task.running:
            return Sight(Seen.RUNNING, run)
        if task.ok:
            return self._proven(one, run, 'Proxmox gave warnings; see the log of the task.'
                                if task.warnings else '')
        if one.state is State.STOPPING:
            return Sight(Seen.ENDED, run, 'time_limit', _stopped(one))
        if task.lost:
            return Sight(Seen.ENDED, run, 'cut_off', 'It was cut off: the host went down, or the task was '
                                                     'killed.')
        return Sight(Seen.ENDED, run, 'task_failed', f'Proxmox ended the task with "{task.result[:200]}".')

    def _proven(self, one: Attempt, run: Mapping[str, Any], note: str) -> Sight:
        """The task says OK. That counts only together with the backup itself."""
        storage = one.plan.storage
        try:
            found = any(volume.volid not in one.run.get('before', ()) and volume.size
                        for volume in self._pve.volumes(storage, _guest(one)))
        except HostnapError as problem:
            return Sight(Seen.UNPROVEN, run, 'no_volume', 'Proxmox says OK, but the backup could not be '
                                                          f'confirmed: {problem}')
        if not found:
            return Sight(Seen.UNPROVEN, run, 'no_volume', f'Proxmox says OK, but there is no new backup in '
                                                          f'the storage {storage}.')
        return Sight(Seen.ENDED, run, OK, note, VERIFIED)

    def verify(self, one: Attempt) -> dict[str, Any]:
        raise Refused('A vzdump job has no separate check.')

    def stop(self, one: Attempt) -> None:
        if one.run.get('upid'):
            self._pve.stop_task(one.run['upid'])

    def clean_up(self, one: Attempt) -> None:
        """Proxmox tidies up its tasks itself."""


class RemoteRuns:
    """Commands and services on machines with systemd, over SSH."""

    def __init__(self, hosts: Mapping[str, RemoteHost]) -> None:
        self._hosts = hosts

    def _host(self, one: Attempt) -> RemoteHost:
        host = self._hosts.get(one.plan.target)
        if host is None:
            raise Unavailable(f'{_capital(one.place)} is no longer in the configuration.',
                              'Add the backup target again to see how the run ended.', sent=False)
        return host

    def prepare(self, one: Attempt) -> dict[str, Any]:
        host, service = self._host(one), one.plan.service
        boot_id = host.boot_id()
        if service and host.service_busy(service):
            raise NotReady(f'{service} is already running on {host.name}, started by something else.',
                           'If it has a timer of its own, disable that: hostnap starts it now.')
        return {'unit': unit_name(one.id), 'boot_before': boot_id}

    def start(self, one: Attempt) -> dict[str, Any]:
        host, plan = self._host(one), one.plan
        if plan.service:
            handle = host.start_service(one.id, plan.service, max_runtime_s=plan.max_runtime_s,
                                        stop_timeout_s=plan.stop_timeout_s)
        else:
            handle = host.start_command(one.id, plan.command, max_runtime_s=plan.max_runtime_s,
                                        stop_timeout_s=plan.stop_timeout_s)
        return {'boot_id': handle.boot_id}

    def look(self, one: Attempt) -> Sight:
        host = self._host(one)
        if one.run.get('verify'):
            return self._look_at_verify(host, one)
        handle = _handle(one)
        found = host.look(handle)
        run = {**one.run, 'boot_id': handle.boot_id or found.boot_id}
        match found.state:
            case RunState.RUNNING:
                return Sight(Seen.RUNNING, run)
            case RunState.REBOOTED:
                return Sight(Seen.ENDED, one.run, 'target_rebooted', f'{host.name} was restarted meanwhile.')
            case RunState.ABSENT if handle.boot_id:
                return Sight(Seen.ENDED, one.run, *_vanished(one))
            case RunState.ABSENT if found.boot_id != one.run.get('boot_before'):
                return Sight(Seen.ENDED, one.run, 'target_rebooted', f'{host.name} was restarted while the '
                                                                     'job was being started.')
            case RunState.ABSENT:
                return Sight(Seen.ABSENT, one.run, 'never_started', _NEVER_STARTED)
        return Sight(Seen.ENDED, run, *_judged(one, found), proof=EXIT_ONLY if found.ok else '')

    def _look_at_verify(self, host: RemoteHost, one: Attempt) -> Sight:
        found = host.look(_verify_handle(one))
        run = {**one.run, 'verify_boot_id': _verify_handle(one).boot_id or found.boot_id}
        if found.state is RunState.RUNNING:
            return Sight(Seen.RUNNING, run)
        if found.ok:
            return Sight(Seen.ENDED, run, OK, '', VERIFIED)
        if found.state is RunState.ENDED:
            how = 'took too long' if found.result == 'timeout' else 'did not succeed'
            text = f'The job ended well, but its verify command {how}.'
            return Sight(Seen.ENDED, run, 'verify_failed', text)
        restarted = found.boot_id != one.run.get('boot_id')     # and it may have run before that
        if restarted or one.run.get('verify_boot_id') or one.state is State.LOST:
            return Sight(Seen.ENDED, one.run, 'not_verified', 'The job ended well, but its verify command '
                                                              'did not come to an end.')
        return Sight(Seen.RUNNING, one.run)     # still to be started by ``step``

    def verify(self, one: Attempt) -> dict[str, Any]:
        """The name of the unit is always the same, so a second start only finds the first."""
        handle = self._host(one).start_command(f'{one.id}-verify', one.plan.verify, max_runtime_s=VERIFY_S,
                                               stop_timeout_s=one.plan.stop_timeout_s)
        return {'verify_boot_id': handle.boot_id}

    def stop(self, one: Attempt) -> None:
        self._host(one).stop(_verify_handle(one) if one.run.get('verify') else _handle(one))

    def clean_up(self, one: Attempt) -> None:
        host = self._host(one)
        host.clean_up(_handle(one))
        if one.run.get('verify'):
            host.clean_up(_verify_handle(one))


@dataclass(frozen=True)
class _Trouble:
    """Why something could not be done just now."""
    text: str
    at: float           # monotonic clock


@dataclass(frozen=True)
class _Obstacle:
    """What keeps a waiting job from starting now."""
    text: str
    goes_on: bool = False       # other work that is under way: the wait for it is no standstill
    guest_down: bool = False    # the target is a guest that is stopped, and nothing else is in the way
    silent: bool = False        # the target gives no answer, and nothing else is in the way


@dataclass
class _Memory:
    """What is only kept while the process runs. Everything in it may be lost."""
    looked_at: float | None = None                          # the look that was last worked through
    listening_since: float | None = None                    # since when the present phase can be judged
    awake: bool = False
    trouble: dict[str, _Trouble] = field(default_factory=dict)      # by place, or by attempt
    trouble_since: dict[str, float] = field(default_factory=dict)   # since a place gives no answer
    down_since: dict[str, float] = field(default_factory=dict)      # attempts that wait for a stopped guest
    stop_asked: dict[str, float] = field(default_factory=dict)      # by attempt
    ready: list[str] = field(default_factory=list)                  # attempts that could start now
    hurry: bool = False


class BackupWindow:
    """The part of the engine that runs backups. ``blockers`` and ``step`` belong to the engine's
    thread; ``run_now``, ``current``, ``history`` and ``next_opening`` may be called from any."""

    name = 'backup'

    def __init__(self, config: BackupConfig, store: Store, clock: Clock, pve: PveClient, runner: Runner,
                 limits: holds.WakeLimits = _LIMITS, *, autostart_grace_s: float = 180.0) -> None:
        """``autostart_grace_s``: for so long after a boot Proxmox may still start guests by itself."""
        self._config = config
        self._store = store
        self._clock = clock
        self._limits = limits
        self._autostart_grace_s = autostart_grace_s
        self._guests = GuestBackups(pve, clock)
        self._remote = RemoteRuns({target.name: RemoteHost(runner, SshTarget(
            target.name, target.address, target.user, str(target.key_file), str(target.known_hosts_file),
            target.port, target.timeout_s)) for target in config.targets})
        self._memory = _Memory()

    # --- for people ---------------------------------------------------------------------------

    def run_now(self, window: str, jobs: Sequence[str] = (), *, who: str = '') -> str:
        """Open a window by hand, with all its enabled jobs or only the named ones, also disabled
        ones. Wakes the host. Returns the id of the new window. ``who`` is recorded with it."""
        config = next((one for one in self._config.windows if one.name == window), None)
        if config is None:
            raise Refused(f'There is no backup window named "{window}".',
                          f'There are: {", ".join(one.name for one in self._config.windows) or "none"}.')
        unknown = set(jobs) - {job.name for job in config.jobs}
        if unknown:
            raise Refused(f'The window "{window}" has no job named "{min(unknown)}".',
                          f'Its jobs are: {", ".join(job.name for job in config.jobs)}.')
        if not self._store.durable:
            raise Refused('hostnap cannot write to its disk, so it could not remember which backups it '
                          'has started.', 'Free some space or repair the disk; "hostnap status" shows the '
                          'problem.')
        with self._store.tx() as tx:
            if tx.query_one("SELECT 1 FROM windows WHERE name = ? AND state != 'closed'", window):
                raise Refused(f'The backup window "{window}" is open already.',
                              '"hostnap backup status" shows how far it is.')
            today = datetime.fromtimestamp(tx.now, config.time_zone).date().isoformat()
            number = 1 + tx.query('SELECT count(*) FROM windows WHERE name = ? AND local_date LIKE ?',
                                  window, f'{today}+%')[0][0]
            return self._open(tx, config, f'{today}+{number}', jobs, person=True, who=who)

    def current(self) -> list[Window]:
        """Windows that are open or have a run that is still watched, oldest first."""
        with self._store.read() as tx:
            return _windows(tx, """state != 'closed' OR id IN (SELECT window_id FROM attempts
                                   WHERE ended_at IS NULL)""", 'ORDER BY opened')

    def history(self, limit: int = 30, window: str | None = None) -> list[Window]:
        """The latest windows, newest first, open ones included."""
        with self._store.read() as tx:
            return _windows(tx, "result != 'unseen' AND (?1 IS NULL OR name = ?1)",
                            'ORDER BY opened DESC LIMIT ?2', window, limit)

    def next_opening(self, now: float) -> float | None:
        """When the next window opens by its schedule."""
        return min((window.schedule.next_after(now).start for window in self._config.windows), default=None)

    # --- for the engine -----------------------------------------------------------------------

    def blockers(self, look: Look) -> list[Blocker]:
        """Look at every run, record what is new, open and close windows, and say why the host has
        to stay on. May ask targets, so it must not be called inside a transaction."""
        try:
            return self._keep_books(look)
        except StoreError as problem:
            return [Blocker(Kind.FAULT, 'backup-records', f'The records of the backups cannot be used: '
                                                          f'{problem}')]

    def step(self, look: Look) -> bool:
        """Do the next thing: ask a run to stop, start a check, start a job, or tidy up."""
        if self._memory.looked_at != look.mono:
            self._keep_books(look)
        if not self._store.durable:     # a start that cannot be remembered could be repeated
            return False
        with self._store.read() as tx:
            live = _live(tx)
        acted = self._stop_one(live, look) or self._verify_one(live, look) or self._start_one(look) \
            or self._tidy_one(look)
        return acted or self._memory.hurry

    # --- looking ------------------------------------------------------------------------------

    def _keep_books(self, look: Look) -> list[Blocker]:
        memory = self._memory
        awake = look.phase is Phase.AWAKE
        if memory.listening_since is None or (awake and not memory.awake):
            memory.listening_since = look.mono
        memory.awake, memory.looked_at, memory.ready = awake, look.mono, []
        with self._store.read() as tx:
            live = _live(tx)
            open_windows = tx.query_one("SELECT 1 FROM windows WHERE state != 'closed'") is not None
            due = [window for window in self._config.windows if self._undecided(tx, window) is not None]
        if due and not (self._store.durable and self._clock.synchronised()):
            due = []
        if not live and not open_windows and not due:
            memory.hurry = False
            return []
        sights = {one.id: self._look_at(one, look) for one in live
                  if look.phase in (Phase.AWAKE, Phase.DRAINING, Phase.ASLEEP)}
        with self._store.tx() as tx:
            for window in due:
                self._open_or_miss(tx, window)
            for one in live:
                if one.id in sights:
                    self._record(tx, one, sights[one.id], look)
            for opened in _windows(tx, "state != 'closed'", 'ORDER BY opened'):
                self._advance(tx, opened, look)
            live = _live(tx)
            memory.hurry = bool(memory.ready) or any(
                one.seen != Seen.SILENT and (one.state in (State.STARTING, State.STOPPING)
                                             or _to_be_verified(one)) for one in live)
            return [*(_run_blocker(one) for one in live), *_window_blockers(tx)]

    def _look_at(self, one: Attempt, look: Look) -> Sight:
        """Never raises: whatever goes wrong with one run concerns only that run."""
        if look.phase is Phase.ASLEEP and self._runs_on_the_host(one):
            return Sight(Seen.ENDED, one.run, 'cut_off', 'The host went off before the end of it was seen.')
        guest = self._stopped_guest(one, look)
        if guest is not None:
            return Sight(Seen.ENDED, one.run, 'target_stopped', f'Guest {guest.vmid} was stopped meanwhile.')
        # During a drain every tick counts: a machine that answers again may still be working.
        trouble = self._trouble(one, look, RETRY_S if look.phase is Phase.AWAKE else 0.0)
        if trouble:
            return Sight(Seen.SILENT, one.run, 'never_answered', trouble)
        try:
            sight = self._worker(one).look(one)
        except HostnapError as problem:
            self._note_trouble(one, problem, look)
            text = str(problem)
        except Exception as problem:    # a mistake in hostnap must not hide the other runs
            text = f'The look at it failed ({type(problem).__name__}).'
        else:
            self._answered(one)
            return sight
        return Sight(Seen.SILENT, one.run, 'never_answered', text)

    def _stopped_guest(self, one: Attempt, look: Look) -> GuestState | None:
        """The guest that an attempt runs in, if that guest itself says now that it is stopped."""
        target = self._config.target(one.plan.target)
        return next((guest for guest in look.view.guests or () if target is not None
                     and guest.vmid == target.guest and guest.status == 'stopped'), None)

    def _runs_on_the_host(self, one: Attempt) -> bool:
        target = self._config.target(one.plan.target)
        return one.plan.guest is not None or (target is not None and target.guest is not None)

    def _worker(self, one: Attempt) -> Worker:
        return self._guests if one.plan.kind == VzdumpJob.kind else self._remote

    def _note_trouble(self, one: Attempt, problem: HostnapError, look: Look) -> None:
        """If nobody answered, that holds for everything at the same place, and for a while."""
        about = one.place if isinstance(problem, Unavailable) else one.id
        last = self._memory.trouble.get(about)
        if last is None or look.mono - last.at > HEARD_S:
            # Nobody asked in between, last night for example, or while every job there waited for
            # another. The place may have answered all that time.
            self._memory.trouble_since[about] = look.mono
        self._memory.trouble[about] = _Trouble(str(problem), look.mono)
        self._memory.trouble_since.setdefault(about, look.mono)

    def _answered(self, one: Attempt) -> None:
        """The place gave a usable answer, so its silence is over and a new one would start fresh."""
        self._memory.trouble_since.pop(one.place, None)
        self._memory.trouble_since.pop(one.id, None)

    def _trouble(self, one: Attempt, look: Look, within_s: float = RETRY_S) -> str:
        """What was wrong a moment ago, or '' if it is time to try."""
        found = (self._memory.trouble.get(about) for about in (one.place, one.id))
        return next((trouble.text for trouble in found
                     if trouble is not None and look.mono - trouble.at <= within_s), '')

    # --- recording ----------------------------------------------------------------------------

    def _record(self, tx: Tx, one: Attempt, sight: Sight, look: Look) -> None:
        """What a look means for the attempt. Evidence comes first and limits second: a job that
        ended while hostnap was away has ended, however late that is noticed."""
        if sight.seen is Seen.ENDED:
            if sight.outcome == OK and one.plan.verify and not one.run.get('verify'):
                _save(tx, one, state=State.RUNNING, started_at=one.started_at or one.intent_at,
                      intent_at=tx.now, run={**sight.run, 'verify': True}, seen=Seen.RUNNING, seen_at=tx.now)
                _moved(tx, one)
            else:
                _finish(tx, one, sight)
            return
        same = sight.seen == one.seen
        patience = _PATIENCE.get(sight.seen)
        if patience is not None and same and tx.age(one.seen_at or 0.0) >= patience:
            _finish(tx, one, sight)
            return
        if not same or (patience is None and tx.age(one.seen_at or 0.0) >= SEEN_EVERY_S):
            one = _save(tx, one, seen=sight.seen, seen_at=tx.now)
        if sight.run != one.run:
            one = _save(tx, one, run=sight.run)
        if one.state is State.STARTING and sight.seen in (Seen.RUNNING, Seen.UNPROVEN):
            one = _begun(tx, one, one.intent_at or tx.now)
        if sight.seen in (Seen.RUNNING, Seen.UNPROVEN) and one.state is State.RUNNING:
            _moved(tx, one)
        if one.state is State.LOST or sight.seen is Seen.UNPROVEN:
            return      # nobody waits for it, or it has ended and only its proof may take a while
        # Right after an outage the time that has passed says little: the first looks may fail, and a
        # check of the backup had nobody to start it.
        if self._has_listened(look) or not (sight.seen is Seen.SILENT or _to_be_verified(one)):
            _apply_limits(tx, one)

    def _has_listened(self, look: Look) -> bool:
        """After a start of hostnap or of the host the first looks may fail although all is well."""
        since = self._memory.listening_since
        return since is not None and look.mono - since >= SETTLE_S

    # --- windows ------------------------------------------------------------------------------

    @staticmethod
    def _undecided(tx: Tx, window: WindowConfig) -> Occurrence | None:
        """The latest scheduled time of a window if nothing was decided about it yet. Whatever was decided
        since that time settles it, also for another day: the owner has moved the window meanwhile. And
        one that was opened stays the only one of its day. That it did not open at an earlier time of the
        day settles nothing."""
        latest = window.schedule.latest(tx.now)
        known = tx.query_one(
            """SELECT 1 FROM windows WHERE name = ? AND local_date NOT LIKE '%+%'
               AND (opened >= ? OR (local_date = ? AND result NOT IN ('unseen', 'missed')))""",
            window.name, latest.start, latest.id)
        return latest if known is None else None

    def _open_or_miss(self, tx: Tx, window: WindowConfig) -> None:
        due = self._undecided(tx, window)
        if due is None:
            return
        in_time = tx.now - due.start <= max(window.catch_up_s, ON_TIME_S)
        by_hand = f'Run "hostnap backup run {window.name}"'
        detail = {'window': window.name, 'date': due.id}
        first_sight = tx.query_one("SELECT 1 FROM windows WHERE name = ? AND local_date NOT LIKE '%+%'",
                                   window.name) is None
        # There is at most the note that it did not open at an earlier time of this day.
        tx.execute('DELETE FROM windows WHERE name = ? AND local_date = ?', window.name, due.id)
        if first_sight:
            # Nothing is known from before: a new installation, a new window, or a lost database.
            # In the last case today's jobs may be running, and nothing may be started twice.
            _insert_window(tx, window, due.id, WindowState.CLOSED, 'unseen')
            if in_time:
                tx.event('window-missed', f'hostnap knows the backup window "{window.name}" only since after '
                         f'its time on {due.id}, so it did not open it. {by_hand} if that backup was not '
                         'made.', detail)
        elif in_time:
            self._open(tx, window, due.id, (), person=False)
        else:
            _insert_window(tx, window, due.id, WindowState.CLOSED, 'missed')
            tx.event('window-missed', f'The backup window "{window.name}" of {due.id} did not open: '
                     'hostnap was not running, or could not use its clock or its disk, until it was too '
                     f'late. {by_hand} to make up for it.', detail)

    def _open(self, tx: Tx, window: WindowConfig, local_date: str, only: Sequence[str], *,
              person: bool, who: str = '') -> str:
        """Window, jobs and the wish for the host in one transaction, so that a crash leaves all of
        them or none."""
        jobs = [job for job in window.jobs if (job.name in only if only else job.enabled)]
        chosen = {job.name for job in jobs}
        window_id = _insert_window(tx, window, local_date, WindowState.OPENING, '')
        plans = [(job.name, plan) for job in jobs for plan in _plans(window, job, chosen)]
        for name, plan in plans:
            tx.execute('INSERT INTO attempts (id, window_id, job, handle) VALUES (?, ?, ?, ?)',
                       _attempt_id(name, plan), window_id, name, _encode_handle(plan, {}))
        self._demand(tx, window.name, window.start_deadline_s, person=person)
        opened = f'{who} has opened the backup window "{window.name}"' if who else \
            f'The backup window "{window.name}" has opened'
        tx.event('window-opened', f'{opened} with {len(plans)} '
                 f'{"backup" if len(plans) == 1 else "backups"} to make.',
                 {'window': window.name, 'date': local_date, **({'by': who} if who else {})})
        return window_id

    def _demand(self, tx: Tx, window: str, ttl_s: float, *, person: bool) -> None:
        """Wanted until no job could start any more. Asked once and not on every tick, so that it
        ends by itself when the host cannot be woken."""
        holds.demand(tx, _source(window), f'the backup window "{window}"', explicit=True, person=person,
                     ttl_s=min(ttl_s, DAY_S), limits=self._limits)

    def _advance(self, tx: Tx, window: Window, look: Look) -> None:
        """Everything about an open window that needs no look at a run."""
        waiting = [one for one in window.attempts if one.state is State.WAITING]
        if look.phase is Phase.AWAKE and window.state is WindowState.OPENING:
            tx.execute('UPDATE windows SET state = ? WHERE id = ?', WindowState.WORKING, window.id)
            if waiting:
                _moved(tx, waiting[0])
        elif look.phase in (Phase.ASLEEP, Phase.UNKNOWN) and waiting:
            self._wake_again(tx, window, waiting[0])
        # Retries first: a job that needs one that runs again waits for it, and is not skipped for
        # the first failure.
        if self._retry(tx, window):
            window, = _windows(tx, 'id = ?', '', window.id)
            waiting = [one for one in window.attempts if one.state is State.WAITING]
        live = _live(tx)
        for one in waiting:
            self._consider(tx, window, one, live, look)
        window, = _windows(tx, 'id = ?', '', window.id)
        unfinished = [one for one in window.attempts if one.ended_at is None and one.state is not State.LOST]
        still_waiting = any(one.state is State.WAITING for one in unfinished)
        # While the host is being woken nothing can move. The start deadline ends that.
        stalled = tx.now >= window.lease_until and not (window.state is WindowState.OPENING and still_waiting)
        if not unfinished:
            _close(tx, window, window.attempts, abandoned=False)
        elif stalled and look.phase is not Phase.RESTORING and self._has_listened(look):
            # A recovering host has not yet had a chance to answer for its runs.
            _give_up(tx, unfinished)
            _close(tx, window, _attempts(tx, 'WHERE a.window_id = ?', window.id), abandoned=True)

    def _wake_again(self, tx: Tx, window: Window, one: Attempt) -> None:
        """The host is off and nobody is waking it for this window any more, so it went off in the
        middle of it, for example in a power cut. It is asked for once more, but not again and again:
        somebody may be pressing the power button. Where nothing measures power, a host that went off is
        only known to be out of sight; switching on one that is on after all does no harm."""
        if any(demand.source == _source(window.name) for demand in holds.waiting(tx)):
            return
        asked = tx.query('SELECT count(*) FROM demands WHERE source = ? AND created >= ?',
                         _source(window.name), window.opened)[0][0]
        left_s = one.plan.start_deadline_s - tx.age(window.opened)
        if asked >= WAKES or left_s < holds.MIN_HOLD_S:
            return
        self._demand(tx, window.name, left_s, person=False)
        tx.execute("UPDATE windows SET state = 'opening' WHERE id = ?", window.id)

    def _retry(self, tx: Tx, window: Window) -> bool:
        """A job that ended badly for a reason that may pass may run again, if its owner allows it,
        the window has time left, and no later attempt of the same job is under way. The first
        failure stays on record; the retry is a new attempt with a name of its own, and it waits
        its turn in ``_consider``. True if an attempt was added."""
        config = next((one for one in self._config.windows if one.name == window.name), None)
        if config is None:
            return False
        added = False
        for one in window.attempts:
            if one.state is not State.FAILED or one.outcome not in _TRANSIENT:
                continue
            same = [other for other in window.attempts
                    if (other.job, other.plan.guest, other.plan.target)
                    == (one.job, one.plan.guest, one.plan.target)]
            if same[-1].id != one.id or len(same) > one.plan.retries:
                continue        # a later attempt, or no retry left
            wait_s = one.plan.retry_backoff_s * 2 ** (len(same) - 1)
            if (one.ended_at or tx.now) + wait_s >= window.opened + one.plan.start_deadline_s:
                continue        # the retry would start after the deadline, so it does not happen
            job = next((job for job in config.jobs if job.name == one.job), None)
            if job is None:
                continue        # the owner has taken the job out of the window
            plan = _retry_plan(one, job)
            tx.execute('INSERT INTO attempts (id, window_id, job, handle) VALUES (?, ?, ?, ?)',
                       _attempt_id(one.job, plan), window.id, one.job, _encode_handle(plan, {}))
            added = True
        return added

    def _consider(self, tx: Tx, window: Window, one: Attempt, live: Sequence[Attempt], look: Look) -> None:
        """Can this waiting job start now, later or never?"""
        failed = next((other for other in last_attempts(window.attempts)
                       if other.job in one.plan.needs and other.state in _NOT_OK), None)
        if failed is not None:
            _refuse(tx, one, State.SKIPPED, 'need_failed', f'It needs "{failed.job}", which did not succeed.')
            return
        wait_s = _retry_wait(one, window.attempts)
        if wait_s and tx.now < wait_s:
            text = 'It tries again after a try that ended badly.'
            if text != one.note:
                _save(tx, one, note=text)
            return
        obstacle = self._obstacle(window, one, live, look)
        if obstacle is not None and obstacle.text != one.note:
            one = _save(tx, one, note=obstacle.text)
        if obstacle is not None and obstacle.goes_on:
            _moved(tx, one)
        if tx.age(window.opened) >= one.plan.start_deadline_s:
            _refuse(tx, one, State.FAILED, 'not_started', f'It could not start in time. {one.note}'.rstrip())
        elif self._guest_down_s(one, obstacle, look) >= TARGET_DOWN_S:
            _refuse(tx, one, State.FAILED, 'target_stopped', one.note)
        elif obstacle is not None and obstacle.silent and self._released(one, look):
            _refuse(tx, one, State.FAILED, 'not_started', obstacle.text)
        elif obstacle is None:
            self._memory.ready.append(one.id)

    def _released(self, one: Attempt, look: Look) -> bool:
        """A job whose turn it is, and whose target has given no answer for a good while, is
        released: it fails, and the window goes on to a normal end instead of holding the host to
        its lease. One that still waits for something else is not: its target may answer again by
        the time its turn comes."""
        return look.mono - self._memory.trouble_since.get(one.place, look.mono) >= RELEASE_S

    def _obstacle(self, window: Window, one: Attempt, live: Sequence[Attempt],
                  look: Look) -> _Obstacle | None:
        plan = one.plan
        if look.phase is not Phase.AWAKE:
            return _Obstacle('The host was not ready.')
        for other in last_attempts(window.attempts):
            if other.job in plan.needs and other.state is not State.OK:
                return _Obstacle(f'It waits for "{other.job}".')
        for other in live:
            waited_for = other.state is not State.LOST
            if (other.window, other.job, other.plan.guest, other.plan.target) == (
                    one.window, one.job, plan.guest, plan.target):
                return _Obstacle('Its earlier run has not ended yet, as far as is known.', goes_on=waited_for)
            if other.plan.slot == plan.slot and waited_for:
                return _Obstacle(f'It waits until {other.what} has ended.', goes_on=True)
        if plan.guest is not None and look.view.tasks is None:
            return _Obstacle('Proxmox could not say whether it makes another backup now.')
        proxmox_saves = any(task.get('type') == 'vzdump' for task in look.view.tasks or ())
        if plan.guest is not None and proxmox_saves:
            return _Obstacle('Proxmox makes another backup now.', goes_on=True)
        if plan.guest is not None and self._may_yet_start(plan.guest, look):
            return _Obstacle(f'Guest {plan.guest} is not running, and Proxmox may be about to start it.')
        guest = self._stopped_guest(one, look)
        if guest is not None and guest.lock == 'backup' and proxmox_saves:
            return _Obstacle(f'Guest {guest.vmid} is stopped while it is backed up itself.', goes_on=True)
        if guest is not None:
            return _Obstacle(f'Guest {guest.vmid} is not running.', guest_down=True)
        trouble = self._trouble(one, look)
        return _Obstacle(trouble, silent=True) if trouble else None

    def _may_yet_start(self, vmid: int, look: Look) -> bool:
        """After a boot Proxmox starts guests itself, and it cannot start one that is being backed up: that
        guest would stay down until somebody notices."""
        view = look.view
        if any(guest.vmid == vmid and guest.running for guest in view.guests or ()):
            return False
        return (view.booted_at is None or view.at - view.booted_at < self._autostart_grace_s
                or any(task.get('type') == 'startall' for task in view.tasks or ()))

    def _guest_down_s(self, one: Attempt, obstacle: _Obstacle | None, look: Look) -> float:
        """For how long a stopped guest was all that kept the job from starting. While the host was off,
        or other work came first, the guest may have been down for a good reason: its own backup in mode
        "stop" is one. After that it gets the whole time again."""
        since = self._memory.down_since
        if obstacle is not None and obstacle.guest_down:
            return look.mono - since.setdefault(one.id, look.mono)
        if look.phase is not Phase.AWAKE or look.view.guests is not None:   # else nobody knows
            since.pop(one.id, None)
        return 0.0

    # --- doing --------------------------------------------------------------------------------

    def _stop_one(self, live: Iterable[Attempt], look: Look) -> bool:
        """The intent is the state ``stopping``. Asking again does no harm, and a lost request must
        not leave a job running over its limit. A run whose window gave it up and that is seen
        running is asked to stop too, until it has ended."""
        asked = self._memory.stop_asked
        one = next((one for one in live if (one.state is State.STOPPING
                                            or (one.state is State.LOST and one.seen == Seen.RUNNING))
                    and look.mono - asked.get(one.id, -LOOK_AGAIN_S) >= LOOK_AGAIN_S), None)
        if one is None:
            return False
        asked[one.id] = look.mono
        try:
            self._worker(one).stop(one)
        except Unavailable as problem:
            self._note_trouble(one, problem, look)
        except HostnapError as problem:
            with self._store.tx() as tx:
                _save(tx, one, note=str(problem))
        else:
            self._answered(one)
        return True

    def _verify_one(self, live: Iterable[Attempt], look: Look) -> bool:
        one = next((one for one in live if one.state is State.RUNNING and _to_be_verified(one)
                    and not self._trouble(one, look)), None)
        if one is None:
            return False
        try:
            started = self._worker(one).verify(one)
        except Unavailable as problem:
            self._note_trouble(one, problem, look)
        except HostnapError as problem:
            with self._store.tx() as tx:
                _finish(tx, one, Sight(Seen.ENDED, one.run, 'verify_failed', 'The job ended well, but its '
                                       f'verify command could not be started: {problem}'))
        else:
            self._answered(one)
            with self._store.tx() as tx:
                _save(tx, one, run={**one.run, **started}, intent_at=tx.now)
        return True

    def _start_one(self, look: Look) -> bool:
        """Look around, save the intent, start, save what was started. If the process dies after the
        intent, the next one looks for the run."""
        if not self._memory.ready:
            return False
        attempt_id = self._memory.ready.pop(0)
        with self._store.read() as tx:
            one = _attempts(tx, 'WHERE a.id = ?', attempt_id)[0]
        if one.state is not State.WAITING:      # its window was given up in this very tick
            return False
        worker = self._worker(one)
        try:
            found = worker.prepare(one)
        except (NotReady, Unavailable) as problem:
            self._note_trouble(one, problem, look)
            return True
        except HostnapError as problem:
            with self._store.tx() as tx:
                _refuse(tx, one, State.FAILED, 'start_refused', str(problem))
            return True
        self._answered(one)
        with self._store.tx() as tx:
            one = _save(tx, one, state=State.STARTING, intent_at=tx.now, run=found, note='')
        if not self._store.durable:     # the disk failed meanwhile, so only the memory has the intent
            self._put_back(one, 'hostnap could not save that it was about to start it.')
            return True
        try:
            started = worker.start(one)
        except Unavailable as problem:
            if not problem.sent:
                self._put_back(one, str(problem))
                self._note_trouble(one, problem, look)
            return True
        except HostnapError as problem:
            with self._store.tx() as tx:
                _refuse(tx, one, State.FAILED, 'start_refused', str(problem))
            return True
        with self._store.tx() as tx:
            _begun(tx, _save(tx, one, run={**one.run, **started}, seen=Seen.RUNNING, seen_at=tx.now), tx.now)
        return True

    def _put_back(self, one: Attempt, why: str) -> None:
        """Certainly nothing began, so it may wait for another try."""
        with self._store.tx() as tx:
            _save(tx, one, state=State.WAITING, intent_at=None, run={}, note=why)

    def _tidy_one(self, look: Look) -> bool:
        """The outcome is saved, so its copy on the target can go. Nothing waits for this."""
        with self._store.read() as tx:
            remains = [(one, tx.age(one.ended_at or 0.0)) for one in _attempts(
                tx, "WHERE a.ended_at IS NOT NULL AND a.seen = 'ended'")]
        one, age_s = next(((one, age_s) for one, age_s in remains if not self._trouble(one, look)),
                          (None, 0.0))
        if one is None:
            return False
        if age_s < TIDY_S:
            try:
                self._worker(one).clean_up(one)
            except HostnapError as problem:
                self._note_trouble(one, problem, look)
                return False
            self._answered(one)
        with self._store.tx() as tx:
            _save(tx, one, seen=Seen.TIDIED)
        return True


# --- what is known about a run --------------------------------------------------------------------

_NEVER_STARTED = 'The request to start it never arrived, or was cut off. It was not repeated.'


def _guest(one: Attempt) -> int:
    if one.plan.guest is None:
        raise ValueError('a vzdump attempt without a guest')
    return one.plan.guest


def _handle(one: Attempt) -> Handle:
    return Handle(one.run.get('unit', ''), one.run.get('boot_id', ''), one.plan.service)


def _verify_handle(one: Attempt) -> Handle:
    return Handle(unit_name(f'{one.id}-verify'), one.run.get('verify_boot_id', ''))


def _to_be_verified(one: Attempt) -> bool:
    return bool(one.run.get('verify')) and not one.run.get('verify_boot_id')


def _stopped(one: Attempt) -> str:
    return f'It was stopped at its limit of {format_duration(one.plan.max_runtime_s)}.'


def _vanished(one: Attempt) -> tuple[str, str]:
    """systemd no longer knows a run that did begin."""
    if one.state is State.STOPPING:
        return 'time_limit', _stopped(one)
    return 'outcome_unknown', 'Somebody stopped it, or removed its record; how it ended is not known.'


def _judged(one: Attempt, found: Run) -> tuple[str, str]:
    """Outcome and sentence for a run that has ended."""
    if found.ok:
        return OK, ''
    if found.result == 'skipped':
        return 'condition_not_met', (f'systemd skipped {one.plan.service}, because a condition in its unit '
                                     'file was not met. Nothing was backed up.')
    if found.result == 'busy':
        return 'busy', f'Something else started {one.plan.service} at the same moment. Disable its own timer.'
    if found.result == 'timeout' or one.state is State.STOPPING:
        return 'time_limit', _stopped(one)
    if found.result == 'unfinished':
        return 'killed', (f'{one.plan.service} was stopped before it was done, or it gave systemd no exit '
                          'status, as a service of Type=forking may.')
    if found.exit_code:
        return 'exit_code', f'It ended with exit status {found.exit_code}.'
    return 'killed', f'It was ended from outside ({found.result}).'


# --- opening --------------------------------------------------------------------------------------

def _plans(window: WindowConfig, job: VzdumpJob | CommandJob | UnitJob, chosen: set[str]) -> list[Plan]:
    """One plan for each run. A need that is not part of this window is the owner's own choice."""
    plan = Plan(kind=job.kind, max_runtime_s=job.max_runtime_s, stop_timeout_s=job.stop_timeout_s,
                start_deadline_s=window.start_deadline_s, lease_s=window.lease_s, slot=job.slot,
                retries=job.retries, retry_backoff_s=job.retry_backoff_s,
                needs=tuple(name for name in job.needs if name in chosen))
    if isinstance(job, VzdumpJob):
        return [replace(plan, guest=vmid, storage=job.storage, mode=job.mode, compress=job.compress)
                for vmid in job.guests]
    plan = replace(plan, target=job.target, verify=job.verify or ())
    if isinstance(job, UnitJob):
        return [replace(plan, service=job.unit)]
    return [replace(plan, command=job.command)]


def _attempt_id(job: str, plan: Plan) -> str:
    """Also names the systemd unit, so it is readable, unique, and free of dots."""
    guest = '' if plan.guest is None else f'-{plan.guest}'
    return f'{re.sub("[^A-Za-z0-9_-]", "-", job)}{guest}-{secrets.token_hex(5)}'


def _retry_plan(one: Attempt, job: VzdumpJob | CommandJob | UnitJob) -> Plan:
    """The plan of a retry: what the attempt knew when the window opened, and the program to run
    again as the configuration says it now. The record of the ended attempt does not hold the
    program any more."""
    if isinstance(job, VzdumpJob):
        return one.plan
    command = () if isinstance(job, UnitJob) else job.command
    return replace(one.plan, command=tuple(command), verify=tuple(job.verify or ()))


def _retry_wait(one: Attempt, attempts: Sequence[Attempt]) -> float:
    """The earliest time a retry may start, or 0.0 when nothing of the same job ended before this
    attempt. The wait before the first retry is the backoff, and it doubles with every retry."""
    earlier = [other for other in attempts
               if (other.job, other.plan.guest, other.plan.target)
               == (one.job, one.plan.guest, one.plan.target) and other.ended_at is not None]
    if not earlier:
        return 0.0
    before = max(earlier, key=lambda other: other.ended_at or 0.0)
    return (before.ended_at or 0.0) + before.plan.retry_backoff_s * 2 ** (len(earlier) - 1)


def _source(window: str) -> str:
    return f'backup:{window}'


def _insert_window(tx: Tx, window: WindowConfig, local_date: str, state: WindowState, result: str) -> str:
    window_id = f'w-{secrets.token_hex(8)}'
    hard_stop = tx.now + window.hard_stop_s
    tx.execute('INSERT INTO windows VALUES (?, ?, ?, ?, ?, ?, ?, ?)', window_id, window.name, local_date,
               tx.now, min(tx.now + window.lease_s, hard_stop), hard_stop, state, result)
    return window_id


# --- closing --------------------------------------------------------------------------------------

def _give_up(tx: Tx, attempts: Iterable[Attempt]) -> None:
    for one in attempts:
        if one.state is State.WAITING:
            text = f'The window ended before it could start. {one.note}'.rstrip()
            _refuse(tx, one, State.FAILED, 'not_started', text)
        elif one.state in _STARTED:
            _lose(tx, one, 'The window ended before it was known how the job went.')


def _close(tx: Tx, window: Window, attempts: Sequence[Attempt], *, abandoned: bool) -> None:
    last = last_attempts(attempts)
    good = sum(one.state is State.OK for one in last)
    if good == len(last):
        result, cause = 'ok', 'window-closed'
    elif abandoned:
        result, cause = 'abandoned', 'window-abandoned'
    elif good:
        result, cause = 'partial', 'window-partial'
    else:
        result, cause = 'failed', 'window-failed'
    name = f'The backup window "{window.name}" of {window.local_date.partition("+")[0]}'
    if result == 'ok':
        text = f'{name} has ended. {"The backup was" if good == 1 else f"All {good} backups were"} made.'
    else:
        bad = [f'{one.what} ({one.state})' for one in last if one.state is not State.OK]
        text = f'{name} has ended with {good} of {len(last)} backups made. Not made: {", ".join(bad)}.'
    tx.execute("UPDATE windows SET state = 'closed', result = ? WHERE id = ?", result, window.id)
    tx.event(cause, text, {'window': window.name, 'date': window.local_date, 'result': result})
    if tx.query_one("SELECT 1 FROM windows WHERE name = ? AND state != 'closed'", window.name) is None:
        for demand in holds.live_demands(tx):
            if demand.source == _source(window.name):
                holds.withdraw(tx, demand.id)


# --- one attempt in the store ---------------------------------------------------------------------

def _encode_handle(plan: Plan, run: Mapping[str, Any]) -> str:
    return encode({'plan': asdict(plan), 'run': dict(run)})


def _save(tx: Tx, one: Attempt, **changes: Any) -> Attempt:
    """Save some fields and return the attempt as it is now."""
    changed = replace(one, **changes)
    tx.execute("""UPDATE attempts SET state = ?, handle = ?, intent_at = ?, started_at = ?, ended_at = ?,
                      seen = ?, seen_at = ?, outcome = ?, proof = ?, note = ? WHERE id = ?""",
               changed.state, _encode_handle(changed.plan, changed.run), changed.intent_at,
               changed.started_at, changed.ended_at, changed.seen, changed.seen_at, changed.outcome,
               changed.proof, changed.note, one.id)
    return changed


def _detail(one: Attempt) -> dict[str, Any]:
    return {'window': one.window, 'job': one.job, 'attempt': one.id, 'run': one.run_key,
            'outcome': one.outcome}


def _begun(tx: Tx, one: Attempt, at: float) -> Attempt:
    one = _save(tx, one, state=State.RUNNING, started_at=at)
    _moved(tx, one)
    tx.event('job-started', f'{_capital(one.what)} has started.', _detail(one))
    return one


def _finish(tx: Tx, one: Attempt, sight: Sight) -> None:
    """The run is over. Its window has already counted a lost one, so that stays lost, and what
    became of it is added."""
    was_lost = one.state is State.LOST
    good = sight.outcome == OK
    state = State.LOST if was_lost else State.OK if good else State.FAILED
    one = _save(tx, one, state=state, started_at=one.started_at or (one.intent_at if good else None),
                ended_at=tx.now, plan=one.plan.without_commands(), run=sight.run, outcome=sight.outcome,
                proof=sight.proof, note=sight.text, seen=Seen.ENDED if one.run.get('unit') else Seen.TIDIED,
                seen_at=tx.now)
    if was_lost:
        end = 'It ended well after all, but too late to count.' if good else sight.text
        tx.event('job-settled', f'hostnap had given up waiting for {one.what}. Now it is known: {end}',
                 _detail(one))
        return
    _moved(tx, one)
    if good:
        proof = ' and verified' if sight.proof == VERIFIED else ''
        tx.event('job-ok', f'{_capital(one.what)} was made{proof}. {sight.text}'.rstrip(), _detail(one))
    else:
        tx.event('job-failed', f'{_capital(one.what)} failed. {sight.text}', _detail(one))


def _refuse(tx: Tx, one: Attempt, state: State, outcome: str, note: str) -> None:
    """It will not run in this window. Certainly nothing was started."""
    one = _save(tx, one, state=state, plan=one.plan.without_commands(), run={}, ended_at=tx.now,
                outcome=outcome, note=note, seen=Seen.TIDIED)
    _moved(tx, one)
    if state is State.SKIPPED:
        tx.event('job-skipped', f'{_capital(one.what)} was skipped. {note}', _detail(one))
    else:
        tx.event('job-failed', f'{_capital(one.what)} was not made. {note}', _detail(one))


def _lose(tx: Tx, one: Attempt, why: str) -> None:
    """Nobody waits for it any more. Without an end it is still watched."""
    one = _save(tx, one, state=State.LOST, plan=one.plan.without_commands(), note=why)
    _moved(tx, one)
    hold = 'While nobody answers, the host stays on for it only for a limited time.' \
        if one.seen == Seen.SILENT else 'If it still runs, the host stays on until it has ended.'
    tx.event('job-lost', f'hostnap gave up waiting for {one.what}. {why} {hold}', _detail(one))


def _apply_limits(tx: Tx, one: Attempt) -> None:
    plan = one.plan
    decided_s = tx.age(one.intent_at or 0.0)
    if one.seen == Seen.SILENT and tx.age(one.seen_at or 0.0) >= plan.lease_s:
        # Whatever else goes on in the window: the jobs behind it must not wait for its other limits.
        _lose(tx, one, f'{_capital(one.place)} has stopped answering.')
    elif one.state is State.STARTING:   # one that nobody knows is settled sooner, see ``_PATIENCE``
        if one.seen != Seen.ABSENT and decided_s >= plan.max_runtime_s + plan.stop_timeout_s:
            _lose(tx, one, 'It could not be found out whether it ever started.')
    elif one.state is State.STOPPING:
        if decided_s >= plan.stop_timeout_s:
            late = f'It did not stop within {format_duration(plan.stop_timeout_s)}.'
            _lose(tx, one, f'{late} {one.note}'.rstrip())
    else:
        verifying = bool(one.run.get('verify'))
        limit_s = VERIFY_S if verifying else plan.max_runtime_s
        if (decided_s if verifying else tx.age(one.started_at or 0.0)) >= limit_s:
            one = _save(tx, one, state=State.STOPPING, intent_at=tx.now)
            _moved(tx, one)
            tx.event('job-stopping', f'{_capital(one.what)} has reached its limit of '
                     f'{format_duration(limit_s)} and is asked to stop.', _detail(one))


def _moved(tx: Tx, one: Attempt) -> None:
    """Something moved, so the window of this attempt may hold the host for its full lease again, but
    never beyond its hard stop."""
    until = tx.now + one.plan.lease_s
    tx.execute("UPDATE windows SET lease_until = min(hard_stop, ?) WHERE id = ? AND state != 'closed' "
               'AND lease_until < ?', until, one.window_id, until - SEEN_EVERY_S)


# --- reading --------------------------------------------------------------------------------------

def _attempts(tx: Tx, where: str, *params: Any) -> list[Attempt]:
    """In the order in which they were planned."""
    return [_attempt(row) for row in tx.query(
        f"""SELECT a.*, w.name AS window FROM attempts a JOIN windows w ON w.id = a.window_id
            {where} ORDER BY w.opened, a.rowid""", *params)]


def _live(tx: Tx) -> list[Attempt]:
    """Every run that is not known to have ended, whatever became of its window."""
    return _attempts(tx, "WHERE a.ended_at IS NULL AND a.state != 'waiting'")


def last_attempts(attempts: Sequence[Attempt]) -> list[Attempt]:
    """The last attempt of each run of one window, in the order in which they were made. A retry
    speaks for the job it tries again; the first failure stays on record beside it."""
    last: dict[tuple[str, int | None, str], Attempt] = {}
    for one in attempts:
        last[(one.job, one.plan.guest, one.plan.target)] = one
    return list(last.values())


def _attempt(row: sqlite3.Row) -> Attempt:
    try:
        handle = decode(row['handle'])
        plan, run = Plan.parse(handle['plan']), dict(handle['run'])
    except (ValueError, TypeError, KeyError):
        # Nobody can say how such a run is, so it is given up in the usual way and in the usual time.
        plan, run = Plan(), {}
    return Attempt(row['id'], row['window_id'], row['window'], row['job'], State(row['state']), plan, run,
                   row['intent_at'], row['started_at'], row['ended_at'], row['seen'], row['seen_at'],
                   row['outcome'], row['proof'], row['note'])


def _windows(tx: Tx, where: str, order: str, *params: Any) -> list[Window]:
    return [Window(row['id'], row['name'], row['local_date'], row['opened'], row['lease_until'],
                   row['hard_stop'], WindowState(row['state']), row['result'],
                   tuple(_attempts(tx, 'WHERE a.window_id = ?', row['id'])))
            for row in tx.query(f'SELECT * FROM windows WHERE {where} {order}', *params)]


# --- reasons to stay on ---------------------------------------------------------------------------

def _run_blocker(one: Attempt) -> Blocker:
    detail = {'attempt': one.id, 'window': one.window, 'job': one.job, 'run': one.run_key}
    if one.seen == Seen.SILENT:
        # Each silence has a clock of its own: the machine may have been working in between.
        return Blocker(Kind.FAULT, f'backup-silent:{one.id}:{one.seen_at or 0.0:.0f}',
                       f'It is not known whether {one.what} has ended, because {one.place} does not answer.',
                       detail)
    late = ', although its window has given it up' if one.state is State.LOST else ''
    return Blocker(Kind.JOB, f'backup:{one.id}', f'{_capital(one.what)} is running{late}.', detail)


def _window_blockers(tx: Tx) -> list[Blocker]:
    """The window's own hold. It ends by itself, also if nothing in this module worked any more."""
    found = []
    for window in _windows(tx, "state != 'closed' AND lease_until > ?", 'ORDER BY opened', tx.now):
        runs = last_attempts(window.attempts)      # a retry is the same backup, not one more
        left = sum(one.ended_at is None and one.state is not State.LOST for one in runs)
        text = (f'The backup window "{window.name}" is open: {left} of {len(runs)} backups are '
                'not finished yet.')
        found.append(Blocker(Kind.JOB, f'backup-window:{window.id}', text,
                             {'window': window.name, 'date': window.local_date}, window.lease_until))
    return found


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]
