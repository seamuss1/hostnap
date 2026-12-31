"""Proxmox VE API client for one host.

The host is asked through one or more endpoints: itself, and in a cluster also members that stay
on. Three rules shape this module:

- Nothing that could have taken effect is sent twice. A lost answer to a POST is raised as
  ``Unavailable(sent=True)``; ``find_task`` and the guest's own state then tell what happened.
- Only live answers of the node itself count for guests, tasks and uptime. The lists that cover
  a whole cluster repeat old figures for up to five minutes.
- ``None`` means "could not be read". Proxmox leaves out what a token may not see instead of
  refusing, so ``view`` checks the token's rights before it believes a list of guests.
"""
from __future__ import annotations

import copy
import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, TypeVar

from .model import BadConfig, GuestState, HostnapError, HostView, Power, Unavailable
from .ports import Answer, Clock, Transport

API = '/api2/json'
READ_S = 10.0
OFFLINE_READ_S = 5.0        # for a host that its cluster reports as gone
WRITE_S = 40.0              # the member that forwards gives up after 30 s; hear that answer
LOOK_S = 30.0               # for everything that one view reads
CLOCK_MARGIN_S = 60.0       # controller and host may disagree by this much
CLOCK_ERROR_S = 43200.0     # and by this much until the host has corrected its clock after a boot
TICKS_PER_S = 100           # of the process start time in a task id; fixed in Linux
GUEST_TYPES = ('qemu', 'lxc')
UNREADABLE = 'unknown'      # status of a guest whose own answer is missing

_T = TypeVar('_T')
_NODE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')
_STORAGE = re.compile(r'[A-Za-z][A-Za-z0-9_.-]*')
_TOKEN = re.compile(r'([^\s@!/:=]+@[^\s@!/:=]+![A-Za-z][A-Za-z0-9_.-]*)=([A-Za-z0-9-]+)')
_UPID = re.compile(r'UPID:(?P<node>[A-Za-z0-9-]+):[0-9A-Fa-f]+:(?P<ticks>[0-9A-Fa-f]+):'
                   r'(?P<start>[0-9A-Fa-f]{8}):(?P<type>[^:/\s]+):(?P<id>[^:/\s]*):(?P<user>[^:/\s]+):')


class Rejected(HostnapError):
    """Proxmox answered and did not do it. ``code`` is 'unauthorised', 'forbidden',
    'bad_request', 'server_error', 'unexpected' or 'nothing_done'."""

    def __init__(self, message: str, hint: str = '', *, status: int, code: str) -> None:
        super().__init__(message, hint)
        self.status = status
        self.code = code


class PeerUnreachable(Unavailable):
    """The endpoint answered but could not pass the request on (595). Nothing was carried out,
    so ``sent`` is False. It does not mean that the host is off."""

    def __init__(self, message: str, hint: str = '') -> None:
        super().__init__(message, hint, sent=False, code='unreachable')


@dataclass(frozen=True)
class Endpoint:
    name: str              # for messages
    transport: Transport


@dataclass(frozen=True)
class Member:
    name: str
    online: bool | None


@dataclass(frozen=True)
class Cluster:
    """Membership as the answering endpoint sees it. ``quorate`` is None without a cluster."""
    clustered: bool
    quorate: bool | None
    members: tuple[Member, ...]

    def online(self, name: str) -> bool | None:
        return next((member.online for member in self.members if member.name == name), None)


@dataclass(frozen=True)
class PveView(HostView):
    """``HostView`` with what only Proxmox knows. ``quorate`` is True when the host itself is an
    online member of a quorate cluster, and None when that is unknown or there is no cluster;
    ``cluster.clustered`` tells the two apart. ``tasks`` are rows with the keys ``upid``,
    ``type``, ``id``, ``user`` (with the token's name) and ``starttime``. ``memory_available`` is
    the memory the node can give to a guest, in bytes, and None when the node does not say."""
    cluster: Cluster | None = None
    ha_guests: tuple[int, ...] | None = None   # guests on this host that HA would move or restart
    keeps_quorum: bool | None = None           # would the others stay quorate without this host
    memory_available: int | None = None

    @property
    def joined(self) -> bool | None:
        """Whether the host can start guests: it is quorate, or needs no quorum."""
        if self.cluster is None:
            return None
        return self.quorate if self.cluster.clustered else True


@dataclass(frozen=True)
class GuestConfig:
    onboot: bool
    start_order: int | None
    devices: tuple[str, ...]     # values of hostpciN and devN, as the running guest has them
    tags: tuple[str, ...]
    memory: int | None = None    # the memory the guest is configured with, in MiB


@dataclass(frozen=True)
class Task:
    upid: str
    type: str                    # 'qmstart', 'vzdump', 'vncproxy', ...
    id: str                      # the guest's number for guest tasks, else often empty
    user: str                    # 'user@realm' or 'user@realm!token'
    started: float               # by the clock of the host
    running: bool
    result: str = ''             # the exit text once it has ended
    ended: float | None = None   # only in lists

    @property
    def ok(self) -> bool:
        """Ended well. ``WARNINGS: 2`` is a success with warnings."""
        return not self.running and (self.result == 'OK' or self.warnings)

    @property
    def warnings(self) -> bool:
        return self.result.startswith('WARNINGS')

    @property
    def lost(self) -> bool:
        """Ended without saying how: killed, crashed or cut off with the power."""
        return not self.running and (self.result in {'', 'unexpected status'}
                                     or self.result.startswith('unable to '))


@dataclass(frozen=True)
class Volume:
    volid: str
    vmid: int | None
    size: int | None
    created: float | None        # by the clock of the host


@dataclass(frozen=True)
class Version:
    release: str                 # '9.1'
    major: int


@dataclass(frozen=True)
class Missing:
    """A right the token lacks. The text says what stops working without it."""
    privilege: str
    path: str
    purpose: str

    def __str__(self) -> str:
        return f'{self.privilege} on {self.path}, to {self.purpose}'


class PveClient:
    """Everything hostnap does with Proxmox. Methods raise ``Unavailable`` when there was no
    usable answer and ``Rejected`` when Proxmox said no; only ``view`` collects failures."""

    def __init__(self, node: str, endpoints: Sequence[Endpoint], token: str, clock: Clock, *,
                 timeout_s: float = READ_S) -> None:
        """``token`` is ``USER@REALM!TOKENID=UUID``."""
        found = _TOKEN.fullmatch(token.strip())
        if not found:
            raise BadConfig('The Proxmox API token is not usable.',
                            'It must be one line of the form USER@REALM!TOKENID=UUID.')
        if not _NODE.fullmatch(node):
            raise BadConfig(f'"{node}" cannot be the name of a Proxmox node.')
        if not endpoints:
            raise BadConfig('No Proxmox API address is configured.')
        self.node = node
        self.token_id = found[1]
        self._endpoints = tuple(endpoints)
        self._first = self._endpoints[0]    # the one that answered last is asked first
        self._headers = {'Authorization': f'PVEAPIToken={found[1]}={found[2]}'}
        self._clock = clock
        self._timeout_s = timeout_s
        self._ends = math.inf       # when this client stops asking; only a look has an end

    # --- one look ---------------------------------------------------------------------------

    def limited(self) -> PveClient:
        """The same client, which asks nothing more once ``LOOK_S`` have passed. A copy, so that the limit
        does not touch calls of other threads."""
        look = copy.copy(self)
        look._ends = min(self._ends, self._clock.monotonic() + LOOK_S)
        return look

    def view(self, *, configs: bool | Collection[int] = False) -> PveView:
        """Everything about the host now. Never raises for a failed read: the field is None and
        ``errors`` says why. Read ``onboot`` for the guests in ``configs``, or for every guest when
        it is True. Takes ``LOOK_S`` at most, even if the host is lost half way or has many guests."""
        look = self.limited()
        try:
            return look._view(configs)
        finally:
            self.keep(look)

    def keep(self, look: PveClient) -> None:
        """A look has ended: the endpoint that answered it is asked first from now on. Without this
        every look at the cluster of a sleeping host begins with the host and waits out its silence."""
        self._first = look._first

    def _view(self, configs: bool | Collection[int]) -> PveView:
        errors: list[str] = []
        try:
            cluster = self.cluster()
        except HostnapError as error:
            cluster = None
            _note(errors, error)
            if isinstance(error, Unavailable) and not error.sent and not isinstance(error, PeerUnreachable):
                # No endpoint accepts a connection. Asking again would only double the wait.
                return PveView(self._clock.now(), Power.UNKNOWN, False, errors=tuple(errors))
        state = _attempt(errors, lambda: self._node_state(offline=self._reported_offline(cluster)))
        booted_at = None if state is None else state[0]
        memory_available = None if state is None else state[1]
        at = self._clock.now()
        quorate = self._host_quorate(cluster)
        if booted_at is None:
            return PveView(at, Power.UNKNOWN, False, quorate=quorate, cluster=cluster, errors=tuple(errors))
        guests = _attempt(errors, lambda: self._guests(errors, configs))
        tasks = _attempt(errors, self.running_tasks)
        on_host = None if guests is None else {guest.vmid for guest in guests}
        ha_guests = None if on_host is None else _attempt(errors, lambda: self._ha_guests(on_host))
        keeps_quorum = None if cluster is None else _attempt(errors, lambda: self._known_quorum(cluster))
        return PveView(
            at, Power.ON, True, booted_at=booted_at, quorate=quorate, guests=guests,
            tasks=None if tasks is None else tuple(_task_row(task) for task in tasks),
            errors=tuple(errors), cluster=cluster, ha_guests=ha_guests, keeps_quorum=keeps_quorum,
            memory_available=memory_available)

    def version(self) -> Version:
        data = _mapping(self._get('read the Proxmox version', '/version'))
        release = str(data.get('release', ''))
        major = _whole(release.partition('.')[0])
        if major is None:
            raise Unavailable('Proxmox did not say which version it is.')
        return Version(release, major)

    def booted_at(self, *, offline: bool = False) -> float:
        """When the present boot began, from the node's own uptime."""
        return self._node_state(offline)[0]

    def _node_state(self, offline: bool) -> tuple[float, int | None]:
        """The boot time, and the memory the node can give to a guest. The one read carries both;
        an unknown figure is None, and never a reason to refuse anything."""
        data = _mapping(self._get(f'read the state of {self.node}', f'/nodes/{self.node}/status',
                                  timeout_s=min(OFFLINE_READ_S, self._timeout_s) if offline else None))
        uptime = _number(data.get('uptime'))
        if not uptime:
            raise Unavailable(f'{self.node} answered without its uptime.')
        return self._clock.now() - uptime, _available(data.get('memory'))

    # --- cluster ----------------------------------------------------------------------------

    def cluster(self) -> Cluster:
        rows = _rows(self._get('read the cluster status', '/cluster/status'))
        members = tuple(Member(str(row.get('name', '')), _flag(row.get('online')))
                        for row in rows if row.get('type') == 'node')
        if all(member.name != self.node for member in members):
            raise BadConfig(f'{self._first.name} does not know a node named {self.node}.',
                            'Check the node name, and that all API addresses belong to one cluster.')
        summary = next((row for row in rows if row.get('type') == 'cluster'), None)
        if summary is None:
            return Cluster(False, None, members)
        return Cluster(True, _flag(summary.get('quorate')), members)

    def would_keep_quorum_without_host(self, cluster: Cluster | None = None) -> bool | None:
        """Whether the members online now still have a majority of all votes once the host is
        off. True for a host that is alone. None if the votes cannot be told."""
        cluster = cluster or self.cluster()
        if not cluster.clustered:
            return True
        rows = _rows(self._get('read the votes of the cluster', '/cluster/config/nodes'))
        votes: dict[str, int] = {}
        for row in rows:
            count = _whole(row.get('quorum_votes', 1))   # Corosync's own default
            if count is None:
                return None
            votes[str(row.get('name') or row.get('node'))] = count
        if self.node not in votes:
            return None
        if len(votes) == 1:
            return True
        device = _device_votes(_mapping(self._get('read the state of the quorum device',
                                                  '/cluster/config/qdevice')), sum(votes.values()))
        if device is None:
            return None
        device_expected, device_present = device
        left = sum(count for name, count in votes.items() if name != self.node and cluster.online(name))
        return left + device_present >= (sum(votes.values()) + device_expected) // 2 + 1

    def would_regain_quorum_with_host(self, cluster: Cluster | None = None) -> bool | None:
        """Whether the host online again would give the cluster a majority of all votes. True when
        its vote completes the majority, False when the cluster is still short with it back. None
        if the votes cannot be told, or the host is not among them. A host that stands alone has
        no cluster to regain."""
        cluster = cluster or self.cluster()
        if not cluster.clustered:
            return None
        rows = _rows(self._get('read the votes of the cluster', '/cluster/config/nodes'))
        votes: dict[str, int] = {}
        for row in rows:
            count = _whole(row.get('quorum_votes', 1))   # Corosync's own default
            if count is None:
                return None
            votes[str(row.get('name') or row.get('node'))] = count
        if self.node not in votes:
            return None
        device = _device_votes(_mapping(self._get('read the state of the quorum device',
                                                  '/cluster/config/qdevice')), sum(votes.values()))
        if device is None:
            return None
        device_expected, device_present = device
        # A member whose place online cannot be read counts as gone: that only makes the answer
        # smaller, so a True stays sound and a False asks for no wake.
        online = sum(count for name, count in votes.items() if name != self.node and cluster.online(name))
        return online + device_present + votes[self.node] >= (sum(votes.values()) + device_expected) // 2 + 1

    def _known_quorum(self, cluster: Cluster) -> bool:
        answer = self.would_keep_quorum_without_host(cluster)
        if answer is None:
            raise Unavailable('It cannot be told whether the cluster keeps its quorum without '
                              f'{self.node}: its votes were not understood.')
        return answer

    def _reported_offline(self, cluster: Cluster | None) -> bool:
        return cluster is not None and cluster.online(self.node) is False

    def _host_quorate(self, cluster: Cluster | None) -> bool | None:
        if cluster is None or cluster.quorate is None:
            return None
        return cluster.quorate and cluster.online(self.node)

    def _ha_guests(self, on_host: Collection[int]) -> tuple[int, ...]:
        rows = _rows(self._get('read the HA resources', '/cluster/ha/resources'))
        managed = {_whole(str(row.get('sid', '')).rpartition(':')[2])
                   for row in rows if row.get('state') != 'ignored'}
        return tuple(sorted(vmid for vmid in on_host if vmid in managed))

    # --- guests -----------------------------------------------------------------------------

    def guest(self, vmid: int, type: str) -> GuestState:
        """The guest's own answer, the only proof that it has stopped."""
        data = _mapping(self._get(f'read the state of guest {vmid}',
                                  self._guest_path(vmid, type) + '/status/current'))
        status = str(data.get('status') or '')
        if not status:
            raise Unavailable(f'Guest {vmid} answered without its status.')
        if status == 'running' and data.get('qmpstatus') == 'prelaunch':
            status = 'prelaunch'    # Proxmox backs up a stopped VM through a process that never runs it
        return GuestState(
            vmid=vmid, type=type, name=str(data.get('name') or f'guest {vmid}'), status=status,
            netin=_whole(data.get('netin')), netout=_whole(data.get('netout')),
            uptime_s=_whole(data.get('uptime')), lock=str(data['lock']) if data.get('lock') else None,
            agent=bool(_flag(data.get('agent'))) if type == 'qemu' else None, tags=_tags(data.get('tags')),
            paused=bool(status == 'running' and data.get('qmpstatus') == 'paused'))

    def guest_config(self, vmid: int, type: str) -> GuestConfig:
        """``current=1``: a changed GPU assignment waits for the next start and is not true yet."""
        data = _mapping(self._get(f'read the configuration of guest {vmid}',
                                  self._guest_path(vmid, type) + '/config', {'current': 1}))
        order = re.search(r'(?:^|,|order=)(\d+)(?:,|$)', str(data.get('startup', '')))
        return GuestConfig(
            onboot=bool(_flag(data.get('onboot'))), start_order=int(order[1]) if order else None,
            devices=tuple(str(data[key]) for key in sorted(data) if re.fullmatch(r'(?:hostpci|dev)\d+', key)),
            tags=_tags(data.get('tags')), memory=_whole(data.get('memory')))

    def _guests(self, errors: list[str], configs: bool | Collection[int]) -> tuple[GuestState, ...]:
        self._check_sight()
        listed = []     # both lists first: guests that are known stay known if the host is lost now
        for type in GUEST_TYPES:
            for row in _rows(self._get(f'list the guests of {self.node}', f'/nodes/{self.node}/{type}')):
                vmid = _whole(row.get('vmid'))
                if vmid is None:
                    raise Unavailable(f'{self.node} listed a guest without a number.')
                if not _flag(row.get('template')):
                    listed.append((vmid, type, row))
        return tuple(self._listed_guest(vmid, type, row, errors,
                                        configs if isinstance(configs, bool) else vmid in configs)
                     for vmid, type, row in sorted(listed, key=lambda guest: guest[0]))

    def _listed_guest(self, vmid: int, type: str, row: Mapping[str, Any], errors: list[str],
                      configs: bool) -> GuestState:
        """A guest that does not answer for itself stays in the list, as neither running nor
        stopped. Leaving it out would let the host go down under it."""
        state = _attempt(errors, lambda: self.guest(vmid, type))
        if state is None:
            return GuestState(vmid, type, str(row.get('name') or f'guest {vmid}'), UNREADABLE)
        config = _attempt(errors, lambda: self.guest_config(vmid, type)) if configs else None
        return state if config is None else replace(state, onboot=config.onboot)

    def _check_sight(self) -> None:
        """Proxmox silently leaves out guests the token may not see. A host that looks empty
        for that reason must not be switched off."""
        tree, entries = self.rights()
        blind = self._lacking('VM.Audit', tree, entries or ())
        if blind:
            raise Rejected(f'The API token may not see every guest: VM.Audit is missing on {blind[0]}.',
                           'Give it to the user and to the token.', status=200, code='forbidden')
        if entries is None:
            raise Rejected('The API token cannot tell whether it sees every guest: Sys.Audit is missing on '
                           '/access.', 'Give it to the user and to the token.', status=200, code='forbidden')

    def start_guest(self, vmid: int, type: str) -> str | None:
        """Returns the task, or None if the guest runs already."""
        return self._change_guest('start', vmid, type, {}, wanted='running')

    def shutdown_guest(self, vmid: int, type: str, timeout_s: float) -> str | None:
        """Asks the guest to shut down; it is never forced. Returns the task, or None if the guest
        has stopped already. After ``timeout_s`` the task fails, but the guest was asked and may
        still stop later."""
        return self._change_guest('shutdown', vmid, type,
                                  {'timeout': max(1, math.ceil(timeout_s)), 'forceStop': 0}, wanted='stopped')

    def _change_guest(self, action: str, vmid: int, type: str, params: Mapping[str, Any], *,
                      wanted: str) -> str | None:
        what = f'{"start" if action == "start" else "shut down"} guest {vmid}'
        try:
            return _started(what, self._post(what, f'{self._guest_path(vmid, type)}/status/{action}', params))
        except Rejected as refusal:
            # Containers refuse at once where VMs start a task that fails or does nothing.
            if refusal.code != 'server_error' or self._status_or_unknown(vmid, type) != wanted:
                raise
            return None

    def _status_or_unknown(self, vmid: int, type: str) -> str:
        try:
            return self.guest(vmid, type).status
        except HostnapError:
            return UNREADABLE

    def _guest_path(self, vmid: int, type: str) -> str:
        if type not in GUEST_TYPES:
            raise ValueError(f'{type!r} is not a guest type')
        return f'/nodes/{self.node}/{type}/{int(vmid)}'

    # --- the host ---------------------------------------------------------------------------

    def shutdown_host(self) -> None:
        """Asks the node to power off. There is no task to look up afterwards. Proxmox kills
        guests that still run after three minutes, so stop them all first."""
        self._post(f'shut down {self.node}', f'/nodes/{self.node}/status', {'command': 'shutdown'})

    # --- tasks ------------------------------------------------------------------------------

    def running_tasks(self) -> tuple[Task, ...]:
        """Tasks running on the host, open consoles and shells among them."""
        return tuple(task for task in self._tasks({'source': 'active', 'limit': 1000}) if task.running)

    def task(self, upid: str) -> Task | None:
        """The state of one task, or None if its node does not know it."""
        try:
            data = _mapping(self._get('read a task', self._task_path(upid) + '/status'))
        except Rejected as refusal:
            if refusal.code == 'bad_request':
                return None
            raise
        status = data.get('status')
        if status not in {'running', 'stopped'}:
            raise Unavailable('Proxmox answered without the state of the task.')
        return _task(upid, running=status == 'running', result=str(data.get('exitstatus') or ''))

    def find_task(self, type: str, vmid: int, since: float, *, ignore: Collection[str] = ()) -> Task | None:
        """The first task of this kind that hostnap's own token started for this guest since
        ``since`` (the time of the intent), for a request whose answer was lost. ``ignore`` must
        hold every task of this kind and guest that is known already, at least of the last
        ``CLOCK_ERROR_S``: the allowance for a wrong clock could otherwise catch one of them.

        None means that there is none now. The request may still be on its way, so believe it only
        when a second look, more than ``WRITE_S`` after the request, finds nothing either."""
        booted_at = self.booted_at()
        # Without 'since', which Proxmox would apply to the clock of the host.
        tasks = self._tasks({'source': 'all', 'vmid': vmid, 'typefilter': type, 'limit': 500})
        now = self._clock.now()
        mine = [task for task in tasks
                if task.user == self.token_id and task.type == type and task.id == str(vmid)
                and task.upid not in ignore
                and (task.running or _latest_start(task, booted_at, now) >= since - CLOCK_MARGIN_S)]
        return min(mine, key=lambda task: task.started, default=None)

    def stop_task(self, upid: str) -> None:
        """Proxmox ends the task with SIGTERM and, five seconds later, SIGKILL."""
        self._call('stop a task', 'DELETE', self._task_path(upid), timeout_s=WRITE_S)

    def _tasks(self, params: Mapping[str, Any]) -> tuple[Task, ...]:
        rows = _rows(self._get(f'list the tasks of {self.node}', f'/nodes/{self.node}/tasks', params))
        found = {}
        for row in rows:
            status = str(row.get('status') or '')
            ended = _number(row.get('endtime'))
            running = ended is None and status.upper() in {'', 'RUNNING'}
            task = _task(str(row.get('upid')), running=running, result='' if running else status, ended=ended)
            if task.upid not in found or not running:   # listed as active and as finished: it has ended
                found[task.upid] = task
        return tuple(found.values())

    @staticmethod
    def _task_path(upid: str) -> str:
        return f'/nodes/{_parse_upid(upid)["node"]}/tasks/{_escaped(upid)}'

    # --- backups ----------------------------------------------------------------------------

    def vzdump(self, vmid: int, storage: str, *, mode: str = 'snapshot', compress: str = 'zstd',
               lock_wait_min: int = 5) -> str:
        """Starts the backup of one guest and returns the task. ``lock_wait_min``: how long it may
        queue behind another backup; Proxmox itself would wait three hours."""
        what = f'back up guest {vmid}'
        answer = self._post(what, f'/nodes/{self.node}/vzdump', {
            'vmid': str(int(vmid)), 'storage': _storage(storage), 'mode': mode, 'compress': compress,
            'lockwait': lock_wait_min})
        if answer == 'OK':     # not a task: Proxmox found no such guest on this node
            raise Rejected(f'Nothing was backed up: guest {vmid} is not on {self.node}.',
                           status=200, code='nothing_done')
        return _started(what, answer)

    def volumes(self, storage: str, vmid: int | None = None) -> tuple[Volume, ...]:
        """The backups in a storage, as the host sees it."""
        params = {'content': 'backup'} if vmid is None else {'content': 'backup', 'vmid': vmid}
        rows = _rows(self._get(f'list the backups in {storage}',
                               f'/nodes/{self.node}/storage/{_storage(storage)}/content', params))
        volumes = (Volume(str(row.get('volid', '')), _whole(row.get('vmid')), _whole(row.get('size')),
                          _number(row.get('ctime'))) for row in rows)
        return tuple(volume for volume in volumes if vmid is None or volume.vmid == vmid)

    # --- rights -----------------------------------------------------------------------------

    def missing_privileges(self, *, sleep: bool = True, backed_up: Collection[int] = (),
                           storages: Sequence[str] = ()) -> tuple[Missing, ...]:
        """The rights the token lacks, by name and place. The names needed are the same in
        Proxmox VE 8 and 9. ``sleep``: also what is needed to stop and start guests and the host.
        ``backed_up`` and ``storages``: also what backups of these guests to these storages need. Whoever
        may back a guest up may also delete its backups, so no other guest is asked for."""
        tree, entries = self.rights()
        node = f'/nodes/{self.node}'
        missing = [] if _flag(tree.get('/', {}).get('Sys.Audit')) else [
            Missing('Sys.Audit', '/', 'see the cluster and its tasks')]
        if entries is None and not missing:
            missing.append(Missing('Sys.Audit', '/access', 'see where a guest is hidden from it'))
        guest_rights = {'VM.Audit': 'see every guest'}
        node_rights = {'Sys.Audit': 'see the host and its tasks'}
        if sleep:
            guest_rights['VM.PowerMgmt'] = 'shut guests down and start them'
            node_rights['Sys.PowerMgmt'] = 'shut the host down'
        held = self._permissions(node).get(node, {})
        missing += [Missing(right, node, why) for right, why in node_rights.items() if right not in held]
        missing += [Missing(right, path, why) for right, why in guest_rights.items()
                    for path in self._lacking(right, tree, entries or ())]
        for vmid in sorted(backed_up):
            path = f'/vms/{int(vmid)}'
            if 'VM.Backup' not in self._permissions(path).get(path, {}):
                missing.append(Missing('VM.Backup', path, 'back this guest up'))
        for storage in storages:
            path = f'/storage/{_storage(storage)}'
            if 'Datastore.AllocateSpace' not in self._permissions(path).get(path, {}):
                missing.append(Missing('Datastore.AllocateSpace', path, 'store backups there'))
        return tuple(missing)

    def _permissions(self, path: str = '') -> dict[str, Mapping[str, Any]]:
        """Path to privileges; the value of a privilege says whether it also holds below. Without
        ``path``: the top levels and each path that has an entry of its own."""
        data = _mapping(self._get('read the rights of the API token', '/access/permissions',
                                  {'path': path} if path else None))
        return {key: _mapping(held) for key, held in data.items()}

    def rights(self) -> tuple[dict[str, Mapping[str, Any]], frozenset[str] | None]:
        """The tree of rights of the token, and every place that has an entry of rights for anybody:
        None if the token may not read those. Proxmox leaves a place where the token holds nothing
        out of the tree without a word, so an entry that is missing there is a place the token
        cannot see into."""
        tree = self._permissions()
        if 'Sys.Audit' not in tree.get('/access', {}):
            return tree, None       # Proxmox would answer with a shorter list and no error
        rows = _rows(self._get('read the entries of rights', '/access/acl'))
        return tree, frozenset(str(row['path']) for row in rows if row.get('path'))

    @staticmethod
    def _lacking(privilege: str, tree: Mapping[str, Mapping[str, Any]],
                 entries: Collection[str]) -> list[str]:
        """Where a right over all guests has a hole. An entry for one guest replaces what it
        would inherit. A guest or a pool with an entry that the tree does not show is one where
        the token holds nothing at all."""
        holes = [] if _flag(tree.get('/vms', {}).get(privilege)) else ['/vms']
        holes += [path for path, held in sorted(tree.items())
                  if path.startswith('/vms/') and privilege not in held]
        return holes + [path for path in sorted(entries)
                        if path.startswith(('/vms/', '/pool/')) and path not in tree]

    # --- requests ---------------------------------------------------------------------------

    def read(self, what: str, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """The answer to a question that this client has no method for: only setup and the checks have
        such questions, and they judge the form of the answer themselves. It can only look. ``what``
        continues "Could not ..."."""
        return self._get(what, path, params)

    def _get(self, what: str, path: str, params: Mapping[str, Any] | None = None, *,
             timeout_s: float | None = None) -> Any:
        return self._call(what, 'GET', path, params, timeout_s=timeout_s or self._timeout_s)['data']

    def _post(self, what: str, path: str, params: Mapping[str, Any]) -> Any:
        return self._call(what, 'POST', path, params, timeout_s=WRITE_S)['data']

    def _call(self, what: str, method: str, path: str, params: Mapping[str, Any] | None = None, *,
              timeout_s: float = READ_S) -> Mapping[str, Any]:
        """Asks the endpoints in turn until one answers. Anything but a GET moves on only if the
        request certainly had no effect."""
        if self._ends <= self._clock.monotonic():
            raise Unavailable(f'Not everything could be read: {self.node} took longer than {LOOK_S:.0f} s '
                              'to answer.', sent=False, code='timeout')
        first = self._first
        failures: list[Unavailable] = []
        for endpoint in (first, *(other for other in self._endpoints if other is not first)):
            left = self._ends - self._clock.monotonic()
            if failures and left <= 0:
                break
            try:
                answer = endpoint.transport.request(method, API + path, params, headers=self._headers,
                                                    timeout_s=min(timeout_s, left))
                body = self._understood(endpoint, what, answer)
            except Rejected:
                self._first = endpoint
                raise
            except Unavailable as failure:
                failures.append(failure)
                if method != 'GET' and failure.sent:
                    break
            else:
                self._first = endpoint
                return body
        raise _combined(f'Could not {what}', failures)

    def _understood(self, endpoint: Endpoint, what: str, answer: Answer) -> Mapping[str, Any]:
        """The body of a good answer. Everything is decided by the status code: the texts change
        between versions."""
        status = answer.status
        reason = ' '.join(re.sub(r'[^ -~]', ' ', answer.reason).split())[:200].rstrip('.!')
        said = f'{status} {reason}'.strip()
        if status == 595:
            raise PeerUnreachable(f'{endpoint.name} could not pass the request on ({said})',
                                  f'{self.node} is off or still starting, or the pvedaemon service on '
                                  f'{endpoint.name} is down.')
        if status in {502, 503, 504} or 596 <= status <= 599:
            raise Unavailable(f'{endpoint.name} lost the connection to the next server ({said})')
        if status == 200 and isinstance(answer.body, Mapping) and 'data' in answer.body:
            return answer.body
        if 200 <= status < 300:
            raise Unavailable(f'{endpoint.name} sent an answer that is not from the Proxmox API',
                              'Check the address and the port.')
        code, hint = _REFUSALS.get(status, ('server_error' if status >= 500 else 'unexpected', ''))
        raise Rejected(f'Could not {what}: {endpoint.name} answered {said}.', hint, status=status, code=code)


_REFUSALS = {
    400: ('bad_request', ''),
    401: ('unauthorised', 'The API token is wrong, expired or deleted. Check that the whole line is there, '
                          'as USER@REALM!TOKENID=UUID, or create a new token.'),
    403: ('forbidden', 'Give the named right to the user and to the token. "hostnap check" lists all '
                       'missing ones.'),
}


def _combined(what: str, failures: Sequence[Unavailable]) -> Unavailable:
    message = f'{what}: ' + '; '.join(str(failure).rstrip('.') for failure in failures) + '.'
    hint = next((failure.hint for failure in failures if failure.hint), '')
    if any(isinstance(failure, PeerUnreachable) for failure in failures) \
            and not any(failure.sent for failure in failures):
        return PeerUnreachable(message, hint)
    return Unavailable(message, hint, sent=any(failure.sent for failure in failures), code=failures[-1].code)


def _attempt(errors: list[str], read: Callable[[], _T]) -> _T | None:
    try:
        return read()
    except HostnapError as error:
        _note(errors, error)
        return None


def _note(errors: list[str], error: HostnapError) -> None:
    """With its hint if Proxmox has refused: that lasts until the owner does something about it."""
    text = f'{error} {error.hint}'.strip() if isinstance(error, Rejected) else str(error)
    if text not in errors:      # the end of a look is the same news for every guest
        errors.append(text)


# --- wire formats. Proxmox sends booleans as 1 and 0, some numbers as text, and leaves out what
# --- is not set.

def _number(value: Any) -> float | None:
    """A finite number that is not negative, else None. A missing counter is not zero."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _whole(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def _available(memory: Any) -> int | None:
    """The memory a node can give to a guest, in bytes, from the ``memory`` of its status; None
    when it does not say, or does not say it whole."""
    if not isinstance(memory, Mapping):
        return None
    figure = _number(memory.get('available'))
    return None if figure is None else int(figure)


def _flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return {'1': True, '0': False}.get(str(value))


def _tags(value: Any) -> tuple[str, ...]:
    return tuple(tag for tag in re.split(r'[;,\s]+', value) if tag) if isinstance(value, str) else ()


def _mapping(data: Any) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise Unavailable('Proxmox sent an answer in an unknown form.')
    return data


def _rows(data: Any) -> list[Mapping[str, Any]]:
    """A list that cannot be read completely is not a shorter list."""
    if not isinstance(data, list) or not all(isinstance(row, Mapping) for row in data):
        raise Unavailable('Proxmox sent a list in an unknown form.')
    return data


def _device_votes(state: Mapping[str, Any], node_votes: int) -> tuple[int, int] | None:
    """Votes a quorum device is expected to have and has now. Nothing is reported without one.
    Proxmox does not tell the votes, but they follow from the algorithm."""
    if not state:
        return 0, 0
    algorithm = state.get('Algorithm')
    if algorithm == 'Fifty-Fifty split':
        votes = 1                   # the only number this algorithm allows
    elif algorithm in {'LMS', '2 Node LMS'}:
        votes = node_votes - 1      # Corosync's default, which this algorithm needs
    else:
        return None
    return votes, votes if state.get('State') == 'Connected' else 0


def _parse_upid(upid: str) -> Mapping[str, str]:
    found = _UPID.fullmatch(upid)
    if not found:
        raise Unavailable('Proxmox sent something that is not a task id.')
    return found.groupdict()


def _task(upid: str, *, running: bool, result: str, ended: float | None = None) -> Task:
    """Kind, guest, owner and start come from the id itself, which always names the token."""
    parts = _parse_upid(upid)
    return Task(upid, parts['type'], parts['id'], parts['user'], float(int(parts['start'], 16)),
                running, result, ended)


def _latest_start(task: Task, booted_at: float, now: float) -> float:
    """When a task may have started, by the clock of the controller. The clock of the host can be
    hours off after a boot and jump when it is corrected. Its uptime does not, and the id of a task
    holds that too. For a task from an earlier boot this gives nonsense, so it is not believed if it
    lies in the future or further off than any plausible clock error."""
    by_uptime = booted_at + int(_parse_upid(task.upid)['ticks'], 16) / TICKS_PER_S
    believed = by_uptime <= now + CLOCK_MARGIN_S and abs(by_uptime - task.started) <= CLOCK_ERROR_S
    return max(task.started, by_uptime) if believed else task.started


def _started(what: str, answer: Any) -> str:
    if not isinstance(answer, str) or not _UPID.fullmatch(answer):
        raise Unavailable(f'Proxmox accepted the request to {what} but did not name a task.')
    return answer


def _task_row(task: Task) -> Mapping[str, Any]:
    return {'upid': task.upid, 'type': task.type, 'id': task.id, 'user': task.user,
            'starttime': task.started}


def _storage(name: str) -> str:
    if not _STORAGE.fullmatch(name):
        raise BadConfig(f'"{name}" cannot be the name of a Proxmox storage.')
    return name


def _escaped(text: str) -> str:
    """Percent-encoding for one segment of a path."""
    return ''.join(char if char.isascii() and (char.isalnum() or char in '-._~')
                   else ''.join(f'%{byte:02X}' for byte in char.encode()) for char in text)
