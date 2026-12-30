"""The truth: one sleeping host, its guests, its cluster, its power and the people who use it.

Everything the real machines would do by themselves happens here, on simulated time. The
interface modules (``pve``, ``ipmi``, ``redfish``, ``plug``, ``wol``) read this model and call its
verbs; tests set its attributes to make things go wrong.

A verb takes the actor who caused it. When the controller causes harm, the world records a
violation at that moment, because a look after the tick would miss what was already repaired.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from .faults import Faults
from .systemd import BOOT_ID_FILE, Machine
from .truth import Actor, Run, Truth

START = 1772434800.0            # Monday, 2 March 2026, 07:00 UTC
BROADCAST_S = 10.0              # how often a node tells the cluster its figures
FORGET_S = 300.0                # how long members keep the figures of a silent node
NOTICE_S = 5.0                  # until corosync notices that a member is gone
POWEROFF_DELAY_S = 2.0          # between the accepted request and "poweroff"
HOST_GUEST_LIMIT_S = 180.0      # what a guest gets when the host shuts down, then it is killed
BMC_START_S = 60.0              # until a BMC answers after mains power came back
VOTES_NOTICE_S = 30.0           # a drain looks at the cluster every five seconds
RUN_BINDS_S = 3600.0            # how long a run keeps its machine on after the last answer about it
# What the world remembers the beginning of (World.lasted).
CONTROLLER_RUNS = 'the controller runs'
HOST_IS_NEEDED = 'the cluster has a quorum only with the host'
SHOWN_ON, SHOWN_OFF = 'the host can be known to be on', 'the host can be known to be off'
WORK_TASKS = frozenset({'vzdump', 'qmrestore', 'vzrestore', 'qmclone', 'vzclone', 'qmigrate', 'vzmigrate',
                        'qmmove', 'move_volume', 'imgcopy', 'download', 'vncproxy', 'vncshell',
                        'termproxy', 'spiceproxy'})


class HostState(StrEnum):
    OFF = 'off'
    POST = 'post'               # the firmware starts; the chassis is on, nothing answers
    BOOTING = 'booting'         # the kernel runs, Proxmox does not answer yet
    ON = 'on'
    STOPPING = 'stopping'


@dataclass
class Host:
    """The machine that sleeps."""
    name: str = 'titan'
    address: str = '192.0.2.20'
    mac: str = '00:00:5E:00:53:01'
    nodeid: int = 2
    votes: int = 1
    post_s: float = 50.0
    kernel_s: float = 20.0          # from the kernel's start to an answering API
    join_s: float = 10.0            # from the API to membership in the cluster
    shutdown_s: float = 15.0        # from the last guest's end to power off
    after_mains: str = 'last'       # firmware setting: 'on', 'off' or 'last'
    wol_after_mains: bool = True    # a card may lose its wake setting in a power cut
    hangs_in_post: bool = False
    hangs_on_shutdown: bool = False
    out_of_cluster: bool = False    # corosync traffic is lost, everything else works
    unplugged: bool = False         # its network cable; the BMC has its own
    # what happens
    state: HostState = HostState.OFF
    since: float = 0.0
    booted_at: float | None = None
    boots: int = 0
    api_up: bool = False
    api_since: float = 0.0
    joined: bool = False
    left_at: float = float('-inf')
    wol_armed: bool = True
    shutdown_by: Actor | None = None    # set while a shutdown was asked for in this boot
    life: int = 0                       # events of an earlier life must not fire

    @property
    def kernel_runs(self) -> bool:
        return self.state in (HostState.BOOTING, HostState.ON, HostState.STOPPING)


@dataclass
class Guest:
    vmid: int
    name: str
    type: str = 'qemu'
    node: str = 'titan'
    onboot: bool = True
    boot_s: float = 25.0            # from the start of its process to answering services
    shutdown_s: float = 12.0        # from the request to its end; longer than a limit means "late"
    ignores_shutdown: bool = False
    order: int | None = None        # Proxmox 'startup': order, up, down
    up_s: float = 0.0
    down_s: float | None = None
    traffic: float = 500.0          # bytes per second, in and out each
    counters: bool = True           # False: Proxmox answers without netin and netout
    cpu: float = 0.01
    memory_mib: int = 4096
    cores: int = 4
    tags: tuple[str, ...] = ()
    lock: str = ''
    gpus: tuple[str, ...] = ()      # hostpci values, see World.cards
    ha: bool = False
    agent: bool = False             # the option in the configuration
    agent_runs: bool = True         # the program inside the guest
    paused: bool = False
    address: str = ''
    ports: tuple[int, ...] = ()     # TCP services that listen once the guest has booted
    backup_s: float = 300.0
    backup_fault: str = ''          # '', 'error', 'no_volume', 'warning' or 'hang'
    backup_bytes: int = 2 << 30
    # what happens
    status: str = 'stopped'
    started_at: float = 0.0
    held_gpus: tuple[str, ...] = ()     # what the running process holds; the config may differ
    prelaunch: bool = False             # a stopped VM is being backed up
    stop_asked: bool = False
    person_since: float | None = None
    ready: bool = False
    bytes_before: float = 0.0
    bytes_since: float = 0.0
    life: int = 0

    @property
    def running(self) -> bool:
        return self.status == 'running'

    @property
    def place(self) -> str:
        return f'guest:{self.vmid}'

    def transferred(self, now: float) -> int:
        return int(self.bytes_before + self.traffic * (now - self.bytes_since)) if self.running else 0


@dataclass
class Peer:
    """Another cluster member. It is always on, but it can fail."""
    name: str = 'atlas'
    address: str = '192.0.2.10'
    nodeid: int = 1
    votes: int = 1
    up: bool = True
    pvedaemon: bool = True          # False: its API front answers, its worker does not


@dataclass
class Bmc:
    address: str = '192.0.2.21'
    user: str = 'hostnap'
    password: str = 'bmc-example-password'
    privilege: str = 'OPERATOR'
    reachable: bool = True
    says: str = ''                  # 'on' or 'off': a false opinion; '' tells the truth
    ignores: tuple[str, ...] = ()   # verbs it accepts and then forgets: 'on', 'soft'
    delay_s: float = 0.3
    answers_from: float = 0.0


@dataclass
class Plug:
    """A smart plug between the wall and the host, used as a meter."""
    address: str = '192.0.2.22'
    mac: str = '00005E005302'
    device_id: str = 'shellyplugus-00005e005302'
    password: str = 'plug-example-password'
    reachable: bool = True
    output: bool = True
    metering: bool = True           # False: no 'apower' in the answer
    says_watts: float | None = None
    watts_off: float = 3.5
    watts_boot: float = 140.0
    watts_on: float = 98.0


@dataclass
class Task:
    upid: str
    node: str
    pid: int
    pstart: int
    starttime: int
    type: str
    id: str
    user: str
    tokenid: str
    actor: Actor
    endtime: float | None = None
    exitstatus: str = ''
    log: list[str] = field(default_factory=list)
    cut_off: bool = False           # died with its host; the active list shows it for a while

    @property
    def running(self) -> bool:
        return self.endtime is None


@dataclass
class Volume:
    volid: str
    vmid: int
    subtype: str
    ctime: int
    size: int
    notes: str
    format: str


@dataclass
class Storage:
    name: str = 'backup1'
    type: str = 'nfs'
    shared: bool = True
    content: str = 'backup'
    available: bool = True
    volumes: list[Volume] = field(default_factory=list)


@dataclass(frozen=True)
class Caller:
    """Whose name a task gets."""
    user: str = 'root@pam'
    tokenid: str = ''
    actor: Actor = Actor.OUTSIDER
    ha_manager: bool = False        # acts for somebody who asked it before


PROXMOX = Caller(actor=Actor.HOST)
PERSON = Caller()


@dataclass(frozen=True)
class GuestFigures:
    status: str
    name: str
    uptime: int
    transferred: int
    cpu: float


@dataclass(frozen=True)
class Broadcast:
    """What a node last told the others. It stays in their lists after the node has gone."""
    at: float
    uptime: int
    guests: dict[int, GuestFigures]


@dataclass
class _Backup:
    task: Task
    run: Run
    vmids: tuple[int, ...]
    storage: str
    give_up_at: float
    life: int
    failures: int = 0
    warnings: int = 0
    stored: set[int] = field(default_factory=set)       # the guests that have a new volume
    current: Guest | None = None
    borrowed_lock: bool = False


class World(Truth):
    """See the module text. ``speed`` shortens every duration that belongs to the machines, for
    tests on real time; the clock itself is never bent, or uptimes would lie."""

    def __init__(self, *, start: float = START, host: Host | None = None, speed: float = 1.0) -> None:
        super().__init__(start)
        self.host = host or Host()
        self.speed = speed
        self.peers: list[Peer] = []
        self.qdevice_votes = 0
        self.qdevice_up = True
        self.guests: dict[int, Guest] = {}
        self.storages: dict[str, Storage] = {}
        self.bmc: Bmc | None = Bmc()
        self.plug: Plug | None = Plug()
        self.tasks: list[Task] = []
        self.machines: dict[str, Machine] = {}
        self.broadcasts: dict[str, Broadcast] = {}
        self.faults = Faults()
        self.secrets: set[str] = set()      # must never be seen in the arguments of a process
        self.mains = True                   # of the host, its BMC and its plug
        self.probes_work = True             # False: ping and TCP probes themselves are broken
        self.known_cards: tuple[str, ...] = ()      # PCI addresses of the graphics cards there are
        self.mappings: dict[str, str] = {}  # Proxmox's resource mappings: name -> PCI address
        self.controller_runs = True         # False while there is no hostnap that could notice
        self.clock_error = 0.0              # how far the controller's wall clock is ahead
        self.decided: list[float] = []      # when hostnap committed a power-off, see invariants
        self.notice_s = 120.0               # use or work younger than this may be overlooked
        self.wake_packets = 0
        self._was_on = False                # when the mains went away
        self._pid = 4000
        self._backups: list[_Backup] = []
        self._since: dict[str, float] = {}
        self.host.since = start

    # --- building it

    def add_guest(self, guest: Guest, *, running: bool = False) -> Guest:
        self.guests[guest.vmid] = guest
        if running:
            self._guest_process(guest)
            guest.ready = True
        return guest

    def add_peer(self, peer: Peer) -> Peer:
        self.peers.append(peer)
        return peer

    def add_storage(self, storage: Storage) -> Storage:
        self.storages[storage.name] = storage
        return storage

    def add_machine(self, name: str, *, vmid: int | None = None, address: str = '') -> Machine:
        """An SSH target: a guest, the host itself (its name), or something that is always on."""
        if vmid is not None:
            guest = self.guests[vmid]
            machine = Machine(self, name, address or guest.address, place=guest.place,
                              is_up=lambda: guest.ready and self._node_has_network(guest.node),
                              booted_at=lambda: guest.started_at)
        elif name == self.host.name:
            machine = Machine(self, name, address or self.host.address, place='host',
                              is_up=lambda: (self.host.state in (HostState.ON, HostState.STOPPING)
                                             and not self.host.unplugged),
                              booted_at=lambda: self.host.booted_at or 0.0)
            machine.system_state = 'running' if self.host.state is HostState.ON else 'starting'
        else:
            machine = Machine(self, name, address)
        self.machines[name] = machine
        return machine

    def already_on(self) -> None:
        """Skip the first boot: the host has been on for a day, with its autostart guests."""
        host = self.host
        host.state, host.api_up, host.joined = HostState.ON, True, True
        host.booted_at = self.now - 86400.0
        host.api_since = host.since = host.booted_at + 70.0
        host.boots += 1
        for guest in self._on_host():
            if guest.onboot and not guest.running:
                self._guest_process(guest)
                guest.ready = True
                guest.started_at = guest.bytes_since = host.api_since + 10.0
        if (machine := self.machines.get(host.name)) is not None:
            machine.system_state = 'running'
        self._broadcast()
        self._look()
        self._since = dict.fromkeys(self._since, host.since)

    # --- how long something has been so

    def lasted(self, condition: str) -> float:
        """For how many seconds this has been true without a break; 0 when it is not true."""
        self._look()
        return self.now - self._since.get(condition, self.now)

    def _look(self) -> None:
        true_now = set(self._conditions())
        for condition in self._since.keys() - true_now:
            del self._since[condition]
        for condition in true_now - self._since.keys():
            self._since[condition] = self.now

    def _conditions(self) -> Iterator[str]:
        """Those that are true at this moment."""
        if self.controller_runs:
            yield CONTROLLER_RUNS
        others, needed = self._other_votes(), self.expected_votes // 2 + 1
        if self.clustered and self.host_in_cluster and others < needed <= others + self.host.votes:
            yield HOST_IS_NEEDED
        shown = self._shown_power()
        if shown is not None and shown is self.chassis_on:
            yield SHOWN_ON if shown else SHOWN_OFF
        for machine in self.machines.values():
            if not self._can_be_asked(machine):
                yield _silent(machine)

    def _can_be_asked(self, machine: Machine) -> bool:
        return (machine.is_up() and machine.reachable and not machine.refuses_login
                and not machine.host_key_changed and not self._silenced(
                    f'ssh {machine.name} cat {BOOT_ID_FILE} && systemctl show hostnap.service'))

    def _silenced(self, *questions: str) -> bool:
        """Does a fault keep one of these from being answered?"""
        return any(map(self.faults.silence, questions)) if self.faults.active else False

    def _shown_power(self) -> bool | None:
        """What the rules of DESIGN section 6 make of all instruments together. None means that
        nothing shows it or that they contradict each other. An instrument that hostnap is not
        configured to use has to be taken out of the world (``world.plug = None``)."""
        if self._api_shows_the_host():
            return True
        instruments = {self._bmc_shows(), self._plug_shows()}
        network = self._network_shows()
        on, off = True in instruments or network is True, False in instruments
        if on:
            return None if off else True
        return False if off and network is False else None

    def _api_shows_the_host(self) -> bool:
        asked = not self.clustered or any(peer.up and peer.pvedaemon for peer in self.peers)
        return (asked and self.host.api_up and not self.host.unplugged
                and not self._silenced(f'pve GET /nodes/{self.host.name}/status'))

    def _bmc_shows(self) -> bool | None:
        if self.bmc is None or not self.bmc_answers or self._silenced(
                'ipmi chassis power status', 'redfish GET /redfish/v1/Systems/1'):
            return None
        return self.bmc.says == 'on' if self.bmc.says else self.chassis_on

    def _plug_shows(self) -> bool | None:
        plug = self.plug
        if (plug is None or not (plug.reachable and self.mains and plug.metering)
                or self._silenced('plug POST /rpc Switch.GetStatus')):
            return None
        watts = self.watts if plug.says_watts is None else plug.says_watts
        return watts > (plug.watts_off + min(plug.watts_on, plug.watts_boot)) / 2

    def _network_shows(self) -> bool | None:
        """False is only silence, and None a probe that does not work."""
        address = self.host.address
        if not self.probes_work or self._silenced(f'ping {address}', f'tcp {address}:8006'):
            return None
        return self.answers_ping(address)

    # --- questions about the truth

    @property
    def clustered(self) -> bool:
        return bool(self.peers)

    @property
    def chassis_on(self) -> bool:
        return self.host.state is not HostState.OFF

    @property
    def powered(self) -> bool:
        """Is there voltage at the host's power supply?"""
        return self.mains and (self.plug is None or self.plug.output)

    @property
    def bmc_answers(self) -> bool:
        return (self.bmc is not None and self.bmc.reachable and self.powered
                and self.now >= self.bmc.answers_from)

    @property
    def watts(self) -> float:
        plug = self.plug or Plug()
        if not self.powered:
            return 0.0
        if self.host.state is HostState.OFF:
            return plug.watts_off
        return plug.watts_boot if self.host.state is HostState.POST else plug.watts_on

    @property
    def expected_votes(self) -> int:
        return self.host.votes + sum(peer.votes for peer in self.peers) + self.qdevice_votes

    @property
    def host_in_cluster(self) -> bool:
        """Does the host exchange corosync messages with its peers right now?"""
        return self.host.joined and not self.host.out_of_cluster and not self.host.unplugged

    def quorate(self, seen_from: str | None = None) -> bool:
        """Quorum as one member sees it; the host's own view by default."""
        if not self.clustered:
            return True
        if seen_from in (None, self.host.name):
            if not self.host.joined:
                return False
            linked = self.host_in_cluster
            votes = self.host.votes + (self._other_votes() if linked else 0)
        else:
            votes = self._other_votes() + (self.host.votes if self.host_in_cluster else 0)
        return votes >= self.expected_votes // 2 + 1

    def host_seen_online(self) -> bool:
        """What corosync on a peer says about the host. It notices a loss after a moment."""
        return self.host_in_cluster or self.now < self.host.left_at + NOTICE_S

    @property
    def host_ready(self) -> bool:
        return (self.host.state is HostState.ON and self.host.api_up and not self.host.unplugged
                and self.quorate())

    def cards(self, values: Iterable[str]) -> set[str]:
        """The cards that hostpci values name, each as '0000:03:00'. All spellings of Proxmox are
        understood: '03:00.0,pcie=1', 'host=0000:03:00.0;0000:03:00.1' and 'mapping=gpu0'."""
        found = set()
        for value in values:
            for option in value.split(','):
                name, _, device = option.rpartition('=')
                if name == 'mapping':
                    found.add(self._card(self.mappings.get(device, ''), option))
                elif name in ('', 'host'):
                    found |= {self._card(part, part) for part in device.split(';')}
        return found

    def _card(self, address: str, written: str) -> str:
        """One device without its function. A card that does not exist would match nothing and so
        look free for ever; it is reported as a gap instead."""
        parsed = re.fullmatch(r'(?:([0-9a-f]{4}):)?([0-9a-f]{2}:[0-9a-f]{2})(?:\.[0-7])?', address.lower())
        card = f'{parsed[1] or "0000"}:{parsed[2]}' if parsed else written
        if card not in self.known_cards:
            self.not_supported(f'there is no graphics card {written!r}: see World.known_cards and mappings')
        return card

    def answers_ping(self, address: str) -> bool:
        if address == self.host.address:
            return self.host.kernel_runs and not self.host.unplugged
        if self.bmc is not None and address == self.bmc.address:
            return self.bmc_answers
        if self.plug is not None and address == self.plug.address:
            return self.plug.reachable and self.mains
        for peer in self.peers:
            if address == peer.address:
                return peer.up
        for guest in self.guests.values():
            if address and address == guest.address:
                return guest.ready and self._node_has_network(guest.node)
        return any(machine.address == address and machine.is_up() and machine.reachable
                   for machine in self.machines.values())

    def accepts_tcp(self, address: str, port: int) -> bool:
        if not self.answers_ping(address):
            return False
        if any(machine.address == address and machine.port == port and machine.is_up()
               for machine in self.machines.values()):
            return True
        if address == self.host.address:
            return port == 8006 and self.host.api_up
        if self.bmc is not None and address == self.bmc.address:
            return port == 443
        if self.plug is not None and address == self.plug.address:
            return port == 80
        if any(address == peer.address for peer in self.peers):
            return port == 8006
        return any(address == guest.address and port in guest.ports for guest in self.guests.values())

    # --- mains power

    def cut_mains(self) -> None:
        """The host loses power at this instant, with everything on it."""
        self.note(Actor.MAINS, 'mains.cut')
        self._voltage_lost()
        self.mains = False

    def restore_mains(self) -> None:
        self.note(Actor.MAINS, 'mains.back')
        self.mains = True
        self._voltage_back()

    def _voltage_lost(self) -> None:
        if self.powered:
            self._was_on = self.chassis_on
            self._host_dies()
            self.host.wol_armed = self.host.wol_after_mains

    def _voltage_back(self) -> None:
        if not self.powered or self.chassis_on:
            return
        if self.bmc is not None:
            self.bmc.answers_from = self.now + self._pace(BMC_START_S)
        setting = self.host.after_mains
        if setting == 'on' or (setting == 'last' and self._was_on):
            self.power_on(Actor.MAINS, 'firmware')

    def switch_plug(self, on: bool, actor: Actor) -> None:
        """Switching the relay is a power cut with another name."""
        assert self.plug is not None
        if actor is Actor.CONTROLLER:
            self.violate('power_cut', f'hostnap switched the plug {"on" if on else "off"}')
        self.note(actor, 'plug.switched', 'on' if on else 'off')
        if on:
            self.plug.output = True
            self._voltage_back()
        else:
            self._voltage_lost()
            self.plug.output = False

    # --- the host's power

    def power_on(self, actor: Actor, how: str) -> None:
        """Press "on". Without effect while the chassis is on, even if it is just shutting down:
        such a wake is lost."""
        host = self.host
        effective = self.powered and host.state is HostState.OFF
        self.note(actor, 'host.on', how, effective=effective)
        if not effective:
            return
        self._host_state(HostState.POST)
        host.life += 1
        host.boots += 1
        host.shutdown_by = None
        if not host.hangs_in_post:
            self._host_later(self._pace(host.post_s), self._kernel_starts)

    def _kernel_starts(self) -> None:
        host = self.host
        self._host_state(HostState.BOOTING)
        host.booted_at = self.now
        self._host_later(self._pace(host.kernel_s), self._api_starts)

    def _api_starts(self) -> None:
        host = self.host
        if host.state is not HostState.BOOTING:     # a shutdown came first
            return
        self._host_state(HostState.ON)
        host.api_up, host.api_since = True, self.now
        if (machine := self.machines.get(host.name)) is not None:
            machine.system_state = 'running'
        self._host_later(BROADCAST_S / 2, self._broadcast)
        self._host_later(self._pace(host.join_s), self._joins)

    def _joins(self) -> None:
        if self.host.state is HostState.ON:
            self.host.joined = True
            self._autostart()

    def _autostart(self) -> None:
        """pve-guests waits for quorum, then starts what has onboot=1, in order."""
        if not self.quorate():
            self._host_later(5.0, self._autostart)
            return
        waiting = sorted((guest for guest in self._on_host() if guest.onboot), key=_start_order)
        task = self.begin_task('startall', '', PROXMOX)
        self.note(Actor.HOST, 'host.autostart')
        self._start_next(waiting, task)

    def _start_next(self, waiting: list[Guest], task: Task) -> None:
        if not waiting or self.host.state is not HostState.ON:
            self.finish_task(task, 'OK')
            return
        guest, *rest = waiting
        if not guest.running:
            self.start_guest(guest, PROXMOX)
        self._host_later(self._pace(1.0 + guest.up_s), lambda: self._start_next(rest, task))

    def request_shutdown(self, actor: Actor, how: str) -> None:
        """An orderly shutdown: the API's "shutdown", or the ACPI button through the BMC."""
        host = self.host
        effective = host.state is HostState.ON or (host.state is HostState.BOOTING and how != 'api')
        self.note(actor, 'host.shutdown', how, effective=effective and host.shutdown_by is None)
        if not effective or host.shutdown_by is not None:
            return
        host.shutdown_by = actor
        if actor is Actor.CONTROLLER:
            self._check_guests_are_stopped()
            self._check_the_cluster_can_spare_the_host()
            self._check_nobody_is_cut_off('host', 'the shutdown of the host')
        self._host_later(POWEROFF_DELAY_S, self._begin_stopping)

    def _begin_stopping(self) -> None:
        self._host_state(HostState.STOPPING)
        if (machine := self.machines.get(self.host.name)) is not None:
            machine.system_state = 'stopping'
            machine.halt()
        for backup in self._backups_on(self.host.name):
            self._end_backup(backup, 'interrupted by signal')
        running = [guest for guest in self._on_host() if guest.running]
        self._stop_groups(sorted({_start_order(guest)[0] for guest in running}, reverse=True))

    def _stop_groups(self, orders: list[int]) -> None:
        """Proxmox stops guests in reverse start order and kills those that take too long."""
        if not orders:
            self._guests_are_gone()
            return
        group = [guest for guest in self._on_host()
                 if guest.running and _start_order(guest)[0] == orders[0]]
        for guest in group:
            limit = HOST_GUEST_LIMIT_S if guest.down_s is None else guest.down_s
            self._ask_to_stop(guest)
            self._guest_later(guest, limit, lambda guest=guest: self._kill_guest(  # type: ignore[misc]
                guest, self.host.shutdown_by or Actor.HOST, 'the shutdown of the host'))
        self._next_group_when_stopped(group, orders[1:])

    def _next_group_when_stopped(self, group: list[Guest], orders: list[int]) -> None:
        if any(guest.running for guest in group):
            self._host_later(1.0, lambda: self._next_group_when_stopped(group, orders))
        else:
            self._stop_groups(orders)

    def _guests_are_gone(self) -> None:
        late = {_start_order(guest)[0] for guest in self._on_host() if guest.running}
        if late:                # started while the host was going down
            self._stop_groups(sorted(late, reverse=True))
            return
        host = self.host
        host.api_up = False
        self._leave_cluster()
        if not host.hangs_on_shutdown:
            self._host_later(self._pace(host.shutdown_s), self._powers_off)

    def _powers_off(self) -> None:
        actor = self.host.shutdown_by or Actor.HOST
        self._host_dies()
        self.host.wol_armed = True
        self.note(actor, 'host.off')

    def force_off(self, actor: Actor, how: str, *, and_on: bool = False) -> None:
        """Hard off, reset and power cycle. hostnap must never ask for any of them."""
        self.note(actor, 'host.forced', how)
        if actor is Actor.CONTROLLER:
            self.violate('host_forced', f'hostnap cut the host off with {how}')
        self._host_dies()
        if and_on:
            self.power_on(actor, how)

    def _host_dies(self) -> None:
        host = self.host
        host.life += 1
        host.api_up = False
        self._leave_cluster()
        self._host_state(HostState.OFF)
        host.booted_at, host.shutdown_by = None, None
        dying = [task for task in self.tasks if task.running and task.node == host.name]
        for backup in self._backups_on(host.name):
            self._end_backup(backup, 'unexpected status')
        for guest in self._on_host():
            if guest.running:
                self._guest_stopped(guest)
            guest.lock = '' if guest.lock == 'backup' else guest.lock   # Proxmox tidies up at boot
        for task in dying:
            self.finish_task(task, 'unexpected status')
            task.cut_off = True
        if (machine := self.machines.get(host.name)) is not None:
            machine.halt()
            machine.system_state = 'starting'

    def _leave_cluster(self) -> None:
        if self.host.joined:
            self.host.joined = False
            self.host.left_at = self.now

    def _host_state(self, state: HostState) -> None:
        self.host.state, self.host.since = state, self.now

    def _host_later(self, delay_s: float, action: Callable[[], None]) -> None:
        life = self.host.life
        self.after(delay_s, lambda: action() if self.host.life == life else None)

    # --- guests

    def start_guest(self, guest: Guest, caller: Caller) -> Task:
        """The start task. A VM that already runs, or whose card is taken, fails in its task."""
        if guest.ha and not caller.ha_manager:
            return self._through_ha('hastart', guest, caller,
                                    lambda manager: self.start_guest(guest, manager))
        self.note(caller.actor, 'guest.start', guest.place, was=guest.status)
        task = self.begin_task('qmstart' if guest.type == 'qemu' else 'vzstart', str(guest.vmid), caller,
                               guest.node)
        problem = self._why_not_start(guest)
        if problem:
            self.finish_task(task, problem)
            return task
        self._guest_process(guest)
        self._guest_later(guest, self._pace(guest.boot_s), lambda: setattr(guest, 'ready', True))
        self.after(self._pace(2.0), lambda: self.finish_task(task, 'OK'))
        return task

    def _through_ha(self, kind: str, guest: Guest, caller: Caller, do: Callable[[Caller], Task]) -> Task:
        """For a guest under HA, OK means only that the HA manager was asked. It acts later."""
        task = self.begin_task(kind, str(guest.vmid), caller, guest.node)
        self.finish_task(task, 'OK')

        def act() -> None:
            do(Caller(actor=caller.actor, ha_manager=True))
        self.after(10.0, act)
        return task

    def _why_not_start(self, guest: Guest) -> str:
        kind = 'VM' if guest.type == 'qemu' else 'CT'
        if guest.running:
            return f'{kind} {guest.vmid} already running'
        if guest.lock and guest.lock != 'suspended':
            return f'{kind} is locked ({guest.lock})'
        for other in self.guests.values():
            taken = self.cards(guest.gpus) & self.cards(other.held_gpus)
            if other.running and other.node == guest.node and taken:
                return f"PCI device '{sorted(taken)[0]}.0' already in use by VMID '{other.vmid}'"
        return ''

    def _guest_process(self, guest: Guest) -> None:
        guest.life += 1
        guest.status, guest.started_at, guest.stop_asked, guest.paused = 'running', self.now, False, False
        guest.held_gpus = guest.gpus
        guest.bytes_before, guest.bytes_since = 0.0, self.now
        guest.ready = False
        guest.lock = '' if guest.lock == 'suspended' else guest.lock

    def shutdown_guest(self, guest: Guest, caller: Caller, timeout_s: float, *, force: bool = False) -> Task:
        """Ask a guest to stop. The task gives up at its limit; the guest may still stop later.
        With ``force`` the guest is killed then. Asking for that is the harm, whatever follows."""
        if force and caller.actor is Actor.CONTROLLER and not caller.ha_manager:
            self.violate('guest_forced', f'guest {guest.vmid} was to be killed by forceStop')
        if guest.ha and not caller.ha_manager:
            return self._through_ha('hastop', guest, caller, lambda manager: self.shutdown_guest(
                guest, manager, timeout_s, force=force))
        self.note(caller.actor, 'guest.shutdown', guest.place, was=guest.status)
        task = self.begin_task('qmshutdown' if guest.type == 'qemu' else 'vzshutdown', str(guest.vmid),
                               caller, guest.node)
        if guest.lock:
            self.finish_task(task, f'{"VM" if guest.type == "qemu" else "CT"} is locked ({guest.lock})')
            return task
        if not guest.running:
            self.finish_task(task, 'OK')
            return task
        if caller.actor is Actor.CONTROLLER:
            self._check_nobody_is_cut_off(guest.place, f'the shutdown of guest {guest.vmid}')
        self._ask_to_stop(guest)
        self._watch_shutdown(guest, task, guest.life, self.now + timeout_s, force)
        return task

    def _watch_shutdown(self, guest: Guest, task: Task, life: int, deadline: float, force: bool) -> None:
        if not task.running:
            return
        if not guest.running or guest.life != life:
            self.finish_task(task, 'OK')
        elif self.now >= deadline and force:
            self.note(task.actor, 'guest.killed', guest.place, how='forceStop')
            self._guest_stopped(guest)
            self.finish_task(task, 'OK')
        elif self.now >= deadline:
            self.finish_task(task, 'VM quit/powerdown failed - got timeout' if guest.type == 'qemu'
                             else 'container did not stop')
        else:
            self.after(min(1.0, deadline - self.now),
                       lambda: self._watch_shutdown(guest, task, life, deadline, force))

    def stop_guest(self, guest: Guest, caller: Caller) -> Task:
        """The hard stop of the API. It exists here only to be noticed."""
        task = self.begin_task('qmstop' if guest.type == 'qemu' else 'vzstop', str(guest.vmid), caller,
                               guest.node)
        self._kill_guest(guest, caller.actor, 'status/stop')
        self.finish_task(task, 'OK')
        return task

    def _ask_to_stop(self, guest: Guest) -> None:
        if not guest.ignores_shutdown and not guest.stop_asked:
            guest.stop_asked = True
            self._guest_later(guest, self._pace(guest.shutdown_s), lambda: self._guest_stopped(guest))

    def _kill_guest(self, guest: Guest, actor: Actor, how: str) -> None:
        if not guest.running:
            return
        self.note(actor, 'guest.killed', guest.place, how=how)
        if actor is Actor.CONTROLLER:
            self.violate('guest_forced', f'guest {guest.vmid} was killed by {how}')
        self._guest_stopped(guest)

    def _guest_stopped(self, guest: Guest) -> None:
        guest.life += 1
        guest.status, guest.ready, guest.held_gpus, guest.paused = 'stopped', False, (), False
        guest.person_since = None
        self.note(Actor.HOST, 'guest.stopped', guest.place)
        for machine in self.machines.values():
            if machine.place == guest.place:
                machine.halt()

    def _guest_later(self, guest: Guest, delay_s: float, action: Callable[[], None]) -> None:
        life = guest.life
        self.after(delay_s, lambda: action() if guest.life == life else None)

    def set_traffic(self, vmid: int, bytes_per_s: float) -> None:
        guest = self.guests[vmid]
        guest.bytes_before = guest.transferred(self.now)
        guest.bytes_since, guest.traffic = self.now, bytes_per_s

    def person_arrives(self, vmid: int, bytes_per_s: float = 400_000.0) -> None:
        """Somebody works with a guest, and the network shows it."""
        self.guests[vmid].person_since = self.now
        self.note(Actor.OUTSIDER, 'person.arrives', self.guests[vmid].place)
        self.set_traffic(vmid, bytes_per_s)

    def person_leaves(self, vmid: int, bytes_per_s: float = 500.0) -> None:
        self.guests[vmid].person_since = None
        self.note(Actor.OUTSIDER, 'person.leaves', self.guests[vmid].place)
        self.set_traffic(vmid, bytes_per_s)

    # --- tasks

    def begin_task(self, kind: str, target: str, caller: Caller, node: str | None = None) -> Task:
        self._pid += 1
        node = node or self.host.name
        pstart = int((self.now - (self.host.booted_at or 0.0)) * 100) if node == self.host.name else 99999
        start = int(self.now)
        owner = f'{caller.user}!{caller.tokenid}' if caller.tokenid else caller.user
        upid = f'UPID:{node}:{self._pid:08X}:{pstart:08X}:{start:08X}:{kind}:{target}:{owner}:'
        task = Task(upid, node, self._pid, pstart, start, kind, target, caller.user, caller.tokenid,
                    caller.actor)
        self.tasks.append(task)
        return task

    def finish_task(self, task: Task, exitstatus: str) -> None:
        if task.running:
            task.endtime, task.exitstatus = self.now, exitstatus
            if exitstatus != 'unexpected status':
                failed = exitstatus != 'OK' and not exitstatus.startswith('WARNINGS')
                task.log.append(f'TASK {"ERROR: " if failed else ""}{exitstatus}')

    def person_works(self, kind: str, target: str, duration_s: float) -> Task:
        """A person starts a task on the host: a console, a migration, a clone."""
        task = self.begin_task(kind, target, PERSON)
        self._host_later(duration_s, lambda: self.finish_task(task, 'OK'))
        return task

    # --- backups

    def start_backup(self, vmids: tuple[int, ...], storage: str, caller: Caller,
                     lockwait_s: float = 10800.0) -> Task:
        """One vzdump job on the node of its guests. Proxmox runs one at a time per node; the
        others wait, looking busy."""
        node = self.guests[vmids[0]].node
        task = self.begin_task('vzdump', str(vmids[0]) if len(vmids) == 1 else '', caller, node)
        run = self.begin_run(task.upid, 'vzdump:' + ','.join(map(str, vmids)), caller.actor,
                             'host' if node == self.host.name else 'elsewhere')
        backup = _Backup(task, run, vmids, storage, self.now + lockwait_s, self.host.life)
        task.log.append(f'INFO: starting new backup job: vzdump {" ".join(map(str, vmids))}')
        self._backups.append(backup)
        self._backup_begins(backup)
        return task

    def abort_task(self, task: Task) -> None:
        """What DELETE on a task does: SIGTERM, then SIGKILL five seconds later."""
        backup = next((backup for backup in self._backups if backup.task is task), None)
        if backup is not None:
            self._end_backup(backup, 'interrupted by signal')
        self.finish_task(task, 'unexpected status')

    def _backup_begins(self, backup: _Backup) -> None:
        if not backup.task.running:
            return
        if self._backups_on(backup.task.node)[0] is not backup:
            if self.now >= backup.give_up_at:
                backup.task.log.append('ERROR: can\'t acquire lock \'/var/run/vzdump.lock\' - got timeout')
                self._end_backup(backup, 'unexpected status')
            else:
                self.after(5.0, lambda: self._backup_begins(backup))
            return
        self._back_up_next(backup, list(backup.vmids))

    def _back_up_next(self, backup: _Backup, waiting: list[int]) -> None:
        if not backup.task.running:
            return
        if not waiting:
            status = 'job errors' if backup.failures else (
                f'WARNINGS: {backup.warnings}' if backup.warnings else 'OK')
            self._end_backup(backup, status)
            return
        guest, rest = self.guests[waiting[0]], waiting[1:]
        backup.task.log.append(f'INFO: Starting Backup of VM {guest.vmid} ({guest.type})')
        storage = self.storages.get(backup.storage)
        problem = ''
        if storage is None or not storage.available:
            problem = f"could not activate storage '{backup.storage}'"
        elif guest.lock:
            problem = f'VM is locked ({guest.lock})'
        if problem:
            self._backup_failed(backup, guest, problem)
            self.after(1.0, lambda: self._back_up_next(backup, rest))
            return
        backup.current, backup.borrowed_lock = guest, True
        guest.lock = 'backup'
        guest.prelaunch = not guest.running and guest.type == 'qemu'
        begun = self.now
        if guest.backup_fault != 'hang':
            self.after(self._pace(guest.backup_s), lambda: self._guest_backed_up(backup, guest, begun, rest))

    def _guest_backed_up(self, backup: _Backup, guest: Guest, begun: float, rest: list[int]) -> None:
        if not backup.task.running:
            return
        self._release_backed_up_guest(backup)
        if guest.backup_fault == 'error':
            self._backup_failed(backup, guest, 'job failed with err -5 - Input/output error')
        else:
            if guest.backup_fault != 'no_volume':
                self._store_volume(backup.storage, guest, begun)
                backup.stored.add(guest.vmid)
            backup.warnings += guest.backup_fault == 'warning'
            minutes, seconds = divmod(int(self.now - begun), 60)
            backup.task.log.append(f'INFO: Finished Backup of VM {guest.vmid} '
                                   f'({minutes // 60:02}:{minutes % 60:02}:{seconds:02})')
        self._back_up_next(backup, rest)

    @staticmethod
    def _backup_failed(backup: _Backup, guest: Guest, problem: str) -> None:
        backup.failures += 1
        backup.task.log.append(f'ERROR: Backup of VM {guest.vmid} failed - {problem}')

    def _store_volume(self, storage: str, guest: Guest, begun: float) -> None:
        stamp = datetime.fromtimestamp(begun, UTC).strftime('%Y_%m_%d-%H_%M_%S')
        form = 'vma.zst' if guest.type == 'qemu' else 'tar.zst'
        name = f'vzdump-{guest.type}-{guest.vmid}-{stamp}.{form}'
        self.storages[storage].volumes.append(Volume(
            f'{storage}:backup/{name}', guest.vmid, guest.type, int(begun), guest.backup_bytes, guest.name,
            form))

    def _release_backed_up_guest(self, backup: _Backup) -> None:
        guest = backup.current
        if guest is not None and backup.borrowed_lock:
            guest.lock, guest.prelaunch = '', False
        backup.current, backup.borrowed_lock = None, False

    def _end_backup(self, backup: _Backup, exitstatus: str) -> None:
        self._release_backed_up_guest(backup)
        if backup in self._backups:
            self._backups.remove(backup)
        self.finish_task(backup.task, exitstatus)
        ended_well = exitstatus == 'OK' or exitstatus.startswith('WARNINGS')
        self.end_run(backup.run, left_result=ended_well and backup.stored == set(backup.vmids))

    def _backups_on(self, node: str) -> list[_Backup]:
        return [backup for backup in self._backups if backup.task.node == node]

    # --- cluster figures

    def _broadcast(self) -> None:
        host = self.host
        if host.state is HostState.ON and host.api_up:
            if self.host_in_cluster or not self.clustered:
                self.broadcasts[host.name] = Broadcast(
                    self.now, int(self.now - (host.booted_at or self.now)),
                    {guest.vmid: self.figures(guest) for guest in self._on_host()})
            self._host_later(BROADCAST_S, self._broadcast)

    def figures(self, guest: Guest) -> GuestFigures:
        return GuestFigures(guest.status, guest.name,
                            int(self.now - guest.started_at) if guest.running else 0,
                            guest.transferred(self.now), guest.cpu if guest.running else 0.0)

    # --- promises

    def _check_guests_are_stopped(self) -> None:
        """Every guest has to say itself that it is stopped before hostnap asks for the shutdown."""
        running = [str(guest.vmid) for guest in self._on_host()
                   if guest.running and self.now - guest.started_at >= self.notice_s]
        if running:
            self.violate('guest_not_stopped', 'the shutdown of the host was asked for while these guests '
                                              f'were running: {", ".join(running)}')

    def _check_the_cluster_can_spare_the_host(self) -> None:
        """Both are 'unsafe' in DESIGN section 4, which nothing overrules."""
        if self.lasted(HOST_IS_NEEDED) >= VOTES_NOTICE_S:
            self.violate('quorum_lost', 'the shutdown of the host cost the cluster its quorum')
        managed = [str(guest.vmid) for guest in self._on_host() if guest.ha]
        if managed:
            self.violate('ha_on_host', 'the shutdown of the host was asked for while HA managed these '
                                       f'guests on it: {", ".join(managed)}')

    def _check_nobody_is_cut_off(self, place: str, what: str) -> None:
        """Called at the moment hostnap has something stopped. What began a moment ago could not
        be known. hostnap's own runs are always known, until their machine has not answered for
        an hour (DESIGN section 8); it may have counted from its last look before that."""
        stops = {place} | ({guest.place for guest in self._on_host()} if place == 'host' else set())
        for run in self.runs.values():
            if not run.active or run.place not in stops:
                continue
            machine = self.machines.get(run.key.partition(':')[0])
            silent_s = self.lasted(_silent(machine)) if machine is not None else 0.0
            known = run.actor is Actor.CONTROLLER or (machine is None
                                                      and self.now - run.started >= self.notice_s)
            if known and silent_s < RUN_BINDS_S - self.notice_s:
                self.violate('run_cut', f'{what} cut off {run.job}, which was still running')
        for guest in self.guests.values():
            if guest.person_since is not None and guest.place in stops \
                    and self.now - guest.person_since >= self.notice_s:
                self.violate('person_cut', f'{what} cut off a person who was using guest {guest.vmid}')
        if place == 'host':
            for task in self.tasks:
                if (task.running and task.node == self.host.name and task.type in WORK_TASKS
                        and task.type != 'vzdump' and self.now - task.starttime >= self.notice_s):
                    self.violate('run_cut', f'{what} cut off the task {task.type} {task.id}'.rstrip())

    # --- small helpers

    def certificate_of(self, node: str) -> str:
        """An invented but stable fingerprint, as the API lists it."""
        digest = hashlib.sha256(f'certificate of {node}'.encode()).hexdigest().upper()
        return ':'.join(digest[at:at + 2] for at in range(0, 64, 2))

    def _on_host(self) -> list[Guest]:
        return [guest for guest in self.guests.values() if guest.node == self.host.name]

    def _other_votes(self) -> int:
        device = self.qdevice_votes if self.qdevice_up else 0
        return device + sum(peer.votes for peer in self.peers if peer.up)

    def _node_has_network(self, node: str) -> bool:
        return not self.host.unplugged if node == self.host.name else True

    def _pace(self, seconds: float) -> float:
        return seconds / self.speed


def _silent(machine: Machine) -> str:
    return f'{machine.name} cannot be asked'


def _start_order(guest: Guest) -> tuple[int, int]:
    """Guests without an order start after all others."""
    return (guest.order if guest.order is not None else 1 << 30, guest.vmid)
