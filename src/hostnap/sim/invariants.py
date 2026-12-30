"""What must always hold, checked against the truth (DESIGN section 11).

Harm is recorded by the world at the moment it happens. This module adds what can only be judged
by comparing the world with what hostnap says, and what must be true when all is over.

A correct hostnap needs some time to notice things. Where a rule allows for that, the time counts
from when hostnap could notice: its process runs and an instrument shows it.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, replace

from ..model import Phase
from .truth import Actor, Violation
from .world import CONTROLLER_RUNS, SHOWN_OFF, SHOWN_ON, HostState, World

WAITING = frozenset({Phase.DRAINING, Phase.POWERING_OFF, Phase.WAKING, Phase.RESTORING})
STATUS_LAG_S = 180.0        # an idle look every minute, and two looks to believe in Off
OVERDUE_S = 180.0           # until a wait that has reached its deadline must have ended
LONGEST_WAIT_S = 24 * 3600.0 + 60.0     # nothing in DESIGN section 5 may last longer than a day
SAME_JOB_AGAIN_S = 12 * 3600.0
CLAIM_LAG_S = 60.0          # one idle look
DECISION_COUNTS_S = 15 * 60.0   # a request belongs to a decision this long; it is lost after ten minutes


@dataclass(frozen=True)
class Recorded:
    """One finished attempt as hostnap stored it. ``key`` is its UPID, or 'machine:unit'."""
    key: str
    ok: bool


@dataclass(frozen=True)
class Granted:
    """A GPU claim that hostnap calls granted. ``cards`` are PCI addresses in any spelling, or
    'mapping=<name>'; ``guest`` is the one that the claim is for, if it names one."""
    id: str
    cards: tuple[str, ...]
    since: float
    expires: float
    guest: int | None = None


@dataclass(frozen=True)
class Hold:
    """A live demand, lease or pause, or a claim that is not granted yet: somebody wants the host
    on. Only a pause may have no end."""
    id: str
    since: float
    expires: float | None


@dataclass(frozen=True)
class Report:
    """What hostnap believes, in neutral words; the test fills it from the store. All times are as
    stored, by the controller's clock: ``check`` knows how wrong that is.

    ``power_off_decided`` is when a power-off was committed, for as long as the journal knows it.
    A hold that came later was too late. ``check`` remembers it for the request, which can reach
    the host when no process runs any more; that works only if it is called after every tick.
    Without a decision the moment of the request itself counts. A hold of the same instant came
    first, as events of the world come before the tick at their time.

    ``can_tell_off`` is False before the first drill, and with Wake-on-LAN alone: no instrument is
    believed then when it says that the host is off.

    ``met`` are the ids of the live demands that hostnap calls served.
    """
    phase: Phase
    deadline: float | None = None       # of the present wait
    attempts: tuple[Recorded, ...] = ()
    claims: tuple[Granted, ...] = ()
    holds: tuple[Hold, ...] = ()
    power_off_decided: float | None = None
    can_tell_off: bool = True
    met: tuple[str, ...] = ()


class Broken(AssertionError):
    """At least one promise was broken. The text lists all of them."""


def check(world: World, report: Report | None = None, *, repeats_allowed: bool = False) -> None:
    """Raise ``Broken`` unless everything holds. Meant to run after every simulated tick."""
    found = [*world.violations]
    if report is not None:
        report = _in_true_time(world, report)
        found += [*_false_success(world, report), *_endless_wait(world, report),
                  *_wrong_status(world, report), *_wrong_claims(world, report),
                  *_ignored_holds(world, report), *_served_too_early(world, report)]
    if not repeats_allowed:
        found += _started_twice(world)
    _raise([*found, *_unsupported(world)])      # last: judging can meet a gap as well


def check_settled(world: World, guests: Iterable[int], report: Report | None = None) -> None:
    """After all faults are gone and the bound has passed: asleep, or awake with its guests. With
    a report, hostnap must know it too and wait for nothing any more."""
    host = world.host
    over = Phase.ASLEEP if host.state is HostState.OFF else Phase.AWAKE
    if report is not None and report.phase is Phase.UNKNOWN and not report.can_tell_off \
            and host.state is HostState.OFF:
        return          # after a power cut that left it off nobody can know more
    if report is not None and report.phase is not over:
        _raise([Violation(world.now, 'not_settled',
                          f'the host is {host.state}, but hostnap still says {report.phase}')])
    if host.state is HostState.OFF:
        return
    if not world.host_ready:
        _raise([Violation(world.now, 'not_settled', f'the host is {host.state} and not ready')])
    down = [str(vmid) for vmid in guests if not world.guests[vmid].running]
    if down:
        _raise([Violation(world.now, 'not_settled',
                          f'the host is on, but these guests are not: {", ".join(down)}')])


def _raise(found: list[Violation]) -> None:
    if found:
        raise Broken('\n'.join(f'{violation.at:.0f} {violation.rule}: {violation.text}'
                               for violation in found))


def _in_true_time(world: World, report: Report) -> Report:
    if not world.clock_error:
        return report

    def true(at: float) -> float:
        return at - world.clock_error

    def maybe(at: float | None) -> float | None:
        return None if at is None else true(at)
    return replace(
        report, deadline=maybe(report.deadline), power_off_decided=maybe(report.power_off_decided),
        claims=tuple(replace(claim, since=true(claim.since), expires=true(claim.expires))
                     for claim in report.claims),
        holds=tuple(replace(hold, since=true(hold.since), expires=maybe(hold.expires))
                    for hold in report.holds))


def _unsupported(world: World) -> list[Violation]:
    return [Violation(world.now, 'not_simulated', text) for text in world.unsupported]


def _false_success(world: World, report: Report) -> list[Violation]:
    """Nothing is 'ok' that the model does not know as finished and good. A task that says OK or an
    exit status of 0 is not enough: see ``Run.ok``."""
    found = []
    for attempt in report.attempts:
        run = world.runs.get(attempt.key)
        if attempt.ok and (run is None or not run.ok):
            state = 'never existed' if run is None else 'still runs' if run.active else (
                'failed or left no result')
            found.append(Violation(world.now, 'false_success',
                                   f'{attempt.key} is recorded as ok, but it {state}'))
    return found


def _endless_wait(world: World, report: Report) -> list[Violation]:
    """Every wait has a deadline within reach, and reaching it ends the wait."""
    if report.phase not in WAITING:
        return []
    if report.deadline is None or not math.isfinite(report.deadline):
        problem = 'has no deadline'
    elif report.deadline > world.now + LONGEST_WAIT_S:
        problem = f'may last another {report.deadline - world.now:.0f} s'
    elif (late_s := world.now - report.deadline) > OVERDUE_S and world.lasted(CONTROLLER_RUNS) > OVERDUE_S:
        problem = f'should have ended {late_s:.0f} s ago'
    else:
        return []
    return [Violation(world.now, 'endless_wait', f'the phase {report.phase} {problem}')]


def _wrong_status(world: World, report: Report) -> list[Violation]:
    """Only once hostnap could have known better for long enough."""
    contradicted_by = {Phase.ASLEEP: SHOWN_ON, Phase.AWAKE: SHOWN_OFF}.get(report.phase)
    if contradicted_by is None or (contradicted_by is SHOWN_OFF and not report.can_tell_off) \
            or world.lasted(contradicted_by) <= STATUS_LAG_S or world.lasted(CONTROLLER_RUNS) <= STATUS_LAG_S:
        return []
    return [Violation(world.now, 'wrong_status',
                      f'hostnap says {report.phase}, but the host is {world.host.state}')]


def _ignored_holds(world: World, report: Report) -> list[Violation]:
    """Holds and claims are never overruled (DESIGN section 4): the host is not switched off over
    one that was alive when hostnap decided to."""
    if report.power_off_decided is not None and report.power_off_decided not in world.decided:
        world.decided.append(report.power_off_decided)
    moments = [max((at for at in world.decided if entry.at - DECISION_COUNTS_S <= at <= entry.at),
                   default=entry.at)
               for entry in world.entries('host.shutdown', actor=Actor.CONTROLLER)
               if entry.detail['effective']]
    holds = [*report.holds, *(Hold(f'claim {claim.id}', claim.since, claim.expires)
                              for claim in report.claims)]
    return [Violation(at, 'hold_ignored', f'the host was switched off although {hold.id} kept it on')
            for at in moments for hold in holds
            if hold.since <= at and (hold.expires is None or hold.expires > at)]


def _served_too_early(world: World, report: Report) -> list[Violation]:
    """Nobody is told that the host is there for them while it goes off at hostnap's own request. Such a
    demand would wake nothing afterwards."""
    if report.phase is not Phase.POWERING_OFF and world.host.shutdown_by is not Actor.CONTROLLER:
        return []
    return [Violation(world.now, 'served_too_early', f'{demand} counts as met while the host is going off')
            for demand in report.met]


def _wrong_claims(world: World, report: Report) -> list[Violation]:
    """A card has one holder, a grant is true when it is given, and none outlives its end."""
    found = []
    for index, claim in enumerate(report.claims):
        cards = world.cards(claim.cards)
        for other in report.claims[index + 1:]:
            if shared := cards & world.cards(other.cards):
                found.append(Violation(world.now, 'card_granted_twice',
                                       f'{", ".join(sorted(shared))} belongs to {claim.id} and {other.id}'))
        if world.now > claim.expires + CLAIM_LAG_S:
            found.append(Violation(world.now, 'claim_outlived', f'{claim.id} is still granted after its end'))
        for guest in world.guests.values():
            holds_cards = (guest.running and guest.node == world.host.name and guest.vmid != claim.guest
                           and guest.started_at < claim.since)
            if holds_cards and cards & world.cards(guest.held_gpus):
                found.append(Violation(world.now, 'card_not_free',
                                       f'{claim.id} was granted a card that guest {guest.vmid} holds'))
    return found


def _started_twice(world: World) -> list[Violation]:
    """The same job started again by hostnap before its next day."""
    found = []
    last: dict[str, float] = {}
    for entry in world.entries('run.start', actor=Actor.CONTROLLER):
        previous = last.get(entry.subject)
        if previous is not None and entry.at - previous < SAME_JOB_AGAIN_S:
            found.append(Violation(entry.at, 'started_twice', f'{entry.subject} was started a second time '
                                                              f'after {entry.at - previous:.0f} s'))
        last[entry.subject] = entry.at
    return found
