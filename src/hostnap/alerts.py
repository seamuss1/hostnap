"""Which events reach a person, and when.

``Alerts`` reads the event table behind the engine's back and at its own pace: sending takes time
and can fail, and no decision may wait for it. An event is taken off the list only after its
message was sent, so a crash repeats a message and never loses one.

An alert opens an episode under a key, for example one guest that does not shut down. While the
episode is open the same trouble is not reported again, except once a day as a reminder and when the
event says ``final``: hostnap has given up and leaves it to the owner. When it is over, one message
says so. Some alerts are single facts with no end, such as a missed wake.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, fields, replace
from typing import TYPE_CHECKING, Any

from .model import HostnapError, Phase, Power
from .ports import Notifier
from .store import DAY_S, Event, Severity, Store, Tx

if TYPE_CHECKING:
    from .engine import Snapshot

log = logging.getLogger('hostnap')

POLL_S = 15.0                           # between two looks at the event table
RETRY_S = (60.0, 300.0, 900.0)          # after a message could not be sent, the last one repeating
SAME_TEXT_S = 3600.0                    # a fact that is repeated word for word is not news
BATCH = 200
_STATE = 'alerts'

# What an alert says in its subject, after the name of the host. Every cause of severity "alert"
# has its line here.
HEADLINES = {
    'drain-failed': 'could not go to sleep',
    'power-off-slow': 'hangs while shutting down',
    'sleep-limit': 'has slept too often today',
    'wake-failed': 'did not wake up',
    'not-joined': 'is on but not in its cluster',
    'cluster-short': 'its cluster has lost its quorum',
    'guest-start-failed': 'came back without a guest',
    'guest-stop-failed': 'a guest still runs after its claim',
    'awake-long': 'is on without being used',
    'hold-long': 'has been kept on for long',
    'hook-failed': 'a program of yours failed',
    'fault-tolerated': 'something is broken',
    'power-unknown': 'on or off is not known',
    'unexpected-off': 'switched off unexpectedly',
    'tick-failed': 'hostnap itself has a problem',
    'drill-failed': 'the drill failed',
    'wake-budget': 'was woken too often today',
    'pause-reminder': 'sleeping is still paused',
    'window-partial': 'not every backup was made',
    'window-failed': 'no backup was made',
    'window-abandoned': 'a backup window was given up',
    'window-missed': 'a backup window did not open',
    'job-lost': 'lost sight of a backup',
    'front-disabled': 'a wake front is out of service',
    'schedule-missed': 'missed a scheduled wake',
    'clock-waits': 'set times wait for the clock',
    'store-replaced': 'hostnap lost its records',
    'store-unwritable': 'hostnap cannot write to its disk',
    'answer-failed': 'cannot answer for its addresses',
}

# Alerts that last, and the events that end them whatever their key. All of them also end with a
# 'fault-cleared' or, for guests, a 'guest-started' of the same key.
LASTING: dict[str, tuple[str, ...]] = {
    'drain-failed': ('asleep',),
    'power-off-slow': ('asleep', 'restored', 'awake'),
    'wake-failed': ('awake', 'external-on'),
    'not-joined': (),
    'cluster-short': ('awake', 'external-on'),
    'guest-start-failed': (),
    'guest-stop-failed': ('asleep',),
    'awake-long': ('asleep',),
    'hold-long': ('asleep',),
    'hook-failed': (),
    'fault-tolerated': (),
    'power-unknown': (),
    'tick-failed': (),
    'clock-waits': (),
    'store-unwritable': ('store-recovered',),
}
_ENDS_BY_KEY = frozenset({'fault-cleared', 'guest-started'})


@dataclass(frozen=True)
class Episode:
    """Trouble that a person was told of and that is not over yet."""
    key: str
    cause: str
    text: str
    since: float
    told_at: float
    final: bool = False       # hostnap does nothing more about it


@dataclass(frozen=True)
class _Message:
    subject: str
    text: str
    kind: str                 # 'alert' or 'clear'
    event: Event
    key: str


@dataclass(frozen=True)
class _State:
    """How far the events were read, and what is known to the person."""
    seq: int = 0
    open: Mapping[str, Mapping[str, Any]] | None = None     # key -> Episode without its key
    said: Mapping[str, float] | None = None                 # hash of a single fact -> when

    @staticmethod
    def load(tx: Tx) -> _State:
        """What another version saved and this one cannot read is dropped. If that is the position, the
        next message is about the next event: nobody wants the alerts of three months again."""
        saved, last = tx.get(_STATE, {}), tx.last_seq()
        if not isinstance(saved, dict):
            saved = {'seq': None}
        seq, said = saved.get('seq', 0), saved.get('said')
        state = _State(seq if isinstance(seq, int) else last, _episodes(saved.get('open')),
                       {fact: at for fact, at in said.items() if isinstance(at, int | float)}
                       if isinstance(said, dict) else {})
        # A new file can begin with lower numbers if the clock was wrong. Then all of it is new.
        return replace(state, seq=0) if last < state.seq else state

    def values(self) -> dict[str, Any]:
        return {'seq': self.seq, 'open': dict(self.open or {}), 'said': dict(self.said or {})}

    def save(self, tx: Tx) -> None:
        tx.put(_STATE, self.values())


class Alerts:
    """Reads events and tells a person. Runs on a thread of its own: ``deliver`` may block for as long
    as the notifier does. ``send_test`` and ``open`` may be called from any thread."""

    def __init__(self, store: Store, notifier: Notifier, host: str) -> None:
        self._store = store
        self._notifier = notifier
        self._host = host
        self._failures = 0

    def deliver(self) -> float:
        """Send all that is new, oldest first. Returns the seconds until the next call. Never raises:
        if the notifier fails, the message waits and everything behind it too. A failure here must not end
        the process, which can still put the host to sleep and wake it."""
        try:
            while self._deliver_batch():
                pass
        except HostnapError as error:
            log.warning('alerts wait: %s', error)
            return RETRY_S[0]
        except Exception as error:
            log.error('alerts wait: hostnap made a mistake (%s). Please report it.', type(error).__name__)
            return RETRY_S[0]
        return RETRY_S[min(self._failures, len(RETRY_S)) - 1] if self._failures else POLL_S

    def _deliver_batch(self) -> bool:
        """True if there may be more."""
        with self._store.read() as tx:
            saved, state = tx.get(_STATE, {}), _State.load(tx)
            events = tx.events_after(state.seq, BATCH)
        if not events:
            if saved != {} and saved != state.values():     # or a new position would be lost each time
                with self._store.tx() as tx:
                    state.save(tx)
            return False
        for event in events:
            state, messages = self._consider(state, event)
            for message in messages:
                if not self._send(message):
                    return False
            state = replace(state, seq=event.seq)
            if messages or event is events[-1]:
                with self._store.tx() as tx:
                    state.save(tx)
        return len(events) == BATCH

    def open(self) -> tuple[Episode, ...]:
        """What a person was told of and is not over, oldest first."""
        with self._store.read() as tx:
            episodes = _State.load(tx).open or {}
        found = [Episode(key, **values) for key, values in episodes.items()]
        return tuple(sorted(found, key=lambda one: one.since))

    def send_test(self, who: str) -> None:
        """Send a message now, so that the owner sees one arrive. Raises HostnapError if it cannot be
        sent."""
        text = f'This is a test that {who} asked for. Alerts of hostnap about {self._host} arrive here.'
        self._notifier.send(f'{self._host}: test message', text,
                            {'host': self._host, 'kind': 'test', 'cause': 'test', 'text': text})

    # --- deciding ---------------------------------------------------------------------------

    def _consider(self, state: _State, event: Event) -> tuple[_State, list[_Message]]:
        """The state after this event, and what has to be said about it."""
        episodes = dict(state.open or {})
        messages = []
        for key, episode in list(episodes.items()):
            by_key = event.cause in _ENDS_BY_KEY and _key(event) == key
            if by_key or event.cause in LASTING.get(episode['cause'], ()):
                del episodes[key]
                messages.append(self._message('clear', episode['cause'], event, key, _over(event, episode)))
        state = replace(state, open=episodes)
        if event.severity is not Severity.ALERT:
            return state, messages
        key = _key(event)
        if event.cause in LASTING:
            known = episodes.get(key)
            final = event.detail.get('final') is True
            if known is not None and event.at - known['told_at'] < DAY_S \
                    and (known.get('final') or not final):
                return state, messages
            since = event.at if known is None else known['since']
            episodes[key] = {'cause': event.cause, 'text': event.text, 'since': since, 'told_at': event.at,
                             'final': final}
        else:
            fact = hashlib.sha256(f'{event.cause}\n{event.text}'.encode()).hexdigest()[:16]
            said = {one: at for one, at in (state.said or {}).items() if 0 <= event.at - at < SAME_TEXT_S}
            if fact in said:
                return state, messages
            state = replace(state, said={**said, fact: event.at})
        messages.append(self._message('alert', event.cause, event, key, event.text))
        return state, messages

    def _message(self, kind: str, cause: str, event: Event, key: str, text: str) -> _Message:
        headline = HEADLINES.get(cause, cause.replace('-', ' '))
        subject = f'{self._host}: {"over: " if kind == "clear" else ""}{headline}'
        return _Message(subject, text, kind, event, key)

    # --- sending ----------------------------------------------------------------------------

    def _send(self, message: _Message) -> bool:
        event = message.event
        try:
            self._notifier.send(message.subject, message.text, {
                'host': self._host, 'kind': message.kind, 'cause': event.cause, 'key': message.key,
                'at': event.at, 'seq': event.seq, 'text': message.text, 'detail': dict(event.detail)})
        except Exception as error:
            self._failures += 1
            if self._failures == 1:
                why = str(error) if isinstance(error, HostnapError) else type(error).__name__
                with self._store.tx() as tx:
                    tx.event('notify-failed', f'An alert could not be sent. hostnap keeps trying. {why}')
            return False
        self._failures = 0
        return True


def _episodes(saved: Any) -> dict[str, Mapping[str, Any]]:
    """Without the fields that only another version of hostnap knows."""
    names = {one.name for one in fields(Episode)}
    found: dict[str, Mapping[str, Any]] = {}
    for key, values in saved.items() if isinstance(saved, dict) else ():
        with suppress(AttributeError, TypeError):
            known = {name: value for name, value in values.items() if name in names}
            Episode(key, **known)
            found[key] = known
    return found


def _key(event: Event) -> str:
    key = event.detail.get('key')
    if isinstance(key, str) and key:
        return key
    guest = event.detail.get('guest')
    return f'guest:{guest}' if guest and event.cause.startswith('guest-') else event.cause


def _over(event: Event, episode: Mapping[str, Any]) -> str:
    return event.text if event.cause == 'fault-cleared' else f'{event.text} Before: {episode["text"]}'


def heartbeat(snapshot: Snapshot, open_alerts: int = 0, *, current: bool = True) -> str:
    """For a monitor outside, in the text format of Prometheus. A dead hostnap cannot raise an alarm,
    so let the monitor do it when ``hostnap_last_tick_timestamp_seconds`` is older than some minutes.
    While that is fresh and ``hostnap_asleep_on_purpose`` is 1, the silence of the host is planned."""
    # The off observation and the completed shutdown belong to the same asleep phase.
    planned = current and snapshot.phase is Phase.ASLEEP and snapshot.power is Power.OFF \
        and snapshot.cause not in ('external', 'found') and not snapshot.last_failure \
        and snapshot.last_asleep == snapshot.since and snapshot.looked_at == snapshot.at \
        and snapshot.since <= snapshot.at
    values = [
        # A tick that failed saw nothing, so it must not keep an alarm quiet.
        ('last_tick_timestamp_seconds', 'When hostnap last looked at the host.', snapshot.looked_at or 0),
        ('asleep_on_purpose', 'Whether hostnap itself put the host to sleep.', int(planned)),
        ('open_alerts', 'Troubles that were reported and are not over.', open_alerts),
    ]
    if snapshot.next_wake is not None:
        values.append(('next_wake_timestamp_seconds', 'When the host is next to be woken by schedule.',
                       snapshot.next_wake.at))
    lines = []
    for name, text, value in values:
        lines += [f'# HELP hostnap_{name} {text}', f'# TYPE hostnap_{name} gauge', f'hostnap_{name} {value}']
    return '\n'.join(lines) + '\n'
