"""``hostnap simulate``: a few days with hostnap, for somebody who has no Proxmox host at hand.

``run`` builds a simulated host that fits a configuration, lets the real hostnap look after it on a
clock that jumps from one look to the next, and writes a diary. People come and go on a fixed
timetable, so the same configuration always tells the same story. The owner in the story does what
a real one has to do: watch first, then run a drill, then arm hostnap.

``serve`` puts the simulated machines behind real sockets and writes everything that the real
``hostnapd`` needs to be run against them into one folder.
"""
from __future__ import annotations

import sys
import tempfile
import time as real_time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta, tzinfo
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import claims, daemon, holds, system
from ..config import (
    CommandPower,
    Config,
    HostConfig,
    IpmiPower,
    RedfishPower,
    UnitJob,
    VzdumpJob,
    WolPower,
    parse,
)
from ..model import HostnapError, Mode, Phase, Refused, Role
from ..ports import Finished
from ..wiring import App, assemble, simulated_ports
from .controller import Simulation, simulate
from .labs import small_lab
from .servers import SimulatedLab
from .systemd import Program, Service
from .tools import install_tools
from .truth import Actor
from .world import PERSON, Bmc, Guest, Host, HostState, Peer, Plug, Storage, World

MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0
LONGEST_DAYS = 31
PATIENCE_S = 30 * MINUTE        # how long somebody waits for the host before giving up
OWNER_WAITS_S = 30 * MINUTE     # after the first "would have slept", until the owner runs the drill
POWER_CUT_S = 20 * MINUTE
QUIET = 500.0                   # bytes per second of a guest that nobody uses
MEMORY = Path('/dev/shm')       # the database of a story is thrown away, so it need not reach a disk

# What hostnap records and the diary leaves out: single steps, and what the next line says anyway.
UNTOLD = frozenset({'demand', 'guest-stopped', 'guest-started', 'power-off-asked', 'asleep', 'awake',
                    'lease-acquired', 'lease-renewed', 'lease-released', 'lease-expired', 'claim-queued',
                    'claim-preparing', 'claim-renewed', 'window-opened', 'job-started', 'job-ok',
                    'drill-started', 'armed', 'store-created', 'controller-started', 'demand-withdrawn',
                    'restored', 'fault-cleared', 'wake-retry'})

EXAMPLE = """\
# A simulated host, written by "hostnap simulate". Nothing in here is real.

[controller]
time_zone = "{zone}"
{controller}
[host]
name = "titan"
address = "{host}"

[host.proxmox]
endpoints = ["https://{member}:8006"]
token_file = "{folder}/proxmox-token"
fingerprints = ["{fingerprint}"]

[host.power]
driver = "ipmi"
address = "{bmc}"
user = "hostnap"
password_file = "{folder}/ipmi-password"
{power}
[host.sleep]
idle = "{idle}"
{sleep}
[[host.guest]]
vmid = 4001
name = "media"
stop_order = 20

[[host.guest]]
vmid = 4002
name = "desktop"
role = "on_demand"

[[host.guest]]
vmid = 4101
name = "nas"
stop_order = 10

[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
guests = [4002]

[[backup.target]]
name = "nas"
guest = 4101
address = "{nas}"
user = "jobs"
key_file = "{folder}/ssh-key"
known_hosts_file = "{folder}/known_hosts"

[[backup.window]]
name = "nightly"
at = "{backup_at}"

[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
max_runtime = "1h"

[[backup.window.job]]
name = "database"
kind = "unit"
target = "nas"
unit = "save-database.service"
max_runtime = "1h"

[[backup.window.job]]
name = "guests"
kind = "vzdump"
guests = [4001, 4101]
storage = "backup1"
max_runtime = "1h"
{more}"""


# What "ip -j" says on a controller whose only address is its own loopback.
ADDRESSES = ('[{"ifname": "lo", "link_type": "loopback", "address": "00:00:00:00:00:00", '
             '"addr_info": [{"local": "127.0.0.1", "prefixlen": 8}]}]')


def example() -> Config:
    """The configuration of the story when the owner gives none. It has the host looked at less often
    than usual, because that is what a simulated week costs time for."""
    return parse(EXAMPLE.format(
        zone='UTC', controller='check_every = "3m"\n', host='192.0.2.20', member='192.0.2.10',
        fingerprint='00' * 32, bmc='192.0.2.21', nas='192.0.2.51', folder='/etc/hostnap', power='',
        backup_at='02:30', idle='30m', sleep='sample_max_age = "10m"\n', more=''))


# --- a world for a configuration ----------------------------------------------------------------

def world_for(config: Config) -> World:
    """A host that is on and has everything the configuration talks about."""
    host = config.host
    member = any(urlsplit(url).hostname not in (host.address, host.name) for url in host.proxmox.endpoints)
    # A host that starts a little faster than its owner allows; otherwise every wake would fail.
    pace = min(1.0, host.wake.ready_timeout_s / 240.0)
    machine = Host(name=host.proxmox.node, address=host.address, nodeid=2 if member else 0,
                   post_s=50.0 * pace, kernel_s=20.0 * pace, join_s=10.0 * pace)
    if isinstance(host.power, WolPower):
        machine.mac = host.power.mac
    world = World(host=machine)
    if member:
        world.add_peer(Peer())
        world.qdevice_votes = 1
    _add_power(world, host)
    _add_guests(world, host)
    _add_backups(world, config)
    world.add_machine(machine.name, address=host.ssh.address if host.ssh else '')
    world.already_on()
    return world


def _add_power(world: World, host: HostConfig) -> None:
    power, meter = host.power, host.power.meter
    world.bmc = world.plug = None
    if isinstance(power, IpmiPower):
        world.bmc = Bmc(address=power.address, user=power.user, privilege=power.privilege)
    elif isinstance(power, RedfishPower):
        world.bmc = Bmc(address=urlsplit(power.url).hostname or '', user=power.user)
    if meter is not None:
        mac = meter.mac.replace(':', '').upper()
        world.plug = Plug(address=urlsplit(meter.url).hostname or '', mac=mac,
                          device_id=f'shellyplugus-{mac.lower()}',
                          watts_off=min(3.5, meter.off_below_watts / 2),
                          watts_on=max(98.0, meter.on_above_watts * 2),
                          watts_boot=max(140.0, meter.on_above_watts * 2))
        if meter.password_file is None:
            world.plug.password = ''


def _add_guests(world: World, host: HostConfig) -> None:
    cards: dict[str, str] = {}      # name in the configuration -> what Proxmox calls it
    for number, card in enumerate(host.gpus, 3):
        address = card.pci.partition('.')[0] if card.pci else f'0000:{number:02x}:00'
        world.known_cards += (address,)
        if card.mapping:
            world.mappings[card.mapping] = address
        cards[card.name] = f'mapping={card.mapping}' if card.mapping else f'{address},pcie=1'
    held: set[str] = set()          # by guests that always run
    for number, guest in enumerate(host.guests):
        always_on = guest.role is not Role.ON_DEMAND
        mine = {card.name for card in host.gpus if guest.vmid in card.guests} - (held if always_on else set())
        if always_on:
            held |= mine
        world.add_guest(Guest(
            guest.vmid, guest.name or f'guest-{guest.vmid}', onboot=always_on, agent=True,
            address=f'192.0.2.{100 + number % 150}', traffic=min(QUIET, guest.traffic_limit / 4),
            gpus=tuple(cards[name] for name in sorted(mine)),
            shutdown_s=min(12.0, guest.stop_timeout_s / 2)))


def _add_backups(world: World, config: Config) -> None:
    for target in config.backup.targets:
        world.add_machine(target.name, address=target.address,
                          vmid=target.guest if target.guest in world.guests else None)
    for job in [job for window in config.backup.windows for job in window.jobs]:
        lasts_s = min(600.0, job.max_runtime_s / 3)
        if isinstance(job, VzdumpJob):
            if job.storage not in world.storages:
                world.add_storage(Storage(job.storage))
            for vmid in job.guests:
                if vmid in world.guests:
                    world.guests[vmid].backup_s = min(300.0, lasts_s)
            continue
        machine = world.machines[job.target]
        if isinstance(job, UnitJob):
            machine.services[job.unit] = Service(Program(lasts_s))
        else:
            machine.programs[job.command[0]] = Program(lasts_s)
        if job.verify:
            machine.programs[job.verify[0]] = Program(5.0)


def _fitted(config: Config) -> Config:
    """The configuration without what has no counterpart in a simulation: the fronts would open real
    ports, and a few addresses and program names mean something only at the owner's place."""
    power = config.host.power
    if isinstance(power, IpmiPower):
        power = replace(power, program=Path('/usr/bin/ipmitool'))
    elif isinstance(power, RedfishPower):
        power = replace(power, system='')
    elif isinstance(power, WolPower):
        power = replace(power, broadcast='255.255.255.255')
    return replace(config, fronts=(), host=replace(config.host, power=power, api_port=8006))


def _add_programs(simulation: Simulation, host: HostConfig) -> None:
    """The owner's own programs: the checks never find the host busy, and the power command works."""
    world, programs = simulation.world, simulation.runner.programs

    def idle(argv: Sequence[str], stdin: str, env: Mapping[str, str]) -> Finished:
        return Finished(0, '{"busy": false}', '')

    def switch(argv: Sequence[str], stdin: str, env: Mapping[str, str]) -> Finished:
        if isinstance(host.power, CommandPower) and tuple(argv) == host.power.turn_on:
            world.power_on(Actor.CONTROLLER, 'command')
            return Finished(0, '', '')
        return Finished(0, 'on\n' if world.chassis_on else 'off\n', '')
    for check in host.checks:
        programs[Path(check.command[0]).name] = idle
    if isinstance(host.power, CommandPower):
        for command in (host.power.turn_on, host.power.read or host.power.turn_on):
            programs[Path(command[0]).name] = switch


# --- what can go wrong --------------------------------------------------------------------------

@dataclass(frozen=True)
class Trouble:
    """Something that is broken from a quarter of the time until seven eighths of it, so that even one
    day has a night with it. ``begin`` and ``end`` change the world and say what happened. ``needs``
    tells why a configuration has no use for it, or nothing."""
    about: str
    begin: Callable[[World, HostConfig], str]
    end: Callable[[World, HostConfig], str]
    needs: Callable[[Config], str] = lambda config: ''
    drill_after: bool = False       # hostnap trusts the repaired thing only after another drill


def _first_service(world: World, host: HostConfig) -> Guest:
    return next(world.guests[guest.vmid] for guest in host.guests if guest.role is Role.SERVICE)


def _needs_service(config: Config) -> str:
    if any(guest.role is Role.SERVICE for guest in config.host.guests):
        return ''
    return 'There is no guest with the role "service" in this configuration.'


def _needs_bmc(config: Config) -> str:
    if isinstance(config.host.power, IpmiPower | RedfishPower):
        return ''
    return 'This configuration has no management controller that could be wrong.'


def _needs_vzdump(config: Config) -> str:
    jobs = [job for window in config.backup.windows for job in window.jobs if job.enabled]
    if any(isinstance(job, VzdumpJob) for job in jobs):
        return ''
    return 'There is no backup of the kind "vzdump" in this configuration.'


def _needs_switch(config: Config) -> str:
    if isinstance(config.host.power, CommandPower):
        return 'What your own power command does cannot be simulated in detail.'
    return ''


def _refuse_shutdown(world: World, host: HostConfig) -> str:
    guest = _first_service(world, host)
    guest.ignores_shutdown = True
    return f'From now on {guest.name} ignores every request to shut down.'


def _obey_shutdown(world: World, host: HostConfig) -> str:
    guest = _first_service(world, host)
    guest.ignores_shutdown = False
    return f'The owner has repaired {guest.name}. It shuts down again when it is asked.'


def _lie(world: World, host: HostConfig) -> str:
    assert world.bmc is not None
    world.bmc.says = 'off'
    return f'From now on the management controller says that {host.name} is off, even while it is on.'


def _tell_the_truth(world: World, host: HostConfig) -> str:
    assert world.bmc is not None
    world.bmc.says = ''
    return 'The owner has restarted the management controller. It tells the truth again.'


def _forget_wakes(world: World, host: HostConfig) -> str:
    world.host.wol_armed = False
    if world.bmc is not None:
        world.bmc.ignores = ('on',)
    return f'From now on {host.name} does not react when it is switched on from afar.'


def _obey_wakes(world: World, host: HostConfig) -> str:
    world.host.wol_armed = True
    if world.bmc is not None:
        world.bmc.ignores = ()
    return f'The owner has found the cause. {host.name} can be switched on from afar again.'


def _lose_backups(world: World, host: HostConfig) -> str:
    for guest in world.guests.values():
        guest.backup_fault = 'no_volume'
    return 'From now on Proxmox says that its backups went well, but no file arrives in the storage.'


def _keep_backups(world: World, host: HostConfig) -> str:
    for guest in world.guests.values():
        guest.backup_fault = ''
    return 'The owner has repaired the storage. Backups arrive in it again.'


def _nothing_yet(world: World, host: HostConfig) -> str:
    return ''       # the power goes in the middle of the next sleep, see Story._power_goes


TROUBLES: dict[str, Trouble] = {
    'refusing-guest': Trouble('a guest does not shut down when it is asked', _refuse_shutdown,
                              _obey_shutdown, _needs_service),
    'lying-bmc': Trouble('the management controller says "off" while the host is on', _lie,
                         _tell_the_truth, _needs_bmc, drill_after=True),
    'no-wake': Trouble('the host does not react when it is switched on', _forget_wakes, _obey_wakes,
                       _needs_switch),
    'lost-backup': Trouble('backups are reported as done, but nothing is stored', _lose_backups,
                           _keep_backups, _needs_vzdump),
    'power-cut': Trouble('the power fails for everything while the host goes to sleep', _nothing_yet,
                         _nothing_yet),
}


# --- the story ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Line:
    """One entry of the diary. ``alert``: hostnap told the owner about it at once."""
    at: float
    text: str
    alert: bool = False


@dataclass(frozen=True)
class Outcome:
    """What became of the days. ``broken`` lists promises that hostnap broke, judged by the truth of
    the simulation and not by what hostnap says; ``gaps`` what the simulator could not follow."""
    host: str
    since: float
    until: float
    asleep_s: float
    outage_s: float             # off without any merit of hostnap: no power, or a wake that had failed
    sleeps: int
    armed: bool
    alerts: int
    kwh: float                  # used, leaving the outage out
    kwh_always_on: float        # and what it would have been without hostnap
    broken: tuple[str, ...]
    gaps: tuple[str, ...]
    diary: tuple[Line, ...]


def require_possible(config: Config, days: int, trouble: str) -> None:
    """Raises ``Refused`` if there is no such story."""
    if not 1 <= days <= LONGEST_DAYS:
        raise Refused(f'The number of days must be from 1 to {LONGEST_DAYS}.')
    if trouble and (missing := TROUBLES[trouble].needs(config)):
        raise Refused(f'"{trouble}" cannot be shown. {missing}',
                      'Try it without --config, or choose another --fault.')


def run(config: Config, days: int = 7, trouble: str = '',
        tell: Callable[[Line], None] = lambda line: None) -> Outcome:
    """``tell`` gets each line of the diary as soon as it is known. Contacts nobody, and leaves
    nothing on the disk."""
    require_possible(config, days, trouble)
    with tempfile.TemporaryDirectory(prefix='hostnap-', dir=MEMORY if MEMORY.is_dir() else None) as folder:
        story = _Story(_fitted(config), days, trouble, Path(folder), tell)
        try:
            return story.run()
        finally:
            story.close()


class _Story:
    def __init__(self, config: Config, days: int, trouble: str, folder: Path,
                 tell: Callable[[Line], None]) -> None:
        self._config = config
        self._host = config.host
        self._trouble = trouble
        self._folder = folder
        self._tell = tell
        self._zone: tzinfo = config.controller.time_zone or UTC
        self._world = world_for(config)
        self._simulation = simulate(self._world)
        _add_programs(self._simulation, self._host)
        self._since = self._world.now
        self._until = self._since + days * DAY
        self._app: App | None = self._start()
        self._seq = 0
        self._asked = False
        self._drills = 0
        self._drill_due = False
        self._power_cut_from = self._since + (self._until - self._since) / 2 if trouble == 'power-cut' \
            else self._until
        self._diary: list[Line] = []
        self._asleep_s = self._outage_s = self._joules = 0.0
        self._wake_failed = False       # and the host has not come back since
        self._state = (self._since, False, False, self._world.watts)    # see _count_time
        self._write_timetable(days)

    def _start(self) -> App:
        return assemble(self._config, simulated_ports(self._simulation, self._config), state_dir=self._folder)

    def close(self) -> None:
        if self._app is not None:
            self._app.close()

    # -- the clock --

    def run(self) -> Outcome:
        world = self._world
        self._say(f'hostnap begins to watch {self._host.name}. It only observes and switches nothing off.')
        while world.now < self._until:
            app = self._app or self._start_again()
            app.panel.refresh()
            delay_s = app.engine.tick()
            self._read_events(app)
            self._wake_failed &= app.engine.snapshot.phase is not Phase.AWAKE
            self._count_time()
            self._act_as_owner(app)
            if world.now >= self._power_cut_from and app.engine.snapshot.phase is Phase.DRAINING:
                self._power_goes(app)
                delay_s = POWER_CUT_S
            self._wait(min(max(delay_s, 0.1), max(0.0, self._until - world.now)))
        return self._outcome()

    def _wait(self, seconds: float) -> None:
        """Until the next look at the host, or until somebody asks for it. As in the daemon, the power
        sources are read more often than that, or their answers would be too old to count."""
        self._asked = False
        while seconds > 0 and not self._asked:
            step_s = min(seconds, daemon.SLOWEST_POWER_LOOK_S)
            self._world.advance(step_s)
            self._count_time()
            seconds -= step_s
            if seconds > 0 and self._app is not None:
                self._app.panel.refresh()

    def _count_time(self) -> None:
        """Adds the time since the last call to what the host did then. Time passes in the looks of hostnap
        as well: a host that sleeps does not answer, and that takes a few seconds each time."""
        world = self._world
        since, off, outage, watts = self._state
        lasted_s = world.now - since
        if outage:
            self._outage_s += lasted_s
        else:
            self._joules += watts * lasted_s
            self._asleep_s += lasted_s if off else 0.0
        off = world.host.state is HostState.OFF
        self._state = (world.now, off, off and (self._wake_failed or not world.powered), world.watts)

    def _outcome(self) -> Outcome:
        self._count_time()
        world, app = self._world, self._app or self._start_again()
        always_on = (world.plug or Plug()).watts_on * (self._until - self._since - self._outage_s)
        with app.store.read() as tx:
            sleeps = len(tx.query("SELECT 1 FROM events WHERE cause = 'asleep'"))
        return Outcome(
            self._host.name, self._since, self._until, self._asleep_s, self._outage_s, sleeps,
            app.engine.snapshot.mode is Mode.ARMED, sum(line.alert for line in self._diary),
            self._joules / 3.6e6, always_on / 3.6e6, tuple(one.text for one in world.violations),
            tuple(world.unsupported), tuple(self._diary))

    # -- the diary --

    def _say(self, text: str, alert: bool = False, at: float | None = None) -> None:
        line = Line(self._world.now if at is None else at, text, alert)
        self._diary.append(line)
        self._tell(line)

    def _read_events(self, app: App) -> None:
        with app.store.read() as tx:
            events = tx.events_after(self._seq)
        if not events:
            return
        messages = self._simulation.notifier.sent
        known = len(messages)
        app.alerts.deliver()
        sent = {message['seq'] for _, _, message in messages[known:] if message['kind'] == 'alert'}
        for event in events:
            self._seq = event.seq
            self._wake_failed |= event.cause == 'wake-failed'
            repeated = event.cause == 'wake-failed' and event.seq not in sent
            if event.cause not in UNTOLD and not repeated:
                self._say(event.text, event.seq in sent, event.at)

    # -- the owner --

    def _act_as_owner(self, app: App) -> None:
        """First a day would pass like this; here half an hour of a virtual sleep has to do."""
        seen, drill = app.engine.snapshot, app.engine.snapshot.drill
        if seen.phase is not Phase.AWAKE or (seen.mode is Mode.ARMED and not self._drill_due):
            return
        try:
            if self._drill_due:
                self._drill_due = False
                self._run_drill(app)
            elif drill is not None and drill.state == 'passed':
                app.engine.arm('ann')
                self._say(f'ann arms hostnap. From now on it puts {self._host.name} to sleep.')
            elif seen.virtual_sleep is not None and self._drills < 3 \
                    and self._world.now - seen.virtual_sleep >= OWNER_WAITS_S \
                    and (drill is None or drill.state == 'failed'):
                self._run_drill(app)
        except Refused as error:
            self._say(f'ann is told: {error}')

    def _run_drill(self, app: App) -> None:
        app.engine.start_drill('ann')
        self._drills += 1
        self._say(f'ann runs "hostnap drill": {self._host.name} has to show that it goes off and comes back.')

    # -- people --

    def _write_timetable(self, days: int) -> None:
        """Everything that happens without hostnap, in the owner's time zone."""
        first = datetime.fromtimestamp(self._since, self._zone).date()
        service = next((one.vmid for one in self._host.guests if one.role is Role.SERVICE), None)
        demand = next((one.vmid for one in self._host.guests if one.role is Role.ON_DEMAND
                       and self._can_start(one.vmid)), None)
        for day in range(days + 1):
            date = first + timedelta(days=day)
            weekend = date.weekday() >= 5
            if service is not None:
                self._at(datetime.combine(date, time(19, 30), self._zone),
                         partial(self._watch_a_film, service, 3 * HOUR if weekend else 1.75 * HOUR))
            if demand is not None and date.weekday() in (2, 5):
                self._at(datetime.combine(date, time(14), self._zone), partial(self._work_at, demand))
            if self._host.gpus and date.weekday() in (1, 3):
                self._at(datetime.combine(date, time(10, 30), self._zone), self._claim_a_card)
        if self._trouble:
            trouble, length = TROUBLES[self._trouble], self._until - self._since
            self._world.after(length / 4, lambda: self._change(trouble.begin))
            self._world.after(length * 7 / 8, lambda: self._change(trouble.end, trouble.drill_after))

    def _at(self, moment: datetime, do: Callable[[], None]) -> None:
        delay_s = moment.timestamp() - self._world.now
        if delay_s > 0:
            self._world.after(delay_s, do)

    def _change(self, do: Callable[[World, HostConfig], str], drill_after: bool = False) -> None:
        if text := do(self._world, self._host):
            self._say(text)
        self._drill_due = drill_after

    def _can_start(self, vmid: int) -> bool:
        """Not if its graphics card always belongs to a guest that runs all the time."""
        held = {card for guest in self._world.guests.values() if guest.onboot for card in guest.gpus}
        return not held & set(self._world.guests[vmid].gpus)

    def _ask(self, source: str, reason: str, *, person: bool) -> bool:
        """The one way to wake the host, as a wake front or the command line uses it."""
        if self._app is None:
            self._say('The controller has no power, so nobody can ask for anything.')
            return False
        try:
            with self._app.store.tx() as tx:
                holds.demand(tx, source, reason, explicit=person, person=person, limits=self._app.limits)
        except Refused as error:
            self._say(f'Somebody is turned away: {error}')
            return False
        self._asked = True
        return True

    def _once(self, ready: Callable[[], bool], then: Callable[[], None], name: str,
              patience_s: float = PATIENCE_S) -> None:
        if ready():
            then()
        elif patience_s <= 0:
            self._say(f'Whoever wanted to use {name} has given up.')
        else:
            self._world.after(MINUTE / 2,
                              lambda: self._once(ready, then, name, patience_s - MINUTE / 2))

    def _watch_a_film(self, vmid: int, lasts_s: float) -> None:
        world, guest = self._world, self._world.guests[vmid]
        busy = 4.0 * next(one.traffic_limit for one in self._host.guests if one.vmid == vmid)
        quiet = guest.traffic

        def begin() -> None:
            self._say(f'Somebody uses {guest.name} for {lasts_s / HOUR:g} hours.')
            world.person_arrives(vmid, busy)
            world.after(lasts_s, lambda: world.person_leaves(vmid, quiet))
        if self._ask(f'front:{guest.name}', f'somebody opens {guest.name}', person=False):
            self._once(lambda: guest.running and guest.ready, begin, guest.name)

    def _work_at(self, vmid: int) -> None:
        world, guest = self._world, self._world.guests[vmid]

        def begin() -> None:
            self._say(f'ben starts {guest.name} and works there for 2 hours.')
            world.start_guest(guest, PERSON)
            world.after(2 * HOUR, end)

        def end() -> None:
            if guest.running:
                world.shutdown_guest(guest, PERSON, 180.0)
        if self._ask('cli:ben', f'work at {guest.name}', person=True):
            self._once(lambda: world.host_ready, begin, guest.name)

    def _claim_a_card(self) -> None:
        if self._app is None:
            return
        card = self._host.gpus[0].name
        request = claims.ClaimRequest((card,), 'cleo', 'render a film', 2 * HOUR, wait_s=HOUR,
                                      op_id=f'story-{self._world.now:.0f}')
        try:
            with self._app.store.tx() as tx:
                claim = claims.acquire(tx, request, self._host).claim
        except Refused as error:
            self._say(f'cleo does not get {card}: {error}')
            return
        self._asked = True
        self._world.after(1.5 * HOUR, lambda: self._give_back(claim.id))

    def _give_back(self, claim_id: str) -> None:
        if self._app is None:
            return
        try:
            with self._app.store.tx() as tx:
                claims.release(tx, claim_id)
        except Refused:
            pass        # it has failed or ended before, and the diary says so already

    # -- the power cut --

    def _power_goes(self, app: App) -> None:
        self._power_cut_from = self._until
        self._say(f'The power fails while {self._host.name} is going to sleep. The controller is without '
                  'power as well.')
        app.close()
        self._app = None
        self._world.controller_runs = False
        self._world.cut_mains()

    def _start_again(self) -> App:
        """hostnap finds in its journal what it was doing. Nobody has to help."""
        self._world.restore_mains()
        self._world.controller_runs = True
        self._simulation.clock.reboot()
        self._say('The power is back, and hostnap has started again.')
        self._app = self._start()
        return self._app


# --- behind real sockets ------------------------------------------------------------------------

@dataclass(frozen=True)
class Served:
    """A folder with all that the real daemon needs. ``starter`` is a program that runs it, and
    ``checker`` one that runs "hostnap check"."""
    folder: Path
    config_file: Path
    socket: Path
    starter: Path
    checker: Path
    control: str            # the address where the simulated world can be changed


@contextmanager
def serve(folder: Path, speed: float = 10.0) -> Iterator[Served]:
    """The simulated servers, for as long as the block lasts. The folder must be private: it gets
    files that the daemon treats as secrets, although they open nothing real."""
    world = small_lab(start=real_time.time(), speed=speed)
    try:
        # The ports below 1024 are for root, and nothing in the configuration needs their numbers.
        lab = SimulatedLab(world, port_shift=10_000)
    except OSError as error:
        raise _cannot_listen(error) from None
    try:
        lab.start()
    except OSError as error:
        lab.stop()
        raise _cannot_listen(error) from None
    try:
        try:
            served = _furnish(folder, lab)
        except OSError as error:
            raise HostnapError(f'The files of the simulation cannot be written to {folder}: '
                               f'{error.strerror or "unknown reason"}.') from None
        yield served
    finally:
        lab.stop()


def _cannot_listen(error: OSError) -> HostnapError:
    return HostnapError(f'The simulated servers cannot be started: {error.strerror or "unknown reason"}.',
                        'Look whether another simulation still runs. It needs Linux and addresses like '
                        '127.0.2.20.')


def _furnish(folder: Path, lab: SimulatedLab) -> Served:
    found: dict[str, Any] = lab.endpoints()
    addresses = {name: str(place).rpartition(':')[0] for name, place in found['listeners'].items()}
    served = Served(folder, folder / 'hostnap.toml', folder / 'api.sock', folder / 'start-hostnapd',
                    folder / 'check', found['control'])
    tools = folder / 'tools'
    install_tools(tools, lab.control_address)
    # Whoever tries hostnap in a small container has no "ip", and without it hostnap could not tell that
    # it does not run on the simulated host itself.
    (tools / 'ip').write_text(f"#!/bin/sh\necho '{ADDRESSES}'\n", encoding='utf-8')
    (tools / 'ip').chmod(0o755)
    more = (f'\n[host.ssh]\nuser = "hostnap"\nkey_file = "{folder}/ssh-key"\n'
            f'known_hosts_file = "{folder}/known_hosts"\n\n[api]\nsocket = "{served.socket}"\n')
    # Far from now: a host that is needed again soon does not go to sleep, and nothing could be seen.
    backup_at = datetime.fromtimestamp(lab.world.now + 12 * HOUR, UTC).strftime('%H:%M')
    text = EXAMPLE.format(
        zone='UTC', backup_at=backup_at,
        controller=f'state_dir = "{folder}/state"\ncheck_every = "5s"\nstep_every = "2s"\n',
        host=found['host']['address'], member=addresses['pve'], fingerprint=found['fingerprint'],
        bmc=found['bmc']['address'], nas=addresses['guest 4101'], folder=folder,
        power=f'program = "{tools}/ipmitool"\n', idle='2m', sleep='', more=more)
    secrets = {'proxmox-token': f'{found["token"]["id"]}={found["token"]["secret"]}',
               'ipmi-password': found['bmc']['password'],
               'ssh-key': 'a stand-in: the simulated ssh reads no key', 'known_hosts': 'a stand-in as well'}
    for name, content in secrets.items():
        path = folder / name
        path.touch(mode=0o600)
        path.write_text(f'{content}\n', encoding='utf-8')
    served.config_file.write_text(text, encoding='utf-8')
    package = Path(__file__).resolve().parents[2]
    for program, name in ((served.starter, 'hostnapd'), (served.checker, 'check')):
        program.write_text(f'#!/bin/sh\n# The real program against the simulated machines.\n'
                           f'PYTHONPATH="{package}" exec "{sys.executable}" -m hostnap.sim.demo '
                           f'{name} "{folder}"\n', encoding='utf-8')
        program.chmod(0o755)
    return served


def run_program(name: str, folder: Path) -> int:
    """The real daemon or the real check, which find the stand-ins for ping and ssh first. A loopback
    address answers the real ping always, so a sleeping host would seem to be on, and nobody answers
    the real ssh there."""
    from .. import cli  # it imports this module when it needs it

    system.CHILD_ENVIRONMENT['PATH'] = f'{folder / "tools"}:{system.CHILD_ENVIRONMENT["PATH"]}'
    config = ['--config', str(folder / 'hostnap.toml')]
    return daemon.main(config) if name == 'hostnapd' else cli.main([name, *config])


if __name__ == '__main__':
    raise SystemExit(run_program(sys.argv[1], Path(sys.argv[2])))
