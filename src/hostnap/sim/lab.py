"""One whole hostnap in one simulated world.

``Lab`` builds the program with the wiring of the daemon and lets it look after a world on simulated
time. The world and the disk outlive the hostnap process, as in reality, so outages can end the
process at any of its side effects and the next one has to find its way from what was saved. After
every tick everything that hostnap believes is compared with the truth.

People act through ``do`` and ``after``: what they do reaches the store just before a tick, as a
request over the API does, and is asked again if hostnap dies while it answers.

Two things are different from the daemon. All threads take turns on one clock, and the wake fronts do
not listen, because real sockets know no simulated time: ``knock`` is a client at the door of one.
"""
from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from .. import claims, holds
from ..answer.manager import AnswerTarget
from ..backup import State
from ..config import Config, HttpFront, IpmiPower, RedfishPower, TcpFront
from ..engine import Snapshot
from ..fronts.limits import Limits
from ..fronts.service import Desk
from ..model import Claim, Demand, HostnapError, Lease, Phase, Role
from ..store import CAUSES, Event, Store
from ..wiring import App, assemble, simulated_ports
from .controller import SimPorts, Simulation, simulate
from .crash import Controller, Lifeline, Outage, guard_opening, guard_store
from .invariants import Broken, Granted, Hold, Recorded, Report, check, check_settled
from .truth import Actor
from .world import World

T = TypeVar('T')

MEMORY = Path('/dev/shm')       # a disk that needs no time to sync, where there is one
POWER_LOOK_S = 60.0             # how often the daemon reads the power sources at the least
FIRST_READ_S = 2.0              # what the daemon's threads need for the first answers after a start
ANSWER_TURN_S = 1.0             # the answerer's probes are a second apart, and its leases a few seconds long
SETTLE_S = 3600.0
ALL_WINDOWS = 1000              # more than any test has
ENTITLES = re.compile(r'\b[cdl]-[0-9a-f]{24}\b')      # whoever knows such an id can end the hold


@dataclass
class Process:
    """One hostnap process, with what its threads remember."""
    app: App
    has_begun: bool = False     # with its first tick, which no reading of a power source has preceded
    due: float = 0.0            # when the engine wants its next tick
    has_ticked: bool = False    # the engine, in this step
    effects: int = 0            # how many side effects there had been before this step
    step: str = ''              # and what hostnap was doing then


@dataclass(order=True)
class _Wish:
    """Something a person does at a certain time, until hostnap has answered."""
    at: float
    order: int
    act: Callable[[App], object] = field(compare=False)


class Lab:
    def __init__(self, config: Config, world: World) -> None:
        """The instruments that ``config`` does not mention are taken out of the world: nobody can be
        blamed for not reading them."""
        self.config, self.world = config, world
        if not isinstance(config.host.power, IpmiPower | RedfishPower):
            world.bmc = None
        if config.host.power.meter is None:
            world.plug = None
        self.simulation: Simulation = simulate(world)
        # The simulated interface must know which addresses have owners to watch, as the real one
        # knows every address on its wire.
        self.simulation.answer.configure([AnswerTarget(one.address, one.mac, one.guest)
                                          for one in config.answer.addresses])
        self.mistakes_allowed = False       # True for a test that breaks hostnap itself
        self.disk_fails = False             # True for one that takes its disk away: a tick may fail then
        # Numbers of the side effects of the present process in ticks in which something happened: an event,
        # a request, another step. In all others hostnap only saves again that nothing did.
        self.eventful: list[int] = []
        # How long after the last outage the host was first asleep, or awake with its guests, and hostnap
        # knew it. None while that is still to come.
        self.recovered_in_s: float | None = None
        self._cards = {card.name: card.pci or f'mapping={card.mapping}' for card in config.host.gpus}
        self._folder = tempfile.TemporaryDirectory(prefix='hostnap-', dir=MEMORY if MEMORY.is_dir() else None)
        self._wishes: list[_Wish] = []
        self._count = 0
        self._heard = 0                     # the last event that was examined
        self._wake_failed = False           # the last one, according to the events
        self._open_apps: list[App] = []
        self.controller: Controller[Process] = Controller(
            self.simulation, self._start, self._tick, watch=self._watch)

    def close(self) -> None:
        self._close_apps()
        self._folder.cleanup()

    def __enter__(self) -> Lab:
        return self

    def __exit__(self, *problem: object) -> None:
        self.close()

    # --- the process ------------------------------------------------------------------------

    def _start(self, ports: SimPorts, life: Lifeline) -> Process:
        self._close_apps()      # the kernel has closed the files of a dead process
        with guard_opening(Store, life):
            app = assemble(self.config, simulated_ports(self.simulation, self.config, ports),
                           state_dir=Path(self._folder.name))
        self.eventful = [*range(1, len(life.effects) + 1)]
        self._open_apps.append(app)
        guard_store(app.store, life)
        for listener in app.fronts.listeners:
            listener.problem = ''
        app.answer.start(threads=False)   # its turns come with the ticks, as every thread's does
        return Process(app)

    def _close_apps(self) -> None:
        while self._open_apps:
            self._open_apps.pop().close()

    def _tick(self, process: Process) -> float:
        """What the threads of the daemon do in turn. The power sources are read more often than the
        engine looks, or their answers would be too old to count. Only the first look of a process does
        not wait for them."""
        app, world = process.app, self.world
        process.effects, process.step = len(self.controller.life.effects), app.engine.snapshot.step
        if process.has_begun:
            app.panel.refresh()
        while self._wishes and self._wishes[0].at <= world.now:
            self._wishes[0].act(app)
            self._wishes.pop(0)             # not before it was answered
            process.due = world.now
        for listener in app.fronts.claim_listeners():
            listener.problem = ''           # as with the fronts themselves: no socket is opened here
        process.has_ticked = world.now >= process.due
        if process.has_ticked:
            process.due = app.engine.tick() + world.now
            app.alerts.deliver()
        app.answer.turn()       # the answerer's threads take their turn here, as everywhere else
        next_wish = self._wishes[0].at if self._wishes else process.due
        power_look_s, process.has_begun = POWER_LOOK_S if process.has_begun else FIRST_READ_S, True
        if app.answer.configured:           # its threads do not wait for the engine
            power_look_s = min(power_look_s, ANSWER_TURN_S)
        return min(process.due - world.now, next_wish - world.now, power_look_s)

    @property
    def app(self) -> App:
        """The running program. Between two ticks nobody else uses it."""
        while self.controller.process is None:
            self.controller.run(1)
        return self.controller.process.app

    @property
    def snapshot(self) -> Snapshot:
        return self.app.engine.snapshot

    @property
    def phase(self) -> Phase:
        return self.snapshot.phase

    def down(self, seconds: float, *, reboots: bool = True, host_too: bool = False) -> None:
        """hostnap does not run for a while; with ``host_too`` the mains of the whole site are gone."""
        world = self.world
        self._close_apps()
        self.controller.process = None
        world.controller_runs = False
        if host_too:
            world.cut_mains()
        world.advance(seconds)
        if host_too:
            world.restore_mains()
        if reboots:
            self.simulation.clock.reboot()

    def restart(self, outages: Sequence[Outage]) -> None:
        """hostnap is started again, and this process and the next ones will end like this."""
        self.down(1.0, reboots=False)
        self.controller.outages = list(outages)

    # --- time -------------------------------------------------------------------------------

    def run(self, seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
        """True if ``until`` held after a tick."""
        return self.controller.run(
            seconds, until=lambda: self.controller.process is not None and until())

    def run_to(self, when: float) -> None:
        self.run(when - self.world.now)

    def until(self, what: Phase | Callable[[], bool], within_s: float) -> None:
        """Like ``run``, and a failure if it does not come true."""
        def holds_now() -> bool:
            return self.phase is what if isinstance(what, Phase) else what()
        if not self.run(within_s, holds_now):
            wanted = what if isinstance(what, Phase) else 'what was expected'
            raise Broken(f'not {wanted} within {within_s:.0f} s\n{self.describe()}')

    def settle(self, within_s: float = SETTLE_S) -> None:
        """Until the host sleeps, or is awake with all its guests, and hostnap knows it."""
        def settled() -> bool:
            try:
                self.check_settled()
            except Broken:
                return False
            return True
        if not self.run(within_s, settled):
            self.check_settled()        # says what is missing

    def check_settled(self) -> None:
        """While a claim lives, the guests that lend it their card need not run."""
        with self.app.store.read() as tx:
            lent = bool(claims.live(tx))
        always = [guest.vmid for guest in self.config.host.guests
                  if guest.role is not Role.ON_DEMAND and self.world.guests[guest.vmid].onboot
                  and not (lent and guest.reclaimable)]
        check_settled(self.world, always, self.report(self.app))

    # --- people -----------------------------------------------------------------------------

    def after(self, delay_s: float, act: Callable[[App], object]) -> None:
        """Somebody asks hostnap for something later. What it refuses ends the test."""
        self._count += 1
        self._wishes.append(_Wish(self.world.now + delay_s, self._count, act))
        self._wishes.sort()
        if self.controller.process is not None:     # it may be planned before the next tick
            self.controller.process.due = min(self.controller.process.due, self._wishes[0].at)

    def do(self, act: Callable[[App], T]) -> T:
        """Somebody asks now and gets the answer, which may be a HostnapError. A second passes first,
        because nobody is as quick as the last tick."""
        answers: list[T] = []
        refusals: list[HostnapError] = []

        def ask(app: App) -> None:
            try:
                answers.append(act(app))
            except HostnapError as error:
                refusals.append(error)
        self.world.advance(1.0)
        self.after(0.0, ask)
        self.until(lambda: bool(answers or refusals), SETTLE_S)
        if refusals:
            raise refusals[0]
        return answers[0]

    def wake(self, reason: str = 'a person asks', *, source: str = 'cli') -> str:
        """The id of the demand of a person at the command line."""
        def ask(app: App) -> str:
            with app.store.tx() as tx:
                asked = holds.demand(tx, source, reason, explicit=True, person=True, limits=app.limits)
            return asked.demand.id
        return self.do(ask)

    def knock(self, front: str, reason: str = 'a client connects') -> None:
        """A client reaches a wake front with something that its rules take for use."""
        def ask(app: App) -> None:
            Desk(front, guest, app.store, app.clock, Limits(), app.limits, app.engine.nudge).ask(reason)
        guest = next(one.guest for one in self.config.fronts
                     if one.name == front and isinstance(one, HttpFront | TcpFront))
        self.do(ask)

    def claim(self, request: claims.ClaimRequest) -> str:
        """The id of a new claim. ``op_id`` makes it one claim even if hostnap dies meanwhile."""
        def ask(app: App) -> str:
            with app.store.tx() as tx:
                return claims.acquire(tx, request, self.config.host).claim.id
        return self.do(ask)

    def claim_state(self, claim_id: str) -> str:
        with self.app.store.read() as tx:
            return claims.find(tx, claim_id).claim.state

    def arm(self) -> None:
        """What an owner has to do: wait for the first "would have slept", run the drill, arm."""
        self.until(lambda: self.snapshot.virtual_sleep is not None, SETTLE_S + 4 * self._idle_s)
        self.drill()
        self.do(lambda app: app.engine.arm('ann'))

    def drill(self) -> None:
        self.do(lambda app: app.engine.start_drill('ann'))
        self.until(lambda: self.snapshot.drill is not None
                   and self.snapshot.drill.state in ('passed', 'failed'), 2 * SETTLE_S)
        if self.snapshot.drill is None or self.snapshot.drill.state != 'passed':
            raise Broken(f'the drill did not pass\n{self.describe()}')

    @property
    def _idle_s(self) -> float:
        return self.config.host.sleep.idle_s

    # --- what must always hold --------------------------------------------------------------

    def _watch(self, process: Process) -> None:
        """What was done between two ticks is seen after the second one: the world forgets nothing."""
        self._check_answers()
        if not process.has_ticked:
            return
        app = process.app
        with app.store.read() as tx:
            events = tx.events_after(self._heard)
        effects = self.controller.life.effects
        if events or app.engine.snapshot.step != process.step or {*effects[process.effects:]} - {'store'}:
            self.eventful += range(process.effects + 1, len(effects) + 1)
        # No run is recorded as ended without an event, and looking them all up takes long.
        check(self.world, self.report(app, runs=bool(events)))
        self._check_events(app, events)
        self._check_explanation(app.engine.snapshot)
        self._check_runs_are_known(app)
        self._follow_recovery()

    def _check_answers(self) -> None:
        """Two machines never use one address: hostnap answers for an address only while the
        machine that owns it is off. The answerer has had its turn in this tick."""
        net = self.simulation.answer
        for address in sorted(net.addresses()):
            if net.owner_is_on(address):
                raise Broken(f'hostnap answers for {address} while the machine that owns it is on')

    def _follow_recovery(self) -> None:
        back = self.controller.power_is_back
        if self.world.now < back or back == float('-inf'):
            self.recovered_in_s = None
        elif self.recovered_in_s is None:
            with suppress(Broken):
                self.check_settled()
                self.recovered_in_s = self.world.now - back

    def report(self, app: App, *, runs: bool = True) -> Report:
        """All that hostnap believes, for the invariants."""
        with app.store.read() as tx:
            op, found = tx.operation(), claims.live(tx)
            demands, waiting = holds.live_demands(tx), holds.waiting(tx)
            wanted: list[Demand | Lease | Claim] = [
                *demands, *holds.live_leases(tx),
                *(one.claim for one in found if one.claim.state != 'granted')]
        granted = [Granted(one.claim.id, tuple(self._cards[name] for name in one.claim.gpus),
                           one.granted_at or 0.0, one.claim.expires, one.claim.guest)
                   for one in found if one.claim.state == 'granted']
        ended = [Recorded(one.run_key, one.state is State.OK)
                 for window in (app.backup.history(ALL_WINDOWS) if runs else ()) for one in window.attempts
                 if one.ended_at is not None and one.run_key]
        return Report(op.phase, op.deadline, attempts=tuple(ended), claims=tuple(granted),
                      holds=tuple(Hold(one.id, one.created, one.expires) for one in wanted),
                      power_off_decided=op.intents.get('power-off'),
                      can_tell_off=bool(app.panel.proven),
                      met=tuple(one.id for one in demands if one not in waiting))

    def _check_events(self, app: App, events: Sequence[Event]) -> None:
        """No secret and no id of a hold in what everybody may read, no unknown cause, no mistake inside
        hostnap, and no word of a failed wake where none has failed."""
        for event in events:
            self._heard = event.seq
            if event.cause in ('wake-failed', 'awake', 'external-on', 'asleep'):
                self._wake_failed = event.cause == 'wake-failed'
            text = f'{event.text} {dict(event.detail)}'
            if ENTITLES.search(text):
                raise Broken(f'an event of the kind {event.cause} contains the id of a hold: {text}')
            if event.cause not in CAUSES:
                raise Broken(f'the event cause {event.cause!r} is not registered')
            if any(secret in text for secret in self.world.secrets):
                raise Broken(f'an event of the kind {event.cause} contains a secret')
            mistake = 'made a mistake' in text or (event.cause == 'tick-failed' and not self.disk_fails)
            if mistake and not self.mistakes_allowed:
                raise Broken(f'{event.text}\n{self._story(app)}')
        seen = app.engine.snapshot
        if seen.phase is Phase.ASLEEP and seen.last_failure and not self._wake_failed:
            raise Broken(f'hostnap says that the last wake failed, which is not true: {seen.last_failure}\n'
                         f'{self._story(app)}')

    @staticmethod
    def _check_explanation(seen: Snapshot) -> None:
        """While the host is awake, hostnap says why, or for how long it has been unused, or what is wrong
        with hostnap itself. In the tick that found it awake, nothing had been asked yet."""
        said = seen.problem or any(reason.counts and reason.text.strip() for reason in seen.reasons)
        if seen.phase is Phase.AWAKE and seen.at - seen.since > POWER_LOOK_S and seen.idle_s is None \
                and not said:
            raise Broken(f'hostnap does not say why the host is awake: {seen}')

    def _check_runs_are_known(self, app: App) -> None:
        """Nothing that hostnap has started goes on without hostnap watching it."""
        going = [run for run in self.world.runs.values() if run.active and run.actor is Actor.CONTROLLER]
        if not going:
            return
        live = [one for window in app.backup.current() for one in window.attempts if one.ended_at is None]
        for run in going:
            if not any(one.run_key == run.key or one.id in run.key or one.state is State.STARTING
                       or (one.plan.service and one.plan.service in run.key) for one in live):
                raise Broken(f'{run.key} runs, and hostnap does not watch it\n{self._story(app)}')

    # --- what came out ----------------------------------------------------------------------

    def events(self, *causes: str) -> list[Event]:
        """Oldest first."""
        with self.app.store.read() as tx:
            return [event for event in tx.events_after(0, 100_000) if not causes or event.cause in causes]

    def alerts(self, kind: str = 'alert') -> list[str]:
        """The causes of the messages that reached the owner."""
        return [str(event['cause']) for _, _, event in self.simulation.notifier.sent if event['kind'] == kind]

    def asked(self, what: str) -> int:
        """How often hostnap really asked for this, for example ``host.shutdown``."""
        return len(self.world.entries(what, actor=Actor.CONTROLLER))

    def describe(self) -> str:
        return f'{self.snapshot.step} {[one.text for one in self.snapshot.reasons]}\n{self._story(self.app)}'

    def _story(self, app: App) -> str:
        with app.store.read() as tx:
            events: list[Any] = tx.latest_events(60)[::-1]
        return '\n'.join(f'{event.at - self.world.now - self.world.clock_error:9.0f} {event.cause}: '
                         f'{event.text}' for event in events)
