"""One thing that hostnap does, cut off at any of its side effects. The files test_crashes*.py say what
hostnap is doing, this one how it is cut off and what must be true afterwards:

- no promise is broken on the way (``Lab`` compares hostnap with the truth after every tick);
- at most ``RECOVERS_IN_S`` after the power is back, the host is asleep, or awake with its
  guests running, and hostnap knows it (promise 5 of DESIGN.md). Nobody helps;
- whoever wanted something has got it, or was told that not;
- the host goes to sleep again, and the evening with its backup window is one like any other.

By default a small sample is made, see ``sample``. ``HOSTNAP_ALL_CUTS=1`` makes every cut with every kind
of outage, and as many again with a second outage soon after the first: about 73,000 days, which take many
hours of one processor. ``HOSTNAP_PIECE=3/16`` makes the third of sixteen parts of that, so that sixteen
processes can share the work. A failure names its case: ``HOSTNAP_CUT=wake/ipmi/17/after/host-off`` repeats
that one alone.
"""
from __future__ import annotations

import os
import random
import unittest
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Any, ClassVar

from hostnap import holds
from hostnap.config import Config
from hostnap.model import Phase, Role
from hostnap.sim.crash import Cut, Outage, When
from hostnap.sim.lab import Lab
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.systemd import Program
from hostnap.sim.world import START, HostState, World
from tests.test_days import HOUR, IPMI, MINUTE, PRESUMED, brisk

ALL = bool(os.environ.get('HOSTNAP_ALL_CUTS'))
ONLY = os.environ.get('HOSTNAP_CUT', '')
PIECE, PIECES = map(int, os.environ.get('HOSTNAP_PIECE', '1/1').split('/'))

# The longest wait in it is that for a shutdown that never reached the host: it counts as lost after ten
# minutes, and then the guests are started again.
RECOVERS_IN_S = 15 * MINUTE
ORDINARY_S = 15 * MINUTE        # from the time of the evening's window until the host is off again
EVENING_WINDOW = """
[[backup.window]]
name = "evening"
at = "{at}"
[[backup.window.job]]
name = "nas"
kind = "vzdump"
guests = [4101]
storage = "backup1"
max_runtime = "1h"
[[backup.window.job]]
name = "mail"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-mail"]
max_runtime = "1h"
"""

# With a management controller to ask, or with Wake-on-LAN alone, where nothing measures the power.
POWERS = {'ipmi': IPMI, 'blind': PRESUMED}


@dataclass(frozen=True)
class Kind:
    """A way in which the power goes, and what the firmware does when it returns."""
    down_s: float
    after_mains: str = 'last'
    reboots: bool = True
    host_too: bool = False
    host_only: bool = False

    @property
    def hits_the_host(self) -> bool:
        return self.host_too or self.host_only

    def outage(self, cut: Cut) -> Outage:
        return Outage(cut, self.down_s, self.reboots, self.host_too, self.host_only)


KINDS = {
    # Shorter than a request is on its way, so the new process meets the last one of the old.
    'restart': Kind(1.0, reboots=False),
    'reboot': Kind(30.0),
    'away': Kind(20 * MINUTE),
    'host-reset': Kind(0.0, 'on', host_only=True),
    'host-on': Kind(40.0, 'on', host_only=True),
    'host-off': Kind(40.0, 'off', host_only=True),
    'site-last': Kind(40.0, host_too=True),
    'site-on': Kind(40.0, 'on', host_too=True),
    'site-off': Kind(40.0, 'off', host_too=True),
}


@dataclass(frozen=True)
class Case:
    """``second``: another outage soon after the first, with the number of side effects between them."""
    scenario: str
    power: str
    cut: Cut
    kind: str
    second: tuple[Cut, str] | None = None

    def __str__(self) -> str:
        first = f'{self.scenario}/{self.power}/{self.cut.effect}/{self.cut.when}/{self.kind}'
        if self.second is None:
            return first
        cut, kind = self.second
        return f'{first}+{cut.effect}/{cut.when}/{kind}'

    @staticmethod
    def parse(text: str) -> Case:
        first, _, then = text.partition('+')
        scenario, power, effect, when, kind = first.split('/')
        second = None
        if then:
            number, moment, other = then.split('/')
            second = Cut(int(number), When(moment)), other
        return Case(scenario, power, Cut(int(effect), When(when)), kind, second)

    @property
    def kinds(self) -> list[Kind]:
        return [KINDS[self.kind], *([KINDS[self.second[1]]] if self.second else [])]

    @property
    def outages(self) -> list[Outage]:
        cuts = [self.cut, *([self.second[0]] if self.second else [])]
        return [kind.outage(cut) for kind, cut in zip(self.kinds, cuts, strict=True)]


class Scenario:
    """One thing that hostnap does. ``act`` is cut off; it has to go on through any outage, as people do."""
    name: ClassVar[str]
    more = ''           # of the configuration
    evening = 9.5       # the hour at which its window opens
    alerts: ClassVar[list[str]] = []    # what the owner is told when nothing is cut off
    may_be_told: ClassVar[list[str]] = []   # and what else, when hostnap was

    def __init__(self, power: str, case: Case | None = None) -> None:
        self.power, self.case = power, case
        self.lab = Lab(self.settings(power), self.make_world(power))
        if case is not None:
            # The first kind of outage decides; the host has one firmware.
            self.world.host.after_mains = case.kinds[0].after_mains

    @property
    def world(self) -> World:
        return self.lab.world

    def make_world(self, power: str) -> World:
        """Short jobs, so that there are few ticks between the side effects."""
        world = (standalone_lab if power == 'blind' else small_lab)()
        for guest in world.guests.values():
            guest.backup_s = 40.0
        nas = world.machines['nas']
        for name, duration_s in (('save-photos', 40.0), ('verify-photos', 15.0), ('save-mail', 40.0)):
            nas.programs[f'/usr/local/bin/{name}'] = Program(duration_s=duration_s)
        nas.services['save-database.service'].program = Program(duration_s=40.0)
        return world

    def settings(self, power: str) -> Config:
        return brisk(idle='3m', power=POWERS[power], sleep='max_per_day = 24', wake='linger = "3m"',
                     more=self.more + EVENING_WINDOW.format(
                         at=f'{int(self.evening):02}:{round(self.evening % 1 * 60):02}'))

    @property
    def lost_s(self) -> float:
        """For how long hostnap may be away."""
        return sum(kind.down_s for kind in self.case.kinds) if self.case is not None else 0.0

    @property
    def host_was_hit(self) -> bool:
        return self.case is not None and any(kind.hits_the_host for kind in self.case.kinds)

    # --- what each scenario says for itself

    def before(self) -> None:
        self.lab.arm()

    def act(self) -> None:
        raise NotImplementedError

    def check(self) -> None:
        """After ``act``: was everybody served, or told?"""

    # --- the day

    def live(self) -> int:
        """Returns how many side effects ``act`` has when nothing happens."""
        lab = self.lab
        self.before()
        lab.restart(self.case.outages if self.case else [])
        self.act()
        effects = len(lab.controller.life.effects)
        lab.run(5.0)            # the host may be hit a moment after the last one
        if self.case is not None:
            assert lab.controller.cuts >= 1, 'nothing was cut off'
        lab.controller.no_more_outages()    # a second one that would come too late for this scenario
        self.check()
        if not self.host_was_hit:
            self.expect_no_alarm()
        self.expect_recovery()
        self.ordinary_evening()
        return effects

    def expect_no_alarm(self) -> None:
        """hostnap alone was gone. It takes that for no fault of the host, and nobody has to hear of it but
        those who miss something."""
        told = {*self.lab.alerts()} - {*self.alerts, *self.may_be_told}
        assert not told, f'{told}\n{self.lab.describe()}'
        assert not self.lab.events('external-off', 'unexpected-off', 'external-on'), self.lab.describe()

    def expect_recovery(self) -> None:
        if self.case is None:
            return
        lab = self.lab
        lab.run(RECOVERS_IN_S, lambda: lab.recovered_in_s is not None)
        if lab.recovered_in_s is None:
            lab.check_settled()         # says what is missing
        assert lab.recovered_in_s is not None
        assert lab.recovered_in_s <= RECOVERS_IN_S, \
            f'back only after {lab.recovered_in_s:.0f} s\n{lab.describe()}'

    def ordinary_evening(self) -> None:
        lab, world = self.lab, self.world
        evening = START + (self.evening - 7) * HOUR
        lab.run_to(evening - MINUTE)
        self.expect_asleep('before the evening')
        alerts, boots = len(lab.alerts()), world.host.boots
        lab.run_to(evening + ORDINARY_S)
        self.expect_asleep('after the evening')
        window = lab.app.backup.history(1)[0]
        assert (window.name, window.result) == ('evening', 'ok'), lab.describe()
        assert world.host.boots == boots + 1, 'one wake'
        assert lab.alerts()[alerts:] == [], lab.alerts()
        if lab.app.alerts.open():
            # A fault is over once it was not found for ten minutes, for which this window was too short.
            lab.wake()
            lab.run(HOUR / 2)
            assert lab.app.alerts.open() == (), lab.app.alerts.open()

    # --- helpers

    def expect_asleep(self, when: str) -> None:
        lab = self.lab
        unseen = self.power == 'blind' and self.host_was_hit and lab.phase is Phase.UNKNOWN
        assert self.world.host.state is HostState.OFF and (lab.phase is Phase.ASLEEP or unseen), \
            f'not asleep {when}\n{lab.describe()}'

    def serves(self) -> bool:
        """Is the host there for whoever asked for it?"""
        lab = self.lab
        return lab.phase is Phase.AWAKE and self.world.host_ready and all(
            self.world.guests[guest.vmid].running for guest in lab.config.host.guests
            if guest.role is not Role.ON_DEMAND)


class Wanted(Scenario):
    """Somebody wants the host and gets it, whatever happens."""

    def wants_it(self) -> None:
        lab = self.lab
        demand = lab.wake()
        if lab.run(HOUR / 2 + self.lost_s, self.serves):
            return
        # The wish had been granted, and then the power cut took the host away and left it off. That
        # person asks again.
        with lab.app.store.read() as tx:
            state = holds.find_demand(tx, demand).state
        assert self.host_was_hit and state == 'met', lab.describe()
        lab.wake()
        lab.until(self.serves, HOUR / 2)


@cache
def undisturbed(scenario: type[Scenario], power: str) -> tuple[tuple[str, ...], frozenset[int]]:
    """The names of all side effects, and the numbers of those at which something happened."""
    calm = scenario(power)
    try:
        effects = calm.live()
        assert calm.lab.alerts() == scenario.alerts, calm.lab.describe()
        return (tuple(calm.lab.controller.life.effects[:effects]),
                frozenset(number for number in calm.lab.eventful if number <= effects))
    finally:
        calm.lab.close()


def cases(scenario: type[Scenario]) -> Iterable[tuple[Case, str]]:
    """Every cut with every kind of outage, and the name of the side effect."""
    for power in POWERS:
        effects, eventful = undisturbed(scenario, power)
        for number, effect in enumerate(effects, 1):
            for kind_name, kind in KINDS.items():
                for when in When:
                    if when is When.MIDDLE and effect == 'store' and not kind.host_only:
                        continue        # rolled back: the same as before it
                    if ALL or number in eventful:
                        yield Case(scenario.name, power, Cut(number, when), kind_name), effect


def sample(found: Sequence[tuple[Case, str]], dice: random.Random) -> list[Case]:
    """Few cases in which every kind of outage meets every moment and every power source, and every kind
    of side effect every moment, with the host on and with the host gone. Two kinds are left out that are
    much like others."""
    meets = {case: {(case.kind, str(case.cut.when)), (case.kind, case.power),
                    (f'{effect} {KINDS[case.kind].hits_the_host}', str(case.cut.when))}
             for case, effect in found if case.kind not in ('host-on', 'site-last')}
    missing = set[tuple[str, str]]().union(*meets.values())
    chosen = []
    while missing:
        some = dice.sample(sorted(meets, key=str), min(100, len(meets)))
        best = max(some, key=lambda case: len(meets[case] & missing))
        if meets[best] & missing:
            missing -= meets[best]
            chosen.append(best)
    return chosen


def followed(case: Case, dice: random.Random) -> Case:
    """The same with a second outage while hostnap is still busy with the first."""
    return Case(case.scenario, case.power, case.cut, case.kind,
                (Cut(dice.randint(1, 25), dice.choice(list(When))), dice.choice(list(KINDS))))


class Sweep(unittest.TestCase):
    """The base of the tests in the other files. ``unittest`` finds nothing to run in it."""

    def sweep(self, scenario: type[Scenario]) -> None:
        dice = random.Random(scenario.name)
        if ONLY:
            wanted = Case.parse(ONLY)
            chosen = [wanted] if wanted.scenario == scenario.name else []
        elif ALL:
            every = [case for case, _ in cases(scenario)]
            chosen = [*every, *(followed(case, dice) for case in every)][PIECE - 1::PIECES]
        else:
            chosen = sample(list(cases(scenario)), dice)
            chosen += [followed(case, dice) for case in chosen[::8]]
        for case in chosen:
            with self.subTest(f'HOSTNAP_CUT={case}'):
                self.live_through(scenario, case)

    def live_through(self, scenario: type[Scenario], case: Case) -> Scenario:
        day = scenario(case.power, case)
        try:
            day.live()
        except AssertionError as error:
            self.fail(f'{error}\n{day.lab.describe()}')
        finally:
            day.lab.close()     # at once: hundreds of them would fill the memory
        return day


def ask(lab: Lab, act: Callable[[Any], Any], refusal: type[Exception]) -> Any:
    """Somebody asks and takes no for an answer. None if it was a no."""
    try:
        return lab.do(act)
    except refusal:
        return None
