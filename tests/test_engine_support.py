"""A whole hostnap engine in the simulated lab, shared by the engine's tests.

``Lab`` owns the world and the disk, both of which outlive the hostnap process. ``Lab.run`` lets time
pass and checks after every tick that no promise is broken.
"""
from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hostnap import holds
from hostnap.cluster import ClusterWatch
from hostnap.config import Config, parse
from hostnap.engine import Engine, drilled
from hostnap.hooks import HookRunner
from hostnap.model import Blocker, Mode, Phase
from hostnap.parts import Look, Part
from hostnap.power import PowerPanel, ShellyMeter, build_driver
from hostnap.probes import Probes
from hostnap.pve import Endpoint, PveClient
from hostnap.remote import RemoteHost, SshTarget
from hostnap.sim.controller import SimPorts, Simulation, simulate
from hostnap.sim.crash import Controller, Lifeline, Outage, guard_store
from hostnap.sim.invariants import Hold, Report, check, check_settled
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.world import World
from hostnap.store import Event, Operation, Store

logging.getLogger('hostnap').addHandler(logging.NullHandler())      # its warnings are expected here

GUESTS = (4001, 4101)       # run whenever the host is on
MEMORY = Path('/dev/shm')   # a disk that needs no time to sync, where there is one

BASE = """
[controller]
time_zone = "UTC"
check_every = "{check}"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://atlas.example.net:8006"]
token_file = "/etc/hostnap/token"
system_trust = true
[host.power]
{power}
[host.sleep]
idle = "{idle}"
{sleep}
[host.wake]
{wake}
[[host.guest]]
vmid = 4001
name = "media"
role = "{role}"
stop_order = 10
[[host.guest]]
vmid = 4002
name = "desktop"
role = "on_demand"
[[host.guest]]
vmid = 4101
name = "nas"
role = "{role}"
stop_order = 20
{more}
"""
IPMI = 'driver = "ipmi"\naddress = "192.0.2.21"\nuser = "hostnap"\npassword_file = "/etc/hostnap/bmc"'
WOL = ('driver = "wol"\nmac = "00:00:5E:00:53:01"\nbroadcast = "192.0.2.255"\npresumed_off = true')


def config(*, idle: str = '5m', check: str = '60s', power: str = IPMI, sleep: str = '', wake: str = '',
           more: str = '', role: str = 'service') -> Config:
    return parse(BASE.format(idle=idle, check=check, power=power, sleep=sleep, wake=wake, more=more,
                             role=role))


class Busy:
    """A part that says what the test tells it to."""
    name = 'busy'

    def __init__(self) -> None:
        self.found: list[Blocker] = []
        self.steps: list[Phase] = []
        self.on_blockers: Callable[[], object] = lambda: None
        self.on_step: Callable[[], bool] = lambda: False

    def blockers(self, look: Look) -> list[Blocker]:
        self.on_blockers()
        return list(self.found)

    def step(self, look: Look) -> bool:
        self.steps.append(look.phase)
        return self.on_step()


@dataclass
class Process:
    """One hostnap process."""
    engine: Engine
    store: Store
    panel: PowerPanel
    ports: SimPorts


class Lab:
    def __init__(self, settings: Config | None = None, *, world: World | None = None, awake: bool = True,
                 standalone: bool = False, armed: bool = True, ssh: bool = False,
                 meter: bool = False, outages: Sequence[Outage] = ()) -> None:
        self.config = settings or config()
        self.world = world or (standalone_lab if standalone else small_lab)(awake=awake)
        self.wol = self.config.host.power.driver == 'wol'
        if self.wol:
            self.world.bmc = None
        if not meter:
            self.world.plug = None
        self.meter = meter
        self.ssh = ssh
        self.simulation: Simulation = simulate(self.world)
        self.clock = self.simulation.clock
        self.folder = tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None)
        self.path = Path(self.folder.name) / 'hostnap.sqlite3'
        self.stores: list[Store] = []
        self.part = Busy()
        self.watching = True
        self.wishes: list[Callable[[], object]] = []    # done once in a tick; again if it dies or says False
        self.eventful: list[int] = []       # numbers of the effects of ticks in which something happened
        if armed:
            self.prove()
        self.controller: Controller[Process] = Controller(
            self.simulation, self.start, self.tick, watch=self.watch, outages=outages)

    def close(self) -> None:
        self.close_stores()
        self.folder.cleanup()

    def close_stores(self) -> None:
        for store in self.stores:
            store.close()
        self.stores.clear()

    def restart(self) -> None:
        """The process ends in an orderly way; the next ``run`` starts another."""
        self.controller.process = None

    # --- the process

    def start(self, ports: SimPorts, life: Lifeline) -> Process:
        host, world = self.config.host, self.world
        self.close_stores()     # a dead process no longer holds the file open
        store = guard_store(Store(self.path, ports.clock), life)
        self.stores.append(store)
        bmc = {} if world.bmc is None else {
            'address': world.bmc.address, 'user': world.bmc.user, 'password': world.bmc.password}
        if self.wol:
            driver = build_driver('wol', clock=ports.clock, runner=ports.runner, network=ports.network,
                                  mac=world.host.mac, broadcast='192.0.2.255')
        else:
            driver = build_driver('ipmi', clock=ports.clock, runner=ports.runner, network=ports.network,
                                  **bmc)
        meter = ShellyMeter(transport=ports.plug, clock=ports.clock, mac=world.plug.mac,
                            password=world.plug.password) if self.meter and world.plug else None
        power = host.power
        panel = PowerPanel(driver=driver, meter=meter, network=ports.network, clock=ports.clock, proofs=store,
                           address=host.address, off_confirm_s=power.off_confirm_s,
                           presumed_off=power.presumed_off, presumed_off_after_s=power.presumed_off_after_s)
        token = self.simulation.pve.tokens[0]
        pve = PveClient(host.name, [Endpoint('atlas', ports.pve)],
                        f'{token.user}!{token.tokenid}={token.secret}', ports.clock)
        ssh = RemoteHost(ports.runner, SshTarget('titan', host.address, 'hostnap', '/etc/hostnap/key',
                                                 '/etc/hostnap/known_hosts')) if self.ssh else None
        probes = Probes(host, runner=ports.runner, panel=panel, token_id=pve.token_id,
                        drilled=lambda: drilled(store, panel))
        parts: list[Part] = [probes, self.part]
        if host.cluster.watch:
            parts.append(ClusterWatch(host.cluster, store, ports.clock, pve, holds.WakeLimits(
                host.wake.linger_s, host.wake.cooldown_s, host.wake.automatic_per_day)))
        engine = Engine(self.config, store, ports.clock, pve, panel, parts, ssh=ssh,
                        hooks=HookRunner(host, ports.runner, store))
        return Process(engine, store, panel, ports)

    def tick(self, process: Process) -> float:
        life = self.controller.life
        before, count = process.engine.snapshot.step, len(life.effects)
        process.panel.refresh()
        self.wishes = [wish for wish in self.wishes if wish() is False]
        delay_s = process.engine.tick()
        if process.engine.snapshot.step != before or len(life.effects) > count + 1:
            self.eventful += range(count + 1, len(life.effects) + 1)
        return delay_s

    def prove(self) -> None:
        """As if a drill had passed and the owner had armed hostnap."""
        process = self.start(self.simulation.ports(), Lifeline(self.world))
        with process.store.tx() as tx:
            tx.put('drill', {'state': 'passed', 'at': tx.now, 'who': 'test',
                             'fingerprint': process.panel.fingerprint})
            tx.put('countdown', tx.now)
            tx.put('power_proofs', {
                source.name: {'identity': source.identity, 'on': tx.now, 'off': tx.now}
                for source in (process.panel.driver, process.panel.meter) if source})
            tx.set_mode(Mode.ARMED)

    # --- time

    def run(self, seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
        """True if ``until`` held after a tick. A process runs when this returns, even if one has died."""
        found = self.controller.run(seconds, until=lambda: self.controller.process is not None and until())
        while self.controller.process is None:
            self.controller.run(1)
        return found

    def until(self, phase: Phase, within_s: float = 1800.0) -> None:
        if not self.run(within_s, lambda: self.phase is phase):
            raise AssertionError(f'never {phase} within {within_s} s: {self.engine.snapshot}\n{self.story()}')

    def watch(self, process: Process) -> None:
        if self.watching:
            check(self.world, self.report(process.store))

    def settled(self, guests: Sequence[int] = GUESTS) -> None:
        check_settled(self.world, guests, self.report(self.store))

    @staticmethod
    def report(store: Store) -> Report:
        with store.read() as tx:
            op = tx.operation()
            demands, waiting = holds.live_demands(tx), holds.waiting(tx)
            found = [Hold(one.id, one.created, one.expires) for one in (*demands, *holds.live_leases(tx))]
        return Report(op.phase, op.deadline, holds=tuple(found),
                      power_off_decided=op.intents.get('power-off'),
                      met=tuple(one.id for one in demands if one not in waiting))

    # --- looking

    @property
    def process(self) -> Process:
        assert self.controller.process is not None
        return self.controller.process

    @property
    def engine(self) -> Engine:
        return self.process.engine

    @property
    def store(self) -> Store:
        return self.process.store

    @property
    def phase(self) -> Phase:
        return self.engine.snapshot.phase

    @property
    def op(self) -> Operation:
        with self.store.read() as tx:
            return tx.operation()

    def keys(self) -> set[str]:
        return {one.key for one in self.engine.snapshot.reasons if one.counts}

    def events(self, cause: str | None = None) -> list[Event]:
        with self.store.read() as tx:
            return tx.latest_events(1000, cause)[::-1]

    def causes(self) -> list[str]:
        return [event.cause for event in self.events()]

    def story(self) -> str:
        return '\n'.join(f'{event.at - self.world.now:8.0f} {event.cause}: {event.text}'
                         for event in self.events())

    def boots(self) -> int:
        return self.world.host.boots

    # --- doing

    def tx(self, do: Callable[[Any], Any]) -> Any:
        with self.store.tx() as tx:
            return do(tx)

    def before_commit(self, phase: Phase, do: Callable[[], object]) -> list[float]:
        """Do something in the tick that would begin a drain (``AWAKE``) or decide the power-off
        (``DRAINING``), after everything was looked at. The list returned holds the time once done."""
        engine, done = self.engine, []
        weigh = engine._weigh

        def hooked(*args: Any) -> Any:
            now = weigh(*args)
            if phase is Phase.AWAKE:
                due = not now.standing and engine._idle_s() >= self.config.host.sleep.idle_s
            else:
                due = not any(self.world.guests[vmid].running for vmid in GUESTS)
            if now.op.phase is phase and due and not done:
                done.append(self.world.now)
                do()
            return now
        engine._weigh = hooked      # type: ignore[method-assign]
        return done

    def stops_slowly(self, seconds: float) -> None:
        """The API of the host still answers for so long after the last guest has stopped."""
        gone = self.world._guests_are_gone
        self.world._guests_are_gone = (     # type: ignore[method-assign]
            lambda: self.world._host_later(seconds, gone))

    def demand(self, reason: str = 'a test', *, person: bool = True, source: str = 'cli') -> Any:
        return self.tx(lambda tx: holds.demand(tx, source, reason, explicit=True, person=person))
