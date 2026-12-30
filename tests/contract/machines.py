"""The same steps against a real machine and against the simulated one.

A scenario talks to a ``Machine``. ``RealMachine`` is the container "target"; ``SimulatedMachine`` is
the one that hostnap's own tests use (``hostnap.sim``). Both write down every answer in the same words,
so that the two records can be compared.
"""
from __future__ import annotations

import shlex
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from hostnap.model import HostnapError, Unavailable
from hostnap.remote import Handle, RemoteHost, Run, RunState, SshTarget
from hostnap.sim.ipmi import SimRunner
from hostnap.sim.labs import small_lab
from hostnap.sim.systemd import Program, Service
from hostnap.system import ProcessRunner

KEY, KNOWN_HOSTS = '/contract/key', '/contract/known_hosts'
TARGET = SshTarget('target', 'target', 'root', KEY, KNOWN_HOSTS)
PROPERTIES = ('LoadState', 'ActiveState', 'SubState', 'Result', 'ExecMainCode', 'ExecMainStatus',
              'TasksCurrent', 'InvocationID', 'Job')
ENDS_WITHIN_S = 40.0


@dataclass(frozen=True)
class Work:
    """What a program on the machine does."""
    seconds: float = 3.0
    exit_code: int = 0
    child_s: float = 0.0        # it leaves a child behind that works for so long
    stubborn: bool = False      # it ignores the request to end


def outside(request: str) -> None:
    """Something that only the person at the machine can do: ``run.sh`` does it."""
    print(request, flush=True)
    answer = input()
    if answer != request:
        raise AssertionError(f'run.sh was asked to {request!r} and said {answer!r}')


def as_root(script: str, stdin: str = '') -> str:
    """On the real machine, beside the code that is tested."""
    done = subprocess.run(
        ['ssh', '-i', KEY, '-o', f'UserKnownHostsFile={KNOWN_HOSTS}', '-o', 'BatchMode=yes', '-o',
         'LogLevel=ERROR', '-o', 'ConnectTimeout=5', 'root@target', script],
        input=stdin, capture_output=True, text=True, timeout=60, check=False)
    if done.returncode != 0:
        raise AssertionError(f'{script!r} ended with {done.returncode}: {done.stderr}')
    return done.stdout


class Machine:
    """What is common to both. ``record`` holds one line for each answer."""

    host: RemoteHost
    boot_id: str
    poll_s: float

    def __init__(self, scenario: str) -> None:
        self.record: list[str] = []
        self.scenario = scenario
        self._names = 0

    # --- for each kind of machine

    def command(self, work: Work, name: str = 'work') -> list[str]:
        """Puts a program there and returns the command line for it."""
        raise NotImplementedError

    def service(self, work: Work, name: str = 'job', *, possible: bool = True, timer: bool = False,
                kind: str = 'oneshot') -> str:
        """The same as a service of a ``kind`` that ``Type=`` names. If it is not ``possible``, a condition
        in its unit file is not met. Written again, it changes what the next run does."""
        raise NotImplementedError

    def wait(self, seconds: float) -> None:
        raise NotImplementedError

    def somebody_starts(self, service: str) -> None:
        raise NotImplementedError

    def somebody_stops(self, service: str) -> None:
        raise NotImplementedError

    def restart(self) -> None:
        raise NotImplementedError

    # --- steps

    def attempt(self) -> str:
        self._names += 1
        return f'{self.scenario}-{self._names}'.replace('_', '-')

    def start(self, what: list[str] | str, *, limit_s: float = 60.0, stop_s: float = 1.0,
              attempt: str = '') -> Handle:
        name = attempt or self.attempt()
        if isinstance(what, list):
            handle = self.host.start_command(name, what, max_runtime_s=limit_s, stop_timeout_s=stop_s)
        else:
            handle = self.host.start_service(name, what, max_runtime_s=limit_s, stop_timeout_s=stop_s)
        self.record.append(f'start: {self._shown(handle.boot_id)}, service {handle.service or "none"}')
        return handle

    def see(self, handle: Handle, state: RunState, result: str = '', code: int | None = None) -> None:
        """Looks at a run and says what the answer has to be."""
        self._judge(self.host.look(handle), Run(state, '', code, result))
        self.record.append(f'    {self.raw(handle.unit)}')
        if handle.service:
            self.record.append(f'    {self.raw(handle.service)}')

    def _judge(self, found: Run, expected: Run) -> None:
        self.record.append(f'look: {found.state} {found.result or "-"} {found.exit_code} '
                           f'{self._shown(found.boot_id)}')

    def settle(self, handle: Handle) -> None:
        """Waits until nothing of the run is left."""
        waited = 0.0
        while self.host.look(handle).state is RunState.RUNNING:
            if waited >= ENDS_WITHIN_S:
                raise AssertionError(f'{handle.unit} runs without end: {self.raw(handle.unit)}')
            self.wait(self.poll_s)
            waited += self.poll_s

    def refused(self, step: Callable[[], object], kind: type[HostnapError]) -> None:
        """A step that must not be possible, and must say so."""
        try:
            step()
        except kind as error:
            sent = f' sent={error.sent} code={error.code}' if isinstance(error, Unavailable) else ''
            self.record.append(f'refused: {type(error).__name__}{sent}')
        else:
            raise AssertionError(f'no {kind.__name__}')

    def raw(self, unit: str) -> str:
        """What systemctl itself says, without what differs from run to run."""
        answer = self.host.ask(f'systemctl show --property={",".join(PROPERTIES)} {shlex.quote(unit)}').out
        shown = dict(line.split('=', 1) for line in answer.splitlines() if '=' in line)
        for key, word in (('InvocationID', 'SET'), ('Job', 'SET'), ('TasksCurrent', 'SOME')):
            if shown.get(key, '') not in ('', '0', '[not set]'):
                shown[key] = word
        if shown.get('TasksCurrent') == '0':    # for a moment after the last process, then "[not set]"
            shown['TasksCurrent'] = '[not set]'
        if shown.get('ExecMainCode') == '2':    # which signal it was, hostnap does not read
            shown['ExecMainStatus'] = 'SIGNAL'
        return ' '.join(f'{key}={shown[key]}' for key in PROPERTIES if key in shown)

    def _shown(self, boot_id: str) -> str:
        return 'same boot' if boot_id == self.boot_id else 'another boot'


class RealMachine(Machine):
    """The container next door."""
    poll_s = 0.2

    def __init__(self, scenario: str, user: str = 'root') -> None:
        super().__init__(scenario)
        self.host = RemoteHost(ProcessRunner(), replace(TARGET, user=user))
        self.boot_id = self.host.boot_id()

    def _judge(self, found: Run, expected: Run) -> None:
        super()._judge(found, expected)
        if replace(found, boot_id='') != expected:
            raise AssertionError(f'{found} is not {expected}')
        if found.ok != (expected == Run(RunState.ENDED, '', 0, 'success')):
            raise AssertionError(f'{found} is called {"good" if found.ok else "bad"}')

    def command(self, work: Work, name: str = 'work') -> list[str]:
        path = f'/usr/local/bin/{self.scenario}-{name}'
        lines = ['#!/bin/sh', f'echo x >> {self._ran(name)}', 'trap "" TERM' if work.stubborn else ':',
                 f'sleep {work.child_s} &' if work.child_s else ':', f'sleep {work.seconds}',
                 f'exit {work.exit_code}', '']
        # Not written over: the shell of an earlier run may still read from it.
        as_root(f'cat > {path}.new && chmod 0755 {path}.new && mv {path}.new {path}', '\n'.join(lines))
        return [path]

    def _ran(self, name: str) -> str:
        return f'/var/tmp/{self.scenario}-{name}'

    def runs(self, name: str = 'work') -> int:
        """How often the program was really started."""
        return len(as_root(f'cat {self._ran(name)} 2>/dev/null || true').split())

    def service(self, work: Work, name: str = 'job', *, possible: bool = True, timer: bool = False,
                kind: str = 'oneshot') -> str:
        unit = f'{self.scenario}-{name}'.replace('_', '-')
        # Without KillMode=process, systemd ends what a service leaves behind.
        self.unit_file(f'{unit}.service', f'''[Unit]
ConditionPathExists={'/' if possible else '/no/such/file'}
[Service]
Type={kind}
KillMode={'process' if work.child_s else 'control-group'}
ExecStart={self.command(work, name)[0]}
''')
        if timer:
            self.unit_file(f'{unit}.timer', '[Timer]\nOnCalendar=yearly\n')
            as_root(f'systemctl start {unit}.timer')
        return f'{unit}.service'

    @staticmethod
    def unit_file(name: str, text: str) -> None:
        as_root(f'cat > /etc/systemd/system/{shlex.quote(name)} && systemctl daemon-reload', text)

    def wait(self, seconds: float) -> None:
        time.sleep(seconds)

    def somebody_starts(self, service: str) -> None:
        as_root(f'systemctl start --no-block {service}')

    def somebody_stops(self, service: str) -> None:
        as_root(f'systemctl stop {service}')

    def restart(self, how: str = 'restart') -> None:
        outside(how)
        for _ in range(60):
            try:
                self.boot_id = self.host.boot_id()
                as_root('systemctl is-system-running --wait || true')
                return
            except Unavailable:
                time.sleep(0.5)
        raise AssertionError('The machine did not come back.')


class SimulatedMachine(Machine):
    """The one of the simulator, asked by the same code through its own ssh."""
    poll_s = 1.0

    def __init__(self, scenario: str) -> None:
        super().__init__(scenario)
        self._world = small_lab()
        self._nas = self._world.machines['nas']
        self.host = RemoteHost(SimRunner(self._world), replace(TARGET, address='192.0.2.51'))
        self.boot_id = self.host.boot_id()

    @staticmethod
    def _program(work: Work) -> Program:
        return Program(work.seconds, work.exit_code, child_s=max(0.0, work.child_s - work.seconds),
                       ignores_term=work.stubborn)

    def command(self, work: Work, name: str = 'work') -> list[str]:
        self._nas.programs[f'/usr/local/bin/{name}'] = self._program(work)
        return [f'/usr/local/bin/{name}']

    def service(self, work: Work, name: str = 'job', *, possible: bool = True, timer: bool = False,
                kind: str = 'oneshot') -> str:
        unit = f'{self.scenario}-{name}.service'.replace('_', '-')
        self._nas.services[unit] = Service(self._program(work), timer=timer, condition=possible, kind=kind)
        return unit

    def wait(self, seconds: float) -> None:
        self._world.advance(seconds)

    def somebody_starts(self, service: str) -> None:
        self._nas.start_service(service)

    def somebody_stops(self, service: str) -> None:
        self.host.ask(f'systemctl stop {service}')

    def restart(self) -> None:
        self._nas.reboot()
        self.boot_id = self.host.boot_id()
