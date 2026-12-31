"""On-demand guests that have fallen idle are asked to shut down.

An on-demand guest counts as use for as long as it runs. One that somebody started and then forgot
would keep the host on for ever. This part measures the traffic of every on-demand guest that the
configuration gives an ``idle_stop_s`` for, and asks a guest to shut down once it has had no traffic
above its limit, no console, no claim, no wish, no connection and no use through a wake front for
that long. It asks once per idle run, by ACPI and never by force.

Every reading that says nothing resets the idle clock: the first sample, a gap that is too long, a
counter or an uptime that goes backwards, a task list that cannot be read. Uncertainty means "leave
it running". A guest that a claim started is left to the claim's own tidy-up, and a guest that is
already shutting down is never asked a second time.

The intent is saved before the request, and its end is learned from the guest itself, so a crash at
any moment leaves nothing half done. A guest that does not go is tried again with growing pauses for
about a day; hostnap tells you at the first failure and at the end, and then leaves the guest to
you.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import Enum
from typing import Any

from .claims import (
    RETRY_S,
    STOP_MARGIN_S,
    UNSENT_S,
    began,
    guests_in_backup,
    guests_of_jobs,
    is_same_start,
    live,
    stop_key,
)
from .config import BackupConfig, GuestConfig, HostConfig
from .fronts.service import guest_key
from .holds import live_demands
from .hooks import HookFailed, HookPassed, HookRunner
from .model import KEEP_AWAKE_TAG, Blocker, GuestState, HookMoment, Mode, Role
from .parts import Look
from .pve import PveClient, Rejected, Unavailable
from .store import Store, Tx

_STOP_TASKS = frozenset({'qmshutdown', 'vzshutdown', 'qmstop', 'vzstop', 'hastop'})
_INTENTS = 'idle-stop:'     # prefix of the meta key that holds a guest's ``_Intent``


@dataclass(frozen=True)
class GuestIdle:
    """What was measured of one guest that this policy may stop. Replaced as a whole on every tick
    that the part runs; any thread may read it."""
    vmid: int
    name: str
    rate: float | None        # bytes per second, both directions together; None until measured
    idle_s: float | None      # for how long the traffic has been below the limit; None while unknown
    window_s: float           # how long that must be before hostnap asks it to shut down
    state: str                # 'busy', 'idle' or 'asked'
    why: str                  # why it keeps running, as the end of a sentence; empty when it is quiet


class _Progress(Enum):
    IDLE = 'idle'       # nothing to do before the next ordinary tick
    SOON = 'soon'       # something is on its way
    ACTED = 'acted'     # the one side effect of this tick is used up


@dataclass(frozen=True)
class _Traffic:
    at: float           # monotonic
    counters: tuple[int, int] | None  # netin and netout, in bytes
    rate: float | None          # bytes per second over the gap; None while unknown
    quiet_since: float | None
    uptime: int | None
    busy: bool = False  # above the limit since the look before, or the reading says nothing
    used: bool = False  # the reading itself shows use: traffic above the limit, or use through a front


@dataclass(frozen=True)
class _Asked:
    """A request of this process. Kept in memory: after a restart it is looked up or repeated."""
    at: float           # monotonic


@dataclass(frozen=True)
class _Pause:
    until: float        # monotonic
    failures: int       # so far; a request that never left does not count


@dataclass(frozen=True)
class _Intent:
    """That hostnap asked a guest to shut down. It holds no times that move with a clock; ``began``
    tells the start of the guest from a later one by somebody else: see the function of that name.
    ``tries`` counts the asks of this idle run, and survives a restart, so that the hook of the
    before-stop moment knows one ask from the next."""
    reported: bool = False            # somebody was told that the stop did not work
    began: tuple[float, float] | None = None
    given_up: bool = False            # every try was made, and the guest is left to its owner
    tries: int = 0                    # asks of this idle run, one more than the last attempt number


@dataclass(frozen=True)
class _Tick:
    """What one step decides from."""
    look: Look
    wanted: frozenset[int]            # guests that a live claim names
    in_backup: frozenset[int] | None  # guests a backup job works in; None: it could be any
    wished: frozenset[int]            # guests that a client of a front still waits for

    def task_runs(self, vmid: int) -> bool:
        return any(task['id'] == str(vmid) and task['type'] in _STOP_TASKS
                   for task in self.look.view.tasks or ())


class IdleStops:
    """The engine's part (``parts.Part``). Only the engine's thread may call it."""

    name = 'idle-stops'

    def __init__(self, store: Store, pve: PveClient, host: HostConfig, backup: BackupConfig, *,
                 visited: Callable[[int], bool] = lambda vmid: False,
                 used_since: Callable[[int, float], bool] = lambda vmid, moment: False,
                 hooks: HookRunner | None = None) -> None:
        """``visited``: is a connection open to this guest through a wake front? One that is silent
        does not show in the guest's traffic. ``used_since``: was this guest used through a front
        after the given monotonic moment? ``hooks``: the owner's own programs at the fixed moments;
        without them the guest is asked to shut down without asking."""
        self._store = store
        self._pve = pve
        self._host = host
        self._visited = visited
        self._used_since = used_since
        self._hooks = hooks
        self._guests_of_jobs = guests_of_jobs(backup)
        self._traffic: dict[int, _Traffic] = {}
        self._asked: dict[int, _Asked] = {}
        self._pauses: dict[int, _Pause] = {}
        self._told: set[int] = set()   # guests that observe mode told they would have been asked
        self.idle: tuple[GuestIdle, ...] = ()   # replaced as a whole; any thread may read it

    def blockers(self, look: Look) -> list[Blocker]:
        """Nothing outside is touched. A running on-demand guest keeps the host on by itself, so
        this part only moves its own work while the host is on."""
        return []

    def step(self, look: Look) -> bool:
        planned = [(guest, window) for guest in self._host.guests
                   if guest.role is Role.ON_DEMAND and (window := guest.idle_stop_s) is not None]
        if not planned or not self._store.durable:
            return False    # the policy is off, and nothing may be stopped that could be forgotten
        self._watch_traffic(look)
        with self._store.read() as tx:
            demands = {one.id for one in live_demands(tx)}
            tick = _Tick(look, _wanted(tx), self._in_backup(tx),
                         frozenset(guest.vmid for guest, _ in planned if _wished(tx, guest.vmid, demands)))
            intents: dict[int, _Intent] = {}
            for config, _ in planned:
                intent = _load_intent(tx, config.vmid)
                if intent is not None:
                    intents[config.vmid] = intent
        seen = {guest.vmid: guest for guest in look.view.guests or ()}
        self._report(planned, seen, tick, intents)
        if look.mode is not Mode.ARMED:
            self._observe(planned, seen, tick)
            return False    # observe mode asks nothing and sends nothing
        soon = False
        for config, window in planned:
            guest = seen.get(config.vmid)
            if guest is None:
                if look.view.guests is not None:
                    self._forget(config.vmid)    # it is not in the look any more; its run is over
                continue
            if guest.status == 'stopped':
                self._forget(config.vmid)
                progress = self._settled(guest.vmid, 'is stopped.') if guest.vmid in intents \
                    else _Progress.IDLE
            elif guest.status == 'running':
                progress = self._step_guest(guest, config, window, tick, intents.get(guest.vmid))
            else:
                progress = _Progress.IDLE
            if progress is _Progress.ACTED:
                return True
            soon = soon or progress is _Progress.SOON
        return soon

    # -- one guest ------------------------------------------------------------------------------

    def _step_guest(self, guest: GuestState, config: GuestConfig, window: float, tick: _Tick,
                    intent: _Intent | None) -> _Progress:
        """One guest that runs and has an idle window."""
        if intent is not None and intent.began is not None \
                and not is_same_start(intent.began, began(tick.look, guest)):
            return self._settled(guest.vmid, 'runs under a new boot.')   # somebody has started it anew
        if intent is not None and not self._is_stopping(guest, intent, tick) and self._in_use(guest, tick):
            return self._settled(guest.vmid, 'is in use again.')   # the idle run is over; a new one may ask
        if intent is not None and intent.given_up:
            return _Progress.IDLE    # every try was made; the guest is left to its owner, and its end
                                     # is learned from the guest itself, as above
        if self._is_stopping(guest, intent, tick):
            if not self._took_too_long(guest, config, tick):
                return _Progress.SOON
            return self._failed(guest, f'{self._called(guest)} was asked to, but did not shut down.',
                                tick)
        if self._is_paused(guest.vmid, tick) or self._why_busy(guest, config, tick):
            return _Progress.IDLE
        traffic = self._traffic[guest.vmid]
        if traffic.quiet_since is None or tick.look.mono - traffic.quiet_since < window:
            return _Progress.IDLE    # the window has not run, and the clock starts anew with every
                                     # reading that says nothing
        return self._ask(guest, config, tick, self._asks(guest.vmid, intent))

    def _asks(self, vmid: int, intent: _Intent | None) -> int:
        """The number that tells this ask from the next one: the count of the tries so far. It
        lives in the pauses of this process, and in the intent where a restart cannot lose it."""
        if vmid in self._pauses:
            return self._pauses[vmid].failures
        return intent.tries if intent is not None else 0

    def _ask(self, guest: GuestState, config: GuestConfig, tick: _Tick, asks: int) -> _Progress:
        """The owner's program first, then save the intent, then ask once. Never by force."""
        vmid = guest.vmid
        traffic = self._traffic[vmid]
        if self._hooks is not None:
            # A verdict is for one ask of one idle run. The run is told by the moment the guest fell
            # quiet: when somebody used the guest after the program passed, the next run has another
            # moment, and the program runs again. After a restart the moment is another one as well.
            run = int((traffic.quiet_since or 0.0) * 10)
            verdict = self._hooks.step(HookMoment.BEFORE_STOP, vmid, f'idle:{vmid}', run * 100 + asks % 100)
            if isinstance(verdict, HookFailed):
                return self._failed(guest, verdict.reason, tick)   # as a request that was refused
            if not isinstance(verdict, HookPassed) or verdict.ran:
                return _Progress.SOON        # one program ran: the ask is in the next tick
        with self._store.tx() as tx:
            if vmid in _wanted(tx):
                return _Progress.IDLE    # a claim arrived since this tick read the claims; it wins
            intent = _load_intent(tx, vmid) or _Intent()
            tx.put(_intent_key(vmid), asdict(replace(intent, began=began(tick.look, guest),
                                                     tries=asks + 1)))
            tx.event('guest-idle-stop',
                     f'{self._called(guest)} has not been used for '
                     f'{_span(tick.look.mono - (traffic.quiet_since or 0.0))} and is asked to shut down.',
                     {'guest': vmid})
        try:
            self._pve.shutdown_guest(vmid, guest.type, config.stop_timeout_s)
        except Rejected as error:
            return self._failed(guest, str(error), tick)
        except Unavailable as error:
            if not error.sent:
                self._put_off(vmid, tick)
                return _Progress.ACTED
        self._asked[vmid] = _Asked(tick.look.mono)
        return _Progress.ACTED

    def _failed(self, guest: GuestState, problem: str, tick: _Tick) -> _Progress:
        """The guest did not go, or the request was refused. The cause may be brief, so it is tried
        again later. Somebody is told at once, and again when hostnap gives up."""
        vmid = guest.vmid
        self._asked.pop(vmid, None)
        failures = self._pauses[vmid].failures + 1 if vmid in self._pauses else 1
        given_up = failures > len(RETRY_S)
        if not given_up:
            self._pauses[vmid] = _Pause(tick.look.mono + RETRY_S[failures - 1], failures)
        with self._store.tx() as tx:
            intent = _load_intent(tx, vmid)
            told = intent is not None and intent.reported
            # The giving up is remembered, so that a restart does not ask the guest again: the
            # owner has been told, and hostnap leaves it to them until the guest goes or begins anew.
            # The count of tries stands in the intent, so that a restart tells one ask from the next.
            tx.put(_intent_key(vmid), asdict(replace(intent or _Intent(), reported=True,
                                                     given_up=given_up or (intent is not None
                                                                            and intent.given_up),
                                                     tries=failures)))
            if given_up or not told:
                what_next = 'hostnap leaves it to you now.' if given_up else 'hostnap tries again later.'
                tx.event('guest-stop-failed', f'{problem} {what_next}',
                         {'guest': vmid, 'final': given_up, 'key': stop_key(vmid)})
        return _Progress.ACTED

    def _settled(self, vmid: int, what: str) -> _Progress:
        """The guest is not running any more, or runs under a new boot: it is not hostnap's trouble
        any more. Somebody who was told of it hears that it is over, and the hook records of this
        idle stop go with it."""
        self._forget(vmid)
        with self._store.tx() as tx:
            intent = _load_intent(tx, vmid)
            if intent is None:
                if self._hooks is not None:
                    self._hooks.forget(tx, None, f'idle:{vmid}')
                return _Progress.IDLE
            tx.delete(_intent_key(vmid))
            if self._hooks is not None:
                self._hooks.forget(tx, None, f'idle:{vmid}')
            if intent.reported:
                tx.event('fault-cleared', f'This is over: {self._called(vmid)} {what}',
                         {'key': stop_key(vmid), 'guest': vmid})
        return _Progress.ACTED

    def _forget(self, vmid: int) -> None:
        """All this process remembers of one run of a guest. The next run starts with a full set of
        tries."""
        self._asked.pop(vmid, None)
        self._pauses.pop(vmid, None)

    def _in_use(self, guest: GuestState, tick: _Tick) -> bool:
        """A sign that the guest is used again: traffic above its limit in the last reading, a
        connection open through a front, or a live claim. A reading that says nothing is no sign."""
        traffic = self._traffic.get(guest.vmid)
        return bool(traffic and traffic.used) or self._visited(guest.vmid) or guest.vmid in tick.wanted

    def _is_stopping(self, guest: GuestState, intent: _Intent | None, tick: _Tick) -> bool:
        """Also true for a request from before a restart, which only Proxmox remembers. Then the
        intent of this part is what says that the stop task it sees is its own; without one, a stop
        task is the owner's, and ``_why_busy`` already says that a task is open."""
        vmid = guest.vmid
        if vmid not in self._asked and intent is not None and tick.task_runs(vmid):
            self._asked[vmid] = _Asked(tick.look.mono)
        return vmid in self._asked

    def _took_too_long(self, guest: GuestState, config: GuestConfig, tick: _Tick) -> bool:
        asked = self._asked[guest.vmid]
        return tick.look.mono - asked.at > config.stop_timeout_s + STOP_MARGIN_S

    def _is_paused(self, vmid: int, tick: _Tick) -> bool:
        pause = self._pauses.get(vmid)
        return pause is not None and tick.look.mono < pause.until

    def _put_off(self, vmid: int, tick: _Tick) -> None:
        """The request did not leave this machine. The pause gives the other guests their turn."""
        failures = self._pauses[vmid].failures if vmid in self._pauses else 0
        self._pauses[vmid] = _Pause(tick.look.mono + UNSENT_S, failures)

    def _why_busy(self, guest: GuestState, config: GuestConfig, tick: _Tick) -> str:
        """Why a guest that may be shut down counts as in use, or says nothing about it: the end of
        a sentence that begins with the guest. Empty if nothing speaks against the stop."""
        if guest.lock:
            return f'it is locked by Proxmox ({guest.lock}).'
        if tick.in_backup is None or guest.vmid in tick.in_backup:
            return 'a backup job may be at work in it.'
        if tick.look.view.tasks is None:
            return 'the tasks of the host cannot be read.'
        if any(task['id'] == str(guest.vmid) for task in tick.look.view.tasks):
            return 'a console or a Proxmox task is open for it.'
        if KEEP_AWAKE_TAG in (tag.lower() for tag in guest.tags):
            return f'it has the tag "{KEEP_AWAKE_TAG}" in Proxmox.'
        if self._visited(guest.vmid):
            return 'a connection to it is open through a wake front.'
        if guest.vmid in tick.wanted:
            return 'a claim names it.'
        if guest.vmid in tick.wished:
            return 'a client of a front still waits for it.'
        traffic = self._traffic.get(guest.vmid)
        if traffic is None:
            return 'hostnap has not measured its traffic yet.'
        if traffic.used:
            return 'its network traffic or a wake front says that it is in use.'
        if traffic.busy:
            return 'the last reading of its network traffic says nothing, so it may be in use.'
        if traffic.counters is None:
            return 'Proxmox does not say how much network traffic it has, so it may be in use.'
        if traffic.quiet_since is None:
            return 'hostnap measures its network traffic first.'
        return ''

    # -- memory of this process and of the disk --------------------------------------------------

    def _watch_traffic(self, look: Look) -> None:
        seen: dict[int, _Traffic] = {}
        for guest in look.view.guests or ():
            config = self._host.guest(guest.vmid)
            if guest.running and config is not None and config.role is Role.ON_DEMAND \
                    and config.idle_stop_s is not None:
                seen[guest.vmid] = self._measured(guest, config, look.mono)
        if look.view.guests is not None:
            self._traffic = seen

    def _measured(self, guest: GuestState, config: GuestConfig, mono: float) -> _Traffic:
        """It is quiet for as long as the traffic has been below the guest's limit, without a gap in
        the samples, without a sign that the guest began anew, and without a use through a front."""
        last = self._traffic.get(guest.vmid)
        counters = None if guest.netin is None or guest.netout is None else (guest.netin, guest.netout)
        if last is None or last.counters is None or counters is None:
            return _Traffic(mono, counters, None, None, guest.uptime_s)
        passed_s = mono - last.at
        received = counters[0] - last.counters[0]
        sent = counters[1] - last.counters[1]
        if passed_s < 0 or received < 0 or sent < 0 or _uptime_fell(guest, last):
            return _Traffic(mono, counters, None, None, guest.uptime_s, busy=True)
        rate = (received + sent) / passed_s if passed_s else None
        if self._used_since(guest.vmid, last.at):
            return _Traffic(mono, counters, rate, None, guest.uptime_s, busy=True, used=True)
        if rate is None:
            if received or sent:
                return _Traffic(mono, counters, None, None, guest.uptime_s, busy=True)
            # A repeated look gives no new rate and adds no time to the known idle window.
            return replace(last, rate=None, uptime=guest.uptime_s)
        if rate > config.traffic_limit:
            return _Traffic(mono, counters, rate, None, guest.uptime_s, busy=True, used=True)
        if passed_s > self._host.sleep.sample_max_age_s:
            return _Traffic(mono, counters, rate, None, guest.uptime_s, busy=True)
        return _Traffic(mono, counters, rate, last.at if last.quiet_since is None else last.quiet_since,
                        guest.uptime_s)

    def _in_backup(self, tx: Tx) -> frozenset[int] | None:
        return guests_in_backup(tx, self._guests_of_jobs)

    def _observe(self, planned: Sequence[tuple[GuestConfig, float]], seen: Mapping[int, GuestState],
                 tick: _Tick) -> None:
        """In observe mode hostnap asks nothing. It tells once per idle run what it would have done,
        so that the owner can see whether the window is right. Only use or the end of the run ends
        what hostnap said, as in armed mode."""
        for vmid in list(self._told):
            guest = seen.get(vmid)
            if guest is None or not guest.running or self._in_use(guest, tick):
                self._told.discard(vmid)
        for config, window in planned:
            guest = seen.get(config.vmid)
            traffic = self._traffic.get(config.vmid)
            if guest is None or not guest.running or config.vmid in self._told or traffic is None \
                    or traffic.quiet_since is None or tick.look.mono - traffic.quiet_since < window \
                    or self._why_busy(guest, config, tick):
                continue
            self._told.add(config.vmid)
            with self._store.tx() as tx:
                tx.event('would-idle-stop',
                         f'{self._called(guest)} would have been asked to shut down now: it has not been '
                         f'used for {_span(tick.look.mono - traffic.quiet_since)}. hostnap only observes.',
                         {'guest': config.vmid})

    def _report(self, planned: Sequence[tuple[GuestConfig, float]], seen: Mapping[int, GuestState],
                tick: _Tick, intents: Mapping[int, _Intent]) -> None:
        """What was measured of every guest of this policy that runs, for the status page."""
        found = []
        for config, window in planned:
            guest = seen.get(config.vmid)
            if guest is None or not guest.running:
                continue
            traffic = self._traffic.get(config.vmid)
            why = '' if config.vmid in intents else self._why_busy(guest, config, tick)
            state = 'busy' if why else 'idle'
            if config.vmid in intents:
                state = 'asked'
            found.append(GuestIdle(
                config.vmid, config.name or guest.name, traffic.rate if traffic else None,
                None if traffic is None or traffic.quiet_since is None
                else tick.look.mono - traffic.quiet_since,
                window, state, why))
        self.idle = tuple(found)

    def _called(self, guest: GuestState | int) -> str:
        vmid = guest if isinstance(guest, int) else guest.vmid
        config = self._host.guest(vmid)
        name = (config.name if config else '') or ('' if isinstance(guest, int) else guest.name)
        return f'Guest {vmid} ({name})' if name else f'Guest {vmid}'


# -- the rows and the small helpers that claims and the fronts leave for this part -----------------

def _intent_key(vmid: int) -> str:
    return f'{_INTENTS}{vmid}'


def _load_intent(tx: Tx, vmid: int) -> _Intent | None:
    saved: dict[str, Any] = tx.get(_intent_key(vmid), None) or {}
    if not saved:
        return None
    began = saved.get('began')
    return _Intent(bool(saved.get('reported')),
                   None if began is None else (float(began[0]), float(began[1])),
                   bool(saved.get('given_up')),
                   int(saved.get('tries', 0)))


def _wanted(tx: Tx) -> frozenset[int]:
    """Guests that a live claim names. The claim's own tidy-up looks after them."""
    return frozenset(status.claim.guest for status in live(tx)
                     if status.claim.guest is not None and status.claim.state != 'queued')


def _wished(tx: Tx, vmid: int, demands: set[str]) -> bool:
    """Is a client of a front still waiting for this guest? Its demand has not ended yet."""
    wish = tx.get(guest_key(vmid))
    return bool(wish) and 'failed' not in wish and wish['demand'] in demands


def _span(seconds: float) -> str:
    """An idle time as people say it. It is a minute at least."""
    minutes = round(seconds / 60)
    if minutes < 120:
        return f'{minutes} minutes'
    return f'{minutes / 60:.1f} hours'.replace('.0 ', ' ')


def _uptime_fell(guest: GuestState, last: _Traffic) -> bool:
    return guest.uptime_s is not None and last.uptime is not None and guest.uptime_s < last.uptime
