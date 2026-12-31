"""The Proxmox VE API of the simulated cluster, as one member serves it.

The answers copy the real ones including what is awkward about them: integers for booleans,
absent fields, numbers in strings, "does not exist" as status 500, 595 for a node that cannot be
reached, lists that silently leave out what a token may not see, and cluster-wide figures that
outlive the node they describe.
"""
from __future__ import annotations

import hmac
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from ..ports import Answer
from .faults import Reply, exchange
from .truth import Actor
from .world import FORGET_S, Broadcast, Caller, Guest, Host, HostState, Peer, Storage, Task, World

PREFIX = '/api2/json'
REFUSAL_S = 3.0             # a wrong token is answered late, on purpose
CONNECT_S = 3.0             # until "No route to host"
STOPPED, RUNNING = 'stopped', 'running'
_JSON = {'Content-Type': 'application/json;charset=UTF-8'}

_TOP_LEVELS = ('/', '/access', '/access/groups', '/nodes', '/pool', '/sdn', '/storage', '/vms')
_ALL_PRIVILEGES: dict[str, dict[str, int]] = {
    '/': {'Sys.Audit': 1, 'VM.Audit': 1, 'Datastore.Audit': 1},
    '/nodes/titan': {'Sys.Audit': 1, 'Sys.PowerMgmt': 1},
    '/vms': {'VM.Audit': 1, 'VM.PowerMgmt': 1, 'VM.Backup': 1, 'VM.GuestAgent.Unrestricted': 1,
             'VM.Monitor': 1},
    '/storage/backup1': {'Datastore.Audit': 1, 'Datastore.AllocateSpace': 1},
}


@dataclass
class Token:
    """An API token and its rights: path -> privilege -> propagate bit. A deeper path replaces
    what it would inherit. The default is the set of roles from the installation guide."""
    user: str = 'hostnap@pve'
    tokenid: str = 'controller'
    secret: str = '5f1c1a52-0000-4000-8000-3d9c0c0a7e11'
    acl: dict[str, dict[str, int]] = field(
        default_factory=lambda: {path: dict(privileges) for path, privileges in _ALL_PRIVILEGES.items()})

    @property
    def header(self) -> str:
        return f'PVEAPIToken={self.user}!{self.tokenid}={self.secret}'

    def privileges(self, path: str) -> dict[str, int]:
        at = path
        while True:
            if at in self.acl:
                return {name: bit for name, bit in self.acl[at].items() if at == path or bit}
            if at == '/':
                return {}
            at = at.rpartition('/')[0] or '/'

    def may(self, path: str, *names: str) -> bool:
        return any(name in self.privileges(path) for name in names)


@dataclass(frozen=True)
class _Call:
    token: Token
    params: dict[str, Any]
    parts: dict[str, str]
    member: str


class _Failure(Exception):
    """An answer that is not 200."""

    def __init__(self, status: int, reason: str, *, errors: dict[str, str] | None = None,
                 delay_s: float = 0.0) -> None:
        super().__init__(reason)
        self.status, self.reason, self.errors, self.delay_s = status, reason, errors, delay_s


# A parameter's type: 'int', 'bool', 'str', 'list' or the allowed words in a tuple.
_Schema = dict[str, 'str | tuple[str, ...]']


@dataclass(frozen=True)
class _Route:
    method: str
    pattern: re.Pattern[str]
    handler: Callable[[PveApi, _Call], Any]
    schema: _Schema
    needs: tuple[str, tuple[str, ...]] | None       # path template and one of these privileges
    forwarded: bool


_ROUTES: list[_Route] = []


def _route(method: str, path: str, /, *, needs: tuple[str, tuple[str, ...]] | None = None,
           forwarded: bool | None = None, **schema: str | tuple[str, ...]) -> Callable[..., Any]:
    pattern = re.sub(r'\{(\w+)\}', r'(?P<\1>[^/]+)', path).replace('(?P<kind>[^/]+)', '(?P<kind>qemu|lxc)')
    goes_to_node = '{node}' in path if forwarded is None else forwarded

    def register(handler: Callable[[PveApi, _Call], Any]) -> Callable[[PveApi, _Call], Any]:
        names = {name.replace('_', '-').strip('-'): kind for name, kind in schema.items()}
        _ROUTES.append(_Route(method, re.compile(pattern), handler, names, needs, goes_to_node))
        return handler
    return register


class PveApi:
    """The HTTPS server of one cluster member. ``release`` is '8.4' or a 9.x."""

    def __init__(self, world: World, member: str, *, tokens: list[Token] | None = None,
                 release: str = '9.1') -> None:
        self.world = world
        self.member = member
        self.tokens = tokens if tokens is not None else [Token()]
        self.release = release
        world.secrets |= {token.secret for token in self.tokens}
        self.backup_jobs: list[dict[str, Any]] = []         # Proxmox's own schedule, as rows of the API
        self.replication_jobs: list[dict[str, Any]] = []
        self._processes: dict[int, tuple[int, float, Mapping[str, Any]]] = {}
        self._next_process = 800

    @property
    def is_up(self) -> bool:
        """Does this member accept connections on port 8006?"""
        if self.member == self.world.host.name:
            return self.world.host.api_up and not self.world.host.unplugged
        return any(peer.name == self.member and peer.up for peer in self.world.peers)

    def handle(self, method: str, path: str, params: Mapping[str, Any] | None,
               headers: Mapping[str, str]) -> Reply:
        """Token first, then privileges, then forwarding: a 403 wins over a 595."""
        try:
            token = self._authenticate(headers)
            data, delay_s = self._dispatch(token, method, path, dict(params or {}))
        except _Failure as failure:
            return Reply(self._error(failure), failure.delay_s)
        body = {'data': data.rows, 'total': data.total} if isinstance(data, _Page) else {'data': data}
        return Reply(Answer(200, 'OK', body, _JSON), delay_s)

    def _authenticate(self, headers: Mapping[str, str]) -> Token:
        given = {name.lower(): value for name, value in headers.items()}.get('authorization', '')
        for token in self.tokens:
            if hmac.compare_digest(given.encode(), token.header.encode()):
                return token
        raise _Failure(401, 'Authentication failed!' if given else 'No ticket', delay_s=REFUSAL_S)

    def _dispatch(self, token: Token, method: str, path: str,
                  params: dict[str, Any]) -> tuple[Any, float]:
        inner = path.removeprefix(PREFIX) if path.startswith(PREFIX + '/') else ''
        for route in _ROUTES:
            match = route.pattern.fullmatch(inner)
            if match is None or route.method != method:
                continue
            parts = {name: unquote(value) for name, value in match.groupdict().items()}
            values = self._checked(route.schema, params)
            call = _Call(token, values, parts, self.member)
            if route.needs is not None:
                self._require(token, route.needs[0].format(**parts), *route.needs[1])
            delay_s = self._forward(parts['node']) if route.forwarded else 0.0
            return route.handler(self, call), delay_s
        self.world.not_supported(f'Proxmox API: {method} {path}')
        raise _Failure(501, f"Method '{method} {inner or path}' not implemented")

    def _checked(self, schema: _Schema, params: dict[str, Any]) -> dict[str, Any]:
        """Parameters as Proxmox parses them. It refuses the words "true" and "false"."""
        errors: dict[str, str] = {}
        values: dict[str, Any] = {}
        for name, value in params.items():
            kind = schema.get(name)
            single = value[0] if isinstance(value, (list, tuple)) and len(value) == 1 else value
            text = str(single)
            if kind is None:
                errors[name] = 'property is not defined in schema and the schema does not allow ' \
                               'additional properties'
            elif kind == 'list':
                values[name] = [str(item) for item in value] if isinstance(value, (list, tuple)) else [text]
            elif kind == 'int' and not re.fullmatch(r'-?\d+', text):
                errors[name] = f"type check ('integer') failed - got '{text}'"
            elif kind == 'bool' and text not in ('0', '1'):
                errors[name] = f"type check ('boolean') failed - got '{text}'"
            elif isinstance(kind, tuple) and text not in kind:
                errors[name] = (f"value '{text}' does not have a value in the enumeration "
                                f"'{', '.join(kind)}'")
            else:
                values[name] = int(text) if kind in ('int', 'bool') else text
        if errors:
            self.world.not_supported(f'Proxmox API: parameters refused: {errors}')
            raise _Failure(400, 'Parameter verification failed.', errors=errors)
        return values

    @staticmethod
    def _require(token: Token, path: str, *names: str) -> None:
        if not token.may(path, *names):
            raise _Failure(403, f'Permission check failed ({path}, {"|".join(names)})')

    def _forward(self, node: str) -> float:
        """Reach the node that has to answer; returns the time that takes."""
        world = self.world
        if node == self.member:
            return 0.0
        if node == world.host.name:
            if not world.host.kernel_runs or world.host.unplugged:
                raise _Failure(595, 'No route to host', delay_s=CONNECT_S)
            if not world.host.api_up:
                raise _Failure(595, 'Connection refused')
            return 0.0
        for peer in world.peers:
            if peer.name == node:
                if not peer.up:
                    raise _Failure(595, 'No route to host', delay_s=CONNECT_S)
                return 0.0
        raise _Failure(500, f"hostname lookup '{node}' failed - failed to get address info for: {node}: "
                            'Name or service not known')

    def _error(self, failure: _Failure) -> Answer:
        if failure.status in (401, 595, 596):
            return Answer(failure.status, failure.reason, None, {})
        body: dict[str, Any] = {'data': None, 'message': failure.reason + '\n'}
        if failure.errors:
            body['errors'] = failure.errors
        return Answer(failure.status, failure.reason, body, _JSON)

    def _protected(self) -> None:
        """Some calls go through the member's own pvedaemon even when nothing is forwarded."""
        if any(peer.name == self.member and not peer.pvedaemon for peer in self.world.peers):
            raise _Failure(595, 'Connection refused')

    # --- the cluster

    @_route('GET', '/version')
    def _version(self, call: _Call) -> Any:
        return {'version': f'{self.release}.1', 'release': self.release, 'repoid': '0123456789abcdef'}

    @_route('GET', '/access/permissions', path='str')
    def _permissions(self, call: _Call) -> Any:
        """One path is answered also when nothing is held there. Without a path: the top levels and
        each path with an entry of its own, and those where nothing is held are left out."""
        path = call.params.get('path')
        if path:
            return {path: call.token.privileges(path)}
        held = {at: call.token.privileges(at) for at in sorted({*_TOP_LEVELS, *call.token.acl})}
        return {at: privileges for at, privileges in held.items() if privileges}

    @_route('GET', '/access/acl')
    def _acl(self, call: _Call) -> Any:
        """Every entry, for whoever may audit /access. Anybody else gets only what he may change
        himself, which is nothing here, and no error."""
        if not call.token.may('/access', 'Sys.Audit'):
            return []
        who = f'{call.token.user}!{call.token.tokenid}'
        return [{'path': path, 'type': 'token', 'ugid': who, 'propagate': int(any(privileges.values())),
                 'roleid': 'Hostnap' if privileges else 'NoAccess'}
                for path, privileges in sorted(call.token.acl.items())]

    @_route('GET', '/cluster/status', needs=('/', ('Sys.Audit',)))
    def _cluster_status(self, call: _Call) -> Any:
        self._protected()
        world, host = self.world, self.world.host
        if not world.clustered:
            return [self._node_row(host.name, 0, host.address, True)]
        here_is_host = self.member == host.name
        rows: list[Any] = [{'type': 'cluster', 'id': 'cluster', 'name': 'lab', 'nodes': len(world.peers) + 1,
                            'version': 2, 'quorate': int(world.quorate(self.member))}]
        linked = world.host_in_cluster
        for peer in world.peers:
            rows.append(self._node_row(peer.name, peer.nodeid, peer.address,
                                       peer.up and (linked or not here_is_host)))
        rows.append(self._node_row(host.name, host.nodeid, host.address,
                                   host.joined if here_is_host else world.host_seen_online()))
        return rows

    def _node_row(self, name: str, nodeid: int, address: str, online: bool) -> dict[str, Any]:
        return {'type': 'node', 'id': f'node/{name}', 'name': name, 'nodeid': nodeid, 'ip': address,
                'local': int(name == self.member), 'online': int(online), 'level': ''}

    def _figures(self, node: str) -> Broadcast | None:
        """What this member still remembers about a node; None after five silent minutes."""
        world = self.world
        if node != world.host.name:
            return Broadcast(world.now, 8640000, {guest.vmid: world.figures(guest)
                                                  for guest in world.guests.values() if guest.node == node})
        figures = world.broadcasts.get(node)
        return figures if figures is not None and world.now - figures.at <= FORGET_S else None

    def _node_state(self, node: str) -> str:
        if node != self.world.host.name:
            return 'online' if any(peer.name == node and peer.up for peer in self.world.peers) else 'offline'
        seen = self.world.host.api_up if self.member == node else self.world.host_seen_online()
        if not seen:
            return 'offline'
        return 'online' if self._figures(node) is not None else 'unknown'

    def _node_names(self) -> list[str]:
        return [*(peer.name for peer in self.world.peers), self.world.host.name]

    def _node_statistics(self, node: str) -> dict[str, Any]:
        figures = self._figures(node)
        if figures is None:
            return {}
        row: dict[str, Any] = {'maxcpu': 32, 'maxmem': 137438953472, 'maxdisk': 100861726720}
        if self._node_state(node) == 'online':
            row |= {'uptime': figures.uptime, 'cpu': 0.02, 'mem': 17179869184, 'disk': 12884901888}
        return row

    @_route('GET', '/nodes')
    def _nodes(self, call: _Call) -> Any:
        rows = []
        for node in self._node_names():
            row = {'node': node, 'id': f'node/{node}', 'type': 'node', 'status': self._node_state(node),
                   'ssl_fingerprint': self.world.certificate_of(node), 'level': ''}
            if call.token.may(f'/nodes/{node}', 'Sys.Audit'):
                row |= self._node_statistics(node)
            rows.append(row)
        return rows

    @_route('GET', '/cluster/resources', type=('vm', 'storage', 'node', 'sdn'))
    def _resources(self, call: _Call) -> Any:
        wanted = call.params.get('type')
        rows: list[dict[str, Any]] = []
        if wanted in (None, 'vm'):
            rows += [self._resource_row(guest) for guest in self.world.guests.values()
                     if call.token.may(f'/vms/{guest.vmid}', 'VM.Audit')]
        if wanted in (None, 'node'):
            rows += [{'id': f'node/{node}', 'type': 'node', 'node': node, 'status': self._node_state(node),
                      'level': '', **self._node_statistics(node)}
                     for node in self._node_names() if call.token.may(f'/nodes/{node}', 'Sys.Audit')]
        if wanted in (None, 'storage'):
            rows += [{'id': f'storage/{node}/{storage.name}', 'type': 'storage', 'node': node,
                      'storage': storage.name, 'plugintype': storage.type, 'content': storage.content,
                      'shared': int(storage.shared), 'disk': 0, 'maxdisk': 0,
                      'status': 'available' if self._node_state(node) == 'online' and storage.available
                      else 'unknown'}
                     for storage in self._visible_storages(call.token) for node in self._node_names()]
        return rows

    def _resource_row(self, guest: Guest) -> dict[str, Any]:
        """Only identity, tags and lock come from the shared configuration. The rest is the last
        broadcast of the guest's node, however old."""
        row: dict[str, Any] = {'id': f'{guest.type}/{guest.vmid}', 'type': guest.type, 'vmid': guest.vmid,
                               'node': guest.node, 'template': 0}
        row |= _present(tags=';'.join(guest.tags), lock=guest.lock)
        figures = self._figures(guest.node)
        seen = figures.guests.get(guest.vmid) if figures else None
        if seen is None:
            return row | {'status': 'unknown'}
        memory = guest.memory_mib << 20
        return row | {'status': seen.status, 'name': seen.name, 'uptime': seen.uptime, 'cpu': seen.cpu,
                      'maxcpu': guest.cores, 'mem': memory // 2 if seen.status == RUNNING else 0,
                      'maxmem': memory, 'disk': 0, 'maxdisk': 68719476736, 'netin': seen.transferred,
                      'netout': seen.transferred, 'diskread': 0, 'diskwrite': 0}

    @_route('GET', '/cluster/tasks')
    def _cluster_tasks(self, call: _Call) -> Any:
        everything = call.token.may('/', 'Sys.Audit')
        return [self._task_row(task) for task in reversed(self.world.tasks[-25:])
                if everything or _owns(call.token, task)]

    @_route('GET', '/cluster/config/nodes', needs=('/', ('Sys.Audit',)))
    def _cluster_config(self, call: _Call) -> Any:
        """The members in corosync.conf. All its numbers are strings."""
        world = self.world
        members: list[Peer | Host] = [*world.peers, world.host] if world.clustered else []
        return [{'node': member.name, 'name': member.name, 'nodeid': str(member.nodeid),
                 'quorum_votes': str(member.votes), 'ring0_addr': member.address} for member in members]

    @_route('GET', '/cluster/config/qdevice', needs=('/', ('Sys.Audit',)))
    def _quorum_device(self, call: _Call) -> Any:
        """The words of corosync-qdevice-tool; an empty object without a device."""
        votes = self.world.qdevice_votes
        if not votes:
            return {}
        return {'Model': 'Net', 'State': 'Connected' if self.world.qdevice_up else 'Connect failed',
                'Algorithm': 'Fifty-Fifty split' if votes == 1 else 'LMS',
                'Tie-breaker': 'Node with lowest node ID', 'QNetd host': '192.0.2.12:5403'}

    @_route('GET', '/cluster/ha/resources', needs=('/', ('Sys.Audit',)))
    def _ha_resources(self, call: _Call) -> Any:
        return [{'sid': f'{"vm" if guest.type == "qemu" else "ct"}:{guest.vmid}',
                 'type': 'vm' if guest.type == 'qemu' else 'ct', 'state': 'started',
                 'digest': '3a7bd3e2360a3d29eea436fcfb7e44c735d117c4'}
                for guest in self.world.guests.values() if guest.ha]

    @_route('GET', '/cluster/backup', needs=('/', ('Sys.Audit',)))
    def _backup_jobs(self, call: _Call) -> Any:
        return self.backup_jobs

    @_route('GET', '/cluster/replication')
    def _replication_jobs(self, call: _Call) -> Any:
        """Jobs of guests that the token may not see are silently left out."""
        return [job for job in self.replication_jobs if call.token.may(f'/vms/{job["guest"]}', 'VM.Audit')]

    # --- one node

    @_route('GET', '/nodes/{node}/hardware/pci', needs=('/nodes/{node}', ('Sys.Audit', 'Sys.Modify')))
    def _pci_devices(self, call: _Call) -> Any:
        """The graphics cards, each with the sound device that belongs to it."""
        if call.parts['node'] != self.world.host.name:
            return []
        return [{'id': f'{card}.{function}', 'class': kind, 'vendor': '0x1234', 'device': f'0x000{function}',
                 'iommugroup': group}
                for group, card in enumerate(self.world.known_cards, 14)
                for function, kind in enumerate(('0x030000', '0x040300'))]

    @_route('GET', '/nodes/{node}/status', needs=('/nodes/{node}', ('Sys.Audit',)))
    def _node_status(self, call: _Call) -> Any:
        world = self.world
        booted_at = world.host.booted_at if call.parts['node'] == world.host.name else None
        uptime = int(world.now - booted_at) if booted_at is not None else 8640000
        return {'uptime': uptime, 'cpu': 0.02, 'wait': 0, 'loadavg': ['0.15', '0.20', '0.18'],
                # This world has no page cache, so all the free memory is available.
                'memory': {'total': 137438953472, 'used': 17179869184, 'free': 120259084288,
                           'available': 120259084288},
                'swap': {'total': 0, 'used': 0, 'free': 0},
                'rootfs': {'total': 100861726720, 'used': 12884901888, 'avail': 82813388800,
                           'free': 87976824832},
                'ksm': {'shared': 0}, 'idle': 0, 'kversion': 'Linux 6.17.2-1-pve #1 SMP',
                'cpuinfo': {'cpus': 32, 'cores': 16, 'sockets': 1, 'model': 'Example CPU'},
                'current-kernel': {'sysname': 'Linux', 'release': '6.17.2-1-pve', 'version': '#1 SMP',
                                   'machine': 'x86_64'},
                'boot-info': {'mode': 'efi'},
                'pveversion': f'pve-manager/{self.release}.1/0123456789abcdef'}

    @_route('POST', '/nodes/{node}/status', needs=('/nodes/{node}', ('Sys.PowerMgmt',)),
            command=('shutdown', 'reboot'))
    def _node_command(self, call: _Call) -> Any:
        command = call.params.get('command')
        if command is None:
            raise _Failure(400, 'Parameter verification failed.',
                           errors={'command': 'property is missing and it is not optional'})
        if call.parts['node'] != self.world.host.name or command != 'shutdown':
            self.world.violate('wrong_host', f'hostnap asked for {command} of {call.parts["node"]}')
            return None
        self.world.request_shutdown(Actor.CONTROLLER, 'api')
        return None

    @_route('POST', '/nodes/{node}/wakeonlan', needs=('/nodes/{node}', ('Sys.PowerMgmt',)), forwarded=False)
    def _wake(self, call: _Call) -> Any:
        node, host = call.parts['node'], self.world.host
        if node == self.member:
            raise _Failure(500, f"'{node}' is local node, cannot wake my self!")
        if node != host.name:
            raise _Failure(500, f"no such cluster node '{node}'")
        self.world.wake_packets += 1
        if host.wol_armed and not host.unplugged:
            self.world.power_on(Actor.CONTROLLER, 'wol')
        return host.mac

    @_route('GET', '/nodes/{node}/config', needs=('/', ('Sys.Audit',)), forwarded=False)
    def _node_config(self, call: _Call) -> Any:
        config = {'digest': 'da39a3ee5e6b4b0d3255bfef95601890afd80709'}
        if call.parts['node'] == self.world.host.name:
            config['wakeonlan'] = self.world.host.mac
        return config

    @_route('GET', '/nodes/{node}/certificates/info')
    def _certificates(self, call: _Call) -> Any:
        return [{'filename': 'pve-ssl.pem', 'notafter': int(self.world.now) + 31536000,
                 'fingerprint': self.world.certificate_of(call.parts['node'])}]

    # --- guests

    def _guest(self, call: _Call) -> Guest:
        """A guest that exists elsewhere, or under the other type, does not exist here."""
        node, kind, vmid = call.parts['node'], call.parts['kind'], call.parts['vmid']
        guest = self.world.guests.get(int(vmid)) if vmid.isdigit() else None
        if guest is None or guest.node != node or guest.type != kind:
            folder = 'qemu-server' if kind == 'qemu' else 'lxc'
            raise _Failure(500, f"Configuration file 'nodes/{node}/{folder}/{vmid}.conf' does not exist")
        return guest

    @_route('GET', '/nodes/{node}/{kind}', full='bool')
    def _guest_list(self, call: _Call) -> Any:
        node, kind = call.parts['node'], call.parts['kind']
        if kind == 'lxc' and 'full' in call.params:
            raise _Failure(400, 'Parameter verification failed.', errors={'full': 'property is not defined'})
        rows = []
        for guest in self.world.guests.values():
            if guest.node == node and guest.type == kind and call.token.may(f'/vms/{guest.vmid}', 'VM.Audit'):
                row = self._current(guest)
                if kind == 'qemu' and not call.params.get('full'):
                    for name in ('qmpstatus', 'diskread', 'diskwrite', 'running-machine', 'running-qemu',
                                 'nics', 'blockstat', 'balloon', 'ballooninfo', 'agent', 'ha'):
                        row.pop(name, None)
                rows.append(row)
        return rows

    @_route('GET', '/nodes/{node}/{kind}/{vmid}/status/current', needs=('/vms/{vmid}', ('VM.Audit',)))
    def _guest_status(self, call: _Call) -> Any:
        return self._current(self._guest(call))

    def _current(self, guest: Guest) -> dict[str, Any]:
        """Live figures of one guest. A VM that is being backed up while stopped looks running."""
        figures = self.world.figures(guest)
        running = guest.running or guest.prelaunch
        memory = guest.memory_mib << 20
        row: dict[str, Any] = {
            'vmid': guest.vmid, 'name': guest.name, 'status': RUNNING if running else STOPPED,
            'uptime': figures.uptime, 'cpu': figures.cpu, 'cpus': guest.cores,
            'mem': memory // 2 if running else 0, 'maxmem': memory, 'disk': 0, 'maxdisk': 68719476736,
            'ha': {'managed': 1, 'state': 'started'} if guest.ha else {'managed': 0}}
        if guest.counters:
            row |= {'netin': figures.transferred, 'netout': figures.transferred}
        row |= _present(lock=guest.lock, tags=';'.join(guest.tags))
        if guest.type == 'lxc':
            return row | {'type': 'lxc', 'swap': 0, 'maxswap': 536870912, 'diskread': 0, 'diskwrite': 0}
        row['qmpstatus'] = ('prelaunch' if guest.prelaunch else 'paused' if guest.paused
                            else RUNNING if running else STOPPED)
        if guest.agent:
            row['agent'] = 1
        if running:
            row |= {'pid': 324000 + guest.vmid, 'diskread': 1048576, 'diskwrite': 2097152,
                    'running-machine': 'pc-q35-9.0+pve0', 'running-qemu': '9.0.2',
                    'nics': {f'tap{guest.vmid}i0': {'netin': figures.transferred,
                                                    'netout': figures.transferred}},
                    'blockstat': {}, 'balloon': memory, 'ballooninfo': {}}
        return row

    @_route('GET', '/nodes/{node}/{kind}/{vmid}/config', needs=('/vms/{vmid}', ('VM.Audit',)),
            current='bool', snapshot='str')
    def _guest_config(self, call: _Call) -> Any:
        """Without current=1 this shows changes that wait for the next start as if applied."""
        guest = self._guest(call)
        qemu = guest.type == 'qemu'
        config: dict[str, Any] = {
            'digest': 'b1946ac92492d2347c6235b4d2611184b1946ac9', 'cores': guest.cores,
            'memory': str(guest.memory_mib) if qemu else guest.memory_mib,
            'name' if qemu else 'hostname': guest.name}
        startup = {'order': guest.order, 'up': int(guest.up_s) or None,
                   'down': int(guest.down_s) if guest.down_s is not None else None}
        config |= _present(onboot=int(guest.onboot), lock=guest.lock, tags=';'.join(guest.tags),
                           agent='1' if guest.agent and qemu else '',
                           startup=','.join(f'{name}={value}' for name, value in startup.items()
                                            if value is not None))
        held = guest.held_gpus if call.params.get('current') and guest.running else guest.gpus
        config |= {f'hostpci{index}': value for index, value in enumerate(held)}
        return config

    @_route('POST', '/nodes/{node}/{kind}/{vmid}/status/start', needs=('/vms/{vmid}', ('VM.PowerMgmt',)),
            timeout='int')
    def _guest_start(self, call: _Call) -> Any:
        guest = self._guest(call)
        if not self.world.quorate(guest.node):
            raise _Failure(500, 'cluster not ready - no quorum?')
        if guest.type == 'lxc' and guest.running:
            raise _Failure(500, f'CT {guest.vmid} already running')
        return self.world.start_guest(guest, _caller(call.token)).upid

    @_route('POST', '/nodes/{node}/{kind}/{vmid}/status/shutdown', needs=('/vms/{vmid}', ('VM.PowerMgmt',)),
            timeout='int', forceStop='bool')
    def _guest_shutdown(self, call: _Call) -> Any:
        guest = self._guest(call)
        if guest.type == 'lxc' and not guest.running:
            raise _Failure(500, f'CT {guest.vmid} not running')
        if guest.paused:
            raise _Failure(500, 'VM is paused - cannot shutdown')
        timeout_s = call.params.get('timeout', guest.down_s if guest.down_s is not None else 60)
        return self.world.shutdown_guest(guest, _caller(call.token), float(timeout_s),
                                         force=bool(call.params.get('forceStop'))).upid

    @_route('POST', '/nodes/{node}/{kind}/{vmid}/status/stop', needs=('/vms/{vmid}', ('VM.PowerMgmt',)),
            timeout='int')
    def _guest_stop(self, call: _Call) -> Any:
        return self.world.stop_guest(self._guest(call), _caller(call.token)).upid

    # --- the guest agent

    def _agent(self, call: _Call, *names: str) -> Guest:
        """A guest whose agent can be asked. Version 9 split the old VM.Monitor privilege."""
        vmid = call.parts['vmid']
        needed = ('VM.Monitor',) if self.release.startswith('8') else names
        self._require(call.token, f'/vms/{vmid}', *needed)
        guest = self.world.guests.get(int(vmid)) if vmid.isdigit() else None
        if guest is None or not guest.agent:
            raise _Failure(500, 'No QEMU guest agent configured')
        if not guest.running:
            raise _Failure(500, f'VM {vmid} is not running')
        if not (guest.agent_runs and guest.ready):
            raise _Failure(500, 'QEMU guest agent is not running', delay_s=3.0)
        return guest

    @_route('POST', '/nodes/{node}/qemu/{vmid}/agent/ping')
    def _agent_ping(self, call: _Call) -> Any:
        self._agent(call, 'VM.GuestAgent.Audit', 'VM.GuestAgent.Unrestricted')
        return {'result': {}}

    @_route('POST', '/nodes/{node}/qemu/{vmid}/agent/exec', command='list', input_data='str')
    def _agent_exec(self, call: _Call) -> Any:
        """Runs one of the programs of the machine that belongs to the guest."""
        guest = self._agent(call, 'VM.GuestAgent.Unrestricted')
        command = call.params.get('command', [])
        machine = next((machine for machine in self.world.machines.values()
                        if machine.place == guest.place), None)
        program = machine.programs.get(command[0]) if machine is not None and command else None
        if program is None:
            raise _Failure(500, f"VM {guest.vmid} qga command 'guest-exec' failed - Failed to execute child "
                                'process (No such file or directory)')
        self._next_process += 1
        result = {'exited': 1, 'exitcode': program.exit_code} | _present(**{'out-data': program.output})
        self._processes[self._next_process] = (guest.vmid, self.world.now + program.duration_s, result)
        return {'pid': self._next_process}

    @_route('GET', '/nodes/{node}/qemu/{vmid}/agent/exec-status', pid='int')
    def _agent_result(self, call: _Call) -> Any:
        """The first look at a finished process is the last: the agent forgets it."""
        guest = self._agent(call, 'VM.GuestAgent.Unrestricted')
        pid = call.params.get('pid', -1)
        vmid, ends_at, result = self._processes.get(pid, (0, 0.0, {}))
        if vmid != guest.vmid:
            raise _Failure(500, "Agent error: PID lookup failed: Invalid parameter 'pid'")
        if self.world.now < ends_at:
            return {'exited': 0}
        del self._processes[pid]
        return dict(result)

    # --- tasks and backups

    def _task(self, call: _Call) -> Task:
        for task in self.world.tasks:
            if task.upid == call.parts['upid'] and task.node == call.parts['node']:
                if not _owns(call.token, task):
                    self._require(call.token, f'/nodes/{task.node}', 'Sys.Audit')
                return task
        raise _Failure(400, 'Parameter verification failed.', errors={'upid': 'no such task'})

    def _task_row(self, task: Task) -> dict[str, Any]:
        row: dict[str, Any] = {'upid': task.upid, 'node': task.node, 'pid': task.pid, 'pstart': task.pstart,
                               'starttime': task.starttime, 'type': task.type, 'id': task.id,
                               'user': task.user}
        row |= _present(tokenid=task.tokenid)
        if self._listed_as_active(task):
            return row | {'status': 'RUNNING', 'saved': '0'}
        return row | {'status': task.exitstatus, 'endtime': int(task.endtime or 0), 'saved': '1'}

    def _listed_as_active(self, task: Task) -> bool:
        """For some seconds after a boot the list still has the tasks that died with the host."""
        host = self.world.host
        fresh = host.state is HostState.ON and self.world.now - host.api_since < 10.0
        return task.running or (task.cut_off and fresh)

    @_route('GET', '/nodes/{node}/tasks', source=('archive', 'active', 'all'), vmid='int', typefilter='str',
            userfilter='str', since='int', until='int', errors='bool', start='int', limit='int',
            statusfilter='str')
    def _tasks(self, call: _Call) -> Any:
        """Finished tasks only, and fifty of them, unless the caller asks for something else."""
        wanted = call.params
        everything = call.token.may(f'/nodes/{call.parts["node"]}', 'Sys.Audit')
        rows = []
        for task in reversed(self.world.tasks):
            active = self._listed_as_active(task)
            source = wanted.get('source', 'archive')
            fits = (task.node == call.parts['node'] and (everything or _owns(call.token, task))
                    and source in ('all', 'active' if active else 'archive')
                    and wanted.get('vmid', task.id) in (task.id, _number(task.id))
                    and wanted.get('typefilter', task.type) == task.type
                    and wanted.get('userfilter', '') in f'{task.user}!{task.tokenid}'
                    and wanted.get('since', 0) <= task.starttime <= wanted.get('until', 1 << 40)
                    and not (wanted.get('errors') and (active or task.exitstatus == 'OK')))
            if fits:
                rows.append(self._task_row(task))
        first = wanted.get('start', 0)
        return _Page(rows[first:first + wanted.get('limit', 50)], len(rows))

    @_route('GET', '/nodes/{node}/tasks/{upid}/status')
    def _task_status(self, call: _Call) -> Any:
        task = self._task(call)
        row = self._task_row(task)
        for name in ('endtime', 'saved'):
            row.pop(name, None)
        row['status'] = RUNNING if task.running else STOPPED
        return row if task.running else row | {'exitstatus': task.exitstatus}

    @_route('DELETE', '/nodes/{node}/tasks/{upid}')
    def _task_stop(self, call: _Call) -> Any:
        task = self._task(call)
        if not _owns(call.token, task):
            self._require(call.token, f'/nodes/{task.node}', 'Sys.Modify')
        self.world.abort_task(task)
        return None

    @_route('POST', '/nodes/{node}/vzdump', vmid='str', storage='str', mode=('snapshot', 'suspend', 'stop'),
            compress=('0', '1', 'gzip', 'lzo', 'zstd'), lockwait='int', stopwait='int', remove='bool',
            notes_template='str', protected='bool', zstd='int')
    def _vzdump(self, call: _Call) -> Any:
        """Answers "OK" without a task when none of the guests is on this node."""
        wanted = [int(part) for part in str(call.params.get('vmid', '')).split(',') if part.isdigit()]
        storage = call.params.get('storage', 'local')
        for vmid in wanted:
            self._require(call.token, f'/vms/{vmid}', 'VM.Backup')
        self._require(call.token, f'/storage/{storage}', 'Datastore.AllocateSpace', 'Datastore.Allocate')
        if storage not in self.world.storages:
            raise _Failure(500, f"storage '{storage}' does not exist")
        here = tuple(vmid for vmid in wanted
                     if vmid in self.world.guests and self.world.guests[vmid].node == call.parts['node'])
        if not here:
            return 'OK'
        lockwait_s = 60.0 * call.params.get('lockwait', 180)
        return self.world.start_backup(here, storage, _caller(call.token), lockwait_s).upid

    # --- storage

    @_route('GET', '/storage', type='str')
    def _storage_settings(self, call: _Call) -> Any:
        """The configuration, which is the same on every member. It says nothing about the space."""
        return [{'storage': storage.name, 'type': storage.type, 'content': storage.content,
                 'shared': int(storage.shared), 'digest': 'da39a3ee5e6b4b0d3255bfef95601890afd80709',
                 **({'server': '192.0.2.60', 'export': f'/{storage.name}'} if storage.type == 'nfs' else {})}
                for storage in self._visible_storages(call.token)
                if call.params.get('type', storage.type) == storage.type]

    def _visible_storages(self, token: Token) -> list[Storage]:
        return [storage for storage in self.world.storages.values()
                if token.may(f'/storage/{storage.name}', 'Datastore.Audit', 'Datastore.AllocateSpace')]

    @_route('GET', '/nodes/{node}/storage', content='str', storage='str', enabled='bool')
    def _storages(self, call: _Call) -> Any:
        return [{'storage': storage.name, 'type': storage.type, 'content': storage.content,
                 'shared': int(storage.shared), 'enabled': 1, 'active': int(storage.available), 'used': 0,
                 'total': 0, 'avail': 0}
                for storage in self._visible_storages(call.token)
                if call.params.get('storage', storage.name) == storage.name
                and call.params.get('content', storage.content) in storage.content.split(',')]

    @_route('GET', '/nodes/{node}/storage/{storage}/content',
            needs=('/storage/{storage}', ('Datastore.Audit', 'Datastore.AllocateSpace')),
            content='str', vmid='int')
    def _content(self, call: _Call) -> Any:
        """Backup files. Those of guests the token may not back up are silently left out."""
        storage = self.world.storages.get(call.parts['storage'])
        if storage is None or not storage.available:
            raise _Failure(500, f"could not activate storage '{call.parts['storage']}'")
        return [{'volid': volume.volid, 'content': 'backup', 'ctime': volume.ctime, 'size': volume.size,
                 'format': volume.format, 'subtype': volume.subtype, 'vmid': volume.vmid,
                 'notes': volume.notes}
                for volume in storage.volumes
                if call.params.get('vmid', volume.vmid) == volume.vmid
                and call.params.get('content', 'backup') == 'backup'
                and call.token.may(f'/vms/{volume.vmid}', 'VM.Backup')]


@dataclass(frozen=True)
class _Page:
    """Rows with the 'total' that task lists and logs carry beside them."""
    rows: list[Any]
    total: int


def _present(**values: Any) -> dict[str, Any]:
    """Proxmox leaves out what is not set."""
    return {name: value for name, value in values.items() if value}


def _number(text: str) -> int | None:
    return int(text) if text.isdigit() else None


def _owns(token: Token, task: Task) -> bool:
    return (token.user, token.tokenid) == (task.user, task.tokenid)


def _caller(token: Token) -> Caller:
    return Caller(token.user, token.tokenid, Actor.CONTROLLER)


class PveTransport:
    """``ports.Transport`` to one member, in process."""

    def __init__(self, api: PveApi) -> None:
        self.api = api

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                headers: Mapping[str, str] | None = None, timeout_s: float = 10.0) -> Answer:
        world = self.api.world
        name = f'pve {method} {path.removeprefix(PREFIX)}'
        return exchange(world, world.faults, name, timeout_s, self.api.is_up,
                        lambda: self.api.handle(method, path, params, headers or {}))
