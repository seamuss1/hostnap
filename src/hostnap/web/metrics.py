"""``GET /metrics``: the state in the text format of Prometheus.

Names and labels stay as they are once released, because alarms are built on them. A value that is not
known is left out; one that means "never" is 0. Reasons, guests and people do not appear as labels:
there would be a new series for each of them.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping

from ..alerts import heartbeat
from ..client import Status
from ..engine import Snapshot
from ..model import Kind, Mode, Phase, Power

METRICS_TYPE = 'text/plain; version=0.0.4; charset=utf-8'

_Sample = tuple[Mapping[str, str], float]


def metrics(status: Status, snapshot: Snapshot) -> str:
    """Everything of ``alerts.heartbeat`` and what is worth a graph besides."""
    counting = Counter(one.kind for one in status.reasons if one.counts)
    claims = Counter(one.claim.state for one in status.claims)
    lines = [
        *_metric('build_info', 'The version of hostnap, always 1.', [({'version': status.version}, 1)]),
        *_metric('ticking', 'Whether hostnap still looks at the host.', _value(status.ticking)),
        *_metric('look_failed', 'Whether the last look failed, so that the rest may be out of date.',
                 _value(status.failing)),
        *_metric('phase', 'The phase of the host: 1 for the present one.',
                 _states('phase', Phase, status.phase)),
        *_metric('mode', 'Whether hostnap only observes or may switch the host off: 1 for the present mode.',
                 _states('mode', Mode, status.mode)),
        *_metric('power_state', 'Whether the host has power: 1 for what is known.',
                 _states('state', Power, status.power.state)),
        *_metric('power_watts', 'What the host draws, by its watt meter or management controller.',
                 _value(status.power.watts)),
        *_metric('idle_seconds', 'How long the host has been unused, 0 while it is used.',
                 _value(status.idle.for_s or 0)),
        *_metric('idle_needed_seconds', 'How long it must be unused before it goes to sleep.',
                 _value(status.idle.needed_s)),
        *_metric('blockers', 'Reasons that keep the host on, by kind.',
                 [({'kind': kind.value}, counting[kind]) for kind in Kind]),
        *_metric('faults_passed_over', 'Faults that lasted so long that they no longer keep the host on.',
                 _value(sum(not one.counts for one in status.reasons))),
        *_metric('sleeps_last_day', 'How often the host fell asleep within 24 hours.',
                 _value(status.sleeps_today)),
        *_metric('last_asleep_timestamp_seconds', 'When the host last fell asleep.',
                 _value(status.last_asleep)),
        *_metric('last_awake_timestamp_seconds', 'When the host last came up.', _value(status.last_awake)),
        *_metric('leases', 'Leases that keep the host on.',
                 _value(sum(one.kind == 'lease' for one in status.leases))),
        *_metric('paused', 'Whether somebody has paused sleeping.',
                 _value(any(one.kind == 'pause' for one in status.leases))),
        *_metric('claims', 'GPU claims by state.',
                 [({'state': state}, claims[state]) for state in ('queued', 'preparing', 'granted')]),
        *_metric('backup_windows_open', 'Backup windows that are open or have a run that is still watched.',
                 _value(len(status.backup.open))),
        *_metric('backup_last_success_timestamp_seconds',
                 'When all backups of a job last succeeded, 0 if that is not known.',
                 [({'window': one.window, 'job': one.job}, one.at or 0) for one in status.backup.last_good]),
        *_metric('front_up', 'Whether a wake front is listening.',
                 [({'front': one.name}, one.ok) for one in status.fronts]),
        *_metric('api_refused_connections', 'Connections to the API since its start that found no place.',
                 _value(status.refused_connections)),
    ]
    current = status.ticking and status.host == snapshot.host and snapshot.at <= status.now
    return heartbeat(snapshot, len(status.alerts), current=current) + '\n'.join(lines) + '\n'


def _value(value: float | None) -> list[_Sample]:
    return [] if value is None else [({}, value)]


def _states(label: str, states: Iterable[str], present: str) -> list[_Sample]:
    return [({label: str(state)}, state == present) for state in states]


def _metric(name: str, text: str, samples: Iterable[_Sample]) -> list[str]:
    """Nothing at all if there is no sample. Every value here can go down, so all are gauges."""
    written = [f'hostnap_{name}{_labels(labels)} {float(value):.15g}' for labels, value in samples]
    return [f'# HELP hostnap_{name} {text}', f'# TYPE hostnap_{name} gauge', *written] if written else []


def _labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ''
    return '{' + ','.join(f'{name}="{_escaped(value)}"' for name, value in labels.items()) + '}'


def _escaped(value: str) -> str:
    return value.replace('\\', r'\\').replace('"', r'\"').replace('\n', r'\n')
