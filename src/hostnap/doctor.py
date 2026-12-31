"""The checks behind ``hostnap check`` and ``hostnap power check``, and the support bundle.

Every check answers in one sentence, and with a remedy when something is to be done. No check
hides another: what cannot be looked at becomes a finding of its own. Nothing is changed and
nothing is switched, so the checks may run at any time, also beside the daemon.

What the controller knows about itself (addresses, neighbours, open ports) is asked from the
usual programs through ``ports.Runner``. A program that is missing means "could not be told",
never "all is well".
"""
from __future__ import annotations

import gzip
import io
import json
import platform
import re
import shlex
import tarfile
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from importlib import resources
from ipaddress import IPv4Interface, IPv6Interface, ip_address, ip_interface
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import (
    CommandJob,
    CommandPower,
    Config,
    ConfigProblems,
    IpmiPower,
    JobConfig,
    LoginConfig,
    RedfishPower,
    RelayFront,
    TargetConfig,
    UnitJob,
    VzdumpJob,
    WolFront,
    WolPower,
    advice,
    describe,
    file_problems,
    format_duration,
    load,
)
from .model import BadConfig, GuestState, HostnapError, Role, Unavailable
from .ports import Clock, Runner
from .power import ApiAnswer, PowerPanel, SourceReport, check_power
from .pve import Cluster, Missing, PveClient, PveView
from .remote import RemoteHost, SshTarget
from .system import answer_settings, normal_fingerprint
from .wiring import Ports, notifier_for, power_driver, power_meter, proxmox_client

USER, TOKEN = 'hostnap@pve', 'controller'      # what setup tells the owner to create
SERVICE = 'hostnapd.service'
SAME_START_S = 5.0          # two machines that began within this are probably one
RENEWAL_S = 30 * 86400.0    # Proxmox replaces a certificate two weeks before it ends
NETWORK_SOURCE = 'network'
LOW_PORTS = 1024            # below this a program needs a special right to listen
ENDLESS_RESTARTS = frozenset({'always', 'on-success'})     # systemd starts it again after a success
DISK_CONTROLLER = '0x01'    # the PCI class of everything that disks are attached to

Interface = IPv4Interface | IPv6Interface
Row = Mapping[str, Any]


class Level(StrEnum):
    PASS = 'pass'
    WARN = 'warn'   # works, but the owner should know
    FAIL = 'fail'   # hostnap cannot do its work, or must not


@dataclass(frozen=True)
class Finding:
    """The result of one check. ``key`` is short and stable, for programs; ``remedy`` is empty when
    nothing is to be done."""
    topic: str
    key: str
    level: Level
    text: str
    remedy: str = ''


@dataclass(frozen=True)
class Dark:
    """Something that is gone while the host sleeps. ``kind``: 'guest', 'storage', 'backup' (a place
    that backups go to) or 'service' (names, the way to the internet)."""
    kind: str
    name: str
    text: str


@dataclass(frozen=True)
class Checkup:
    """All results. ``complete`` is False when the host did not answer, so that its guests, its
    storages and its cluster could not be looked at. ``host`` is empty when the configuration cannot
    be used, so that nothing else was looked at."""
    host: str
    at: float
    findings: tuple[Finding, ...]
    dark: tuple[Dark, ...] = ()
    complete: bool = True

    @property
    def level(self) -> Level:
        levels = {finding.level for finding in self.findings}
        return next((level for level in (Level.FAIL, Level.WARN) if level in levels), Level.PASS)

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), 'level': self.level}


def render(checkup: Checkup) -> str:
    """The results as text for a terminal."""
    lines: list[str] = []
    for topic in dict.fromkeys(finding.topic for finding in checkup.findings):
        lines += ['', topic]
        for finding in checkup.findings:
            if finding.topic == topic:
                mark = finding.level.upper() if finding.level is Level.FAIL else finding.level.value
                lines.append(f'  {mark}  {finding.text}')
                if finding.remedy:
                    about = 'Good to know' if finding.level is Level.PASS else 'What to do'
                    lines += [f'        {line}' for line in f'{about}: {finding.remedy}'.splitlines()]
    if checkup.dark:
        lines += ['', f'What goes dark while {checkup.host} sleeps']
        lines += [f'  {one.kind:<8}{one.name}: {one.text}' for one in checkup.dark]
    if not checkup.host:
        lines += ['', 'Everything else can only be checked with a usable configuration.']
    elif not checkup.complete:
        lines += ['', f'{checkup.host} did not answer or could not be asked, so not everything was checked. '
                      'Run this again while it is on.']
    count = Counter(finding.level for finding in checkup.findings)
    lines += ['', f'{count[Level.PASS]} passed, {_plural(count[Level.WARN], "warning")}, '
                  f'{_plural(count[Level.FAIL], "problem")}.']
    return '\n'.join(lines[1:]) + '\n'


# --- what the token needs -----------------------------------------------------------------------

@dataclass(frozen=True)
class Grant:
    """One role for one place in Proxmox."""
    role: str
    path: str
    privileges: tuple[str, ...]
    purpose: str


@dataclass(frozen=True)
class Dumps:
    """What hostnap backs up through Proxmox: these guests, into these storages. Rights are asked for
    them and for nothing else, because whoever may back a guest up into a storage may also delete the
    backups of this guest there. A stolen token should reach as few of them as possible."""
    guests: tuple[int, ...] = ()
    storages: tuple[str, ...] = ()


def grants(node: str, dumps: Dumps = Dumps()) -> tuple[Grant, ...]:
    """The least rights hostnap works with. They have the same names in Proxmox VE 8 and 9: only
    running commands inside guests differs, and hostnap never does that. An entry for a deeper path
    replaces what it would inherit, so each role repeats the rights from above."""
    guest = ('VM.Audit', 'VM.PowerMgmt')
    return (
        Grant('HostnapRead', '/', ('Sys.Audit', 'VM.Audit', 'Datastore.Audit'),
              'see the cluster, the guests and the storages'),
        Grant('HostnapNode', f'/nodes/{node}', ('Sys.Audit', 'Sys.PowerMgmt'), f'shut {node} down'),
        Grant('HostnapGuest', '/vms', guest, 'shut guests down and start them'),
        *(Grant('HostnapBackup', f'/vms/{vmid}', (*guest, 'VM.Backup'), f'the same for guest {vmid}, and '
                'back it up') for vmid in dumps.guests),
        *(Grant('HostnapStore', f'/storage/{name}', ('Datastore.Audit', 'Datastore.AllocateSpace'),
                f'store backups in {name}') for name in dumps.storages))


def grant_commands(wanted: Iterable[Grant], token_id: str = f'{USER}!{TOKEN}') -> tuple[str, ...]:
    """For a root shell on the Proxmox side. The user and the token both get each right, because a
    token has only what both of them have."""
    user, quoted = token_id.partition('!')[0], shlex.quote(token_id)
    return tuple(f'pveum acl modify {grant.path} --roles {grant.role} --users {user} --tokens {quoted}'
                 for grant in wanted)


def dumps_of(jobs: Iterable[JobConfig]) -> Dumps:
    found = [job for job in jobs if isinstance(job, VzdumpJob)]
    return Dumps(tuple(sorted({vmid for job in found for vmid in job.guests})),
                 tuple(dict.fromkeys(job.storage for job in found)))


def role_commands(wanted: Iterable[Grant]) -> tuple[str, ...]:
    roles = {grant.role: grant.privileges for grant in wanted}
    return tuple(f'pveum role add {role} --privs "{" ".join(privileges)}"'
                 for role, privileges in roles.items())


def proxmox_commands(node: str, dumps: Dumps = Dumps()) -> tuple[str, ...]:
    """All that has to be pasted on the Proxmox side, in order. The one that adds the token prints its
    secret value, once."""
    wanted = grants(node, dumps)
    return (*role_commands(wanted), f'pveum user add {USER} --comment "hostnap controller"',
            f'pveum user token add {USER} {TOKEN} --privsep 1', *grant_commands(wanted))


def rights_remedy(missing: Missing, token_id: str, node: str, dumps: Dumps = Dumps()) -> str:
    """The commands that give one missing right."""
    wanted = {grant.path: grant for grant in grants(node, dumps)}
    below_guests = missing.path.startswith(('/vms/', '/pool/'))
    place = missing.path if missing.path in wanted else '/vms' if below_guests else '/'
    grant = replace(wanted[place], path=missing.path)
    role = role_commands([grant])[0]
    return '\n'.join(['Run this on the Proxmox side. If the role exists already, write "modify" instead '
                      'of "add".', role, *grant_commands([grant], token_id)])


def unseen_storages(pve: PveClient) -> tuple[Missing, ...]:
    """Where the token may not see storages. Proxmox leaves those out of its lists without a word.
    hostnap works without this right, but then nobody can say everything that goes dark."""
    tree, entries = pve.rights()

    def sees(top: str) -> bool:
        return str(tree.get(top, {}).get('Datastore.Audit')) in {'1', 'True'}
    blind = [] if sees('/storage') else ['/storage' if sees('/') else '/']  # "/": the role itself lacks it
    blind += [path for path, held in sorted(tree.items()) if path.startswith('/storage/')
              and not {'Datastore.Audit', 'Datastore.AllocateSpace'} & set(held)]
    blind += [path for path in sorted(entries or ()) if path.startswith('/storage/') and path not in tree]
    return tuple(Missing('Datastore.Audit', path, 'see every storage') for path in blind)


# --- the controller -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Listener:
    protocol: str       # 'tcp' or 'udp'
    address: str        # empty for "every address"
    port: int


@dataclass(frozen=True)
class Controller:
    """What the machine that hostnap runs on says about itself. None means "could not be told"."""
    name: str = ''
    user: str = ''
    networks: tuple[Interface, ...] | None = None
    macs: frozenset[str] = frozenset()
    neighbours: Mapping[str, str] = field(default_factory=dict)     # address -> network card
    gateways: tuple[str, ...] = ()
    name_servers: tuple[str, ...] | None = None
    known_names: frozenset[str] = frozenset()                       # from /etc/hosts
    listeners: frozenset[Listener] | None = None
    service: Mapping[str, str] = field(default_factory=dict)        # systemd's view of hostnapd

    def has_address(self, address: str) -> bool:
        return any(str(network.ip) == address or (network.ip.is_loopback and ip_address(address).is_loopback)
                   for network in self.networks or ())

    def network_of(self, address: str) -> Interface | None:
        """The controller's own network that this address belongs to."""
        try:
            wanted = ip_address(address)
        except ValueError:
            return None
        return next((network for network in self.networks or ()
                     if wanted in network.network and network.network.num_addresses > 1), None)


def look_at_controller(runner: Runner) -> Controller:
    links = _json_rows(_output(runner, 'ip', '-j', 'address'))
    addresses = [ip_interface(f'{one["local"]}/{one["prefixlen"]}') for link in links or ()
                 for one in link.get('addr_info', ()) if 'local' in one and 'prefixlen' in one]
    near = _json_rows(_output(runner, 'ip', '-j', 'neigh')) or []
    routes = _json_rows(_output(runner, 'ip', '-j', 'route', 'show', 'default')) or []
    hosts = _output(runner, 'cat', '/etc/hosts') or ''
    service = _output(runner, 'systemctl', 'show', SERVICE,
                      '--property=ActiveState,User,AmbientCapabilities') or ''
    return Controller(
        name=(_output(runner, 'uname', '-n') or '').strip(),
        user=(_output(runner, 'id', '-un') or '').strip(),
        networks=None if links is None else tuple(addresses),
        macs=frozenset(str(link['address']).lower() for link in links or ()
                       if link.get('link_type') == 'ether' and 'address' in link),
        neighbours={str(one['dst']): str(one['lladdr']).lower() for one in near
                    if 'dst' in one and 'lladdr' in one},
        gateways=tuple(str(one['gateway']) for one in routes if 'gateway' in one),
        name_servers=_name_servers(runner),
        known_names=frozenset(word.lower() for line in hosts.splitlines()
                              for word in line.partition('#')[0].split()[1:]),
        listeners=_listeners(_output(runner, 'ss', '-H', '-l', '-n', '-t', '-u')),
        service=dict(line.split('=', 1) for line in service.splitlines() if '=' in line))


def _output(runner: Runner, *argv: str) -> str | None:
    try:
        finished = runner.run(argv, timeout_s=5.0)
    except Unavailable:
        return None
    return finished.out if finished.code == 0 else None


def _json_rows(text: str | None) -> list[Row] | None:
    try:
        rows = json.loads(text) if text else None
    except ValueError:
        return None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


def _up(link: Row) -> bool:
    """Whether "ip -j link show" says that the interface is up."""
    return any(str(flag).upper() == 'UP' for flag in link.get('flags', ()))


def _name_servers(runner: Runner) -> tuple[str, ...] | None:
    """The servers behind systemd-resolved too: its own address on this machine says nothing."""
    own = _output(runner, 'cat', '/etc/resolv.conf')
    if own is None:
        return None
    behind = _output(runner, 'cat', '/run/systemd/resolve/resolv.conf') or ''
    found = re.findall(r'^\s*nameserver\s+([^\s%#]+)', f'{own}\n{behind}', re.MULTILINE)
    return tuple(dict.fromkeys(address for address in found if _is_address(address)
                               and not ip_address(address).is_loopback))


def _listeners(text: str | None) -> frozenset[Listener] | None:
    if text is None:
        return None
    found = set()
    for line in text.splitlines():
        words = line.split()
        if len(words) < 5:
            continue
        address, _, port = words[4].rpartition(':')
        address = address.partition('%')[0].strip('[]')
        if port.isdigit():
            found.add(Listener(words[0], '' if address in {'*', '0.0.0.0', '::'} else address, int(port)))
    return frozenset(found)


def _is_address(text: str) -> bool:
    try:
        ip_address(text)
    except ValueError:
        return False
    return True


# --- the guests as Proxmox has them written down ------------------------------------------------

@dataclass(frozen=True)
class GuestSheet:
    """A guest with the raw settings that the checks and setup look at. ``settings`` is None if they
    could not be read. Then nothing below shows anything, which is not the same as "no"."""
    state: GuestState
    settings: Row | None

    @property
    def known(self) -> bool:
        return self.settings is not None

    def _get(self, key: str, default: str) -> str:
        return str((self.settings or {}).get(key, default))

    @property
    def onboot(self) -> bool:
        return self._get('onboot', '0') == '1'

    @property
    def start_order(self) -> int | None:
        found = re.search(r'(?:^|,|order=)(\d+)(?:,|$)', self._get('startup', ''))
        return int(found[1]) if found else None

    @property
    def macs(self) -> frozenset[str]:
        found = (re.search(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', value) for value in self._all(r'net\d+'))
        return frozenset(mac[0].lower() for mac in found if mac)

    @property
    def addresses(self) -> frozenset[str]:
        """Only what is fixed in Proxmox; an address from a DHCP server is not known there."""
        return frozenset(address for value in self._all(r'(?:net|ipconfig)\d+')
                         for address in re.findall(r'\bip6?=([^,/]+)', value) if _is_address(address))

    @property
    def cards(self) -> tuple[str, ...]:
        """Devices of the host that the guest has for itself, as Proxmox writes them."""
        return tuple(self._all(r'hostpci\d+'))

    @property
    def whole_disks(self) -> tuple[str, ...]:
        return tuple(value.partition(',')[0] for value in self._all(r'(?:scsi|sata|ide|virtio)\d+')
                     if value.startswith('/dev/'))

    @property
    def can_be_shut_down(self) -> bool | None:
        """None when nothing says so either way. Proxmox asks the agent, else it presses the virtual
        power button, which needs ACPI and a system that listens."""
        if self.state.type == 'lxc' or self.state.agent:
            return True
        if self._get('acpi', '1') == '0':
            return False
        return True if self._get('ostype', 'other') != 'other' else None

    def _all(self, keys: str) -> Iterator[str]:
        settings = self.settings or {}
        return (str(settings[key]) for key in sorted(settings) if re.fullmatch(keys, key))


def read_sheets(pve: PveClient, guests: Iterable[GuestState]) -> tuple[GuestSheet, ...]:
    """A guest whose settings cannot be read has a sheet that says so."""
    def settings(guest: GuestState) -> Row | None:
        path = f'/nodes/{pve.node}/{guest.type}/{guest.vmid}/config'
        what = f'read the settings of guest {guest.vmid}'
        found = _tried(lambda: pve.read(what, path, {'current': 1}))
        return found if isinstance(found, Mapping) else None
    return tuple(GuestSheet(guest, settings(guest)) for guest in guests)


def _rows(pve: PveClient, what: str, path: str) -> list[Row]:
    rows = pve.read(what, path)
    if not isinstance(rows, list):
        raise Unavailable(f'Could not {what}: the answer has an unknown form.')
    return [row for row in rows if isinstance(row, Mapping)]


def _tried(read: Callable[[], Any]) -> Any:
    try:
        return read()
    except HostnapError:
        return None


# --- is it the same machine ---------------------------------------------------------------------

def identity(controller: Controller, clock: Clock, node: str, address: str, *, booted_at: float | None,
             sheets: Sequence[GuestSheet] | None, boot_id: str = '') -> Finding:
    """Whether hostnap runs on the host it is to switch off, directly or in one of its guests. Then
    nothing would be left to wake it. One clear sign settles it; so do two that could each be chance.
    ``booted_at`` and ``sheets`` are None if they could not be read: "no sign was found" only counts if
    everything could be compared. ``boot_id`` is the host's own, if it is known: a container shares the
    kernel of its host."""
    clear, chance = [], []
    if _is_address(address) and controller.has_address(address) and not ip_address(address).is_loopback:
        clear.append(f'it has the address {address} of {node}')
    for sheet in sheets or ():
        if controller.macs & sheet.macs:
            clear.append(f'its network card belongs to {_label(sheet.state)}')
        elif controller.name and controller.name.lower() == sheet.state.name.lower():
            chance.append(f'it has the name of {_label(sheet.state)}')
    if boot_id and _tried(clock.boot_id) == boot_id:
        clear.append(f'it shares the kernel of {node}')
    if controller.name.partition('.')[0].lower() == node.lower():
        chance.append(f'it is called {node} as well')
    if booted_at is not None and abs(clock.now() - clock.monotonic() - booted_at) <= SAME_START_S:
        chance.append(f'it was started in the same moment as {node}')
    signs = ' and '.join([*clear, *chance])
    move = (f'Install hostnap on another machine that is always on, such as a small computer or another '
            f'member of the cluster that does not depend on {node}.')
    if clear or len(chance) > 1:
        return Finding('Controller', 'same-machine', Level.FAIL,
                       f'This machine runs on {node} itself: {signs}. hostnap could never wake it again.',
                       move)
    if chance:
        return Finding('Controller', 'same-machine', Level.WARN,
                       f'Signs that this machine runs on {node} itself: {signs}.', f'If it does: {move}')
    unread = ['the addresses of this machine'] if controller.networks is None else []
    remedies = ['Install the package iproute2, which has the program "ip".'] if unread else []
    unknown = [_label(sheet.state) for sheet in sheets or () if not sheet.known]
    there = [*([] if _is_address(address) else [f'the address of {node}']),
             *([f'the guests of {node}'] if sheets is None else []),
             *([f'the settings of {_and(unknown)}'] if unknown else []),
             *([f'the start time of {node}'] if booted_at is None else [])]
    if there:
        remedies.append(f'Check again while {node} is on and answers.')
    if unread or there:
        return Finding('Controller', 'same-machine', Level.WARN,
                       f'It could not be checked fully whether this machine runs on {node} itself. '
                       f'Not known: {_and([*unread, *there])}.', ' '.join(remedies))
    return Finding('Controller', 'same-machine', Level.PASS, f'This machine does not run on {node}.')


# --- the checks ---------------------------------------------------------------------------------

def check_file(path: str, ports: Ports, *, proven: Collection[str] = ()) -> Checkup:
    """``hostnap check``. A configuration that cannot be used is a result like any other."""
    try:
        config = load(path)
    except ConfigProblems as wrong:
        findings = [Finding('Configuration', f'config:{problem.path}', Level.FAIL,
                            f'{problem.path} {problem.message}.', problem.hint) for problem in wrong.problems]
    except BadConfig as wrong:
        findings = [Finding('Configuration', 'config', Level.FAIL, str(wrong), wrong.hint)]
    else:
        return check(config, ports, proven=proven)
    return Checkup('', ports.clock.now(), tuple(findings), complete=False)


def check(config: Config, ports: Ports, *, proven: Collection[str] = ()) -> Checkup:
    """Everything. ``proven`` names the power sources that a drill has proven, as the status of the
    daemon tells (``Snapshot.power_proven``). To be run as the user of the daemon, because what this
    user may read is part of the question."""
    return _Examination(config, ports, proven).all()


def power_checkup(config: Config, ports: Ports, *, proven: Collection[str] = ()) -> Checkup:
    """``hostnap power check``: the power sources and the way to wake the host, nothing else."""
    return _Examination(config, ports, proven).only_power()


def same_machine(config: Config, ports: Ports) -> Finding:
    """Only whether hostnap runs on the host itself. The daemon asks this before it switches the host off
    for the first time: the controller would go off as well, and nobody would be left to wake anything.
    Somebody waits for the answer, so guests that Proxmox does not tell about in time count as not known."""
    look = _Examination(config, ports, ())
    look.each('Proxmox', look.quick_connection)
    look.each('Controller', look.same_machine)
    return look.found[-1]


class _NoProofs:
    """The checks neither use nor change what the daemon has learned in a drill."""

    def load_proofs(self) -> Mapping[str, Any]:
        return {}

    def save_proofs(self, proofs: Mapping[str, Any]) -> None:
        pass


class _Skipped(Exception):
    """There is nothing to look at now, and another finding has said why."""


class _Examination:
    def __init__(self, config: Config, ports: Ports, proven: Collection[str]) -> None:
        self.config = config
        self.host = config.host
        self.name = config.host.name
        self.ports = ports
        self.proven = proven
        self.controller = look_at_controller(ports.runner)
        self.address = looked_up(ports.runner, config.host.address)     # empty if the name is unknown
        self.reachable = False
        self.found: list[Finding] = []
        self.dark: list[Dark] = []
        self.pve: PveClient | None = None
        self.view: PveView | None = None
        self.sheets: tuple[GuestSheet, ...] = ()        # empty too if the guests could not be listed
        self.jobs = [job for window in config.backup.windows for job in window.jobs if job.enabled]
        self.dumps = dumps_of(self.jobs)

    def all(self) -> Checkup:
        self.each('Configuration', self.configuration, self.files, self.alerts, self.programs)
        self.each('Controller', self.user, self.clock)
        self.each('Proxmox', self.endpoints, self.connection, self.rights, self.certificates)
        self.each('Controller', self.same_machine, self.names)
        self.each('Power', self.power, self.wake_way)
        self.each('Cluster', self.quorum, self.high_availability)
        self.each('Guests', self.listed_guests, self.shutdown_routes, self.disk_controllers)
        self.each('Backups', self.foreign_backups, self.replication, self.targets, self.vzdump_storages)
        self.each('Access', self.fronts, self.api)
        self.each('Answering', self.answering)
        self.each('Storages', self.what_goes_dark)
        return self.result(complete=self.view is not None and self.view.api)

    def only_power(self) -> Checkup:
        self.pve = _tried(lambda: proxmox_client(self.host.proxmox, self.ports))
        self.each('Power', self.power, self.wake_way)
        return self.result(complete=True)

    def result(self, *, complete: bool) -> Checkup:
        order = {topic: number for number, topic in
                 enumerate(dict.fromkeys(finding.topic for finding in self.found))}
        found = sorted(self.found, key=lambda finding: order[finding.topic])
        return Checkup(self.name, self.ports.clock.now(), tuple(found), tuple(self.dark), complete)

    def each(self, topic: str, *checks: Callable[[], Iterable[Finding]]) -> None:
        for look in checks:
            for finding in self._guarded(look.__name__.replace('_', '-'), look()):
                self.found.append(replace(finding, topic=topic))

    @staticmethod
    def _guarded(name: str, findings: Iterable[Finding]) -> Iterator[Finding]:
        """A failure becomes a finding. It costs neither what was found before it nor other checks."""
        try:
            yield from findings
        except _Skipped:
            return
        except BadConfig as error:      # a setting or a secret that cannot be used
            yield _fail(f'unusable:{name}', _sentence(str(error)), error.hint)
        except HostnapError as error:
            yield _warn(f'unread:{name}', f'This could not be checked. {_sentence(str(error))}', error.hint)

    # --- the configuration and the controller ---

    def configuration(self) -> Iterator[Finding]:
        yield _pass('config', 'The configuration is valid.')
        for problem in advice(self.config):
            if problem.path == 'notify':
                yield _warn('config:notify', f'No way to send alerts is set up. {problem.hint}',
                            'Set command or webhook_url_file in the table [notify].')
            else:
                yield _warn(f'config:{problem.path}', f'{problem.path} {problem.message}.', problem.hint)

    def files(self) -> Iterator[Finding]:
        from .daemon import state_dir_problem  # the API of the daemon needs this module

        folder = state_dir_problem(self.config.controller.state_dir)
        problems = [*file_problems(self.config), *([folder] if folder else [])]
        for problem in problems:
            yield _fail(f'file:{problem.path}', f'{problem.path} {problem.message}.', problem.hint
                        or 'Correct the path, or put a file there that the user of hostnapd can read.')
        if not problems:
            yield _pass('files', 'All files that the configuration names can be used and are '
                        'safe from others.')

    def alerts(self) -> Iterator[Finding]:
        """hostnapd does not start with an address that it cannot use. The rule is asked where it is."""
        if self.config.notify.webhook_url_file is not None:
            notifier_for(self.config.notify, self.ports)
            yield _pass('alerts', 'The address for alerts has the right form. "hostnap notify test" shows '
                        'whether alerts arrive.')

    def programs(self) -> Iterator[Finding]:
        """The owner's own. The one that switches the host on belongs to the power. A hook is never
        run here: only its program file is looked for, as with the checks."""
        commands = [self.config.notify.command, *(check.command for check in self.host.checks),
                    *(hook.command for hook in self.host.hooks)]
        for path in dict.fromkeys(command[0] for command in commands if command):
            yield from self._program(path)

    def user(self) -> Iterator[Finding]:
        service = self.controller.service.get('User', '')
        if self.controller.user and service and self.controller.user != service:
            yield _warn('user', f'You run this check as {self.controller.user}, but hostnapd runs as '
                        f'{service}. What the two may read differs.',
                        f'Run "sudo -u {service} hostnap check".')

    def clock(self) -> Iterator[Finding]:
        now, zone = self.ports.clock.now(), self.config.controller.time_zone
        if self.ports.clock.synchronised():
            yield _pass('clock', 'The clock of this machine is synchronised.')
        else:
            yield _warn('clock', 'The clock of this machine is not synchronised. hostnap leaves out wake '
                        'times and backup windows until it is; waking on demand works.',
                        'Run "timedatectl set-ntp true", and look at "timedatectl" a minute later.')
        if zone is not None:
            yield _pass('time-zone', f'Times of day are in {zone}, where it is '
                        f'{datetime.fromtimestamp(now, zone):%H:%M} now.')

    def names(self) -> Iterator[Finding]:
        """Names must work while the host sleeps, and the name server may be one of its guests."""
        names = [name for name in self._places_asked_while_asleep() if not _is_address(name)]
        names = [name for name in dict.fromkeys(names) if name.lower() not in self.controller.known_names]
        if not names:
            yield _pass('names', 'hostnap needs no name server to reach anything.')
            return
        for name in names:
            if not self._resolves(name):
                yield _fail(f'name:{name}', f'The name {name} cannot be looked up.',
                            'Use the address instead, or add the name to /etc/hosts.')
        servers = self.controller.name_servers
        shown = _and(names)
        remedy = 'Write the addresses instead of the names, or add the names to /etc/hosts.'
        if not servers:
            yield _warn('names', f'It is not known which name server {shown} depends on.', remedy)
            return
        inside = [f'{server} ({where})' for server in servers if (where := self._where(server))]
        if len(inside) == len(servers):
            yield _fail('names', f'While {self.name} sleeps, {shown} cannot be looked up: the name server '
                        f'{_and(inside)} sleeps with it.', remedy)
        elif inside:
            yield _warn('names', f'While {self.name} sleeps, looking up {shown} takes long: the name server '
                        f'{_and(inside)} sleeps with it.', remedy)
        else:
            yield _pass('names', f'Names are looked up at {_and(servers)}, which does not seem to be on '
                        f'{self.name}.')

    def _resolves(self, name: str) -> bool:
        """A missing "getent" counts as yes: the connections will show whether the name works."""
        try:
            return self.ports.runner.run(['getent', 'ahosts', name], timeout_s=10.0).code == 0
        except Unavailable:
            return True

    def _places_asked_while_asleep(self) -> Iterator[str]:
        power = self.host.power
        yield self.host.address
        for url in self.host.proxmox.endpoints:
            yield urlsplit(url).hostname or ''
        if isinstance(power, IpmiPower):
            yield power.address
        if isinstance(power, RedfishPower):
            yield urlsplit(power.url).hostname or ''
        if power.meter is not None:
            yield urlsplit(power.meter.url).hostname or ''
        for front in self.config.fronts:
            if isinstance(front, RelayFront):
                yield front.target.host

    def same_machine(self) -> Iterator[Finding]:
        ssh = self.host.ssh
        boot_id = _tried(self._ssh(self.name, ssh.address, ssh).boot_id) if ssh else None
        view = self.view
        yield identity(self.controller, self.ports.clock, self.name, self.address,
                       booted_at=view.booted_at if view else None,
                       sheets=None if view is None or view.guests is None else self.sheets,
                       boot_id=boot_id or '')

    # --- Proxmox ---

    def endpoints(self) -> Iterator[Finding]:
        """One by one: the client goes on to the next, so a broken one would stay unnoticed."""
        for url in self.host.proxmox.endpoints:
            place = urlsplit(url).netloc
            one = proxmox_client(replace(self.host.proxmox, endpoints=(url,)), self.ports)
            try:
                release = one.version().release
            except HostnapError as error:
                if self._is_host(url) and isinstance(error, Unavailable) and not error.sent \
                        and error.code != 'pin_mismatch':
                    yield _warn(f'endpoint:{place}', f'{place} does not answer. That is normal while '
                                f'{self.name} is off.')
                else:
                    yield _fail(f'endpoint:{place}', _sentence(str(error)), error.hint
                                or 'Check the address, and whether that machine is on.')
            else:
                self.reachable = True
                yield _pass(f'endpoint:{place}', f'Proxmox VE {release} answers at {place} with the '
                            'confirmed certificate, and takes the token.')

    def _is_host(self, url: str) -> bool:
        return urlsplit(url).hostname == self.host.address

    def connection(self) -> Iterator[Finding]:
        yield from self._connect(proxmox_client(self.host.proxmox, self.ports))

    def quick_connection(self) -> Iterator[Finding]:
        """One limit for the view and the settings of all guests together."""
        yield from self._connect(proxmox_client(self.host.proxmox, self.ports).limited())

    def _connect(self, pve: PveClient) -> Iterator[Finding]:
        self.pve = pve
        self.view = view = self.pve.view()
        if view.guests is not None:
            self.sheets = read_sheets(self.pve, view.guests)
        for number, error in enumerate(view.errors, 1):
            if self.reachable:      # else the endpoints have said it
                yield _warn(f'proxmox:{number}', _sentence(error))
        if view.cluster and view.cluster.clustered and all(map(self._is_host, self.host.proxmox.endpoints)):
            yield _warn('always-on-member', f'hostnap only asks {self.name} itself. While that sleeps, '
                        'nobody can say how the cluster is.',
                        'Put the address of a member that stays on first in host.proxmox.endpoints.')

    def rights(self) -> Iterator[Finding]:
        pve = self._client()
        if not self.reachable:
            raise _Skipped
        missing = pve.missing_privileges(backed_up=self.dumps.guests, storages=self.dumps.storages)
        for one in missing:
            yield _fail(f'right:{one.privilege}:{one.path}', f'The API token lacks the right {one}.',
                        rights_remedy(one, pve.token_id, self.host.proxmox.node, self.dumps))
        unseen = unseen_storages(pve)
        for one in unseen:
            yield _warn(f'right:{one.privilege}:{one.path}', f'The API token lacks the right {one}. hostnap '
                        'works without it, but cannot name everything that goes dark.',
                        rights_remedy(one, pve.token_id, self.host.proxmox.node, self.dumps))
        if not missing and not unseen:
            yield _pass('rights', 'The API token has every right it needs.')

    def certificates(self) -> Iterator[Finding]:
        """Proxmox renews its certificates by itself, and a pin then no longer fits."""
        if not self.host.proxmox.fingerprints:
            return
        view = self._answered()
        for member in view.cluster.members if view.cluster else ():
            if member.online:
                key = f'certificate:{member.name}'
                yield from self._guarded(key, self._certificate(key, member.name))

    def _certificate(self, key: str, member: str) -> Iterator[Finding]:
        for row in _rows(self._client(), f'read the certificates of {member}',
                         f'/nodes/{member}/certificates/info'):
            ends = row.get('notafter')
            if not isinstance(ends, int) or _plain_fingerprint(row) not in self.host.proxmox.fingerprints:
                continue
            text = f'The certificate of {member} is valid until {datetime.fromtimestamp(ends, UTC):%Y-%m-%d}.'
            if ends - self.ports.clock.now() < RENEWAL_S:
                yield _warn(key, f'{text} Proxmox replaces it soon, and hostnap will refuse the new one.',
                            'When it has changed, compare its fingerprint and add it to '
                            'host.proxmox.fingerprints. With ca_file instead of fingerprints this never '
                            'comes up again.')
            else:
                yield _pass(key, text)

    def _client(self) -> PveClient:
        if self.pve is None:
            raise _Skipped
        return self.pve

    def _answered(self) -> PveView:
        if self.view is None or not self.view.api:
            raise _Skipped
        return self.view

    # --- power ---

    def power(self) -> Iterator[Finding]:
        power = self.host.power
        if isinstance(power, IpmiPower) and self._can_run(str(power.program)) is False:
            yield _fail(f'program:{power.program}', f'hostnap needs the program {power.program} to reach the '
                        'management controller, and it is missing or may not be run.',
                        'Install the package ipmitool. If the program is somewhere else, set '
                        'host.power.program.')
        panel = PowerPanel(driver=power_driver(self.host, self.ports),
                           meter=power_meter(power.meter, self.ports), network=self.ports.network,
                           clock=self.ports.clock, proofs=_NoProofs(),
                           address=self.host.address, ports=(self.host.api_port,),
                           off_confirm_s=power.off_confirm_s, presumed_off=power.presumed_off,
                           presumed_off_after_s=power.presumed_off_after_s)
        sources = check_power(panel, self._ask_api).sources
        readable = [source.name for source in sources if source.can_read and source.name != NETWORK_SOURCE]
        for source in sources:
            yield self._judged(source, needed=source.can_turn_on or readable == [source.name]
                               or source.name == NETWORK_SOURCE or source.reason == 'plug_off')
        yield self._proof(readable)

    def _ask_api(self) -> ApiAnswer | None:
        if self.pve is None:
            return None
        try:
            return ApiAnswer(self.ports.clock.now(), self.pve.booted_at())
        except HostnapError:
            return None

    @staticmethod
    def _judged(source: SourceReport, *, needed: bool) -> Finding:
        """``needed``: without this source the host could not be woken, or no sleep be seen to end."""
        key = f'power:{source.name}'
        if not source.ok:
            return (_fail if needed else _warn)(key, source.text, source.hint)
        watts = f' It measures {source.watts:g} W.' if source.watts is not None else ''
        return _pass(key, source.text + watts, source.hint)

    def _proof(self, readable: Sequence[str]) -> Finding:
        """Which source may say that the host is off. Without one no sleep can be seen to end."""
        labels = {'bmc': 'the management controller', 'meter': 'the watt meter', 'command': 'your command'}
        proven = [labels[name] for name in readable if name in self.proven]
        if proven:
            return _pass('power-proof', f'A drill has shown that {_and(proven)} can be believed when '
                         f'{"it says" if len(proven) == 1 else "they say"} that {self.name} is off.')
        if readable:
            return _warn('power-proof', f'{_capital(_and([labels[name] for name in readable]))} can show '
                         f'whether {self.name} is off, but no drill has proven that yet.',
                         f'Run "hostnap drill" when {self.name} may be off for a few minutes.')
        silence = format_duration(self.host.power.presumed_off_after_s)
        return _warn('power-proof', f'Nothing can read whether {self.name} is off. hostnap takes {silence} '
                     'of silence after its own shutdown for it.',
                     'That works. A plug that measures watts would make it certain.')

    def wake_way(self) -> Iterator[Finding]:
        power = self.host.power
        if isinstance(power, WolPower):
            yield from self._wake_on_lan(power)
        elif isinstance(power, CommandPower):
            for command in filter(None, (power.turn_on, power.read)):
                yield from self._program(command[0])
        else:
            address = power.address if isinstance(power, IpmiPower) else \
                urlsplit(power.url).hostname if isinstance(power, RedfishPower) else ''
            if address == self.host.address:
                yield _fail('wake', f'The address of the management controller is the one of {self.name} '
                            f'itself, which does not answer while {self.name} is off.',
                            'Look up the address of the management controller in the firmware settings.')

    def _can_run(self, path: str) -> bool | None:
        """None if that could not be told."""
        try:
            return self.ports.runner.run(['test', '-x', path], timeout_s=5.0).code == 0
        except Unavailable:
            return None

    def _program(self, path: str) -> Iterator[Finding]:
        usable = self._can_run(path)
        if usable is None:
            return
        yield _pass(f'program:{path}', f'The program {path} is there.') if usable else _fail(
            f'program:{path}', f'The program {path} is missing or may not be run.',
            'Correct its path in the configuration, or make it executable for the user of hostnapd.')

    def _wake_on_lan(self, power: WolPower) -> Iterator[Finding]:
        """A magic packet is a broadcast, so both machines must be in one network. Nobody confirms
        it: that the host really starts is for the drill to show."""
        if self.controller.networks is None or not self.address or ':' in self.address:
            yield _warn('wake', f'It could not be checked whether a magic packet can reach {self.name}.',
                        'This check needs the IPv4 address of the host, and the program "ip" from the '
                        'package iproute2.')
            return
        if ip_address(self.address).is_loopback:     # a simulated host, on this machine itself
            yield _pass('wake', f'{self.name} is on this machine, so a magic packet needs no network.')
            return
        network = self.controller.network_of(self.address)
        if network is None:
            yield _fail('wake', f'This machine is not in the network of {self.name} ({self.address}), '
                        'and magic packets do not pass a router.',
                        f'Give this machine an address in the network of {self.name}, or choose another way '
                        'to wake it.')
            return
        broadcast = str(network.network.broadcast_address)
        several = len({one.network for one in self.controller.networks
                       if one.version == 4 and not one.ip.is_loopback}) > 1
        if power.broadcast not in {broadcast, '255.255.255.255'}:
            yield _fail('wake', f'{power.broadcast} is not the broadcast address of the network that '
                        f'{self.name} is in.', f'Set host.power.broadcast = "{broadcast}".')
        elif power.broadcast != broadcast and several:
            yield _warn('wake', 'This machine is in several networks, and a packet to 255.255.255.255 leaves '
                        'through only one of them.', f'Set host.power.broadcast = "{broadcast}".')
        else:
            yield _pass('wake', f'Magic packets can reach the network of {self.name}. Only a drill shows '
                        'that it starts.')
        seen = self.controller.neighbours.get(self.address)
        if seen and seen != power.mac:
            yield _warn('wake-card', f'{self.name} answers from the network card {seen}, but the magic '
                        f'packet is for {power.mac}.', f'That is right only if {self.name} has several '
                        'network cards. Compare with "ip link" there.')

    # --- the cluster ---

    def quorum(self) -> Iterator[Finding]:
        view, pve = self._answered(), self._client()
        if view.cluster is None:
            raise _Skipped
        if not view.cluster.clustered:
            yield _pass('quorum', f'{self.name} stands alone, so no other machine misses its vote.')
        elif view.keeps_quorum is False:
            yield self._quorum_lost(view.cluster)
        elif view.keeps_quorum is None:
            yield _warn('quorum', 'It is not known whether the cluster keeps its quorum without '
                        f'{self.name}.', 'Compare "Expected votes" and "Quorum" in "pvecm status".')
        else:
            device = _tried(lambda: pve.read('read the state of the quorum device',
                                             '/cluster/config/qdevice'))
            note = ' Proxmox shows no quorum device; if you have one, look why.' if device == {} else ''
            yield _pass('quorum', f'The other members keep the quorum while {self.name} sleeps.{note}')

    def _quorum_lost(self, cluster: Cluster) -> Finding:
        away = [member.name for member in cluster.members
                if not member.online and member.name != self.host.proxmox.node]
        if away:
            return _fail('quorum', f'Without {self.name} the cluster loses its quorum at present, because '
                         f'{_and(away)} {"is" if len(away) == 1 else "are"} off as well.',
                         f'Bring {_and(away)} back, or remove it from the cluster for good.')
        return _fail('quorum', f'Without {self.name} the cluster loses its quorum: the other members could '
                     'not start guests or change settings.',
                     'Add a quorum device on another small machine: "pvecm qdevice setup". Never lower the '
                     'expected votes instead.')

    def high_availability(self) -> Iterator[Finding]:
        guests = self._answered().ha_guests
        if guests is None:
            raise _Skipped
        if guests:
            yield _fail('high-availability', f'High availability manages guests on {self.name}: '
                        f'{_and([self._guest(vmid) for vmid in guests])}. It would move them away or start '
                        'them elsewhere at each sleep.', 'Remove them under Datacenter, HA, or do not let '
                        'this machine sleep.')
        else:
            yield _pass('high-availability', f'High availability manages no guest on {self.name}.')

    # --- guests ---

    def listed_guests(self) -> Iterator[Finding]:
        present = {guest.vmid: guest for guest in self._answered_guests()}
        missing = [guest.vmid for guest in self.host.guests if guest.vmid not in present]
        for vmid in missing:
            yield _fail(f'guest-missing:{vmid}', f'{self._guest(vmid)} is in the configuration but not on '
                        f'{self.name}.', 'Correct its number, or remove its entry.')
        unlisted = [sheet.state for sheet in self.sheets if self.host.guest(sheet.state.vmid) is None
                    and (sheet.state.running or sheet.onboot)]
        for guest in unlisted:
            yield _warn(f'guest-unlisted:{guest.vmid}', f'{_label(guest)} is not in the configuration, so '
                        f'{self.name} stays awake for as long as it runs.',
                        'Add a [[host.guest]] entry for it.')
        unread = [sheet for sheet in self.sheets if not sheet.known]
        for sheet in unread:
            yield _warn(f'guest-unread:{sheet.state.vmid}', f'The settings of '
                        f'{self._guest(sheet.state.vmid)} could not be read, so its shutdown and its devices '
                        'were not checked.', 'Run this check again. If this stays, look at the guest in '
                        'Proxmox.')
        if not missing and not unlisted and not unread:
            yield _pass('guests', f'The configuration knows every guest of {self.name} that matters.')

    def _answered_guests(self) -> tuple[GuestState, ...]:
        guests = self._answered().guests
        if guests is None:
            raise _Skipped
        return guests

    def _guest(self, vmid: int) -> str:
        """A guest by the name that the owner or Proxmox gave it."""
        listed = self.host.guest(vmid)
        if listed and listed.name:
            return f'{listed.name} ({vmid})'
        return next((_label(sheet.state) for sheet in self.sheets if sheet.state.vmid == vmid),
                    f'guest {vmid}')

    def shutdown_routes(self) -> Iterator[Finding]:
        self._answered_guests()
        doubtful = False
        for sheet in self.sheets:
            name, way = self._guest(sheet.state.vmid), sheet.can_be_shut_down
            agent = 'Install the QEMU guest agent in it and switch the option "QEMU Guest Agent" on.'
            if way is False:
                yield _fail(f'shutdown:{sheet.state.vmid}', f'{name} cannot be asked to shut down: it has '
                            f'neither the guest agent nor ACPI. {self.name} could not sleep while it runs.',
                            agent)
            elif way is None and sheet.known:
                yield _warn(f'shutdown:{sheet.state.vmid}', f'Nothing shows that {name} reacts when it is '
                            f'asked to shut down. If it does not, {self.name} stays awake.',
                            f'Try "Shutdown" in Proxmox once. {agent}')
            doubtful = doubtful or not way
        if not doubtful:
            yield _pass('shutdown', 'Every guest can be asked to shut down.')

    def disk_controllers(self) -> Iterator[Finding]:
        """A guest that serves disks of its own needs time to let go of them, and all that is on them
        goes with it."""
        self._answered_guests()
        classes: dict[str, str] = {}
        if any(sheet.cards for sheet in self.sheets):
            with suppress(HostnapError):    # no reason to give the token more rights
                classes = {str(row.get('id')): str(row.get('class')) for row in _rows(
                    self._client(), f'list the devices of {self.name}',
                    f'/nodes/{self.host.proxmox.node}/hardware/pci')}
        graphics = {card.mapping for card in self.host.gpus}
        unknown: list[str] = []
        for sheet in self.sheets:
            controllers: list[str] = []
            for card in sheet.cards:
                kinds = {device: kind for device, kind in classes.items() if _is_part(device, card)}
                controllers += [device for device, kind in kinds.items() if kind.startswith(DISK_CONTROLLER)]
                name = re.sub(r'^(?:host|mapping)=', '', card.partition(',')[0])
                if not kinds and name not in graphics:
                    unknown.append(f'{name} in {self._guest(sheet.state.vmid)}')
            if controllers or sheet.whole_disks:
                yield _warn(f'disks:{sheet.state.vmid}', f'{self._guest(sheet.state.vmid)} has disks of its '
                            f'own ({_and([*controllers, *sheet.whole_disks])}). What is on them is gone '
                            f'while {self.name} sleeps, and they stop and start each time.',
                            'Give it a long stop_timeout and a high stop_order, so that it goes last.')
        if unknown:     # a resource mapping has only a name, and to look it up takes one more right
            yield _warn('disks', f'Some guests have devices of {self.name} for themselves, and Proxmox does '
                        f'not tell hostnap what they are: {_and(unknown)}.', 'If disks are attached to one '
                        'of them, give that guest a long stop_timeout and a high stop_order.')

    # --- backups ---

    def foreign_backups(self) -> Iterator[Finding]:
        """Proxmox's own schedule does not wake a host; it skips one that is off. The jobs of other
        machines fail if they store their backups on this one."""
        here = {guest.vmid for guest in self._answered_guests()}
        jobs = [job for job in _rows(self._client(), "read Proxmox's own backup jobs", '/cluster/backup')
                if str(job.get('enabled', '1')) != '0']
        count = 0
        for job in jobs:
            if self._covers(job, here):
                count += 1
                yield _warn(f'proxmox-backup:{job.get("id")}', f'{_job(job)} covers guests of {self.name}. '
                            f'It does nothing while {self.name} sleeps.',
                            'Let a backup window of hostnap do it, or set a wake time shortly before it.')
        others = [job for job in jobs if job.get('storage') and self._covers_others(job, here)]
        servers = self._storage_servers() if others else {}
        for job in others:
            if where := self._where(servers.get(str(job['storage']), '')):
                count += 1
                yield _warn(f'proxmox-backup-storage:{job.get("id")}', f'{_job(job)} stores backups in '
                            f'{job["storage"]}, which is served by {where}. It fails while {self.name} '
                            'sleeps.', 'Store them on a machine that stays on, or set a wake time shortly '
                            'before the job.')
        if not count:
            yield _pass('proxmox-backup', f"No backup job of Proxmox's own schedule needs {self.name}.")

    def _covers(self, job: Row, here: Collection[int]) -> bool:
        if job.get('node') not in {None, '', self.host.proxmox.node}:
            return False
        if str(job.get('all', '0')) == '1':
            return bool(set(here) - _vmids(job, 'exclude'))
        return 'pool' in job or bool(_vmids(job, 'vmid') & set(here))

    def _covers_others(self, job: Row, here: Collection[int]) -> bool:
        """Whether other machines may take part in this job as well."""
        cluster, chosen = self._answered().cluster, _vmids(job, 'vmid')
        return (cluster is None or cluster.clustered) and job.get('node') != self.host.proxmox.node \
            and not (chosen and chosen <= set(here))

    def _storage_servers(self) -> dict[str, str]:
        """The machine behind each storage that comes over the network."""
        return {str(row.get('storage')): re.sub(r'^([^:]+):\d+$', r'\1',
                                                str(row.get('server') or row.get('portal') or ''))
                for row in _rows(self._client(), 'read the settings of the storages', '/storage')}

    def replication(self) -> Iterator[Finding]:
        node, count = self.host.proxmox.node, 0
        for job in _rows(self._client(), 'read the replication jobs', '/cluster/replication'):
            if job.get('target') == node and str(job.get('disable', '0')) != '1':
                count += 1
                yield _warn(f'replication:{job.get("id")}', f'Guest {job.get("guest")} is replicated to '
                            f'{self.name}. This fails, with a mail each time, while {self.name} sleeps.',
                            'Replicate to a machine that stays on, or accept the gaps and the mails.')
        if not count:
            yield _pass('replication', f'Nothing is replicated to {self.name}.')

    def vzdump_storages(self) -> Iterator[Finding]:
        if not self.dumps.storages:
            return
        known = {str(row.get('storage')): str(row.get('content', '')).split(',')
                 for row in self._storage_rows()}
        for name in self.dumps.storages:
            if name not in known:
                yield _fail(f'storage:{name}', f'{self.name} has no storage named {name} that the token may '
                            'use.', 'Correct the name in the backup job.')
            elif 'backup' not in known[name]:
                yield _fail(f'storage:{name}', f'The storage {name} does not take backups.',
                            'Allow the content "VZDump backup file" for it in Proxmox.')
            else:
                yield _pass(f'storage:{name}', f'The storage {name} takes backups.')

    def _storage_rows(self) -> list[Row]:
        self._answered()
        return _rows(self._client(), f'list the storages of {self.name}',
                     f'/nodes/{self.host.proxmox.node}/storage')

    def targets(self) -> Iterator[Finding]:
        """The machines that commands run on over SSH. They sleep with the host if they are its guests."""
        asleep = self.view is None or not self.view.api
        running = {sheet.state.vmid for sheet in self.sheets if sheet.state.running}
        if self.host.ssh and not asleep:
            yield from self._guarded(f'ssh:{self.name}', self._login(
                self.name, self.host.ssh.address, self.host.ssh, runs_jobs=False))
        for target in self.config.backup.targets:
            if target.guest is not None and target.guest not in running:
                yield _warn(f'ssh:{target.name}', f'{target.name} is not running, so its SSH login was not '
                            'checked.', 'Run this check again while it runs.')
            else:
                yield from self._guarded(f'ssh:{target.name}', self._target(target))

    def _target(self, target: TargetConfig) -> Iterator[Finding]:
        for finding in self._login(target.name, target.address, target, runs_jobs=True):
            yield finding
            if finding.level is Level.FAIL:
                return
        remote = self._ssh(target.name, target.address, target)
        for job in self.jobs:
            if isinstance(job, UnitJob | CommandJob) and job.target == target.name:
                yield from self._guarded(f'job:{job.name}', self._job(remote, job))

    def _ssh(self, name: str, address: str, login: LoginConfig) -> RemoteHost:
        return RemoteHost(self.ports.runner, SshTarget(
            name, address, login.user, str(login.key_file), str(login.known_hosts_file), login.port,
            login.timeout_s))

    def _login(self, name: str, address: str, login: LoginConfig, *, runs_jobs: bool) -> Iterator[Finding]:
        remote = self._ssh(name, address, login)
        try:
            remote.boot_id()
            if runs_jobs and login.user != 'root' \
                    and not remote.ask('sudo -n systemctl is-system-running').out:
                yield _fail(f'ssh:{name}', f'{login.user} may not use systemctl through sudo on {name}.',
                            f'Allow {login.user} to run systemd-run and systemctl there with sudo and '
                            'without a password, or log in as root.')
                return
        except HostnapError as error:
            yield _fail(f'ssh:{name}', _sentence(str(error)), error.hint
                        or f'As the user of hostnapd, try "ssh -i {login.key_file} {login.user}@{address}".')
        else:
            yield _pass(f'ssh:{name}', f'The SSH login on {name} works.')

    def _job(self, remote: RemoteHost, job: UnitJob | CommandJob) -> Iterator[Finding]:
        for command in filter(None, (job.command if isinstance(job, CommandJob) else None, job.verify)):
            if remote.ask(f'command -v {shlex.quote(command[0])}').code != 0:
                yield _fail(f'job:{job.name}', f'The job "{job.name}" needs the program {command[0]}, which '
                            f'is missing on {remote.name}.', 'Install it there, or correct the job.')
        if isinstance(job, UnitJob):
            yield from self._wrapped_service(remote, job.unit)

    def _wrapped_service(self, remote: RemoteHost, unit: str) -> Iterator[Finding]:
        """hostnap starts this service and waits for its end, so it must have one, and nobody else
        may start it at other times."""
        properties = 'LoadState,Type,Restart,RemainAfterExit,TriggeredBy'
        answer = remote.ask(f'systemctl show --property={properties} {shlex.quote(unit)}').out
        shown = dict(line.split('=', 1) for line in answer.splitlines() if '=' in line)
        key, may_stay = f'service:{unit}', shown.get('Type') != 'oneshot'
        timers = [name for name in shown.get('TriggeredBy', '').split() if name.endswith('.timer')]
        if shown.get('LoadState') != 'loaded':
            yield _fail(key, f'{remote.name} has no service {unit}.', 'Correct the name in the backup job.')
            return
        if shown.get('RemainAfterExit') == 'yes':
            yield _fail(key, f'{unit} on {remote.name} never ends for systemd (RemainAfterExit=yes), so the '
                        'backup would only stop at its time limit.', 'Remove RemainAfterExit from the unit.')
            return
        if shown.get('Restart') in ENDLESS_RESTARTS:
            yield _fail(key, f'systemd starts {unit} on {remote.name} again each time it ends '
                        f'(Restart={shown["Restart"]}), so the backup would only stop at its time limit.',
                        'Remove Restart from the unit.')
            return
        if shown.get('Type') == 'forking':
            yield _warn(key, f'{unit} on {remote.name} goes on in the background (Type=forking). systemd may '
                        'then not see how it ended, and hostnap never counts such a run as a good backup.',
                        'Let the program stay in the foreground, and set Type=oneshot.')
        elif may_stay:
            yield _warn(key, f'{unit} on {remote.name} may be a service that stays '
                        f'(Type={shown.get("Type", "not known")}). hostnap waits until it ends.',
                        'A backup service should have Type=oneshot. If this one ends by itself when the '
                        'backup is done, it may stay as it is.')
        own_timers = [timer for timer in timers if {'enabled', 'active'} & set(remote.ask(
            f'systemctl is-enabled {shlex.quote(timer)}; systemctl is-active {shlex.quote(timer)}'
            ).out.split())]
        for timer in own_timers:
            yield _warn(f'timer:{timer}', f'{unit} on {remote.name} also has a timer of its own ({timer}). '
                        'It would run twice, or outside of the window.',
                        f'Run "systemctl disable --now {timer}" on {remote.name}.')
        if not own_timers and not may_stay:
            yield _pass(key, f'{unit} on {remote.name} can run as a backup.')

    # --- who can reach hostnap ---

    def fronts(self) -> Iterator[Finding]:
        for front in self.config.fronts:
            wanted = [Listener('udp', '', port) for port in front.ports] if isinstance(front, WolFront) \
                else [Listener('tcp', front.listen.host, front.listen.port)]
            problems = [problem for one in wanted if (problem := self._cannot_listen(one))]
            for text, remedy in problems:
                yield _fail(f'front:{front.name}', f'The wake front "{front.name}" cannot listen: {text}',
                            remedy)
            if not problems and self._knows_ports():
                yield _pass(f'front:{front.name}', f'The wake front "{front.name}" can listen.')
            elif not problems:
                yield _warn(f'front:{front.name}', f'It could not be checked whether the wake front '
                            f'"{front.name}" can listen.',
                            'Install the package iproute2, which has the programs "ip" and "ss".')

    def _knows_ports(self) -> bool:
        """Whether "nothing is in the way" means anything: a missing "ss" finds nothing either."""
        return self.controller.networks is not None and (
            self.controller.listeners is not None or self._serves())

    def _serves(self) -> bool:
        """Then whatever listens on its ports is hostnapd itself, or shows in its status."""
        return self.controller.service.get('ActiveState') == 'active'

    def _cannot_listen(self, wanted: Listener) -> tuple[str, str] | None:
        """Without trying it: this check may run as another user than the daemon, beside the daemon
        that listens already."""
        service, known = self.controller.service, self.controller.networks is not None
        if wanted.address and known and not self.controller.has_address(wanted.address):
            return (f'{wanted.address} is not an address of this machine.',
                    'Use an address that "ip address" shows here.')
        if wanted.port < LOW_PORTS and service.get('User') not in {None, '', 'root'} \
                and 'cap_net_bind_service' not in service.get('AmbientCapabilities', ''):
            return (f'port {wanted.port} is below {LOW_PORTS}, and hostnapd has no right to such ports.',
                    'Choose a higher port, or add AmbientCapabilities=CAP_NET_BIND_SERVICE to the service '
                    f'with "systemctl edit {SERVICE}".')
        if self._serves():
            return None
        for other in self.controller.listeners or ():
            if (other.protocol, other.port) == (wanted.protocol, wanted.port) \
                    and (not other.address or not wanted.address or other.address == wanted.address):
                return (f'another program uses {wanted.protocol.upper()} port {wanted.port} already.',
                        f'Find it with "ss -lnp | grep :{wanted.port}", and stop it or choose another port.')
        return None

    def api(self) -> Iterator[Finding]:
        listen, tokens = self.config.api.listen, self.config.api.tokens
        if listen is None:
            yield _pass('api', 'hostnap offers no HTTP address; commands use a local socket.')
            return
        problem = self._cannot_listen(Listener('tcp', listen.host, listen.port))
        if problem is None and not self._knows_ports():
            yield _warn('api-port', 'It could not be checked whether the API can listen.',
                        'Install the package iproute2, which has the programs "ip" and "ss".')
        if problem:
            yield _fail('api', f'The API cannot listen: {problem[0]}', problem[1])
        elif ip_address(listen.host).is_loopback and tokens:
            yield _pass('api', f'The API at {listen} can only be reached from this machine, and only with a '
                        'token.')
        elif ip_address(listen.host).is_loopback:
            yield _pass('api', f'The API at {listen} can only be reached from this machine. Everybody on it '
                        'may read the status page and the metrics; for all else a token would be needed.',
                        'If other people or a proxy use this machine, add an [[api.token]]. Then reading '
                        'needs a token too.')
        else:
            strong = [token.name for token in tokens if 'operate' in token.rights]
            may = f' The tokens of {_and(strong)} can even put {self.name} to sleep.' if strong else ''
            yield _warn('api', f'The API at {listen} is open to the network, and it is not encrypted: '
                        f'whoever can listen in can use the tokens.{may}',
                        'Listen on 127.0.0.1 behind a web server with HTTPS, or use it only in a network you '
                        'trust, and give each token no more rights than it needs.')

    # --- the answers for the addresses of sleeping machines ---

    def answering(self) -> Iterator[Finding]:
        """What the claim interface must show before the answerer can take an address: the interface
        up and with a card of its own, the kernel set so that it never answers ARP itself, the right
        to add addresses and to send frames, and a way to give the addresses back at a stop."""
        answer = self.config.answer
        if not answer.addresses:
            yield _pass('answer', 'hostnap answers for no address.')
            return
        interface, management = answer.interface or '', answer.management or ''
        links = _json_rows(_output(self.ports.runner, 'ip', '-j', 'link', 'show'))
        if links is None:
            yield _fail('answer:ip', 'The program "ip" could not be run, and the answerer needs it for '
                        'every claim.', 'Install the package iproute2, which has the program "ip".')
            return
        cards = {str(row.get('ifname', '')): row for row in links if isinstance(row, dict)}
        claim = cards.get(interface)
        if claim is None:
            yield _fail('answer:interface', f'The claim interface {interface} does not exist.',
                        'Check "interface" in the table [answer], and that the interface is set up '
                        'before hostnap starts.')
            return
        wrong: list[Finding] = []
        if not _up(claim):
            wrong.append(_fail('answer:interface', f'The claim interface {interface} is down.',
                               f'Bring it up with "ip link set {interface} up", and make it come up '
                               'with the machine, for instance where its addresses are set up.'))
        own, theirs = str(claim.get('address', '')).lower(), cards.get(management)
        if theirs is None:
            wrong.append(_fail('answer:mac', f'The management interface {management} does not exist, '
                            'so the answerer will not claim any address.',
                            'Check "management" in the table [answer].'))
        else:
            if not _up(theirs):
                wrong.append(_fail('answer:management', f'The management interface {management} is '
                               'down, and the claimed addresses have no way to the LAN.',
                               f'Bring it up with "ip link set {management} up", and make it come up '
                               'with the machine.'))
            if str(theirs.get('address', '')).lower() == own:
                wrong.append(_fail('answer:mac', f'The claim interface {interface} has the same card as the '
                               f'management interface {management}. The answerer could not tell the frames '
                               'of the two apart, and the kernel may not deliver them as it should.',
                               'A macvlan child of the management interface gets a card of its own; set '
                               '"interface" to that child.'))
        for device, setting, allowed, wanted in answer_settings(interface, management):
            if device == management and theirs is None:
                continue                # said once already: the interface does not exist
            found = self._effective(device, setting)
            if found is None:
                wrong.append(_fail('answer:sysctl', f'net.ipv4.conf.{device}.{setting} cannot be read.',
                                   self._SYSCTL_REMEDY))
            elif found not in allowed:
                wrong.append(_fail('answer:sysctl', f'net.ipv4.conf.{device}.{setting} is in effect '
                               f'{found} and must be {wanted}.', self._SYSCTL_REMEDY))
        service = self.controller.service
        if service.get('User') not in {None, '', 'root'}:
            caps = service.get('AmbientCapabilities', '').lower()
            lacking = [cap for cap in ('CAP_NET_ADMIN', 'CAP_NET_RAW') if cap.lower() not in caps]
            if lacking:
                wrong.append(_fail('answer:rights', f'hostnapd has no right to {" or ".join(lacking)}, '
                               'and the answerer needs it to add addresses and to send frames.',
                               f'Add {" and ".join(lacking)} to AmbientCapabilities and to '
                               f'CapabilityBoundingSet of {SERVICE} with "systemctl edit {SERVICE}".'))
        rules = _output(self.ports.runner, 'ip', 'rule', 'show', 'table', str(answer.table))
        if rules is not None and rules.strip() and not self._serves():
            wrong.append(_warn('answer:table', f'Policy-routing table {answer.table} holds rules already.',
                               f'Find them with "ip rule show table {answer.table}". If they are not '
                               'hostnap\'s leftovers from a crash, choose another number for "table" '
                               'in [answer].'))
        post = _output(self.ports.runner, 'systemctl', 'show', SERVICE, '--property=ExecStopPost')
        if post is not None and 'answer release' not in post.lower():
            wrong.append(_warn('answer:hook', 'hostnapd has no stop hook that gives the claimed '
                            'addresses back. A stop or a restart would leave them on the interface '
                            'until their lease ends.',
                            f'Add ExecStopPost=+/usr/bin/hostnap answer release to {SERVICE}, or '
                            'update the package.'))
        yield from wrong
        if not wrong:
            yield _pass('answer', f'The claim interface {interface} can carry the claimed addresses.')

    _SYSCTL_REMEDY = ('Set the values in /etc/sysctl.d and load them with "sysctl --system"; the '
                      'package brings an example for the claim interface.')

    def _effective(self, interface: str, name: str) -> int | None:
        """The value the kernel acts on: the larger of the "all" setting and the interface's own.
        None when either cannot be read: a setting that cannot be read is not a setting to rely on."""
        all_value, own = self._sysctl('all', name), self._sysctl(interface, name)
        if all_value is None or own is None:
            return None
        return max(all_value, own)

    def _sysctl(self, interface: str, name: str) -> int | None:
        text = _output(self.ports.runner, 'cat', f'/proc/sys/net/ipv4/conf/{interface}/{name}')
        try:
            return int(text.strip()) if text is not None else None
        except (AttributeError, ValueError):
            return None

    # --- what goes dark ---

    def what_goes_dark(self) -> Iterator[Finding]:
        for sheet in self.sheets:
            listed = self.host.guest(sheet.state.vmid)
            if listed and listed.role is Role.ON_DEMAND:
                continue    # the host does not sleep while it runs
            if sheet.state.running or sheet.onboot:
                self.dark.append(Dark('guest', self._guest(sheet.state.vmid), f'shuts down with {self.name}'))
        self._dark_services()
        yield from self._dark_ways()
        rows = [row for row in self._storage_rows() if str(row.get('enabled', '1')) == '1']
        if not rows:
            yield _warn('storages', f'The API token may not see the storages of {self.name}, so nobody can '
                        'say which of them go dark.',
                        'Give Datastore.Audit on / to the user and to the token.')
            return
        kinds = {str(row.get('storage')): 'backup' if 'backup' in str(row.get('content', '')).split(',')
                 else 'storage' for row in rows}
        shared = [str(row.get('storage')) for row in rows if str(row.get('shared', '0')) == '1']
        self.dark += [Dark(kind, name, f'is part of {self.name}') for name, kind in kinds.items()
                      if name not in shared]
        servers = self._storage_servers() if shared else {}
        for name in shared:
            if where := self._where(servers.get(name, '')):
                self.dark.append(Dark(kinds[name], name, f'is served by {where}, so every machine loses it'))
        if unseen_storages(self._client()):
            yield _warn('storages', 'Only the storages that the API token may see were looked at, so more of '
                        'them may go dark.', 'Give Datastore.Audit on / to the user and to the token.')
        else:
            yield _pass('storages', 'The storages were looked at; those that go dark are listed below.')

    def _dark_services(self) -> None:
        for server in self.controller.name_servers or ():
            if where := self._where(server):
                self.dark.append(Dark('service', f'name server {server}', f'is {where}'))
        for gateway in self.controller.gateways:
            if where := self._where(gateway):
                self.dark.append(Dark('service', f'router {gateway}', f'is {where}'))

    def _dark_ways(self) -> Iterator[Finding]:
        services = [one for one in self.dark if one.kind == 'service']
        for one in services:
            yield _warn(f'dark:{one.name}', f'The {one.name} {one.text}. While {self.name} sleeps, '
                        'everything that needs it stops working.', 'Move it to a machine that stays on.')

    def _where(self, address: str) -> str:
        """The host or the guest of it that has this address, or nothing if none is known to. The
        network card settles it, where the controller has talked to that address lately."""
        address = looked_up(self.ports.runner, address) or address
        if not address:
            return ''
        if address in {self.host.address, self.address}:
            return f'{self.name} itself'
        card = self.controller.neighbours.get(address, '')
        for sheet in self.sheets:
            if address in sheet.addresses or card in sheet.macs:
                return self._guest(sheet.state.vmid)
        told = [(target.address, target.guest) for target in self.config.backup.targets]
        told += [(front.target.host, front.guest) for front in self.config.fronts
                 if isinstance(front, RelayFront)]
        return next((self._guest(vmid) for place, vmid in told if place == address and vmid is not None), '')


def looked_up(runner: Runner, name: str) -> str:
    """The first address of a name, an address as it is, or nothing."""
    if not name or _is_address(name):
        return name
    words = (_output(runner, 'getent', 'ahosts', name) or '').split()
    return words[0] if words and _is_address(words[0]) else ''


def _job(job: Row) -> str:
    return "Proxmox's own backup job" + (f' at {job["schedule"]}' if job.get('schedule') else '')


def _vmids(job: Row, key: str) -> set[int]:
    return {int(vmid) for vmid in re.findall(r'\d+', str(job.get(key, '')))}


def _plain_fingerprint(row: Row) -> str | None:
    try:
        return normal_fingerprint(str(row.get('fingerprint')))
    except BadConfig:
        return None


def _is_part(device: str, card: str) -> bool:
    """Whether '0000:03:00.1' is meant by '0000:03:00,pcie=1' or 'host=03:00.1;...'."""
    for address in re.findall(r'(?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}(?:\.[0-7])?', card.lower()):
        full = address if address.count(':') == 2 else f'0000:{address}'
        if device == full or ('.' not in full and device.startswith(f'{full}.')):
            return True
    return False


def _pass(key: str, text: str, remedy: str = '') -> Finding:
    return Finding('', key, Level.PASS, text, remedy)


def _warn(key: str, text: str, remedy: str = '') -> Finding:
    return Finding('', key, Level.WARN, text, remedy)


def _fail(key: str, text: str, remedy: str = '') -> Finding:
    return Finding('', key, Level.FAIL, text, remedy)


def _label(guest: GuestState) -> str:
    return f'{guest.name} ({guest.vmid})'


def _and(names: Sequence[object]) -> str:
    words = [str(name) for name in names]
    return ' and '.join([', '.join(words[:-1]), words[-1]] if len(words) > 1 else words)


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _sentence(text: str) -> str:
    return text if text.endswith('.') else f'{text}.'


def _plural(count: int, word: str) -> str:
    return f'{count or "no"} {word}{"" if count == 1 else "s"}'


# --- the support bundle -------------------------------------------------------------------------

# Ids entitle to things. What people have typed themselves is left out too: no rule can tell what
# is in it, and it may consist of words that hostnap uses as well.
_IDS = frozenset({'id', 'op_id', 'demand'})
_PEOPLES_CAUSES = ('demand', 'lease', 'claim', 'pause')
_PEOPLES_LISTS = frozenset({'demands', 'leases', 'claims'})
_LEFT_OUT = '(left out)'
_COMMANDS = frozenset({'command', 'verify', 'turn_on', 'read'})     # settings that hold a command

# Settings whose values name something of the owner's, and what their stand-ins are called.
_NAMING = {
    **dict.fromkeys(('name', 'node', 'host', 'system', 'mapping', 'storage', 'target', 'unit', 'slot',
                     'needs', 'job', 'window', 'interface'), 'name'),
    **dict.fromkeys(('user', 'owner', 'who'), 'user'), 'time_zone': 'zone'}

# Addresses also hide in other names: "host-192-0-2-20", "v192.0.2.20", "192.0.2.20.51234".
_DOTTED = r'(?<!\d)\d{1,3}(?:\.\d{1,3}){3}(?!\d)'
_ADDRESS = '|'.join(_DOTTED.replace(r'\.', separator) for separator in (r'\.', '-', '_'))
_ADDRESS_V6 = rf'(?<!\w)(?:[0-9A-Fa-f]{{0,4}}:){{2,7}}(?:{_DOTTED}|[0-9A-Fa-f]{{0,4}})(?![\w:])'
_CARD = (r'(?<!\w)[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}(?![\w:])'
         r'|(?<!\w)[0-9A-Fa-f]{4}(?:\.[0-9A-Fa-f]{4}){2}(?!\w)')
_CODE = (r'(?<!\w)(?:[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){7,}|[0-9A-Fa-f]{32,}'      # fingerprints
         r'|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})(?!\w)')
_PERSON = r'[\w.+-]+(?=@)|(?<=/home/)[\w.+-]+'
_CLOCK = r'\d{1,2}(?::\d{2}){1,2}'
_EVERYBODYS = frozenset({'hostnap', 'root', '(not set)'})
_NOBODYS = frozenset({'0.0.0.0', '127.0.0.1', '255.255.255.255', '::', '::1'})
_WORD = r'[^\W\d_][^\W_]*'
_NUMBER = r'\d+[^\W_]*'


@dataclass(frozen=True)
class BundleFile:
    name: str
    about: str
    content: str


@dataclass(frozen=True)
class Bundle:
    """What a bug report needs. Nothing has been written yet."""
    files: tuple[BundleFile, ...]

    def contents(self) -> str:
        """The list that is shown before the archive is written."""
        return '\n'.join(f'  {file.name:<20}{file.about}' for file in self.files) + '\n'

    def archive(self, at: float) -> bytes:
        """A .tar.gz. The same bundle at the same time gives the same bytes."""
        plain, packed = io.BytesIO(), io.BytesIO()
        with tarfile.open(fileobj=plain, mode='w') as tar:
            for file in self.files:
                data = file.content.encode()
                entry = tarfile.TarInfo(f'hostnap-support/{file.name}')
                entry.size, entry.mtime, entry.mode = len(data), int(at), 0o600
                tar.addfile(entry, io.BytesIO(data))
        with gzip.GzipFile(fileobj=packed, mode='wb', mtime=int(at)) as out:
            out.write(plain.getvalue())
        return packed.getvalue()


def support_bundle(checkup: Checkup, config: Config | None = None, *, status: Row | None = None,
                   events: Sequence[Row] = ()) -> Bundle:
    """For a bug report. ``status`` and ``events`` are what the API answers.

    No input holds what was read from a secret file. The arguments of the owner's commands are left
    out, because nobody can tell whether one of them is a password. Everything else goes through
    ``_StandIns``, which lets only hostnap's own words, short numbers and the shape of the data pass.
    The same name gets the same stand-in in every file, so the report stays readable."""
    hidden = _StandIns()
    settings = [] if config is None else [asdict(shown) for shown in describe(config)]
    for shown in settings:
        key = str(shown['path']).rpartition('.')[2]
        if key in _NAMING and shown['origin'] == 'file':
            for value in str(shown['value']).split(', '):
                hidden.know(value, _NAMING[key])
        for host in re.findall(r'https?://([\w.-]+)', str(shown['value'])):
            hidden.know(host, 'name')
    hidden.know(checkup.host, 'name')
    for one in checkup.dark:
        if one.kind != 'service':
            hidden.know(one.name, 'name')
    hidden.learn(status)
    for event in events:
        hidden.learn(event)
    for shown in settings:
        shown.pop('doc')
        program, *arguments = str(shown['value']).split(', ')
        if arguments and str(shown['path']).rpartition('.')[2] in _COMMANDS:
            shown['value'] = f'{program} (arguments left out)'
    told = [{**event, 'text': _LEFT_OUT, 'detail': _LEFT_OUT}
            if str(event.get('cause', '')).startswith(_PEOPLES_CAUSES) else event for event in events]
    versions = {'hostnap': __version__, 'python': platform.python_version(), 'machine': platform.machine()}
    data: list[tuple[str, str, Any]] = [
        ('versions.json', 'the versions of hostnap and Python', versions),
        ('checks.json', 'the results of "hostnap check"', hidden.clean(checkup.as_dict())),
        ('configuration.json', 'every setting with its value and origin', hidden.clean(settings)),
        ('status.json', 'what "hostnap status" says', hidden.clean(status or {})),
        ('events.json', 'the latest events, without what people wrote', hidden.clean(told))]
    files = [BundleFile(name, about, json.dumps(value, indent=1, ensure_ascii=True) + '\n')
             for name, about, value in data]
    about = ('A support bundle of hostnap. Names, addresses, users and all words that hostnap does not use '
             'itself\nare replaced: "address-1" is the same address wherever it appears. The files with '
             'your passwords and\ntokens are not in here. The arguments of your commands, the ids of leases '
             'and claims, and what people\nwrote are left out. Please read the files before you pass them '
             'on.\n\n')
    readme = BundleFile('README.txt', 'what is in here and what was replaced', '')
    listing = Bundle((readme, *files)).contents()
    return Bundle((replace(readme, content=about + listing), *files))


def write_support_bundle(bundle: Bundle, path: str, at: float, *, say: Callable[[str], None],
                         confirm: Callable[[str], bool], write: Callable[[str, bytes], None]) -> bool:
    """Shows the list, asks, and only then hands the archive to ``write``. False if the answer was no."""
    say(f'The support bundle holds these files, with names and addresses replaced:\n{bundle.contents()}')
    if not confirm(f'Write it to {path}?'):
        return False
    write(path, bundle.archive(at))
    say(f'Written to {path}. Nothing was sent anywhere. Read it before you attach it to a report.')
    return True


class _StandIns:
    """Replaces everything that could belong to the owner. It works from a list of what may stay, not
    of what must go: a word passes if hostnap's own program text contains it, and is no name that
    is known to be the owner's."""

    def __init__(self) -> None:
        self._own_words = _vocabulary()
        self._known: dict[str, str] = {}
        self._given: dict[str, str] = {}
        self._counts: Counter[str] = Counter()
        self._pattern: re.Pattern[str] | None = None

    def know(self, value: str, kind: str) -> None:
        """This text names something of the owner's, also where hostnap uses the same word."""
        text = re.sub(r' \(\d+\)$', '', value.strip().lower())      # "media (4001)"
        place = re.sub(r':\d+$', '', text).strip('[]')
        if text and not text.isdigit() and text not in _EVERYBODYS and not _is_address(place) \
                and text not in self._known:
            self._known[text] = kind
            self._pattern = None

    def learn(self, data: Any) -> None:
        """Finds the names in an answer of the API."""
        if isinstance(data, Mapping):
            for key, value in data.items():
                if key in _NAMING and isinstance(value, str):
                    self.know(value, _NAMING[key])
                if key in _PEOPLES_LISTS and isinstance(value, list | tuple):
                    for one in value:       # the same words come back in the reasons to stay awake
                        self.know(str(one.get('reason', '')) if isinstance(one, Mapping) else '', 'words')
                self.learn(value)
        elif isinstance(data, list | tuple):
            for item in data:
                self.learn(item)

    def clean(self, data: Any, key: str = '') -> Any:
        if key in _IDS and isinstance(data, str):
            return _LEFT_OUT if data else ''
        if isinstance(data, Mapping):
            return {self._word(str(name)) if not self._is_own(str(name)) else str(name):
                    _LEFT_OUT if key in _PEOPLES_LISTS and name == 'reason' else self.clean(value, str(name))
                    for name, value in data.items()}
        if isinstance(data, list | tuple):
            return [self.clean(item, key) for item in data]
        if data is None or isinstance(data, bool | int | float):
            return data
        return self.text(str(data))

    def text(self, text: str) -> str:
        if self._pattern is None:
            names = sorted(map(re.escape, self._known), key=len, reverse=True)
            known = rf'(?<![^\W_])(?:{"|".join(names)})(?![^\W_])' if names else r'(?!)'
            self._pattern = re.compile(
                f'(?P<known>{known})|(?P<code>{_CODE})|(?P<mac>{_CARD})|(?P<address>{_ADDRESS_V6}|{_ADDRESS})'
                rf'|(?P<user>{_PERSON})|(?P<word>[^\W\d_]+(?={_ADDRESS})|{_WORD})|(?P<number>{_NUMBER})',
                re.IGNORECASE)
        return self._pattern.sub(self._replaced, text)

    def _replaced(self, found: re.Match[str]) -> str:
        text, kind = found[0], str(found.lastgroup)
        if kind == 'known':
            return self._stand_in(text, self._known[text.lower()])
        if kind == 'address':
            return self._address(text)
        if kind in {'mac', 'code'}:
            return self._stand_in(re.sub(r'[^0-9A-Fa-f]', '', text), kind)
        if kind == 'user':
            return text if text.lower() in _EVERYBODYS else self._stand_in(text, kind)
        if kind == 'number':
            return text if re.fullmatch(r'\d{1,9}(?:s|m|h|d|W)?', text) else self._stand_in(text, 'word')
        return self._word(text)

    def _address(self, text: str) -> str:
        """The same stand-in for each way to write one address. A colon beside it belongs to the text."""
        for before, after in ((0, 0), (0, 1), (1, 0), (1, 1)):
            inner = text[before:len(text) - after]
            address = _any_address(inner)
            if address:
                known = inner if address in _NOBODYS else self._stand_in(address, 'address')
                return f'{":" * before}{known}{":" * after}'
        return text if re.fullmatch(_CLOCK, text) or not re.search(r'\w', text) \
            else self._stand_in(text, 'word')

    def _word(self, text: str) -> str:
        return text if self._is_own(text) else self._stand_in(text, 'word')

    def _is_own(self, text: str) -> bool:
        parts = filter(None, re.split(r'[\W_]+', text.lower()))
        return all(part in self._own_words or part.isdigit() for part in parts)

    def _stand_in(self, text: str, kind: str) -> str:
        key = text.lower()
        if key not in self._given:
            self._counts[kind] += 1
            self._given[key] = f'{kind}-{self._counts[kind]}'
        return self._given[key]


def _any_address(text: str) -> str:
    """The usual form of an address that may be written with "-" or "_", or as IPv4 inside of IPv6."""
    numbers = re.split(r'[._-]', text)
    if all(number.isdigit() and int(number) < 256 for number in numbers) and len(numbers) == 4:
        return '.'.join(str(int(number)) for number in numbers)
    if not _is_address(text):
        return ''
    address = ip_address(text)
    return str(getattr(address, 'ipv4_mapped', None) or address)


@cache
def _vocabulary() -> frozenset[str]:
    """The words of hostnap's own program text, without the simulator, whose words are examples."""
    words: set[str] = set()
    for package in ('hostnap', 'hostnap.power', 'hostnap.fronts'):
        for file in resources.files(package).iterdir():
            if file.name.endswith('.py'):
                words.update(word.lower() for word in re.findall(r'[^\W\d_]+\d*', file.read_text('utf-8')))
    return frozenset(words)
