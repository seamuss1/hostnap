"""Builds a whole hostnap from a configuration and a set of ports.

There is one way to put the parts together, and the daemon, ``hostnap simulate`` and the tests all
use it. They differ only in the ``Ports`` they pass: real ones, or those of a simulated world.
Building switches nothing, asks nobody and starts no thread; it reads the secret files and opens
the database.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from ipaddress import IPv6Address
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .alerts import Alerts
from .answer import Answerer
from .backup import BackupWindow
from .claims import Claims
from .cluster import ClusterWatch
from .config import (
    CommandPower,
    Config,
    HostConfig,
    HttpFront,
    IpmiPower,
    MeterConfig,
    NotifyConfig,
    ProxmoxConfig,
    RedfishPower,
    VzdumpJob,
    WolPower,
    read_secret,
)
from .engine import Engine, drilled
from .fronts import LOGIN_HEADERS, Fronts, HeaderRules
from .holds import WakeLimits
from .hooks import HookRunner
from .idle_stop import IdleStops
from .model import BadConfig, HostnapError, Refused, Unavailable
from .ports import AnswerNet, Clock, Network, Notifier, Runner, Transport
from .power import PowerPanel, ShellyMeter, build_driver
from .power.common import Driver
from .probes import Probes
from .pve import LOOK_S, WRITE_S, Endpoint, PveClient
from .remote import RemoteHost, SshTarget
from .store import LOCK_WAIT_S, Store
from .system import HttpsTransport, LinuxAnswerNet, ProcessRunner, SystemClock, SystemNetwork

if TYPE_CHECKING:
    from .sim.controller import SimPorts, Simulation

log = logging.getLogger('hostnap')

DATABASE = 'hostnap.sqlite3'

# What a server is to hostnap. A simulated world answers by role and not by address.
PROXMOX, BMC, METER, WEBHOOK = 'proxmox', 'bmc', 'meter', 'webhook'


@dataclass(frozen=True)
class Server:
    """An address to connect to, and how its certificate is judged."""
    role: str
    url: str
    pins: tuple[str, ...] = ()
    ca_file: str = ''
    plain_http: bool = False    # the device knows nothing better; no password is sent in clear


@dataclass(frozen=True)
class Ports:
    """Everything that differs between the real world and a simulated one."""
    clock: Clock
    runner: Runner
    network: Network
    connect: Callable[[Server], Transport]
    secret: Callable[[Path], str] = read_secret     # the one line in a secret file
    notifier: Notifier | None = None                # None: as [notify] in the configuration says
    # Builds the claim interface from the configuration; None: the answerer never runs. The
    # simulator replaces it and nothing else.
    answer: Callable[[Config], AnswerNet] | None = None


@dataclass(frozen=True)
class App:
    """One hostnap, ready to run. The engine's thread owns ``engine.tick``; what else may be called
    from which thread is written at each part."""
    config: Config
    clock: Clock
    store: Store
    pve: PveClient
    panel: PowerPanel
    probes: Probes
    claims: Claims
    backup: BackupWindow
    fronts: Fronts
    cluster_watch: ClusterWatch
    idle_stops: IdleStops
    answer: Answerer
    alerts: Alerts
    engine: Engine
    ports: Ports                # for the few questions that nobody but a person asks
    limits: WakeLimits          # for every call of ``holds.demand``
    tick_limit_s: float         # a tick that takes longer than this hangs

    def close(self) -> None:
        """Only when no thread uses it any more. The fronts hold sockets even before they start,
        and the answerer holds addresses: both go before the store closes."""
        self.answer.stop()
        self.fronts.stop()
        self.store.close()


def real_ports() -> Ports:
    runner = ProcessRunner()
    return Ports(SystemClock(runner), runner, SystemNetwork(runner), connect,
                 answer=lambda config: LinuxAnswerNet(config.answer, runner))


def connect(server: Server) -> Transport:
    return HttpsTransport(server.url, pins=server.pins, ca_file=server.ca_file, plain_http=server.plain_http)


def simulated_ports(simulation: Simulation, config: Config, ports: SimPorts | None = None) -> Ports:
    """The ports of a simulated world. Its machines are asked instead of the addresses in the
    configuration, and its passwords are used instead of the files. ``ports``: a guarded set, for
    tests that cut hostnap off in the middle."""
    use = ports or simulation.ports()
    world, token = simulation.world, simulation.pve.tokens[0]
    servers = {PROXMOX: use.pve, BMC: use.redfish, METER: use.plug}
    power = config.host.power
    secrets = {config.host.proxmox.token_file: f'{token.user}!{token.tokenid}={token.secret}'}
    if isinstance(power, IpmiPower | RedfishPower) and world.bmc is not None:
        secrets[power.password_file] = world.bmc.password
    if power.meter is not None and power.meter.password_file is not None and world.plug is not None:
        secrets[power.meter.password_file] = world.plug.password
    answer_net = use.answer
    return Ports(use.clock, use.runner, use.network, lambda server: servers[server.role],
                 lambda path: secrets[path], use.notifier,
                 answer=None if answer_net is None else lambda config: answer_net)


def assemble(config: Config, ports: Ports, *, state_dir: Path | None = None) -> App:
    """Raises BadConfig if a secret file or a setting turns out to be unusable, and StoreError if a
    newer hostnap has written the database. ``state_dir`` replaces the one in the configuration."""
    # The token and the passwords come first: a mistake there must not leave an open database.
    host = config.host
    pve = proxmox_client(host.proxmox, ports)
    driver, meter = power_driver(host, ports), power_meter(host.power.meter, ports)
    ssh = _boot_id_reader(host, ports.runner)
    notifier = ports.notifier or notifier_for(config.notify, ports)
    store = Store((state_dir or config.controller.state_dir) / DATABASE, ports.clock)
    try:
        return _join(config, ports, store, pve, driver, meter, ssh, notifier)
    except BaseException:
        store.close()
        raise


def _join(config: Config, ports: Ports, store: Store, pve: PveClient, driver: Driver,
          meter: ShellyMeter | None, ssh: RemoteHost | None, notifier: Notifier) -> App:
    host, clock = config.host, ports.clock
    limits = WakeLimits(host.wake.linger_s, host.wake.cooldown_s, host.wake.automatic_per_day,
                        host.wake.quiet_s)
    panel = PowerPanel(driver=driver, meter=meter, network=ports.network, clock=clock, proofs=store,
                       address=host.address, ports=(host.api_port,), off_confirm_s=host.power.off_confirm_s,
                       presumed_off=host.power.presumed_off,
                       presumed_off_after_s=host.power.presumed_off_after_s)
    probes = Probes(host, runner=ports.runner, panel=panel, token_id=pve.token_id,
                    drilled=lambda: drilled(store, panel))
    # The fronts and the engine need each other, and claims ask the fronts. All of these calls come
    # only after everything has been built. One HookRunner for the engine and its parts: one hook
    # program runs in one tick, in the whole of hostnap, whoever sends the start or the stop.
    hooks = HookRunner(host, ports.runner, store)
    # The answerer is built before the claims and the fronts: they consult its start gate, and it
    # opens their listeners on a claimed address. It asks the fronts through calls that are only
    # made once everything has been built, as ``visited`` above does.
    answer_net = ports.answer(config) if ports.answer is not None else None
    answer = Answerer(config.answer, store, clock, answer_net,
                      listeners=_ClaimListeners(lambda address: fronts.bind_address(address),
                                                lambda address: fronts.unbind_address(address)),
                      max_age_s=config.controller.check_every_s + tick_limit_s(config))
    claims = Claims(store, pve, host, config.backup, visited=lambda vmid: fronts.is_visited(vmid),
                    hooks=hooks, answer=answer)
    idle_stops = IdleStops(store, pve, host, config.backup, visited=lambda vmid: fronts.is_visited(vmid),
                           used_since=lambda vmid, moment: fronts.used_since(vmid, moment), hooks=hooks)
    backup = BackupWindow(config.backup, store, clock, pve, ports.runner, limits,
                          autostart_grace_s=host.wake.autostart_grace_s)
    fronts = Fronts(config.fronts, host, store, clock, pve, lambda: engine.nudge(),
                    rules=_header_rules(config), hooks=hooks, answer=answer)
    cluster_watch = ClusterWatch(host.cluster, store, clock, pve, limits)
    # Fronts come after the claims: a claim that takes a card in this tick is seen by a front that
    # would start another guest on it. Idle stops come after the fronts: a guest that a front
    # started in this tick is not looked at again in this one. The answerer comes after them all:
    # its verdicts only describe what the other parts have decided.
    engine = Engine(config, store, clock, pve, panel,
                    [probes, claims, backup, fronts, cluster_watch, idle_stops, answer],
                    ssh=ssh, hooks=hooks)
    return App(config, clock, store, pve, panel, probes, claims, backup, fronts, cluster_watch,
               idle_stops, answer, Alerts(store, notifier, host.name), engine, ports, limits,
               tick_limit_s(config))


class _ClaimListeners:
    """The answer manager's view of the fronts: the listeners that answer on a claimed address.
    ``bind`` raises when a listener cannot open, and the manager then releases and backs off."""

    def __init__(self, bind: Callable[[str], None], unbind: Callable[[str], None]) -> None:
        self._bind, self._unbind = bind, unbind

    def bind(self, address: str) -> None:
        self._bind(address)

    def unbind(self, address: str) -> None:
        self._unbind(address)


# --- the host -----------------------------------------------------------------------------------
# Setup and the checks build these one by one, to try them before there is a hostnap.

def proxmox_client(proxmox: ProxmoxConfig, ports: Ports) -> PveClient:
    endpoints = [Endpoint(urlsplit(url).netloc, ports.connect(
        Server(PROXMOX, url, proxmox.fingerprints, _text(proxmox.ca_file)))) for url in proxmox.endpoints]
    return PveClient(proxmox.node, endpoints, ports.secret(proxmox.token_file), ports.clock,
                     timeout_s=proxmox.timeout_s)


def power_driver(host: HostConfig, ports: Ports) -> Driver:
    power = host.power
    settings: dict[str, Any] = {}
    if isinstance(power, IpmiPower):
        settings = {'address': power.address, 'user': power.user, 'program': str(power.program),
                    'password': ports.secret(power.password_file), 'cipher_suite': power.cipher_suite,
                    'privilege': power.privilege, 'timeout_s': power.timeout_s}
    elif isinstance(power, RedfishPower):
        server = Server(BMC, power.url, power.fingerprints, _text(power.ca_file))
        settings = {'transport': ports.connect(server), 'address': power.url, 'user': power.user,
                    'password': ports.secret(power.password_file), 'system': power.system,
                    'timeout_s': power.timeout_s}
    elif isinstance(power, WolPower):
        settings = {'mac': power.mac, 'broadcast': power.broadcast, 'ports': power.ports,
                    'interface': power.interface}
    elif isinstance(power, CommandPower):
        settings = {'turn_on': power.turn_on, 'read': power.read or (), 'timeout_s': power.timeout_s}
    return build_driver(power.driver, clock=ports.clock, runner=ports.runner, network=ports.network,
                        **settings)


def power_meter(meter: MeterConfig | None, ports: Ports) -> ShellyMeter | None:
    if meter is None:
        return None
    password = ports.secret(meter.password_file) if meter.password_file else ''
    return ShellyMeter(transport=ports.connect(Server(METER, meter.url, plain_http=True)), clock=ports.clock,
                       mac=meter.mac, password=password, channel=meter.channel,
                       off_below_watts=meter.off_below_watts, on_above_watts=meter.on_above_watts,
                       timeout_s=meter.timeout_s)


def _boot_id_reader(host: HostConfig, runner: Runner) -> RemoteHost | None:
    ssh = host.ssh
    if ssh is None:
        return None
    return RemoteHost(runner, SshTarget(host.name, ssh.address, ssh.user, str(ssh.key_file),
                                        str(ssh.known_hosts_file), ssh.port, ssh.timeout_s))


def _text(path: Path | None) -> str:
    return '' if path is None else str(path)


def _header_rules(config: Config) -> dict[str, HeaderRules]:
    return {front.name: HeaderRules((*LOGIN_HEADERS, *front.strip_headers), front.trusted_proxies)
            for front in config.fronts if isinstance(front, HttpFront)}


# --- how long a tick may take -------------------------------------------------------------------

QUESTIONS = 3       # asked before or after one effect, and at most for one look at a run


def tick_limit_s(config: Config) -> float:
    """After this time a tick is not slow but stuck. It is the sum of all that one tick can have to
    wait for if everything answers at the last moment: a tick that is only slow must never be taken
    for one that hangs, because the restart would begin the same slow tick again."""
    host, power = config.host, config.host.power
    endpoints = len(host.proxmox.endpoints)
    question = host.proxmox.timeout_s * endpoints
    logins = {target.name: target.timeout_s for target in config.backup.targets}
    waits = [
        LOOK_S,                                                 # the look at Proxmox
        max((check.timeout_s for check in host.checks), default=0.0),   # they run side by side
        max((hook.timeout_s for hook in host.hooks), default=0.0),      # one hook runs in one tick
        # One effect of the engine and one of each part that acts: claims, backup, fronts and
        # idle stops.
        5 * (WRITE_S * endpoints + QUESTIONS * question),
        getattr(power, 'timeout_s', 0.0),                       # switching on, or off through the BMC
        2 * host.ssh.timeout_s if host.ssh else 0.0,            # boot id and system state
        LOCK_WAIT_S,                                            # another thread uses the database
    ]
    for job in [job for window in config.backup.windows for job in window.jobs]:
        # A look at its run, on its machine or in Proxmox.
        waits.append(QUESTIONS * (question if isinstance(job, VzdumpJob) else logins[job.target]))
    return sum(waits)


# --- telling a person ---------------------------------------------------------------------------

def notifier_for(notify: NotifyConfig, ports: Ports) -> Notifier:
    """The owner's command, the webhook, or both. Reads the address of the webhook."""
    ways: list[tuple[str, Notifier]] = []
    if notify.command is not None:
        ways.append(('The notification command',
                     CommandNotifier(ports.runner, notify.command, notify.timeout_s)))
    if notify.webhook_url_file is not None:
        url = ports.secret(notify.webhook_url_file)
        ways.append(('The webhook', _webhook(url, notify, ports)))
    return OwnersNotifier(ways)


_NAME = re.compile(r'[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})*\.?')


def _webhook(url: str, notify: NotifyConfig, ports: Ports) -> WebhookNotifier:
    try:
        origin, path = _webhook_address(url)
    except ValueError:
        # The address itself is a secret, so the message only names the file.
        raise BadConfig(f'{notify.webhook_url_file} does not hold a usable webhook address.',
                        'It must be one line that begins with https://, as the service shows it, '
                        'with a space written as %20 and special letters in their encoded form.') from None
    return WebhookNotifier(ports.connect(Server(WEBHOOK, origin)), path, notify.timeout_s)


def _webhook_address(url: str) -> tuple[str, str]:
    """The server and the path. Raises ValueError for what would fail at every alert: that must be
    found when the configuration is checked, not when there is trouble."""
    parts = urlsplit(url)
    host = parts.hostname or ''
    if ':' in host:
        IPv6Address(host)       # early versions of Python 3.11 leave this check to us
    elif not _NAME.fullmatch(host):
        raise ValueError('no usable server name')
    if parts.scheme != 'https' or '@' in parts.netloc or parts.port == 0 or not re.fullmatch('[!-~]+', url):
        raise ValueError('not an https address, or with a login, or not encoded')
    return f'https://{parts.netloc}', (parts.path or '/') + (f'?{parts.query}' if parts.query else '')


class CommandNotifier:
    """Gives the alert to a program as one JSON object on its input."""

    def __init__(self, runner: Runner, command: Sequence[str], timeout_s: float) -> None:
        self._runner = runner
        self._command = tuple(command)
        self._timeout_s = timeout_s

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        done = self._runner.run(self._command, stdin=json.dumps({**event, 'subject': subject, 'text': text}),
                                timeout_s=self._timeout_s)
        if done.code != 0:      # its output is not quoted: nobody knows what is in it
            how = f'ended with code {done.code}' if done.code is not None else (
                f'was stopped after {self._timeout_s:g} s')
            raise Unavailable(f'The notification command {self._command[0]} {how}.',
                              'Run it by hand with a JSON object on its input.')


class WebhookNotifier:
    """Posts the alert as one JSON object. ``path`` may be the secret part of the address."""

    def __init__(self, transport: Transport, path: str, timeout_s: float) -> None:
        self._transport = transport
        self._path = path
        self._timeout_s = timeout_s

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        answer = self._transport.request('POST', self._path, {**event, 'subject': subject, 'text': text},
                                         headers={'Content-Type': 'application/json'},
                                         timeout_s=self._timeout_s)
        if not 200 <= answer.status < 300:
            raise Unavailable(f'The webhook answered with status {answer.status}.',
                              'Check its address and whether it accepts JSON.')


class OwnersNotifier:
    """All ways the owner has set up. One that works is enough for an alert: repeating it because
    the other way is broken would send it again and again. A test is there to find the broken one."""

    def __init__(self, ways: Sequence[tuple[str, Notifier]]) -> None:
        self._ways = tuple(ways)

    def send(self, subject: str, text: str, event: Mapping[str, Any]) -> None:
        is_test = event.get('kind') == 'test'
        if not self._ways:
            if is_test:
                raise Refused('No way to send alerts is set up, so they only go to the log.',
                              'Set "command" or "webhook_url_file" in the table [notify].')
            return      # the daemon writes every event to the log
        failures: list[HostnapError] = []
        for name, way in self._ways:
            try:
                way.send(subject, text, event)
            except HostnapError as error:
                log.warning('%s failed: %s', name, error)
                failures.append(error)
        if failures and (is_test or len(failures) == len(self._ways)):
            raise failures[0]
