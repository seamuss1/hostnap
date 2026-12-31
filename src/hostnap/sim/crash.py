"""Cut the controller off at any of its side effects, and start it again.

Every side effect gets a number. One cut names a number and a moment:

- ``before``: the process dies and nothing has left it;
- ``middle``: a request is on its way and lands after the process has died; a transaction has
  run its statements but is not committed, so it is rolled back;
- ``after``: the effect is complete, and the process dies before it can use the answer.

A dead process has no effects any more, not even from its ``finally`` blocks.

A cut can also hit the host alone. Then hostnap goes on, and the same three moments say when the host
goes away: before the request reaches it, while it is doing what was asked, or once it has answered.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from posixpath import basename
from typing import Any, Generic, Protocol, TypeVar

from ..model import HostnapError
from ..ports import Answer, AnswerNet, Clock, Finished, Network, Notifier, Runner, Transport
from .controller import SimPorts, Simulation
from .truth import Truth

FLIGHT_S = 2.0      # how long a request of a dead process is still on its way

T = TypeVar('T')
ProcessT = TypeVar('ProcessT')


class ControllerDied(BaseException):
    """The end of the process. Not an ``Exception``: no error handling may survive it."""


class When(StrEnum):
    BEFORE = 'before'
    MIDDLE = 'middle'
    AFTER = 'after'


@dataclass(frozen=True)
class Cut:
    effect: int             # 1 is the first side effect of the process
    when: When


def every_cut(effects: int) -> Iterator[Cut]:
    """All moments at which a process with this many side effects can die."""
    for number in range(1, effects + 1):
        for when in When:
            yield Cut(number, when)


class Lifeline:
    """Counts the side effects of one process and strikes at the chosen one. That ends the process,
    unless it is ``spared``."""

    def __init__(self, truth: Truth, cut: Cut | None = None, on_strike: Callable[[], None] = lambda: None,
                 *, spared: bool = False) -> None:
        self.truth = truth
        self.cut = cut
        self.spared = spared
        self.effects: list[str] = []
        self.dead = False
        self._on_strike = on_strike

    def check(self) -> None:
        if self.dead:
            raise ControllerDied

    def strike(self) -> None:
        self.dead = not self.spared
        self._on_strike()
        self.check()

    def count(self, name: str) -> When | None:
        """Register the next side effect. Strikes here if the cut is before it, and otherwise says
        what the caller still has to do."""
        self.check()
        self.effects.append(name)
        if self.cut is None or self.cut.effect != len(self.effects):
            return None
        when = self.cut.when
        if when is When.BEFORE:
            self.strike()
            return None
        if when is When.MIDDLE and self.spared:
            self.truth.after(FLIGHT_S, self.strike)
            return None
        return when

    def effect(self, name: str, do: Callable[[], T]) -> T:
        when = self.count(name)
        if when is When.MIDDLE:
            self.truth.after(FLIGHT_S, lambda: _unheard(do))
            self.strike()
        try:
            return do()
        finally:
            if when is When.AFTER:
                self.strike()

    def read(self, do: Callable[[], T]) -> T:
        """A question changes nothing, but a dead process cannot ask it."""
        self.check()
        return do()

    def guard(self, ports: SimPorts) -> SimPorts:
        """The same ports, with this process's life in between."""
        return SimPorts(_Clock(ports.clock, self), _Transport(ports.pve, self, 'pve'),
                        _Transport(ports.redfish, self, 'redfish'), _Transport(ports.plug, self, 'plug'),
                        _Runner(ports.runner, self), _Network(ports.network, self),
                        _Notifier(ports.notifier, self),
                        answer=None if ports.answer is None else _AnswerNet(ports.answer, self))


def _unheard(do: Callable[[], object]) -> None:
    with suppress(HostnapError):    # the answer to a process that no longer exists
        do()


@dataclass(frozen=True)
class _Clock:
    inner: Clock
    life: Lifeline

    def now(self) -> float:
        return self.life.read(self.inner.now)

    def monotonic(self) -> float:
        return self.life.read(self.inner.monotonic)

    def boot_id(self) -> str:
        return self.life.read(self.inner.boot_id)

    def synchronised(self) -> bool:
        return self.life.read(self.inner.synchronised)


@dataclass(frozen=True)
class _Transport:
    inner: Transport
    life: Lifeline
    name: str

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                headers: Mapping[str, str] | None = None, timeout_s: float = 10.0) -> Answer:
        def ask() -> Answer:
            return self.inner.request(method, path, params, headers=headers, timeout_s=timeout_s)
        # The plug is asked for its reading with a POST.
        called = str((params or {}).get('method', ''))
        if method == 'GET' or called.partition('.')[2].startswith('Get'):
            return self.life.read(ask)
        return self.life.effect(f'{self.name} {method} {path}', ask)


@dataclass(frozen=True)
class _Runner:
    inner: Runner
    life: Lifeline

    def run(self, argv: Sequence[str], *, stdin: str = '', env: Mapping[str, str] | None = None,
            timeout_s: float = 20.0) -> Finished:
        def start() -> Finished:
            return self.inner.run(argv, stdin=stdin, env=env, timeout_s=timeout_s)
        name = basename(argv[0])
        if name == 'ping' or (name == 'ipmitool' and argv[-1] == 'status'):
            return self.life.read(start)
        return self.life.effect(f'run {name}', start)


@dataclass(frozen=True)
class _Network:
    inner: Network
    life: Lifeline

    def ping(self, address: str, timeout_s: float = 2.0) -> bool | None:
        return self.life.read(lambda: self.inner.ping(address, timeout_s))

    def port_open(self, address: str, port: int, timeout_s: float = 2.0) -> bool | None:
        return self.life.read(lambda: self.inner.port_open(address, port, timeout_s))

    def send_udp(self, payload: bytes, address: str, port: int, *, interface: str = '') -> None:
        self.life.effect(f'udp {address}:{port}',
                         lambda: self.inner.send_udp(payload, address, port, interface=interface))


@dataclass(frozen=True)
class _Notifier:
    inner: Notifier
    life: Lifeline

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        self.life.effect('notify', lambda: self.inner.send(subject, text, event))


@dataclass(frozen=True)
class _AnswerNet:
    """The claim interface of a simulated world. Every change to it is a side effect that can be
    cut: a process that dies between two of them leaves the interface as it is, and the next
    start reconciles it."""
    inner: AnswerNet
    life: Lifeline

    def claim_mac(self) -> str:
        return self.life.read(self.inner.claim_mac)

    def our_macs(self) -> frozenset[str]:
        return self.life.read(self.inner.our_macs)

    def selftest(self) -> list[str]:
        return self.life.read(self.inner.selftest)

    def addresses(self) -> frozenset[str]:
        return self.life.read(self.inner.addresses)

    def add_address(self, address: str, valid_lft: int) -> None:
        self.life.effect(f'answer add {address}', lambda: self.inner.add_address(address, valid_lft))

    def renew_address(self, address: str, valid_lft: int) -> None:
        self.life.effect(f'answer renew {address}',
                         lambda: self.inner.renew_address(address, valid_lft))

    def remove_address(self, address: str) -> None:
        self.life.effect(f'answer remove {address}',
                         lambda: self.inner.remove_address(address))

    def remove_all(self) -> None:
        self.life.effect('answer remove all', self.inner.remove_all)

    def send(self, frame: bytes) -> None:
        self.life.effect('answer send', lambda: self.inner.send(frame))

    def recv(self, timeout_s: float = 1.0) -> bytes | None:
        return self.life.read(lambda: self.inner.recv(timeout_s))

    def close(self) -> None:
        self.life.effect('answer close', self.inner.close)


COMMIT = '_commit'


class Commits(Protocol):
    """The part of the store that matters here: all that it saves goes through this one method."""

    def _commit(self, db: sqlite3.Connection) -> None: ...


StoreT = TypeVar('StoreT', bound=Commits)


def guard_store(store: StoreT, life: Lifeline) -> StoreT:
    """Make everything that this store object saves from now on a side effect that can be cut. The method
    is replaced on the object, so that what the store saves by itself is counted too."""
    setattr(store, COMMIT, _counted(store._commit, life))
    return store


@contextmanager
def guard_opening(kind: type[Commits], life: Lifeline) -> Iterator[None]:
    """The same for all that a store of this kind saves while it is being opened."""
    commit = kind._commit

    def counted(store: Commits, db: sqlite3.Connection) -> None:
        _counted(lambda inner: commit(store, inner), life)(db)
    setattr(kind, COMMIT, counted)
    try:
        yield
    finally:
        setattr(kind, COMMIT, commit)


def _counted(commit: Callable[[sqlite3.Connection], None],
             life: Lifeline) -> Callable[[sqlite3.Connection], None]:
    def save(db: sqlite3.Connection) -> None:
        when = life.count('store')
        if when is When.MIDDLE:
            life.strike()           # everything is written, and nothing of it counts
        commit(db)
        if when is When.AFTER:
            life.strike()
    return save


@dataclass(frozen=True)
class Outage:
    """One cut, and what it does beyond ending the process. What a returning mains supply does to
    the host is up to ``Host.after_mains``."""
    cut: Cut
    down_s: float = 30.0            # until the process runs again
    reboots: bool = True            # the controller lost power, not only the process
    host_too: bool = False          # the same power cut takes the host
    host_only: bool = False         # it takes nothing but the host, for ``down_s``; hostnap goes on


class Controller(Generic[ProcessT]):
    """Runs a hostnap process against a simulation, tick by tick, through outages.

    ``start`` builds a process from its ports, as the daemon does; state may survive only in what
    ``start`` reads back from disk. It gets the lifeline to guard its store with. ``tick`` makes
    one step and returns the seconds until the next. ``watch`` runs after every tick.
    """

    def __init__(self, simulation: Simulation, start: Callable[[SimPorts, Lifeline], ProcessT],
                 tick: Callable[[ProcessT], float], *, watch: Callable[[ProcessT], None] | None = None,
                 outages: Sequence[Outage] = ()) -> None:
        self.simulation = simulation
        self.process: ProcessT | None = None
        self.life = Lifeline(simulation.world)
        self.starts = 0
        self.deaths = 0
        self.cuts = 0                       # deaths, and cuts that only the host has felt
        self.last_death = float('-inf')     # when
        self.power_is_back = float('-inf')  # when the last outage ended or will end
        self._start = start
        self._tick = tick
        self._watch = watch
        # One after the other. Each counts the side effects from the start of a process, or from the
        # outage before it if that one left the process alive.
        self.outages = list(outages)

    def run(self, seconds: float, *, until: Callable[[], bool] = lambda: False) -> bool:
        """Let the time pass. True as soon as ``until`` holds after a tick."""
        world = self.simulation.world
        end = world.now + seconds
        while world.now < end:
            try:
                delay_s = self._step()
            except ControllerDied:
                self._after_death()
                continue
            if until():
                return True
            world.advance(min(max(delay_s, 0.1), max(0.0, end - world.now)))
        return until()

    def _step(self) -> float:
        if self.process is None:
            self.starts += 1
            self.simulation.world.controller_runs = True
            self.life = Lifeline(self.simulation.world, on_strike=self._power_goes)
            self._plan_the_next()
            self.process = self._start(self.life.guard(self.simulation.ports()), self.life)
        delay_s = self._tick(self.process)
        if self._watch is not None:
            self._watch(self.process)
        return delay_s

    def _plan_the_next(self) -> None:
        life, before = self.life, len(self.life.effects)
        life.cut = None
        if self.outages:
            outage = self.outages[0]
            life.cut = replace(outage.cut, effect=before + outage.cut.effect)
            life.spared = outage.host_only

    def no_more_outages(self) -> None:
        """Those that are still to come are called off."""
        self.outages.clear()
        self.life.cut = None

    def _power_goes(self) -> None:
        if not self.outages:
            return              # called off while the request was on its way
        world, outage = self.simulation.world, self.outages[0]
        self.cuts += 1
        self.power_is_back = world.now + outage.down_s
        if outage.host_too or outage.host_only:
            world.cut_mains()
        if outage.host_only:
            world.after(outage.down_s, world.restore_mains)
            self.outages.pop(0)
            self._plan_the_next()

    def _after_death(self) -> None:
        outage = self.outages.pop(0)
        self.process = None
        self.deaths += 1
        world = self.simulation.world
        self.last_death = world.now
        world.controller_runs = False
        world.advance(outage.down_s)
        if outage.host_too:
            world.restore_mains()
        if outage.reboots:
            self.simulation.clock.reboot()
