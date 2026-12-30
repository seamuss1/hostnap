"""Mornings with one to three faults at random moments, and nobody who helps.

There is always the same to do: the host goes to sleep, a backup window with all kinds of jobs wakes it, a
claim borrows a card, and two people want the host. Into this fall the faults: a power cut in the middle of
any side effect, answers that get lost, instruments, cables, guests, jobs, clocks and hostnap's own disk
that fail for a while. Every one of them is over after half an hour at most. Then

- the host must be asleep again within ``Morning.recovers_in_s``, without a word to hostnap;
- the evening with its backup window must be one like any other.

What only a person can put right is left to test_days_random.py, where the days are wilder and an owner
looks after hostnap at noon.

A failure names its number and the smallest set of its faults that still fails: ``HOSTNAP_SEED=17:1,3``
repeats the morning 17 with its first and third fault. ``HOSTNAP_SEEDS=1000`` tries the first 1000, and
``HOSTNAP_PIECE=3/16`` the third of sixteen parts of them.
"""
from __future__ import annotations

import os
import random
import sqlite3
import unittest
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import combinations
from typing import Any, ClassVar
from unittest import mock

from hostnap import holds, store
from hostnap.claims import ClaimRequest, acquire
from hostnap.config import Config
from hostnap.model import HostnapError, Phase
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.systemd import Program
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, START, HostState, World
from hostnap.wiring import App
from tests.test_crashes_backup import Backups
from tests.test_crashes_claim import Claim
from tests.test_crashes_support import ALL, KINDS, PIECE, PIECES
from tests.test_days import DESKTOP, HOUR, IPMI, MEDIA, MINUTE, NAS, PLUG, PRESUMED, brisk

SEEDS = int(os.environ.get('HOSTNAP_SEEDS', '600' if ALL else '14'))
ONLY = os.environ.get('HOSTNAP_SEED', '')

BEGINS, ENDS = START + 10 * MINUTE, START + 2 * HOUR        # of the time in which something may break
LONGEST_S = HOUR / 2
QUESTIONS = ('pve GET *', 'pve GET */status/current', 'pve GET /cluster/*', 'pve GET */tasks*',
             'pve GET */storage/*', 'ipmi *status', 'ping *', 'tcp *', 'plug *', 'ssh nas *')
REQUESTS = ('pve POST *', 'pve POST /nodes/titan/status', 'pve POST */shutdown', 'pve POST */start',
            'pve POST */vzdump', 'ipmi *on', 'udp *', 'ssh nas *systemd-run*')


@dataclass(frozen=True)
class Fault:
    """``begin`` breaks something at a certain time and ``end`` repairs it, both without hostnap. An outage
    comes at a side effect instead."""
    text: str
    at: float = 0.0
    lasts_s: float = 0.0
    begin: Callable[[Morning], None] = lambda morning: None
    end: Callable[[Morning], None] = lambda morning: None
    outage: Outage | None = None

    def __str__(self) -> str:
        when = f'at the side effect {self.outage.cut.effect}' if self.outage else (
            f'{self.at - START:.0f} s after the start, for {self.lasts_s:.0f} s')
        return f'{self.text}, {when}'


@dataclass(frozen=True)
class Plan:
    """All that chance decides. It is drawn before the day begins, so that a fault can be left out and
    the rest stays as it was."""
    power: str
    standalone: bool
    after_mains: str
    wishes: dict[str, float] = field(default_factory=dict)      # who asks when
    faults: tuple[Fault, ...] = ()

    @staticmethod
    def draw(seed: int) -> Plan:
        dice = random.Random(seed)
        wishes = {who: dice.uniform(BEGINS, ENDS) for who in ('claim', 'ann', 'script')}
        power = dice.choice((IPMI, IPMI, IPMI + PLUG, PRESUMED))
        # Most trouble comes while something happens; a sleeping host has little of it.
        busy = [BEGINS, START + HOUR, *wishes.values()]
        faults = tuple(fault(dice, min(ENDS, dice.choice(busy) + dice.uniform(0, 8 * MINUTE)))
                       for _ in range(dice.randint(1, 3)))
        return Plan(power, dice.random() < 0.4, dice.choice(('last', 'on', 'off')), wishes, faults)


def fault(dice: random.Random, at: float) -> Fault:
    lasts_s = dice.uniform(5, LONGEST_S)
    kind = dice.choice(('outage', 'outage', 'outage', 'question', 'question', 'request', 'request', 'thing',
                        'thing', 'thing'))
    if kind == 'outage':
        name = dice.choice(list(KINDS))
        cut = Cut(dice.randint(1, 400), dice.choice(list(When)))
        return Fault(f'{name} {cut.when} it', outage=KINDS[name].outage(cut))
    if kind in ('question', 'request'):
        match = dice.choice(QUESTIONS if kind == 'question' else REQUESTS)
        effect = dice.choice(('drop', 'refuse', 'garbage', 'status') if kind == 'question' else
                             ('lose_reply', 'lose_reply', 'drop', 'refuse', 'slow', 'status', 'garbage'))
        options: dict[str, Any] = {'times': None if kind == 'question' else dice.randint(1, 3),
                                   'status': dice.choice((403, 500, 595)), 'seconds': 12.0}
        if kind == 'request':       # there are few of them, so it lies in wait for the next ones
            at, lasts_s = at - 5 * MINUTE, LONGEST_S
        found: list[Any] = []
        return Fault(f'{match!r} {effect} {options["status"] if effect == "status" else ""}', at, lasts_s,
                     lambda morning: found.append(morning.world.faults.add(match, effect, **options)),
                     lambda morning: morning.world.faults.remove(found.pop()))
    return dice.choice(list(things(dice, at, lasts_s)))


def things(dice: random.Random, at: float, lasts_s: float) -> Iterator[Fault]:
    def attribute(text: str, of: Callable[[Morning], Any], name: str, wrong: object) -> Fault:
        """Something is set wrong, and in the end to what it was before the first fault."""
        def begin(morning: Morning) -> None:
            if (thing := of(morning)) is not None:
                morning.normal.setdefault((id(thing), name), getattr(thing, name))
                setattr(thing, name, wrong)

        def end(morning: Morning) -> None:
            if (thing := of(morning)) is not None:
                setattr(thing, name, morning.normal[id(thing), name])
        return Fault(text, at, lasts_s, begin, end)

    vmid = dice.choice((MEDIA, NAS, DESKTOP))
    yield attribute('the BMC does not answer', lambda day: day.world.bmc, 'reachable', False)
    yield attribute('the BMC forgets to switch on', lambda day: day.world.bmc, 'ignores', ('on',))
    yield attribute('the plug does not answer', lambda day: day.world.plug, 'reachable', False)
    yield attribute('the network cable of the host is out', lambda day: day.world.host, 'unplugged', True)
    yield attribute('the host does not find its cluster', lambda day: day.world.host, 'out_of_cluster', True)
    yield attribute('the third vote is missing', lambda day: day.world, 'qdevice_up', False)
    yield attribute(f'guest {vmid} ignores its shutdown', lambda day: day.world.guests[vmid],
                    'ignores_shutdown', True)
    yield attribute(f'guest {vmid} boots slowly', lambda day: day.world.guests[vmid], 'boot_s', 200.0)
    yield attribute('the storage is away', lambda day: day.world.storages['backup1'], 'available', False)
    yield attribute(f'dumps end with {(wrong := dice.choice(("error", "no_volume", "warning")))}',
                    lambda day: day.world.guests[MEDIA], 'backup_fault', wrong)
    yield attribute('the dump hangs', lambda day: day.world.guests[MEDIA], 'backup_fault', 'hang')
    yield attribute('the machine with the jobs is out of reach', lambda day: day.world.machines['nas'],
                    'reachable', False)
    yield attribute('it refuses the login', lambda day: day.world.machines['nas'], 'refuses_login', True)
    slow = Program(duration_s=dice.uniform(1, 1500), exit_code=dice.choice((0, 1)), child_s=60.0,
                   ignores_term=dice.random() < 0.5)
    yield attribute(f'a job behaves badly: {slow}', lambda day: day.database, 'program', slow)
    wrong_s = dice.choice((-90 * MINUTE, -30.0, 30.0, 40 * MINUTE))
    yield Fault(f'the clock is wrong by {wrong_s:.0f} s', at, lasts_s,
                lambda day: day.lab.simulation.clock.jump(wrong_s),
                lambda day: day.lab.simulation.clock.jump(-wrong_s))
    yield Fault("hostnap's disk can only be read", at, lasts_s, lambda day: day.disk.fail(),
                lambda day: day.disk.recover())
    yield Fault(f'somebody restarts guest {vmid}', at, 60.0, lambda day: day.stop(vmid),
                lambda day: day.start(vmid))
    yield Fault('somebody presses the power button', at, 0.0, lambda day: day.press_the_button())
    yield Fault('nas is restarted', at, 0.0, lambda day: day.world.machines['nas'].reboot())


class Disk:
    """The disk with hostnap's database. When it fails, it can still be read."""

    def __init__(self, morning: Morning) -> None:
        self._morning = morning
        self._open = store._open
        self._failed = False
        self.patch = mock.patch.object(store, '_open', self.open)

    def open(self, path: str) -> sqlite3.Connection:
        if self._failed and path != ':memory:':
            error = sqlite3.OperationalError('attempt to write a readonly database')
            error.sqlite_errorcode = sqlite3.SQLITE_READONLY
            raise error
        return self._open(path)

    def fail(self) -> None:
        self._failed = self._morning.lab.disk_fails = True
        process = self._morning.lab.controller.process
        if process is not None and process.app.store.durable:
            process.app.store._db.execute('PRAGMA query_only = ON')

    def recover(self) -> None:
        self._failed = False                # the last failure may only be read of in the next tick


class Morning(Claim):
    """One day, decided by its plan alone. The last fault is over at 09:30."""
    name = 'random'
    recovers_in_s = 2.5 * HOUR
    evening = 13.5
    more = Backups.more + Claim.more
    alerts: ClassVar[list[str]] = []

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.disk = Disk(self)
        self.normal: dict[tuple[int, str], object] = {}     # of what a fault has changed
        super().__init__('blind' if plan.power == PRESUMED else 'ipmi')
        self.world.host.after_mains = plan.after_mains
        self.database = self.world.machines['nas'].services['save-database.service']

    def make_world(self, power: str) -> World:
        return super().make_world('blind' if self.plan.standalone or power == 'blind' else power)

    def settings(self, power: str) -> Config:
        plain = super().settings(power)
        with_plug = brisk(power=self.plan.power)
        return replace(plain, host=replace(plain.host, power=with_plug.host.power))

    @property
    def host_was_hit(self) -> bool:
        return True

    def before(self) -> None:
        self.lab.arm()

    def act(self) -> None:
        lab = self.lab
        for who, at in self.plan.wishes.items():
            lab.after(at - self.world.now, {'claim': self.claim, 'ann': self.wake, 'script': self.lease}[who])
        for one in self.plan.faults:
            if one.outage is None:
                begins_in_s = one.at - self.world.now
                self.world.after(begins_in_s, partial(one.begin, self))
                self.world.after(begins_in_s + one.lasts_s, partial(one.end, self))
        lab.controller.outages = [fault.outage for fault in self.plan.faults if fault.outage]
        lab.run_to(ENDS + LONGEST_S + MINUTE)

    def check(self) -> None:
        self.world.faults.clear()           # those that no request has met

    def expect_recovery(self) -> None:
        if not self.lab.run(self.recovers_in_s, self.is_asleep):
            self.expect_asleep('long after the last fault')

    def is_asleep(self) -> bool:
        return self.world.host.state is HostState.OFF and self.lab.phase in (Phase.ASLEEP, Phase.UNKNOWN)

    # --- what people do. A refusal is an answer like any other.

    def claim(self, app: App) -> None:
        with suppress(HostnapError), app.store.tx() as tx:
            acquire(tx, ClaimRequest(('card0',), 'cleo', 'render a film', ttl_s=10 * MINUTE, guest=DESKTOP,
                                     op_id='film'), self.lab.config.host)

    def wake(self, app: App) -> None:
        with suppress(HostnapError), app.store.tx() as tx:
            holds.demand(tx, 'cli:ann', 'ann asks', explicit=True, person=True, limits=app.limits)

    def lease(self, app: App) -> None:
        with suppress(HostnapError), app.store.tx() as tx:
            holds.acquire(tx, 'script', 'a job', 10 * MINUTE)

    # --- what people do to the machines

    def stop(self, vmid: int) -> None:
        if self.world.guests[vmid].running:
            self.world.shutdown_guest(self.world.guests[vmid], PERSON, 180)

    def start(self, vmid: int) -> None:
        if self.world.host_ready and vmid != DESKTOP:
            self.world.start_guest(self.world.guests[vmid], PERSON)

    def press_the_button(self) -> None:
        if self.world.host.state is HostState.OFF:
            self.world.power_on(Actor.OUTSIDER, 'power button')
        else:
            self.world.request_shutdown(Actor.OUTSIDER, 'power button')


class RandomMornings(unittest.TestCase):
    def test_every_morning_ends_well_and_the_evening_is_an_ordinary_one(self) -> None:
        if ONLY:
            number, colon, some = ONLY.partition(':')
            plan = Plan.draw(int(number))
            self.explain(int(number), plan, [int(one) - 1 for one in some.split(',') if one]
                         if colon else range(len(plan.faults)))
            return
        for number in range(PIECE - 1, SEEDS, PIECES):
            plan = Plan.draw(number)
            self.explain(number, plan, range(len(plan.faults)))

    def explain(self, number: int, plan: Plan, chosen: Sequence[int]) -> None:
        """Fails with the smallest set of faults that is enough for it."""
        if self.failure(plan, chosen) is None:
            return
        for size in range(len(chosen) + 1):
            for some in combinations(chosen, size):
                if (problem := self.failure(plan, some)) is not None:
                    names = ','.join(str(index + 1) for index in some)
                    faults = '\n'.join(f'  {index + 1}: {plan.faults[index]}' for index in some)
                    with self.subTest(f'HOSTNAP_SEED={number}:{names}'):
                        self.fail(f'{problem}\nwith these faults:\n{faults}\n{plan}')
                    return

    def failure(self, plan: Plan, chosen: Collection[int]) -> str | None:
        """What went wrong with these faults alone."""
        morning = Morning(replace(plan, faults=tuple(plan.faults[index] for index in chosen)))
        with morning.disk.patch:
            try:
                morning.live()
            except AssertionError as error:
                return f'{error}\n{morning.lab.describe()}'
            finally:
                morning.lab.close()
        return None


if __name__ == '__main__':
    unittest.main()
