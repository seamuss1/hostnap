"""One answer to "does the host have power?" out of several sources, each of which can be wrong.

``refresh()`` talks to the devices and may take as long as a slow BMC does; ``read()`` only
combines what is known and returns at once. Nothing here starts a thread or loads an old
reading: after a restart the panel knows nothing until it has looked, and Off has to be shown
twice again.

A BMC has been seen to report Off for a machine that was serving users, and a silent host may
just have lost its network. So Off needs a source that a drill has watched telling the truth in
both directions, and silence on the network, both twice. On needs only one sign.
"""
from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..model import BadConfig, Blocker, HostnapError, Kind, Power
from ..ports import Clock, Network, Reading
from .common import INCONCLUSIVE, Driver, explain, fingerprint

NETWORK = 'network'
FRESH_S = 150.0         # survives one missed reading at the slow pace of one a minute
API_FRESH_S = 30.0      # an answer from an earlier tick says nothing about now
SAME_BOOT_S = 30.0      # two boot times this close are one boot
LOGIN_PAUSE_S = 300.0   # repeating a wrong password locks accounts
LOGIN_FAILURES = frozenset({'login_refused', 'rate_limited'})
# An IPMI session that does not open can be a lost packet, a BMC that is starting, or a refused
# password. So after each further failure the next try waits longer.
SESSION_FAILURES = frozenset({'session_refused', 'no_session'})
SESSION_PAUSES_S = (0.0, 30.0, 60.0, 120.0, LOGIN_PAUSE_S)


@dataclass(frozen=True)
class ApiAnswer:
    """The node's own Proxmox API answered an authenticated request at ``at`` (wall clock).
    ``booted_at`` comes from the uptime in that answer."""
    at: float
    booted_at: float | None = None


@dataclass(frozen=True)
class PowerView:
    """What the panel makes of its sources. ``reason`` is a code for programs, ``text`` the same
    for people. ``findings`` are what is broken; they do not depend on ``power``."""
    at: float
    power: Power
    reason: str
    text: str
    watts: float | None = None
    changing: bool = False
    readings: tuple[Reading, ...] = ()
    findings: tuple[Blocker, ...] = ()

    @property
    def presumed_off(self) -> bool:
        """Off by silence alone. To be labelled wherever it is shown."""
        return self.reason == 'presumed_off'


class ProofStore(Protocol):
    """Keeps what drills have proven about the sources: one small JSON document."""

    def load_proofs(self) -> Mapping[str, Any]:
        """What was saved last, or an empty mapping."""

    def save_proofs(self, proofs: Mapping[str, Any]) -> None:
        """Replaces the document, durably."""


class NetworkProbe(Driver):
    """Ping and TCP ports of the host, as one source. It can show that the host is on; its
    silence alone never means off."""

    name = NETWORK
    label = 'the network probe'
    can_read = True

    def __init__(self, *, network: Network, clock: Clock, address: str, ports: Sequence[int]) -> None:
        super().__init__(clock, fingerprint('network', address, *ports))
        if not address:
            raise BadConfig('The power check needs the network address of the host.')
        self._network = network
        self._address = address
        self._ports = tuple(ports)

    def read(self) -> Reading:
        ping = self._network.ping(self._address)
        if ping:
            return self.reading(Power.ON, 'ping_answered')
        broken = ping is None
        for port in self._ports:
            answers = self._network.port_open(self._address, port)
            if answers:
                return self.reading(Power.ON, 'port_open')
            broken = broken or answers is None
        return self.reading(Power.UNKNOWN, 'probe_broken' if broken else 'silent')


class _Track:
    """What one source has said lately. A failed reading is no news: it neither replaces the
    last answer nor breaks a series. Ages follow the monotonic clock, so that a step of the wall
    clock cannot make an old answer look new."""

    def __init__(self, source: Driver, now: float, confirm_s: float) -> None:
        self.source = source
        self._confirm_s = confirm_s
        self.busy = threading.Lock()
        self.created = now
        self.latest: Reading | None = None     # the last attempt, failed or not
        self.answer: Reading | None = None     # the last one that said something
        self.asked_at = 0.0                    # when that answer was asked for ...
        self.answered_at = 0.0                 # ... and had arrived
        self.settled_at = -math.inf            # when the last one was asked for that said on or off
        self.quiet_since: float | None = None  # first of an unbroken series of "off" or "silent"
        self._quiet: deque[float] = deque()    # that series, as far back as Off needs it
        self._session_failures = 0
        self.paused_until = -math.inf

    def record(self, reading: Reading, asked_at: float, answered_at: float) -> None:
        self.latest = reading
        self.paused_until = answered_at + self._pause_s(reading.reason)
        if reading.power is Power.UNKNOWN and reading.reason not in INCONCLUSIVE:
            return
        self._session_failures = 0
        quiet = reading.power is Power.OFF or reading.reason == 'silent'
        if reading.power is not Power.UNKNOWN or quiet:   # silence is all a network probe can say
            self.settled_at = asked_at
        if not quiet or asked_at - self.asked_at > FRESH_S:
            self.quiet_since = None
            self._quiet.clear()
        if quiet:
            self._remember_quiet(asked_at)
        self.answer, self.asked_at, self.answered_at = reading, asked_at, answered_at

    def _pause_s(self, reason: str) -> float:
        """How long to leave the source alone after this reading."""
        if reason in LOGIN_FAILURES:
            return LOGIN_PAUSE_S
        if reason not in SESSION_FAILURES:
            return 0.0
        self._session_failures += 1
        if reason == 'session_refused' and self.answer is None:
            return LOGIN_PAUSE_S   # it is alive and has never accepted this login
        return SESSION_PAUSES_S[min(self._session_failures, len(SESSION_PAUSES_S)) - 1]

    def _remember_quiet(self, at: float) -> None:
        if self.quiet_since is None:
            self.quiet_since = at
        self._quiet.append(at)
        while len(self._quiet) > 1 and at - self._quiet[1] >= self._confirm_s:
            self._quiet.popleft()

    def fresh(self, now: float) -> Reading | None:
        return self.answer if self.answer is not None and now - self.asked_at <= FRESH_S else None

    def settled(self, now: float) -> bool:
        """Whether it has lately said something that can be used, not only answered."""
        return now - self.settled_at <= FRESH_S

    def quiet_for(self) -> float:
        """How long the unbroken series lasts, from its first to its last sample."""
        return 0.0 if self.quiet_since is None else self.asked_at - self.quiet_since

    def confirms(self, other: _Track) -> bool:
        """Whether this one was quiet twice, long enough apart, while the other one was quiet too.
        What it said while the other still showed a sign of life does not count."""
        if other.quiet_since is None or not self._quiet:
            return False
        first = next((at for at in self._quiet if at >= other.quiet_since), math.inf)
        return self._quiet[-1] - first >= self._confirm_s


class PowerPanel:
    """All that hostnap knows about, and can do to, the power of one host."""

    def __init__(self, *, driver: Driver, network: Network, clock: Clock, proofs: ProofStore,
                 address: str, ports: Sequence[int] = (8006,), meter: Driver | None = None,
                 off_confirm_s: float = 10.0, presumed_off: bool = False,
                 presumed_off_after_s: float = 180.0) -> None:
        """``address`` and ``ports`` are the host's own and must never be answered by anything
        else while the host is off. ``off_confirm_s`` lies between the first and the last of the
        samples that prove Off. ``presumed_off`` lets silence after hostnap's own shutdown count
        as Off; it is for hosts whose power nothing can read, and has no effect on others."""
        self.driver = driver
        self.meter = meter
        self._clock = clock
        self._store = proofs
        self._lock = threading.Lock()     # never held while anything is asked or saved
        self._saving = threading.Lock()   # one save at a time, so that the newest one is the last
        self._unsaved = False
        self._confirm_s = off_confirm_s
        self._presume_after_s = presumed_off_after_s
        now = clock.monotonic()
        self.probe = NetworkProbe(network=network, clock=clock, address=address, ports=ports)
        self._network = _Track(self.probe, now, off_confirm_s)
        self._sources = [_Track(source, now, off_confirm_s) for source in (driver, meter)
                         if source and source.can_read]
        self._presumes = presumed_off and not self._sources
        self._tracks = {track.source.name: track for track in (*self._sources, self._network)}
        self._proofs = _load_proofs(proofs)
        # A drill counts only for the configuration it was made with.
        self.fingerprint = fingerprint(driver.identity, meter.identity if meter else '',
                                       self.probe.identity)

    # --- talking to the devices -------------------------------------------------------------

    @property
    def names(self) -> tuple[str, ...]:
        """What ``refresh`` can be asked for; one poller each keeps a slow BMC from delaying
        the others."""
        return tuple(self._tracks)

    def refresh(self, name: str = '', *, insist: bool = False) -> None:
        """Ask one source, or all one after the other. Blocks as long as they take. After a
        refused login the source is left alone for a while, unless a person insists."""
        for track in [self._tracks[name]] if name else self._tracks.values():
            with track.busy:
                asked_at = self._clock.monotonic()
                if asked_at < track.paused_until and not insist:
                    continue
                reading = track.source.read()
                with self._lock:
                    track.record(reading, asked_at, self._clock.monotonic())

    def turn_on(self) -> None:
        """Safe to repeat and harmless when the host is on. Blocks for one time limit of the driver
        at most, however many requests it takes."""
        self.driver.turn_on()

    def soft_off(self) -> None:
        """Ask the operating system to shut down through the BMC. Blocks as ``turn_on`` does."""
        self.driver.soft_off()

    # --- the answer -------------------------------------------------------------------------

    def read(self, api: ApiAnswer | None = None, *, shutdown_accepted_at: float | None = None,
             drill: bool = False) -> PowerView:
        """Combine what is known, without asking any device. Not to be called inside a store
        transaction: catching a source in a lie is saved at once. If that fails it is a finding,
        the source is distrusted all the same, and the next call saves again.

        ``api``: the node's answer from the present tick, if there was one.
        ``shutdown_accepted_at``: when the host accepted hostnap's own shutdown (wall clock),
        for as long as nothing has switched it on since. Allows ``presumed_off``.
        ``drill``: a drill is running, so a source that told the truth while the host was on is
        believed when it says off after the drill's own shutdown.
        """
        now, wall = self._clock.monotonic(), self._clock.now()
        if api is not None and not -1 <= wall - api.at <= API_FRESH_S:
            api = None
        elapsed = None if shutdown_accepted_at is None else wall - shutdown_accepted_at
        if elapsed is not None and not math.isfinite(elapsed):
            elapsed = None
        with self._lock:
            caught = self._catch_liars(api, now, wall)
            power, reason = self._judge(api, now, elapsed, drill and elapsed is not None)
            readings = tuple(track.latest for track in self._tracks.values() if track.latest)
            current = [reading for track in self._tracks.values() if (reading := track.fresh(now))]
            text = self._sentence(reason, current)
            findings = self._findings(reason, text, caught, now)
        if not self._save_lies():
            findings += (Blocker(Kind.FAULT, 'power-unsaved', 'hostnap could not save which power source '
                                 'it no longer believes. It tries again at the next look.'),)
        return PowerView(
            at=wall, power=power, reason=reason, text=text, readings=readings, findings=findings,
            watts=next((reading.watts for reading in current if reading.watts is not None), None),
            changing=any(reading.changing for reading in current))

    def _judge(self, api: ApiAnswer | None, now: float, since_shutdown: float | None,
               drill: bool) -> tuple[Power, str]:
        if api is not None:
            return Power.ON, 'api'
        fresh = [(track, reading) for track in self._sources if (reading := track.fresh(now))]
        network = self._network.fresh(now)
        off = [track for track, reading in fresh if reading.power is Power.OFF and not self._lied(track)]
        source_on = any(reading.power is Power.ON for _, reading in fresh)
        network_on = network is not None and network.power is Power.ON
        if off and (source_on or network_on):
            return Power.UNKNOWN, 'disagree'
        if source_on:
            return Power.ON, 'source_on'
        if network_on:
            return Power.ON, 'network_answers'
        if any(reading.changing for _, reading in fresh):
            return Power.UNKNOWN, 'changing'
        if network is None:
            return Power.UNKNOWN, 'network_unread'
        if off:
            return self._judge_off(off, drill)
        if self._presumes and since_shutdown is not None:
            silent = min(self._network.quiet_for(), since_shutdown - (now - self._network.asked_at))
            if silent >= self._presume_after_s:
                return Power.OFF, 'presumed_off'
            return Power.UNKNOWN, 'confirming'
        return Power.UNKNOWN, 'silent'

    def _judge_off(self, off: Sequence[_Track], drill: bool) -> tuple[Power, str]:
        proven = [track for track in off if self._proven(track)]
        trusted = proven or [track for track in off if drill and 'on' in self._proof(track)]
        if not trusted:
            return Power.UNKNOWN, 'unproven'
        if not any(track.confirms(self._network) and self._network.confirms(track) for track in trusted):
            return Power.UNKNOWN, 'confirming'
        return Power.OFF, 'proven_off' if proven else 'drill_off'

    def _sentence(self, reason: str, current: Sequence[Reading]) -> str:
        def named(power: Power) -> str:
            return ' and '.join(self._label(reading.source) for reading in current if reading.power is power)

        sentences = {
            'api': 'The host is on: its Proxmox API answers.',
            'source_on': f'The host is on, according to {named(Power.ON)}.',
            'network_answers': 'The host is on: it answers on the network.',
            'disagree': f'The signals contradict each other: the host is off according to '
                        f'{named(Power.OFF)}, but on according to {named(Power.ON)}.',
            'changing': 'The host is just switching on or off.',
            'network_unread': 'It is not known whether the host is on: the network probe has not run.',
            'unproven': f'The host is off according to {named(Power.OFF)}, but no drill has '
                        'proven yet that this can be believed.',
            'confirming': 'The first reading says off. hostnap reads once more before it believes it.',
            'proven_off': f'The host is off according to {named(Power.OFF)}, and silent on the network.',
            'drill_off': f'The host is off according to {named(Power.OFF)}, and silent on the network.',
            'presumed_off': 'The host is presumed off: it accepted the shutdown and has been silent since.',
            'silent': 'The host is silent on the network, but nothing confirms that it is off.',
        }
        return sentences[reason]

    # --- proof ------------------------------------------------------------------------------

    @property
    def proven(self) -> tuple[str, ...]:
        """The sources whose "off" is believed."""
        return tuple(track.source.name for track in self._sources if self._proven(track))

    @property
    def can_tell_off(self) -> bool:
        """Whether a sleep could be recognised as finished if it began now. False before the first
        drill, after a change of the power configuration, once the only proven source has been
        wrong, and while no proven source or no network probe gives usable answers."""
        now = self._clock.monotonic()
        with self._lock:
            return self._network.settled(now) and (self._presumes or any(
                self._proven(track) and track.settled(now) for track in self._sources))

    def testify(self, truth: Power) -> tuple[str, ...]:
        """For the drill, when it knows the state from elsewhere: ON while the node's API answers
        and all sources were just refreshed, OFF once ``read(drill=True)`` has said so. Records
        which sources told the truth and returns their names. A source is proven after both.
        If it cannot be saved this raises, and nothing counts as recorded."""
        with self._saving:
            with self._lock:
                before = self._proofs
                after, truthful = self._witnessed(truth)
            self._store.save_proofs(after)
            with self._lock:
                # A lie that was caught during the save is not in ``after``, and must not get lost.
                caught = {name: proof for name, proof in self._proofs.items()
                          if before.get(name) is not proof}
                self._proofs = {**after, **caught}
                self._unsaved = bool(caught)
        return truthful

    def _witnessed(self, truth: Power) -> tuple[dict[str, dict[str, Any]], tuple[str, ...]]:
        """The proofs as they are once ``truth`` is held against the present readings, and the
        sources that agree with it."""
        proofs, truthful = dict(self._proofs), []
        now = self._clock.monotonic()
        for track in self._sources:
            reading, name = track.fresh(now), track.source.name
            if reading is None or reading.power is Power.UNKNOWN:
                continue
            proof = {} if self._lied(track) and truth is Power.ON else self._proof(track)
            if reading.power is not truth:
                proofs[name] = {'identity': track.source.identity}
            elif truth is Power.ON or 'on' in proof:
                proofs[name] = {**proof, 'identity': track.source.identity, truth.value: self._clock.now()}
                truthful.append(name)
        return proofs, tuple(truthful)

    def _save_lies(self) -> bool:
        """Save the sources that lost their proof, if that is still to be done. False if it failed."""
        if not self._unsaved or not self._saving.acquire(blocking=False):
            return True   # nothing to do, or another thread is at it and the next call looks again
        try:
            proofs = self._proofs
            self._store.save_proofs(proofs)
            with self._lock:
                self._unsaved = self._proofs is not proofs
        except HostnapError:
            return False
        finally:
            self._saving.release()
        return True

    def _proof(self, track: _Track) -> dict[str, Any]:
        """What is known about this source as it is configured now."""
        proof = self._proofs.get(track.source.name, {})
        return proof if proof.get('identity') == track.source.identity else {}

    def _proven(self, track: _Track) -> bool:
        proof = self._proof(track)
        return 'on' in proof and 'off' in proof and 'lied' not in proof

    def _lied(self, track: _Track) -> bool:
        return 'lied' in self._proof(track)

    def _catch_liars(self, api: ApiAnswer | None, now: float, wall: float) -> set[str]:
        """Sources that said off during a boot that the API shows to be still running. Once is
        reported; a second time, a while later, takes away the source's right to say off."""
        caught: set[str] = set()
        if api is None or api.booted_at is None or not math.isfinite(api.booted_at):
            return caught
        up_since = now - (wall - api.booted_at) + SAME_BOOT_S
        up_until = now - (wall - api.at)
        for track in self._sources:
            reading = track.fresh(now)
            if reading is None or reading.power is not Power.OFF or track.quiet_since is None:
                continue
            if track.asked_at < up_since or track.answered_at > up_until:
                continue
            caught.add(track.source.name)
            in_this_boot = track.asked_at - max(track.quiet_since, up_since)
            if in_this_boot >= self._confirm_s and not self._lied(track):
                lie = {'identity': track.source.identity, 'lied': wall}
                self._proofs, self._unsaved = {**self._proofs, track.source.name: lie}, True
        return caught

    # --- what is broken ---------------------------------------------------------------------

    def _findings(self, reason: str, text: str, caught: set[str], now: float) -> tuple[Blocker, ...]:
        found = []
        if reason == 'disagree':
            found.append(Blocker(Kind.FAULT, 'power-disagree', text))
        for track in self._tracks.values():
            name = track.source.name
            reading = track.fresh(now)
            if reading is None:
                failed = track.latest is not None and track.latest is not track.answer
                if failed or now - max(track.created, track.asked_at) > FRESH_S:
                    code = track.latest.reason if failed and track.latest else 'not_read'
                    # A first read that fails may be a lost packet. A refused login is an answer.
                    settling = track.answer is None and now - track.created <= FRESH_S \
                        and code not in LOGIN_FAILURES
                    found.append(self._fault('power-source', name, code, settling=settling))
            elif reading.reason == 'plug_off':
                found.append(self._fault('power-plug', name, 'plug_off'))
            elif not track.settled(now) and now - track.created > FRESH_S:
                found.append(self._fault('power-source', name, reading.reason))
        for track in self._sources:
            if self._lied(track):
                found.append(self._fault('power-wrong', track.source.name, 'distrusted'))
            elif track.source.name in caught:
                found.append(self._fault('power-wrong', track.source.name, 'contradicted'))
        return tuple(found)

    def _fault(self, key: str, name: str, code: str, *, settling: bool = False) -> Blocker:
        text, hint = explain(self._label(name), code)
        return Blocker(Kind.FAULT, f'{key}:{name}', f'{text}. {hint}'.strip(),
                       {'source': name, 'reason': code, **({'settling': True} if settling else {})})

    def _label(self, name: str) -> str:
        return self._tracks[name].source.label


def _load_proofs(store: ProofStore) -> dict[str, dict[str, Any]]:
    """Anything unexpected in the store counts as "not proven"."""
    saved = store.load_proofs()
    if not isinstance(saved, Mapping):
        return {}
    return {str(name): dict(proof) for name, proof in saved.items() if isinstance(proof, Mapping)}
