"""While the host sleeps, watch the cluster of its Proxmox members, and wake the host when the
cluster has lost its quorum and the host's vote would bring it back.

The watch is a part like the others: the engine asks it in every phase, and it acts only while the
host is asleep and the engine has proven its power off. A host asleep on plan is expected to be
unreachable; the same unreachability while its power is unknown is a reported problem, not sleep,
and the watch keeps out of it. It reads the cluster itself, through an always-on API endpoint,
because the engine does not ask the API of a host it has proven off. A failed read is a fault and
never a wake, and nothing here ever changes the cluster or its votes.

While the host is awake the watch only notes whether the host is in a cluster at all. A host that
stands alone has no other member to ask while it sleeps, so the watch leaves it alone.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from . import holds
from .config import ClusterConfig
from .holds import WakeLimits
from .model import Blocker, HostnapError, Kind, Phase, Power, Refused
from .parts import Look
from .ports import Clock
from .pve import Cluster, PveClient
from .store import Store, Tx

WATCH = 'cluster-watch'      # the durable record of this part, in the meta table
SOURCE = 'cluster'           # the source of the demand this part raises
SHORT = 'cluster-short'      # the alert while the cluster is short and the host cannot help
REASON = 'the cluster lost its quorum'


@dataclass(frozen=True)
class _Record:
    """What the watch remembers between looks and between restarts. Bounded: three small fields."""
    streak: int = 0        # looks in a row that confirmed the short quorum
    short: bool = False    # the owner has been told that the cluster is short
    held: bool = False     # the owner has been told that automatic wakes are held back
    clustered: bool | None = None    # what the host said while it was awake; None before that

    def saved(self) -> dict[str, object]:
        return {'streak': self.streak, 'short': self.short, 'held': self.held,
                'clustered': self.clustered}


class ClusterWatch:
    """Watches the cluster while the host sleeps and wakes it when its vote would restore quorum.

    The demand is the only way to wake the host, and it is saved before any effect, so a crash
    between the two cannot buy a second wake. The guards of ``holds.demand`` — the cooldown and
    the automatic budget — are the engine's own, shared by all automatic wakes.
    """

    name = 'cluster-watch'

    def __init__(self, cluster_config: ClusterConfig, store: Store, clock: Clock, pve: PveClient,
                 limits: WakeLimits) -> None:
        self._config = cluster_config
        self._store = store
        self._clock = clock
        self._pve = pve
        self._limits = limits

    def blockers(self, look: Look) -> list[Blocker]:
        """The whole watch. It acts only while the host sleeps and its power is proven off; in the
        awake phases the cluster belongs to the probes, and unknown power to the engine's watch."""
        if not self._config.watch:
            return []
        if look.phase is Phase.AWAKE:
            self._note_membership(look)
            return []
        if look.phase is not Phase.ASLEEP or look.view.power is not Power.OFF:
            return []
        with self._store.read() as tx:
            if self._record(tx).clustered is False:
                return []      # a host that stands alone has no cluster to watch
            if holds.waiting(tx):
                return []      # the host is about to be woken, and a look would only delay that
        pve = self._pve.limited()
        try:
            return self._look(pve)
        finally:
            self._pve.keep(pve)

    def _look(self, pve: PveClient) -> list[Blocker]:
        try:
            cluster = pve.cluster()
        except HostnapError as problem:
            return self._fault(f'The state of the cluster cannot be read while {self._pve.node} '
                               f'sleeps: {problem} The watch needs a member that stays on among the '
                               'endpoints of [host.proxmox].')
        if not cluster.clustered:
            return []          # a standalone host is never watched
        if cluster.quorate is None:
            return self._fault('The cluster does not say whether it has its quorum.')
        if cluster.quorate:
            self._settle()
            return []
        try:
            regain = pve.would_regain_quorum_with_host(cluster)
        except HostnapError as problem:
            return self._fault(f'The votes of the cluster cannot be read: {problem}')
        if regain is None:
            return self._fault('The votes of the cluster were not understood.')
        if not regain:
            self._alert_short(cluster)
            return []
        self._confirm()
        return []

    def step(self, look: Look) -> bool:
        return False

    # --- what the watch remembers ----------------------------------------------------------------

    def _note_membership(self, look: Look) -> None:
        """While the host is awake it says itself whether it is in a cluster, and what the watch
        counted during the last sleep is over: the alerts of that sleep ended with it. Saved only
        when something changes, so an awake host costs the store nothing."""
        cluster = getattr(look.view, 'cluster', None)
        with self._store.read() as tx:
            record = self._record(tx)
        clustered = cluster.clustered if isinstance(cluster, Cluster) else record.clustered
        fresh = _Record(clustered=clustered)
        if fresh == record:
            return
        with self._store.tx() as tx:
            tx.put(WATCH, fresh.saved())

    def _fault(self, reason: str) -> list[Blocker]:
        """A read that failed is a fault, never a wake. It also ends the streak: only looks that
        confirm the short quorum count, and a look that could not tell nothing."""
        with self._store.tx() as tx:
            record = self._record(tx)
            if record.streak:
                tx.put(WATCH, replace(record, streak=0).saved())
        return [Blocker(Kind.FAULT, WATCH, reason)]

    def _settle(self) -> None:
        """The cluster has its quorum again: the streak ends and the alert ends with it."""
        with self._store.tx() as tx:
            record = self._record(tx)
            if not (record.streak or record.short or record.held):
                return
            if record.short:
                tx.event('fault-cleared', 'This is over: the cluster has its quorum again.',
                         {'key': SHORT})
            tx.put(WATCH, replace(record, streak=0, short=False, held=False).saved())

    def _alert_short(self, cluster: Cluster) -> None:
        """The host's vote would not bring the quorum back, so a wake would not fix anything.
        Tell the owner once, and never demand a wake that cannot help."""
        offline = [member.name for member in cluster.members
                   if member.name != self._pve.node and member.online is False]
        with self._store.tx() as tx:
            record = self._record(tx)
            if record.short:
                # Told already. The look still confirmed nothing, so a streak begins again.
                if record.streak:
                    tx.put(WATCH, replace(record, streak=0).saved())
                return
            who = f': {", ".join(offline)} is offline.' if offline else '.'
            tx.event(SHORT, f'{self._pve.node} is asleep. The cluster has lost its quorum, and '
                     f'waking {self._pve.node} would not bring it back{who}',
                     {'key': SHORT, 'offline': offline})
            tx.put(WATCH, replace(record, streak=0, short=True, held=False).saved())

    def _confirm(self) -> None:
        """One more look that confirms the short quorum. After the streak the watch demands a
        wake, unless one of this source is already waiting."""
        with self._store.tx() as tx:
            record = self._record(tx)
            streak = min(record.streak + 1, self._config.confirmations)
            held, short = record.held, record.short
            if streak >= self._config.confirmations:
                if short:
                    # The verdict changed and held for the whole streak: a wake can fix it now.
                    # Not at the first look that says so, or members that come and go would
                    # raise this alert and end it again at every look.
                    tx.event('fault-cleared', 'This is over: waking the host would bring its '
                             'quorum back.', {'key': SHORT})
                    short = False
                if not self._waiting(tx):
                    try:
                        holds.demand(tx, SOURCE, REASON, explicit=False, limits=self._limits)
                        held = False
                    except Refused as why:
                        # The cooldown after a wake is over in minutes and is no news. The
                        # daily limit lasts for hours, and the owner hears of it once.
                        if not held and holds.budget_spent(tx, self._limits):
                            tx.event('wake-budget', f'hostnap would wake {self._pve.node} for '
                                     f'its cluster, but not yet. {why}', {'key': 'wake-budget'})
                            held = True
            tx.put(WATCH, replace(record, streak=streak, short=short, held=held).saved())

    @staticmethod
    def _waiting(tx: Tx) -> bool:
        return any(one.source == SOURCE for one in holds.waiting(tx))

    def _record(self, tx: Tx) -> _Record:
        """What was saved. A record of another version, or a damaged one, counts as nothing."""
        saved = tx.get(WATCH)
        if not isinstance(saved, dict):
            return _Record()
        streak, clustered = saved.get('streak', 0), saved.get('clustered')
        if type(streak) is not int or streak < 0 or clustered not in (None, True, False):
            return _Record()
        return _Record(streak, saved.get('short') is True, saved.get('held') is True, clustered)
