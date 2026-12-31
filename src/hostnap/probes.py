"""Reasons to stay awake that come from the host itself: its guests and their traffic, its tasks,
its cluster, its power, and the owner's own checks.

Every check runs in every tick and reports all it finds; none hides another, not even by
crashing. Nothing here decides anything. The kind of a finding says what it is worth: use and
danger hold the host for as long as they last, and whatever is broken is a fault, which the
engine passes over after a while.

While the host is off, switching on or switching off, only its power is judged. That it does not
answer then is no fault.
"""
from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from itertools import chain
from typing import Any

from .config import CheckConfig, GuestConfig, HostConfig, format_bytes, format_duration
from .model import (
    KEEP_AWAKE_TAG,
    Blocker,
    GuestState,
    HostnapError,
    HostView,
    Kind,
    Mode,
    Phase,
    Power,
    Role,
)
from .parts import Look
from .ports import Finished, Runner
from .power import ApiAnswer, PowerPanel, PowerView
from .pve import PveView

WAKE_UNPROVEN = 'wake-unproven'   # the one finding that a drill has to pass over: it is the cure

HOST_IS_UP = frozenset({Phase.AWAKE, Phase.DRAINING, Phase.RESTORING})
CONSOLES = frozenset({'vncproxy', 'vncshell', 'termproxy', 'spiceproxy', 'spiceshell'})
GUEST_SWITCHING = frozenset({'qmstart', 'qmshutdown', 'vzstart', 'vzshutdown'})
CLONES = frozenset({'qmclone', 'vzclone'})
UNFINISHED = frozenset({'clone', 'create'})      # locks of a guest that is only being made
TASK_WORDS = {'vzdump': 'a backup', 'qmigrate': 'a migration', 'vzmigrate': 'a migration',
              'qmclone': 'a clone', 'vzclone': 'a clone', 'qmrestore': 'a restore', 'vzrestore': 'a restore'}

MEASURE_S = 50.0            # traffic is averaged over at least this, however fast the ticks come
BEGINNINGS_IN_A_ROW = 3     # more without an idle interval between them are a defect and no restart
SEEN_GAP_S = 600.0          # a job of a check that was not seen for longer is another one
SETTLE_S = 60.0             # a task that has just ended may leave its traces in the same look
ERRORS_LIMIT = 300

_DAY = 86400.0
_KIB = 1024
_SUGGESTED_STEP = 16 * _KIB
_SUGGESTED_MARGIN = 1.5


@dataclass(frozen=True)
class GuestTraffic:
    """What was measured of one ``service`` guest, in bytes per second, both directions together."""
    vmid: int
    name: str
    limit: int
    rate: float | None        # now; None before the first measurement
    quietest: float | None    # the peak in the quietest idle interval of the last day or two
    suggested: int | None     # a limit that would fit, if the present one is below ``quietest``


class Probes:
    """The part of the engine that looks at the host. Implements ``parts.Part``."""

    name = 'probes'

    def __init__(self, host: HostConfig, *, runner: Runner, panel: PowerPanel, token_id: str,
                 drilled: Callable[[], bool]) -> None:
        """``token_id`` is hostnap's own API token (``PveClient.token_id``): the guests it starts
        and stops itself are not somebody's work. ``drilled`` says whether a drill has passed for
        the power configuration of ``panel``; it may open a store transaction of its own."""
        self._host = host
        self._runner = runner
        self._panel = panel
        self._token_id = token_id
        self._drilled = drilled
        sleep = host.sleep
        self._meters = {guest.vmid: _Meter(guest.traffic_limit, sleep.sample_max_age_s, sleep.idle_s)
                        for guest in host.guests if guest.role is Role.SERVICE}
        self._leftovers: dict[str, tuple[str, float]] = {}      # by key: what it is, and since when
        self._busy_runs: dict[str, tuple[float, float]] = {}    # by check: its first and last busy answer
        self.traffic: tuple[GuestTraffic, ...] = ()   # replaced as a whole; any thread may read it

    def blockers(self, look: Look) -> list[Blocker]:
        """Never to be called inside a store transaction: the power panel may have to save. Takes
        as long as the slowest of the owner's checks, which the configuration limits to a minute."""
        found = _collected('power', lambda: self._power(look))
        if look.phase not in {Phase.AWAKE, Phase.UNKNOWN}:
            for meter in self._meters.values():
                meter.pass_over_sleep(look.mono)
        if look.phase in HOST_IS_UP:
            if look.view.api:
                found += self._guests(look)
                found += _collected('tasks', lambda: self._tasks(look.view))
                found += _collected('cluster', lambda: self._cluster(look.view))
            else:
                found.append(self._unread(look.view, 'api',
                                          'The Proxmox API of {host} gives no usable answer'))
            if look.phase is not Phase.RESTORING:
                # Nobody needs their answer then, and a hung one would keep the guests down.
                found += _collected('checks', lambda: self._own_checks(look))
        else:
            for meter in self._meters.values():
                meter.forget()
            self._leftovers.clear()
            self._busy_runs.clear()
        self.traffic = tuple(self._traffic_of(guest) for guest in self._host.guests
                             if guest.role is Role.SERVICE)
        unique: dict[str, Blocker] = {}
        for blocker in found:
            unique.setdefault(blocker.key, blocker)   # two people may use the same console
        return list(unique.values())

    def step(self, look: Look) -> bool:
        """Probes only look."""
        return False

    # --- power ------------------------------------------------------------------------------

    def _power(self, look: Look) -> Iterator[Blocker]:
        """A failure in here is danger too, and not only a fault that time overrules."""
        view = look.view
        may_be_on = look.phase in HOST_IS_UP or look.phase is Phase.UNKNOWN
        try:
            power = self._panel.read(ApiAnswer(view.at, view.booted_at) if view.api else None)
        except Exception:
            if may_be_on:
                yield Blocker(Kind.UNSAFE, 'power-unknown', 'hostnap could not work out what its power '
                              f'sources say, so it would not see {self._host.name} switch off.')
            raise
        yield from power.findings
        if not may_be_on:
            return
        if power.power is Power.UNKNOWN and not view.api:
            yield Blocker(Kind.UNSAFE, 'power-unknown', power.text, {'reason': power.reason})
        yield from self._waking(look.mode, power)

    def _waking(self, mode: Mode, power: PowerView) -> Iterator[Blocker]:
        """Whether the host would come back, and whether hostnap could see it go. Sleeping
        without either is a danger that does not get smaller with time."""
        name = self._host.name
        driver = f'power-source:{self._panel.driver.name}'
        for finding in power.findings:
            if finding.key == driver or finding.key.startswith('power-plug:'):
                yield Blocker(Kind.UNSAFE, 'wake-doubtful', f'{name} would not wake again: {finding.reason}',
                              finding.detail)
                return
        try:
            drilled = self._drilled()
        except Exception:
            if mode is Mode.ARMED:
                yield Blocker(Kind.UNSAFE, WAKE_UNPROVEN,
                              f'hostnap could not look up whether a drill has shown that {name} wakes again.')
            raise
        if not drilled:
            # While only observing, nothing goes to sleep. Reporting this then would hide what
            # else keeps the host awake, which is what observing is for.
            if mode is Mode.ARMED:
                yield Blocker(Kind.UNSAFE, WAKE_UNPROVEN,
                              f'No drill has shown yet that {name} wakes again with the present power '
                              'settings. Run "hostnap drill".')
        elif not self._panel.can_tell_off and (
                {*self._panel.names} - {one.source for one in power.readings}
                or any(finding.detail.get('settling') for finding in power.findings)):
            # That is no news. A sleep that hostnap finds after a restart waits for it.
            yield Blocker(Kind.UNSAFE, 'off-unseen',
                          f'hostnap has just started and does not know yet whether it could see {name} '
                          'switch off.', {'settling': True})
        elif not self._panel.can_tell_off:
            yield Blocker(Kind.UNSAFE, 'off-unseen',
                          f'hostnap could not see at the moment whether {name} has switched off, because no '
                          'power source that a drill has proven gives usable answers.')

    # --- guests -----------------------------------------------------------------------------

    def _guests(self, look: Look) -> list[Blocker]:
        view = look.view
        if view.guests is None:
            return [self._unread(view, 'guests', 'The guests of {host} cannot be read')]
        found = []
        for guest in view.guests:
            config = self._host.guest(guest.vmid)
            label = _label(guest.vmid, config, guest.name)
            for check in (self._presence, self._boot_policy, self._frozen, self._tag, self._traffic,
                          self._lock):
                found += _collected(f'{check.__name__.strip("_")}:{guest.vmid}',
                                    partial(check, look, guest, config, label))
        present = {guest.vmid for guest in view.guests}
        for listed in self._host.guests:
            if listed.vmid not in present:
                if listed.vmid in self._meters:
                    self._meters[listed.vmid].forget()
                found.append(Blocker(
                    Kind.FAULT, f'guest-missing:{listed.vmid}',
                    f'{_label(listed.vmid, listed)} is in the configuration but not on {self._host.name}. '
                    'Was it removed or moved?'))
        return found

    def _presence(self, look: Look, guest: GuestState, config: GuestConfig | None,
                  label: str) -> Iterator[Blocker]:
        """Guests that count as use by running at all. A stopped guest never matters, listed or not."""
        if guest.paused:
            yield Blocker(Kind.UNSAFE, f'guest-paused:{guest.vmid}',
                          f'{label} is paused in Proxmox. Resume it or stop it before the host can sleep.')
        elif guest.running and config is None:
            yield Blocker(Kind.IN_USE, f'guest-unlisted:{guest.vmid}',
                          f'{label} is running and is not in the configuration, so it counts as use.')
        elif guest.running and config is not None and config.role is Role.ON_DEMAND:
            yield Blocker(Kind.IN_USE, f'guest-on-demand:{guest.vmid}',
                          f'{label} is running, and it counts as use for as long as it runs.')
        elif guest.status not in {'running', 'stopped', 'prelaunch'}:
            yield self._unread(look.view, f'guest:{guest.vmid}', f'It is not known whether {label} runs')

    def _boot_policy(self, look: Look, guest: GuestState, config: GuestConfig | None,
                     label: str) -> Iterator[Blocker]:
        if look.phase is not Phase.AWAKE or config is None or config.expected_onboot is None \
                or guest.onboot is config.expected_onboot:
            return
        wanted = 'enabled' if config.expected_onboot else 'disabled'
        what = 'could not be read' if guest.onboot is None else f'differs from the expected value ({wanted})'
        parked = guest.status == 'stopped'
        key = 'guest-onboot-stopped' if parked else 'guest-onboot'
        yield Blocker(Kind.FAULT, f'{key}:{guest.vmid}', f'The Proxmox autostart of {label} {what}.',
                      fault_tolerance_s=0.0 if parked else None)

    def _frozen(self, look: Look, guest: GuestState, config: GuestConfig | None,
                label: str) -> Iterator[Blocker]:
        """A VM in the state ``prelaunch`` has a process that has not begun to run. A backup of a
        stopped VM works that way, and every start passes through it. Without a task it stays so, and
        time does not help: it can neither be shut down nor count as stopped."""
        key, tasks = f'guest-frozen:{guest.vmid}', look.view.tasks
        if tasks is None:
            return          # reported as such; it may well be a backup
        if guest.status != 'prelaunch' or _worked_on(guest, tasks):
            self._leftovers.pop(key, None)
        elif self._is_fresh(key, guest.status, look.mono):
            yield Blocker(Kind.JOB, key, f'{label} is just starting or stopping; hostnap waits a moment.')
        else:
            yield Blocker(Kind.UNSAFE, key,
                          f'{label} is frozen before its first step, so it cannot be shut down, and '
                          f'{self._host.name} would have to kill it to switch off. The cause may be a backup '
                          'that was cut off, or the option "Freeze CPU at startup". Resume or stop it in '
                          'Proxmox.')

    def _tag(self, look: Look, guest: GuestState, config: GuestConfig | None,
             label: str) -> Iterator[Blocker]:
        if guest.running and KEEP_AWAKE_TAG in (tag.lower() for tag in guest.tags):
            yield Blocker(Kind.IN_USE, f'guest-tag:{guest.vmid}',
                          f'{label} is running and has the tag "{KEEP_AWAKE_TAG}" in Proxmox.')

    def _traffic(self, look: Look, guest: GuestState, config: GuestConfig | None,
                 label: str) -> Iterator[Blocker]:
        meter = self._meters.get(guest.vmid)
        if config is None or meter is None:
            return
        if guest.status == 'stopped':
            meter.forget()
        total = None if guest.netin is None or guest.netout is None else guest.netin + guest.netout
        if guest.running and total is not None:
            meter.measure(total, guest.uptime_s, look.mono)
        restless = meter.is_restless(look.mono)
        if restless:
            # In every look, also while the guest is down or quiet: the clock of a fault starts again
            # when it is not seen for a while.
            yield Blocker(Kind.FAULT, f'traffic-unmeasured:{guest.vmid}',
                          f'The traffic of {label} is never measured without a break for as long as the idle '
                          'time: the guest restarts again and again, or hostnap looks too rarely.')
        if not guest.running:
            return
        if total is None:
            yield Blocker(Kind.FAULT, f'traffic-unread:{guest.vmid}',
                          f'Proxmox does not say how much traffic {label} has, so nobody can tell whether it '
                          'is in use.')
        elif meter.busy:
            measured = self._traffic_of(config)
            yield Blocker(Kind.IN_USE, f'traffic:{guest.vmid}',
                          f'{label} is in use: it transfers {_rate(meter.rate or 0.0)}, and its limit is '
                          f'{format_bytes(config.traffic_limit)}/s.',
                          {'rate': meter.rate, 'limit': config.traffic_limit,
                           'suggested_limit': measured.suggested})
        elif meter.unmeasured and not restless:
            yield Blocker(Kind.IN_USE, f'traffic-settling:{guest.vmid}', {
                'first': f'hostnap has just begun to measure the traffic of {label}.',
                'restarted': f'{label} has just been restarted, so its traffic is measured anew.',
                'stale': f'The last look at the traffic of {label} is too long ago, so it is measured anew.',
            }[meter.unmeasured], {'settling': True})

    def _traffic_of(self, guest: GuestConfig) -> GuestTraffic:
        meter = self._meters[guest.vmid]
        quietest = meter.quietest.rate
        suggested = None
        if quietest is not None and quietest > guest.traffic_limit:
            suggested = math.ceil(quietest * _SUGGESTED_MARGIN / _SUGGESTED_STEP) * _SUGGESTED_STEP
        return GuestTraffic(guest.vmid, guest.name or f'guest {guest.vmid}', guest.traffic_limit,
                            meter.rate, quietest, suggested)

    def _lock(self, look: Look, guest: GuestState, config: GuestConfig | None,
              label: str) -> Iterator[Blocker]:
        """A locked guest cannot be shut down. That is normal while a task works on it."""
        key, tasks = f'guest-lock:{guest.vmid}', look.view.tasks
        if tasks is None:
            return          # reported as such; nobody can say whose lock it is
        hibernated = guest.lock == 'suspended' and not guest.running
        if not guest.lock or hibernated or _worked_on(guest, tasks):
            self._leftovers.pop(key, None)
        elif self._is_fresh(key, guest.lock, look.mono):
            yield Blocker(Kind.JOB, key,
                          f'{label} is still locked ("{guest.lock}"); hostnap waits a moment for it to end.')
        else:
            yield Blocker(Kind.FAULT, key,
                          f'{label} is locked ("{guest.lock}") although no task works on it. "qm unlock" or '
                          '"pct unlock" on the host removes a lock that was left behind.')

    def _is_fresh(self, key: str, what: str, now: float) -> bool:
        """Whether something odd may still pass by itself. The guests are read before the tasks, so
        the end of every backup looks odd once, and that must not restart the idle time."""
        seen, since = self._leftovers.get(key, ('', 0.0))
        if seen != what:
            self._leftovers[key] = what, now
            return True
        return now - since < SETTLE_S

    # --- tasks ------------------------------------------------------------------------------

    def _tasks(self, view: HostView) -> Iterator[Blocker]:
        if view.tasks is None:
            yield self._unread(view, 'tasks', 'The running tasks of {host} cannot be read')
            return
        for task in view.tasks:
            kind, place, user = str(task['type']), str(task['id']), str(task['user'])
            if kind in GUEST_SWITCHING and user == self._token_id:
                continue    # hostnap's own drain must not be stopped by itself
            on = self._place(place, view)
            key = f'{kind}:{place}' if place else kind
            if kind in CONSOLES:
                yield Blocker(Kind.IN_USE, f'console:{key}',
                              f'{user} has a console of {on or self._host.name} open.', {'user': user})
            else:
                work = TASK_WORDS.get(kind, f'the task "{kind}"')
                yield Blocker(Kind.JOB, f'task:{key}',
                              f'{self._host.name} is busy with {work}{f" of {on}" if on else ""}.',
                              {'user': user, 'upid': task['upid']})

    def _place(self, place: str, view: HostView) -> str:
        """What a task works on, as people call it: usually a guest, sometimes a disk or a service."""
        for guest in view.guests or ():
            if str(guest.vmid) == place:
                return _label(guest.vmid, self._host.guest(guest.vmid), guest.name)
        return place

    # --- cluster ----------------------------------------------------------------------------

    def _cluster(self, view: HostView) -> Iterator[Blocker]:
        name = self._host.name
        if not isinstance(view, PveView) or view.cluster is None:
            yield self._unread(view, 'cluster', 'The cluster of {host} cannot be read')
            return
        if view.ha_guests:
            yield Blocker(Kind.UNSAFE, 'cluster-ha',
                          f'High availability manages guests on {name} ({_numbers(view.ha_guests)}): it '
                          'would move or restart them if the host went down.')
        elif view.ha_guests is None and view.guests is not None:
            yield self._unread(view, 'ha',
                               'It is not known whether high availability manages a guest on {host}')
        if not view.cluster.clustered:
            return
        if view.quorate is False:
            # Its guests go on running without a quorum, but none of them could be started again.
            yield Blocker(Kind.UNSAFE, 'cluster-not-joined',
                          f'{name} is on but not a working member of its cluster: it has no quorum. A guest '
                          'that is stopped now could not be started again.')
        elif view.keeps_quorum is False:
            yield Blocker(Kind.UNSAFE, 'cluster-quorum',
                          f'The cluster would lose its quorum without {name}, and then no guest could be '
                          'started on the other members.')
        elif view.keeps_quorum is None:
            yield self._unread(view, 'quorum',
                               'It is not known whether the cluster keeps its quorum without {host}')

    # --- the owner's own checks -------------------------------------------------------------

    def _own_checks(self, look: Look) -> Iterator[Blocker]:
        """All at once, so that a hung one delays the tick once and hides no other."""
        checks = [check for check in self._host.checks if _has_somebody_to_ask(check, look.view)]
        asked = {check.name for check in checks}
        for name in self._busy_runs.keys() - asked:
            del self._busy_runs[name]       # its guest is down, and the job with it
        rounds = [partial(_collected, f'check:{check.name}', partial(self._ask, check, look.mono))
                  for check in checks]
        if len(rounds) > 1:
            with ThreadPoolExecutor(len(rounds)) as pool:
                answers = list(pool.map(lambda ask: ask(), rounds))
        else:
            answers = [ask() for ask in rounds]
        for answer in chain.from_iterable(answers):
            # A check may well ask a guest that has just been stopped. It answered
            # before the drain began, so its silence now says nothing about the host.
            silent = answer.kind is Kind.FAULT or answer.key.startswith('check-failed:')
            if not silent or look.phase is Phase.AWAKE:
                yield answer

    def _ask(self, check: CheckConfig, now: float) -> Iterator[Blocker]:
        """What the program printed is never repeated: nobody knows what is in it."""
        try:
            finished = self._runner.run(check.command, timeout_s=check.timeout_s)
        except HostnapError:
            problem = 'could not be started'
        else:
            busy = _busy(finished)
            if busy is not None:
                if not busy:
                    self._busy_runs.pop(check.name, None)
                elif self._is_stuck(check, now):
                    yield Blocker(Kind.FAULT, f'check-stuck:{check.name}',
                                  f'Your check "{check.name}" has said for '
                                  f'{format_duration(check.stuck_after_s or 0.0)} without a break that '
                                  f'{self._host.name} is busy, so its job counts as stuck.',
                                  fault_tolerance_s=0.0)
                else:
                    says = 'must not sleep now' if check.kind is Kind.UNSAFE else 'is busy'
                    yield Blocker(check.kind, f'check:{check.name}',
                                  f'Your check "{check.name}" says that {self._host.name} {says}.')
                return
            if finished.code is None:
                problem = f'did not finish within {format_duration(check.timeout_s)}'
            elif finished.code:
                problem = f'ended with exit code {finished.code}'
            else:
                problem = 'did not print {"busy": true} or {"busy": false}, and nothing else'
        if check.kind is Kind.UNSAFE:
            # Whoever guards against a loss and cannot look has not said that there is none.
            yield Blocker(Kind.UNSAFE, f'check-failed:{check.name}',
                          f'Your check "{check.name}" {problem}. It guards against a loss, so '
                          f'{self._host.name} stays on until it answers. Try its command by hand, as the '
                          'user that hostnapd runs as.')
            return
        yield Blocker(Kind.FAULT, f'check-failed:{check.name}',
                      f'Your check "{check.name}" {problem}. Try its command by hand, as the user that '
                      'hostnapd runs as.', {'preserve_idle': True} if check.kind is Kind.JOB else {})

    def _is_stuck(self, check: CheckConfig, now: float) -> bool:
        """Whether one job has gone on for longer than its owner allows. Kept in memory: after a restart
        it has the whole time again. A failed answer says nothing and leaves the clock alone."""
        began, last = self._busy_runs.get(check.name, (now, now))
        if now - last > SEEN_GAP_S:
            began = now
        self._busy_runs[check.name] = began, now
        return check.stuck_after_s is not None and now - began >= check.stuck_after_s

    def _unread(self, view: HostView, what: str, sentence: str) -> Blocker:
        """The key follows what is missing. The causes are only quoted: they change from one look
        to the next, and a new key would start the clock of the fault again."""
        causes = ' '.join(view.errors)
        text = sentence.replace('{host}', self._host.name)
        if len(causes) > ERRORS_LIMIT:
            causes = causes[:ERRORS_LIMIT] + '...'
        return Blocker(Kind.FAULT, f'unread:{what}', f'{text}: {causes}' if causes else f'{text}.')


class _Meter:
    """The traffic of one guest since it was started. Between two looks there is only the
    difference of two counters, so the first look, a look after a long gap and a restart begin
    anew and say nothing about quiet. A lot of traffic shows in spite of that.

    Every beginning restarts the idle time. If they follow each other so closely that no idle
    interval fits in between, the host would never sleep: after a few that is a defect."""

    def __init__(self, limit: float, max_age_s: float, idle_s: float) -> None:
        self._limit = limit
        self._max_age_s = max_age_s
        # The idle time starts when the first measurement is complete, and ends at a look of its own.
        self._rest_s = idle_s + MEASURE_S + max_age_s
        self.quietest = _Quietest(idle_s)
        self._last: _Counted | None = None
        self._base = _Counted(0.0, 0, None)       # where the present measurement began
        self._begun_at = -math.inf
        self._beginnings = 0     # in a row, each within an idle interval of the one before
        self.rate: float | None = None
        self.busy = False
        self.unmeasured = ''     # why quiet cannot be claimed: 'first', 'restarted' or 'stale'

    def forget(self) -> None:
        """The guest or the host has stopped."""
        self._last, self.rate, self.busy = None, None, False

    def is_restless(self, now: float) -> bool:
        return self._beginnings > BEGINNINGS_IN_A_ROW and now - self._begun_at <= self._rest_s

    def pass_over_sleep(self, now: float) -> None:
        """hostnap puts the host to sleep, or has done so: the guest got its rest, and what follows
        when it is started again is no fault of its own. A defect that is known by then stays known,
        or it would have to be waited out after every wake."""
        if self.is_restless(now):
            self._begun_at = now
        else:
            self._beginnings = 0

    def measure(self, transferred: int, uptime_s: int | None, now: float) -> None:
        previous, self._last = self._last, _Counted(now, transferred, uptime_s)
        if previous is None:
            self._begin('first', self._last)
            return
        restarted = self._last.is_younger_than(previous)
        moved = transferred - (0 if restarted else self._base.transferred)
        elapsed = now - self._base.at
        # Several looks may come within seconds. A short burst is not yet use, but one that would
        # exceed the limit even with silence for the rest of the time is.
        rate = moved / max(elapsed, MEASURE_S)
        busy = rate > self._limit
        if restarted or now - previous.at > self._max_age_s:
            self._begin('restarted' if restarted else 'stale', self._last)
        elif elapsed >= MEASURE_S:
            self.quietest.add(self._base.at, now, rate)
            self._base, self.busy, self.unmeasured, self.rate = self._last, busy, '', rate
        if busy:
            self.busy, self.rate = True, rate

    def _begin(self, why: str, counted: _Counted) -> None:
        self._base, self.busy, self.rate = counted, False, None
        self.quietest.interrupt()
        if counted.at - self._begun_at > self._rest_s:
            self._beginnings = 0
        self._begun_at, self._beginnings, self.unmeasured = counted.at, self._beginnings + 1, why


@dataclass(frozen=True)
class _Counted:
    at: float                # monotonic
    transferred: int
    uptime_s: int | None

    def is_younger_than(self, earlier: _Counted) -> bool:
        """Whether the guest was started again in between; its counters then began at zero."""
        if self.uptime_s is not None and earlier.uptime_s is not None and self.uptime_s < earlier.uptime_s:
            return True
        return self.transferred < earlier.transferred


class _Quietest:
    """The lowest limit that would have let a guest pass for unused during one whole idle
    interval. Regular background traffic is in every interval and raises it; use is not, as long
    as the guest is left alone once in a day or two."""

    def __init__(self, interval_s: float) -> None:
        self._interval_s = interval_s
        self._since: float | None = None                  # begin of unbroken measurement
        self._peaks: deque[tuple[float, float]] = deque()   # time and rate, highest first
        self._days: deque[tuple[float, float]] = deque(maxlen=2)   # begin and result

    @property
    def rate(self) -> float | None:
        return min((rate for _, rate in self._days), default=None)

    def interrupt(self) -> None:
        self._since = None
        self._peaks.clear()

    def add(self, begun: float, ended: float, rate: float) -> None:
        if self._since is None:
            self._since = begun
        while self._peaks and self._peaks[-1][1] <= rate:
            self._peaks.pop()
        self._peaks.append((ended, rate))
        while self._peaks[0][0] <= ended - self._interval_s:
            self._peaks.popleft()
        if ended - self._since < self._interval_s:
            return
        peak = self._peaks[0][1]
        if not self._days or ended - self._days[-1][0] > _DAY:
            self._days.append((ended, peak))
        else:
            begin, lowest = self._days[-1]
            self._days[-1] = begin, min(lowest, peak)


def _collected(what: str, check: Callable[[], Iterable[Blocker]]) -> list[Blocker]:
    """What a check finds. If it fails, that is one more finding, and those before it remain."""
    found: list[Blocker] = []
    try:
        for blocker in check():
            found.append(blocker)
    except HostnapError as error:
        found.append(Blocker(Kind.FAULT, f'probe-failed:{what}', str(error)))
    except Exception as error:
        # Only the kind of the error: its text may quote anything.
        found.append(Blocker(Kind.FAULT, f'probe-failed:{what}',
                             f'The check "{what}" failed because of a mistake in hostnap '
                             f'({type(error).__name__}). Please report it.'))
    return found


def _has_somebody_to_ask(check: CheckConfig, view: HostView) -> bool:
    """A check that asks a guest has nobody to ask while it is down or paused. If the guests cannot
    be seen, its answer may be the only news, so hostnap still asks."""
    if check.guest is None or view.guests is None:
        return True
    return any(guest.vmid == check.guest and guest.running and not guest.paused for guest in view.guests)


def _busy(finished: Finished) -> bool | None:
    """The answer of a check, or None for anything but exactly the two that are allowed."""
    if finished.code != 0:
        return None
    try:
        pairs = json.loads(finished.out, object_pairs_hook=tuple)   # keeps a key that comes twice
    except (ValueError, RecursionError):
        return None
    if not isinstance(pairs, tuple) or len(pairs) != 1 or pairs[0][0] != 'busy':
        return None
    return pairs[0][1] if isinstance(pairs[0][1], bool) else None


def _worked_on(guest: GuestState, tasks: Iterable[Mapping[str, Any]]) -> bool:
    """Whether a running task explains what is odd about a guest. A backup of several guests names
    none of them, and a clone names the guest it copies, not the new one."""
    return any((task['id'] == str(guest.vmid) and task['type'] not in CONSOLES)
               or (task['type'] == 'vzdump' and not task['id'])
               or (task['type'] in CLONES and guest.lock in UNFINISHED) for task in tasks)


def _label(vmid: int, config: GuestConfig | None, name: str = '') -> str:
    name = (config.name if config else '') or name
    return f'{name} ({vmid})' if name else f'guest {vmid}'


def _numbers(vmids: Iterable[int]) -> str:
    return ', '.join(str(vmid) for vmid in vmids)


def _rate(bytes_per_s: float) -> str:
    if bytes_per_s >= _KIB * _KIB:
        return f'{bytes_per_s / _KIB / _KIB:.1f} MiB/s'
    if bytes_per_s >= _KIB:
        return f'{bytes_per_s / _KIB:.0f} KiB/s'
    return f'{bytes_per_s:.0f} B/s'
