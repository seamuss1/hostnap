"""The simulated machines behind real sockets, for hostnap as it is installed.

Every machine gets its own loopback address (127.0.2.20 for 192.0.2.20), which Linux needs no
setup for, and its real port. A server listens only while its machine would: a sleeping host
refuses connections. The world runs on real time; ``speed`` makes the machines boot and stop
faster without bending the clock. With ``manual`` time moves only through the control address.

The control address has no login and can do everything, so it belongs on loopback:

    GET  /state      the truth                  POST /run      one command line (the fake tools)
    GET  /requests   what the servers were asked
    GET  /endpoints  addresses and logins       POST /do       {"verb": ..., arguments}
    POST /advance    {"seconds": n}, manual     POST /set      {"object": "guest:4001", "values": {}}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import signal
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, fields, is_dataclass
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_network
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..model import Unavailable
from ..ports import Answer
from .controller import Simulation, simulate
from .faults import Reply, exchange
from .labs import small_lab, standalone_lab
from .pve import PveApi
from .tools import install_tools
from .truth import Actor
from .wol import receive_magic
from .world import PERSON, World

CERTIFICATE = Path(__file__).with_name('simulator.pem')
TICK_S = 0.05
LONGEST_ADVANCE_S = 31 * 86400.0    # in one request; everything else has to wait for it
SLOWEST, FASTEST = 0.01, 10_000.0
HIGHEST_PORT, HIGHEST_SHIFT = 65535, 65535 - 1023
PRESENCE_PING = bytes.fromhex('0600ff06000011be80')
_Handle = Callable[[str, str, Mapping[str, Any] | None, Mapping[str, str]], Reply]


@dataclass(frozen=True)
class Request:
    """What a server received, for tests that ask what was done and whether a credential was sent."""
    service: str
    method: str
    path: str
    headers: tuple[str, ...]        # names only


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], lab: SimulatedLab, service: str, handle: _Handle,
                 tls: Callable[[], ssl.SSLContext] | None, is_up: Callable[[], bool] = lambda: True) -> None:
        self.lab, self.service, self.handle, self.tls, self.is_up = lab, service, handle, tls, is_up
        self._serving = False
        super().__init__(address, _HttpHandler)

    def serve(self) -> None:
        """Answer requests in a thread of its own, until ``end``."""
        self._serving = True
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def end(self) -> None:
        """Give the address back. ``shutdown`` alone would wait for ever for a server that never ran."""
        if self._serving:
            self.shutdown()
        self.server_close()

    def server_bind(self) -> None:
        """Without the base class's reverse lookup of the address, which can take seconds."""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), int(self.server_address[1])

    def get_request(self) -> tuple[Any, Any]:
        connection, address = super().get_request()
        if self.tls is not None:    # the handshake happens in the thread of the connection
            connection = self.tls().wrap_socket(connection, server_side=True, do_handshake_on_connect=False)
        return connection, address

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Clients leave in the middle all the time; that is part of the tests."""


class _HttpHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 5.0                   # like pveproxy with idle connections
    server: _HttpServer

    def _answer_request(self) -> None:
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length) if length else b''
        address = urlsplit(self.path)
        try:
            params = self._params(raw, address.query)
        except ValueError:
            self._send(Answer(400, 'Bad Request', None, {}))
            return
        lab, service = self.server.lab, self.server.service
        lab.requests.append(Request(service, self.command, address.path, tuple(self.headers.keys())))
        path = address.path if service != 'plug' else self.path
        try:
            answer = lab.exchange(self.server, self.command, path, params, dict(self.headers.items()))
        except Unavailable:         # a fault, or the machine died: the connection ends without an answer
            self.close_connection = True
            return
        self._send(answer)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _answer_request

    def _params(self, raw: bytes, query: str) -> dict[str, Any] | None:
        if not raw:
            return _single_values(query)
        if self.headers.get_content_type() == 'application/json':
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError('a JSON object is needed')
            return parsed
        return _single_values(raw.decode())

    def _send(self, answer: Answer) -> None:
        body = b'' if answer.body is None else json.dumps(answer.body).encode()
        self.send_response(answer.status, answer.reason)
        for name, value in answer.headers.items():
            if name != 'Connection':
                self.send_header(name, value)
        next_hop_failed = answer.status in range(595, 600)
        if not next_hop_failed:
            self.send_header('Content-Length', str(len(body)))
        if answer.status >= 400 or answer.headers.get('Connection') == 'close':
            self.send_header('Connection', 'close')
            self.close_connection = True
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Quiet: the ledger of the world is the log."""


def _single_values(text: str) -> dict[str, Any]:
    """Form or query fields. A name that appears more than once is a list."""
    return {name: values[0] if len(values) == 1 else values
            for name, values in parse_qs(text, keep_blank_values=True).items()}


class _TcpServer:
    """A service inside a guest: answers an HTTP request with a small page, echoes all else."""

    def __init__(self, address: tuple[str, int], name: str) -> None:
        self._socket = socket.create_server(address, backlog=16)
        self._name = name

    def serve(self) -> None:
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with connection, suppress(OSError):
            while data := connection.recv(65536):
                if b' HTTP/1.' in data.partition(b'\r\n')[0]:
                    page = f'{self._name} answers\n'.encode()
                    head = f'HTTP/1.1 200 OK\r\nContent-Length: {len(page)}\r\nConnection: close\r\n\r\n'
                    connection.sendall(head.encode() + page)
                    return
                connection.sendall(data)

    def end(self) -> None:
        with suppress(OSError):     # wakes the thread that waits in accept()
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()


@dataclass
class _Listener:
    """A TCP address that exists only while the machine behind it would accept connections."""
    name: str
    address: str
    port: int
    is_up: Callable[[], bool]
    open: Callable[[tuple[str, int]], _HttpServer | _TcpServer]
    server: _HttpServer | _TcpServer | None = None

    def update(self) -> None:
        if self.is_up() and self.server is None:
            self.server = self.open((self.address, self.port))
            self.server.serve()
        elif not self.is_up():
            self.close()

    def close(self) -> None:
        if self.server is not None:
            self.server.end()
            self.server = None


class SimulatedLab:
    """All servers of one simulation. ``port_shift`` is added to ports below 1024, for users who
    may not open them.

    Loopback addresses always answer a ping. On a network card the machines can be more real:
    ``place`` is called with an address and True when its machine appears in the network, and with
    False when it is gone. ``certificates`` has the file of each server that does not show the usual
    certificate: 'pve' (the member that is asked), 'host' and 'redfish'."""

    def __init__(self, world: World, *, prefix: str = '127.0.2', port_shift: int = 0,
                 control: tuple[str, int] = ('127.0.0.1', 0), manual: bool = False,
                 simulation: Simulation | None = None, place: Callable[[str, bool], None] | None = None,
                 certificates: Mapping[str, Path] | None = None) -> None:
        self.world = world
        self.requests: list[Request] = []
        self._shift = port_shift
        self._manual = manual
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._addresses = _move_to(world, prefix)
        self._place = place or (lambda address, here: None)
        self._present: set[str] = set()
        self.simulation = simulation or simulate(world)
        self._tls: dict[str, ssl.SSLContext] = {}
        for name in ('pve', 'host', 'redfish'):
            self._show_certificate(name, (certificates or {}).get(name, CERTIFICATE))
        self._listeners = self._tcp_listeners()
        self._control = _HttpServer(control, self, 'control', self._control_request, None)
        self._udp: list[socket.socket] = []
        self._epoch = (0.0, 0.0)

    @property
    def control_address(self) -> str:
        address, port = self._control.server_address[:2]
        return f'{address!s}:{port}'

    def start(self) -> None:
        if not self._manual:
            if abs(self.world.now - time.time()) > 60:
                raise ValueError('a world on real time has to start now: pass start=time.time()')
            self.world.sleeper = self._sleep
        self._epoch = (self.world.now, time.monotonic())
        with self._lock:
            self._update()
        self._open_udp()
        self._control.serve()
        threading.Thread(target=self._tick, daemon=True).start()

    def stop(self) -> None:
        """Also after a ``start`` that failed on the way."""
        self._stopping.set()
        self._control.end()
        for udp in self._udp:
            udp.close()
        with self._lock:
            for listener in self._listeners:
                listener.close()

    # --- time

    def _tick(self) -> None:
        while not self._stopping.wait(TICK_S):
            with self._lock:
                if not self._stopping.is_set():
                    self._update()

    def _update(self) -> None:
        self._catch_up()
        self._follow_the_machines()

    def _follow_the_machines(self) -> None:
        """An address is there before its servers, and goes after them."""
        here = {address for address in self._addresses if self.world.answers_ping(address)}
        for address in here - self._present:
            self._place(address, True)
        for listener in self._listeners:
            listener.update()
        for address in self._present - here:
            self._place(address, False)
        self._present = here

    def _catch_up(self) -> None:
        if not self._manual:
            began, monotonic = self._epoch
            self.world.advance_to(began + time.monotonic() - monotonic)

    def _sleep(self, seconds: float) -> None:
        """How the world waits on real time: others go on meanwhile."""
        self._lock.release()
        try:
            time.sleep(seconds)
        finally:
            self._lock.acquire()
        self._catch_up()

    def exchange(self, server: _HttpServer, method: str, path: str, params: Mapping[str, Any] | None,
                 headers: Mapping[str, str]) -> Answer:
        """One request, one at a time, with the faults a test has asked for. A connection may be
        older than the sleep of the machine it was made to; it is not answered any more."""
        service = 'pve' if server.service == 'host' else server.service     # as the faults know it
        shown = path.removeprefix('/api2/json') if service == 'pve' else path
        with self._lock:
            self._catch_up()
            if service == 'control':
                return server.handle(method, path, params, headers).answer
            return exchange(self.world, self.world.faults, f'{service} {method} {shown}', math.inf,
                            server.is_up(), lambda: server.handle(method, path, params, headers))

    # --- servers

    def _port(self, port: int) -> int:
        return port + self._shift if port < 1024 else port

    def _show_certificate(self, server: str, file: str | Path) -> None:
        """From the next connection on. A new context, because an old one goes on offering what it has."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(file)
        self._tls[server] = context

    def _tcp_listeners(self) -> list[_Listener]:
        world, simulation = self.world, self.simulation

        def web(name: str, address: str, port: int, is_up: Callable[[], bool], handle: _Handle,
                *, tls: bool = True) -> _Listener:
            context = (lambda: self._tls[name]) if tls else None
            return _Listener(name, address, port, is_up,
                             lambda place: _HttpServer(place, self, name, handle, context, is_up))

        asked = simulation.pve
        address = next((peer.address for peer in world.peers if peer.name == asked.member),
                       world.host.address)
        found = [web('pve', address, 8006, lambda: asked.is_up, asked.handle)]
        if asked.member != world.host.name:     # every member has the whole API
            own = PveApi(world, world.host.name, tokens=asked.tokens, release=asked.release)
            own.backup_jobs, own.replication_jobs = asked.backup_jobs, asked.replication_jobs
            found.append(web('host', world.host.address, 8006, lambda: own.is_up, own.handle))
        if world.bmc is not None:
            found.append(web('redfish', world.bmc.address, self._port(443), lambda: world.bmc_answers,
                             simulation.redfish.handle))
        if (plug := world.plug) is not None:
            found.append(web('plug', plug.address, self._port(80), lambda: world.mains and plug.reachable,
                             simulation.plug.handle, tls=False))
        for guest in world.guests.values():
            for port in guest.ports:
                found.append(_Listener(
                    f'guest {guest.vmid}', guest.address, self._port(port),
                    lambda guest=guest, port=port: world.accepts_tcp(  # type: ignore[misc]
                        guest.address, port),
                    lambda place, name=guest.name: _TcpServer(place, name)))  # type: ignore[misc]
        return found

    def _open_udp(self) -> None:
        self._listen_udp(('0.0.0.0', self._port(9)), self._magic_packet)
        if self.world.bmc is not None:
            self._listen_udp((self.world.bmc.address, self._port(623)), self._presence_ping)

    def _listen_udp(self, address: tuple[str, int], receive: Callable[[bytes], bytes | None]) -> None:
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp.bind(address)
        self._udp.append(udp)

        def serve() -> None:
            while True:
                try:
                    data, sender = udp.recvfrom(2048)
                    answer = receive(data)
                    if answer is not None:
                        udp.sendto(answer, sender)
                except OSError:
                    return
        threading.Thread(target=serve, daemon=True).start()

    def _magic_packet(self, data: bytes) -> None:
        with self._lock:
            self._catch_up()
            receive_magic(self.world, data)

    def _presence_ping(self, data: bytes) -> bytes | None:
        """RMCP: is there a management controller? Answered without a login."""
        with self._lock:
            if data[:9] != PRESENCE_PING or not self.world.bmc_answers:
                return None
        return (bytes.fromhex('0600ff06000011be40') + data[9:10] + bytes.fromhex('0010000011be00000000')
                + bytes([0x81]) + bytes(7))

    # --- the control address

    def _control_request(self, method: str, path: str, params: Mapping[str, Any] | None,
                         headers: Mapping[str, str]) -> Reply:
        body = dict(params or {})
        try:
            _refuse_endless(body)
            result = self._control_action(f'{method} {path}', body)
        except (KeyError, TypeError, ValueError, AttributeError) as problem:
            return Reply(Answer(400, 'Bad Request', {'error': f'{type(problem).__name__}: {problem}'},
                                {'Content-Type': 'application/json'}))
        self._follow_the_machines()
        return Reply(Answer(200, 'OK', _plain(result), {'Content-Type': 'application/json'}))

    def _control_action(self, called: str, body: dict[str, Any]) -> Any:
        match called:
            case 'GET /state':
                return self.state()
            case 'GET /requests':
                return [request for request in self.requests if request.service != 'control']
            case 'GET /endpoints':
                return self.endpoints()
            case 'POST /run':
                return self.simulation.runner.run(body['argv'], stdin=body.get('stdin', ''),
                                                  env=body.get('env'), timeout_s=3600.0)
            case 'POST /advance':
                if not self._manual:
                    raise ValueError('this simulator runs on real time')
                seconds = float(body['seconds'])
                if not 0 <= seconds <= LONGEST_ADVANCE_S:
                    raise ValueError(f'seconds must be a number from 0 to {LONGEST_ADVANCE_S:.0f}')
                self.world.advance(seconds)
                return {'now': self.world.now}
            case 'POST /set':
                _set(self._object(str(body['object'])), body['values'])
                return {}
            case 'POST /do':
                return self._do(str(body.pop('verb')), body)
        raise ValueError(f'{called} is not known here')

    def _object(self, name: str) -> Any:
        kind, _, key = name.partition(':')
        world = self.world
        match kind:
            case 'host' | 'bmc' | 'plug' | 'world':
                return world if kind == 'world' else getattr(world, kind)
            case 'guest':
                return world.guests[int(key)]
            case 'storage':
                return world.storages[key]
            case 'machine':
                return world.machines[key]
            case 'peer':
                return next(peer for peer in world.peers if peer.name == key)
            case 'token':
                return self.simulation.pve.tokens[0]
        raise ValueError(f'there is no {name}')

    def _do(self, verb: str, given: dict[str, Any]) -> Any:
        """Things that happen without hostnap."""
        world = self.world
        verbs: dict[str, Callable[..., Any]] = {
            'cut_mains': world.cut_mains, 'restore_mains': world.restore_mains,
            'person_arrives': world.person_arrives, 'person_leaves': world.person_leaves,
            'set_traffic': world.set_traffic, 'add_fault': world.faults.add,
            'clear_faults': world.faults.clear, 'person_works': world.person_works,
            'show_certificate': self._show_certificate,
            'power_on': lambda: world.power_on(Actor.OUTSIDER, 'button'),
            'shut_down': lambda: world.request_shutdown(Actor.OUTSIDER, 'button'),
            'start_guest': lambda vmid: world.start_guest(world.guests[vmid], PERSON),
            'stop_guest': lambda vmid: world.shutdown_guest(world.guests[vmid], PERSON, 180.0)}
        verbs[verb](**given)
        return {}

    def state(self) -> dict[str, Any]:
        """The truth, for tests that wait for something and then judge it."""
        world = self.world
        return {
            'now': world.now, 'host': world.host.state, 'since': world.host.since,
            'ready': world.host_ready, 'quorate': world.quorate(), 'boots': world.host.boots,
            'mains': world.mains, 'watts': world.watts, 'wake_packets': world.wake_packets,
            'guests': {str(guest.vmid): {'status': guest.status, 'ready': guest.ready, 'lock': guest.lock}
                       for guest in world.guests.values()},
            'runs': [asdict(run) | {'ok': run.ok} for run in world.runs.values()],
            'violations': world.violations, 'unsupported': world.unsupported,
            'volumes': [volume.volid for storage in world.storages.values() for volume in storage.volumes],
            'ledger': world.ledger[-200:]}

    def endpoints(self) -> dict[str, Any]:
        """What has to go into hostnap's configuration. The credentials exist only in here."""
        world, simulation = self.world, self.simulation
        token = simulation.pve.tokens[0]
        return {
            'control': f'http://{self.control_address}', 'member': simulation.pve.member,
            'fingerprint': _fingerprint(),
            'listeners': {listener.name: f'{listener.address}:{listener.port}'
                          for listener in self._listeners},
            'host': {'name': world.host.name, 'address': world.host.address, 'mac': world.host.mac},
            'token': {'id': f'{token.user}!{token.tokenid}', 'secret': token.secret},
            'bmc': None if world.bmc is None else {
                'address': world.bmc.address, 'user': world.bmc.user, 'password': world.bmc.password},
            'plug': None if world.plug is None else {
                'mac': world.plug.mac, 'password': world.plug.password},
            'wol': {'address': '127.255.255.255', 'port': self._port(9)}}


def _move_to(world: World, prefix: str) -> list[str]:
    """Give every machine the address that ends like its documentation address, and list them."""
    owners: list[Any] = [world.host, *world.peers, *world.guests.values(), *world.machines.values()]
    owners += [owner for owner in (world.bmc, world.plug) if owner is not None]
    for owner in owners:
        if owner.address:
            owner.address = f'{prefix}.{owner.address.rpartition(".")[2]}'
    return sorted({owner.address for owner in owners if owner.address})


def _fingerprint() -> str:
    pem = CERTIFICATE.read_text(encoding='ascii')
    start = pem.index('-----BEGIN CERTIFICATE-----')
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem[start:])).hexdigest().upper()
    return ':'.join(digest[at:at + 2] for at in range(0, 64, 2))


def _set(target: Any, values: Mapping[str, Any]) -> None:
    """Change attributes that exist, and refuse others: a typing mistake must not pass."""
    known = {item.name for item in fields(target)} if is_dataclass(target) else set(vars(target))
    for name, value in values.items():
        if name not in known or name.startswith('_'):
            raise ValueError(f'{type(target).__name__} has no {name}')
        present = getattr(target, name)
        setattr(target, name, tuple(value) if isinstance(present, tuple) else value)


def _refuse_endless(value: Any) -> None:
    """NaN and infinity get through Python's JSON. In the world they would stop the time."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f'{value} is not a number that can be used here')
    inner = value.values() if isinstance(value, Mapping) else value if isinstance(value, list) else ()
    for item in inner:
        _refuse_endless(item)


def _plain(value: Any) -> Any:
    """Data as JSON knows it."""
    if is_dataclass(value) and not isinstance(value, type):
        return _plain(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _is_loopback(prefix: str) -> bool:
    try:
        return ip_network(f'{prefix}.0/24').is_loopback
    except ValueError:
        return False


def _choices(argv: list[str] | None) -> tuple[argparse.Namespace, tuple[str, int]]:
    """The command line and the control address in it. Ends the program at a mistake."""
    parser = argparse.ArgumentParser(
        prog='hostnap simulate',
        description='Run a simulated Proxmox VE host, with its cluster, BMC and smart plug, on loopback.')
    parser.add_argument('--standalone', action='store_true', help='a single host instead of a cluster')
    parser.add_argument('--asleep', action='store_true', help='start with the host off')
    parser.add_argument('--speed', type=float, default=10.0, metavar='N',
                        help='machines boot, stop and back up N times faster (default: 10)')
    parser.add_argument('--manual', action='store_true', help='time moves only through POST /advance')
    parser.add_argument('--prefix', default='127.0.2', help='first three parts of the addresses')
    parser.add_argument('--port-shift', type=int, default=0, metavar='N',
                        help='add N to ports below 1024, which only root may open')
    parser.add_argument('--control', default='127.0.0.1:8099', metavar='ADDRESS:PORT')
    parser.add_argument('--tools', type=Path, metavar='FOLDER',
                        help='write stand-ins for ipmitool, ssh and ping into this folder')
    chosen = parser.parse_args(argv)
    if not SLOWEST <= chosen.speed <= FASTEST:
        parser.error(f'--speed must be a number from {SLOWEST:g} to {FASTEST:g}')
    if not 0 <= chosen.port_shift <= HIGHEST_SHIFT:
        parser.error(f'--port-shift must be a number from 0 to {HIGHEST_SHIFT}')
    if not _is_loopback(chosen.prefix):
        parser.error('--prefix must be the first three parts of a loopback address, such as 127.0.2')
    address, _, port = chosen.control.rpartition(':')
    if not address or not port.isdecimal() or int(port) > HIGHEST_PORT:
        parser.error(f'--control must look like 127.0.0.1:8099, with a port up to {HIGHEST_PORT}')
    return chosen, (address, int(port))


def main(argv: list[str] | None = None) -> int:
    chosen, control = _choices(argv)
    build = standalone_lab if chosen.standalone else small_lab
    world = build(start=time.time(), speed=chosen.speed, awake=not chosen.asleep)
    lab = None
    try:
        lab = SimulatedLab(world, prefix=chosen.prefix, port_shift=chosen.port_shift,
                           control=control, manual=chosen.manual)
        lab.start()
    except OSError as problem:
        if lab is not None:
            lab.stop()
        print(f'The simulator cannot open its addresses: {problem}.', file=sys.stderr)
        if isinstance(problem, PermissionError):
            print('Ports below 1024 need root; --port-shift 10000 avoids them.', file=sys.stderr)
        return 1
    if chosen.tools is not None:
        try:
            install_tools(chosen.tools, lab.control_address)
        except OSError as problem:
            lab.stop()
            print(f'The stand-ins cannot be written: {problem}.', file=sys.stderr)
            return 1
    print(json.dumps(lab.endpoints(), indent=2), flush=True)
    finished = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: finished.set())
    finished.wait()
    lab.stop()
    return 0
