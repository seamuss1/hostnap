"""Machines that hostnap reaches over SSH, with the parts of systemd that decide whether a
backup is known to have finished.

What is modelled because it misleads: a unit that succeeded is forgotten unless something keeps
it, and then answers with defaults that look like success; a unit kept after exit reads
``active (exited)``; a running oneshot is ``activating``; a child left in the control group is
work that still runs, even when the unit reads ``inactive``; ``systemctl show`` prints in its own
order; a reboot drops every transient unit.
"""
from __future__ import annotations

import hashlib
import math
import re
import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NoReturn

from .shell import Launcher, Output, Shell, Steps, Unsupported
from .truth import Actor, Event, Run, Truth

BOOT_ID_FILE = '/proc/sys/kernel/random/boot_id'
POLL_S = 1.0                # how often a blocking systemctl looks again
SIGKILL = 9
KILL_SIGNALS = {'SIGINT': 2, 'SIGUSR1': 10, 'SIGTERM': 15}     # that KillSignal= may name here
EXITED, KILLED = 1, 2       # the values of ExecMainCode

_REFERENCES = ('After', 'Before', 'BindsTo', 'Requires', 'Wants')
_KNOWN_SETTINGS = frozenset({
    *_REFERENCES, 'CPUWeight', 'CollectMode', 'Description', 'Environment', 'ExitType', 'Group',
    'IOSchedulingClass', 'IOWeight', 'KillMode', 'KillSignal', 'MemoryMax', 'Nice', 'NoNewPrivileges',
    'PrivateTmp', 'RemainAfterExit', 'RuntimeMaxSec', 'SendSIGKILL', 'StandardError', 'StandardInput',
    'StandardOutput', 'SuccessExitStatus', 'SyslogIdentifier', 'TasksAccounting', 'TimeoutStartSec',
    'TimeoutStopSec', 'Type', 'UMask', 'User', 'WorkingDirectory'})

_TIME_LIMITS = ('RuntimeMaxSec', 'TimeoutStartSec', 'TimeoutStopSec')


@dataclass
class Program:
    """What a command on a machine does. ``duration_s`` may be infinite."""
    duration_s: float = 60.0
    exit_code: int = 0
    output: str = ''
    child_s: float = 0.0        # a child outlives the main process by this long
    ignores_term: bool = False  # only SIGKILL ends it


@dataclass
class Service:
    """A unit file on the machine. An enabled timer is what makes systemd remember its result."""
    program: Program
    timer: bool = False
    condition: bool = True
    kind: str = 'oneshot'


@dataclass
class Unit:
    """A loaded unit and its present or last run."""
    name: str
    job: str
    settings: dict[str, str]
    transient: bool
    has_timer: bool             # an enabled timer refers to it and keeps it loaded
    actor: Actor
    invocation: str
    started: float
    active: str = 'activating'
    sub: str = 'start'
    result: str = 'success'
    code: int = 0
    status: int = 0
    main_pid: int = 0
    last_pid: int = 0
    ended: float | None = None
    children_until: float = 0.0
    abandoned: bool = False     # the stop timed out and nothing was killed: it still runs
    condition: bool = True
    program: Program | None = None
    run: Run | None = None
    process: _Process | None = None
    limit: Event | None = None

    @property
    def kind(self) -> str:
        return self.settings.get('Type', 'simple')

    @property
    def remains(self) -> bool:
        return self.settings.get('RemainAfterExit', 'no') in ('yes', 'true', '1', 'on')

    @property
    def kill_signal(self) -> int:
        """What asks it to stop."""
        name = self.settings.get('KillSignal', 'SIGTERM')
        return KILL_SIGNALS[name] if name in KILL_SIGNALS else _refuse(f'KillSignal={name}')

    @property
    def settled(self) -> bool:
        return self.active in ('inactive', 'failed')


class _Process:
    """Runs steps in the background, one event after the other."""

    def __init__(self, truth: Truth, steps: Steps, ended: Callable[[int], None]) -> None:
        self._truth, self._steps, self._ended = truth, steps, ended
        self._next: Event | None = None

    def step(self) -> None:
        try:
            delay = next(self._steps)
        except StopIteration as end:
            self._ended(int(end.value or 0))
            return
        if math.isfinite(delay):
            self._next = self._truth.after(delay, self.step)

    def kill(self) -> None:
        if self._next is not None:
            self._next.cancel()


class Machine:
    """One SSH target. Whether it is up, and which boot it is in, belongs to the caller: a guest
    lives and dies with its host."""

    def __init__(self, truth: Truth, name: str, address: str, *, place: str = 'elsewhere',
                 is_up: Callable[[], bool] = lambda: True,
                 booted_at: Callable[[], float] | None = None, port: int = 22) -> None:
        self.truth, self.name, self.address, self.place, self.port = truth, name, address, place, port
        self.is_up = is_up
        yesterday = truth.now - 86400.0
        self._booted_at = booted_at or (lambda: yesterday)
        self.programs: dict[str, Program] = {}
        self.services: dict[str, Service] = {}
        self.units: dict[str, Unit] = {}
        self.files: dict[str, str] = {}
        self.system_state = 'running'
        self.reachable = True           # False: no connection, although the machine may run
        self.refuses_login = False
        self.host_key_changed = False
        self._counter = 0
        self._reboots = 0

    # --- the machine

    @property
    def boot_id(self) -> str:
        """The kernel's boot id. It is new after every start of the machine or its system."""
        digest = hashlib.sha256(f'{self.name} {self.boot}'.encode()).hexdigest()
        return f'{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}'

    @property
    def boot(self) -> tuple[float, int]:
        """The same for as long as nothing in the machine has been restarted."""
        return self._booted_at(), self._reboots

    def halt(self) -> None:
        """The machine goes down: nothing survives and systemd starts with a clean memory."""
        for unit in list(self.units.values()):
            self._stop_process(unit)
            if unit.run is not None:
                self.truth.end_run(unit.run, left_result=False)
            unit.active, unit.sub = 'inactive', 'dead'
        self.units.clear()

    def reboot(self) -> None:
        """A restart of the operating system alone. Proxmox does not notice it."""
        self.halt()
        self._reboots += 1

    def execute(self, script: str, output: Output, *, stdin: str = '',
                actor: Actor = Actor.CONTROLLER) -> Steps:
        """What sshd does with a command: hand it to the login shell."""
        try:
            return (yield from Shell(self._launcher(actor), output, stdin=stdin).run(script))
        except Unsupported as problem:
            self.truth.not_supported(f'ssh {self.name}: {problem}')
            output.complain(f'sh: 1: Syntax error: {problem}')
            return 2

    # --- programs

    def _launcher(self, actor: Actor, unit: Unit | None = None) -> Launcher:
        def launch(argv: list[str], stdin: str, output: Output) -> Steps:
            return self._program(argv, stdin, output, actor, unit)
        return launch

    def _program(self, argv: list[str], stdin: str, output: Output, actor: Actor,
                 unit: Unit | None) -> Steps:
        program = self.programs.get(shlex.join(argv)) or self.programs.get(argv[0])
        if program is not None:
            if unit is not None:
                unit.program = program
            yield program.duration_s
            output.out.append(program.output)
            return program.exit_code
        name = re.sub(r'^(/usr)?/s?bin/', '', argv[0])
        inner = self._wrapped_command(name, argv)
        if inner is not None:
            if name == 'timeout':
                return (yield from self._with_timeout(float(argv[1].rstrip('s')), inner, stdin, output,
                                                      actor, unit))
            return (yield from self._program(inner, stdin, output, actor, unit))
        match name:
            case 'sh' | 'bash' | 'dash':
                script = _shell_script(argv[1:], stdin)
                return (yield from Shell(self._launcher(actor, unit), output, stdin=stdin).run(script))
            case 'systemctl':
                return (yield from self._systemctl(argv[1:], output, actor, unit))
            case 'systemd-run':
                return (yield from self._systemd_run(argv[1:], output, actor))
            case 'sleep':
                yield float(argv[1])
                return 0
            case _:
                return self._small_program(name, argv, stdin, output)

    @staticmethod
    def _wrapped_command(name: str, argv: list[str]) -> list[str] | None:
        """The command inside sudo, env, nice and timeout."""
        rest = argv[1:]
        if name == 'sudo':
            while rest and rest[0] in ('-n', '--non-interactive', '--'):
                rest = rest[1:]
        elif name == 'env':
            while rest and '=' in rest[0]:
                rest = rest[1:]
        elif name == 'timeout':
            rest = rest[1:]
        else:
            return None
        if not rest or rest[0].startswith('-'):
            raise Unsupported(f'{name} {shlex.join(rest)}')
        return rest

    def _with_timeout(self, limit_s: float, argv: list[str], stdin: str, output: Output, actor: Actor,
                      unit: Unit | None) -> Steps:
        steps = self._program(argv, stdin, output, actor, unit)
        deadline = self.truth.now + limit_s
        while True:
            try:
                delay = next(steps)
            except StopIteration as end:
                return int(end.value or 0)
            left = deadline - self.truth.now
            if delay > left:
                yield left
                return 124
            yield delay

    def _small_program(self, name: str, argv: list[str], stdin: str, output: Output) -> int:
        rest = argv[1:]
        match name:
            case 'true' | ':':
                return 0
            case 'false':
                return 1
            case 'echo':
                newline = rest[:1] != ['-n']
                output.out.append(' '.join(rest if newline else rest[1:]) + ('\n' if newline else ''))
                return 0
            case 'printf':
                output.out.append(_printf(rest))
                return 0
            case 'cat':
                return self._cat(rest, stdin, output)
            case 'test' | '[':
                return self._test(rest[:-1] if name == '[' else rest)
            case 'command' if rest[:1] == ['-v']:
                known = rest[1] in ('systemctl', 'systemd-run', 'sh') or rest[1] in self.programs
                if known:
                    output.say(rest[1] if '/' in rest[1] else f'/usr/bin/{rest[1]}')
                return 0 if known else 127
            case 'id' if rest == ['-u']:
                output.say('0')
                return 0
        self.truth.not_supported(f'ssh {self.name}: there is no program {argv[0]!r}')
        output.complain(f'sh: 1: {argv[0]}: not found')
        return 127

    def _cat(self, names: list[str], stdin: str, output: Output) -> int:
        status = 0
        for name in names or ['-']:
            text = stdin if name == '-' else self._file(name)
            if text is None:
                output.complain(f'cat: {name}: No such file or directory')
                status = 1
            else:
                output.out.append(text)
        return status

    def _file(self, path: str) -> str | None:
        if path == BOOT_ID_FILE:
            return self.boot_id + '\n'
        if path == '/proc/uptime':
            uptime = self.truth.now - self._booted_at()
            return f'{uptime:.2f} {uptime:.2f}\n'
        group = re.fullmatch(r'/sys/fs/cgroup/system\.slice/([^/]+)/cgroup\.(procs|events)', path)
        if group and path not in self.files:
            unit = self.units.get(group[1])
            if unit is None or not self._processes(unit):
                return None
            pids = self._processes(unit)
            return ''.join(f'{pid}\n' for pid in pids) if group[2] == 'procs' else 'populated 1\nfrozen 0\n'
        return self.files.get(path)

    def _test(self, words: list[str]) -> int:
        match words:
            case ['!', *rest]:
                return int(self._test(rest) == 0)
            case ['-n', text] | [text]:
                return int(not text)
            case ['-z', text]:
                return int(bool(text))
            case ['-e' | '-f' | '-r' | '-s', path]:
                return int(self._file(path) is None)
            case ['-x', path]:
                return int(path not in self.programs)
            case ['-d', _]:
                return 0
            case [left, '=' | '==', right]:
                return int(left != right)
            case [left, '!=', right]:
                return int(left == right)
            case [left, '-eq' | '-ne' | '-lt' | '-le' | '-gt' | '-ge' as operator, right]:
                a, b = int(left), int(right)
                return int(not {'-eq': a == b, '-ne': a != b, '-lt': a < b, '-le': a <= b,
                                '-gt': a > b, '-ge': a >= b}[operator])
        raise Unsupported(f'test {shlex.join(words)}')

    # --- systemd: starting

    def _systemd_run(self, words: list[str], output: Output, actor: Actor) -> Steps:
        name, block, wait, settings, command = self._systemd_run_options(words)
        for setting in settings:
            if setting not in _KNOWN_SETTINGS:
                self.truth.not_supported(f'ssh {self.name}: unit setting {setting!r}')
                output.complain(f'Unknown assignment: {setting}={settings[setting]}')
                return 1
            if setting in _TIME_LIMITS:
                time_span(settings[setting])    # refused here, before anything has started
            if setting == 'KillSignal' and settings[setting] not in KILL_SIGNALS:
                _refuse(f'KillSignal={settings[setting]}')
        if not command:
            output.complain('Command line to execute required.')
            return 1
        if name in self.units or name in self.services:
            output.complain(f'Failed to start transient service unit: Unit {name} was already loaded '
                            'or has a fragment file.')
            return 1
        if not self._can_execute(command[0]):
            output.complain(f'Failed to find executable {command[0]}: No such file or directory')
            return 1
        command = [command[0], *(word.replace('$$', '$') for word in command[1:])]
        unit = self._new_unit(name, settings, actor, transient=True, has_timer=False,
                              job=f'{self.name}:{shlex.join(command)}')
        self._begin(unit, self._program(command, '', Output(), actor, unit))
        output.err.append(f'Running as unit: {name}\n')
        if wait:
            while not unit.settled:
                yield POLL_S
            return unit.status if unit.code == EXITED else int(unit.result != 'success')
        if block:
            return (yield from self._wait_for_start(unit, output))
        return 0

    def _systemd_run_options(self, words: list[str]) -> tuple[str, bool, bool, dict[str, str], list[str]]:
        name, block, wait = '', True, False
        settings: dict[str, str] = {}
        queue = list(words)
        while queue and queue[0].startswith('-'):
            option, separator, value = queue.pop(0).partition('=')
            if option == '--':
                break
            if option in ('-u', '--unit', '-p', '--property', '--service-type', '--description', '--uid',
                          '--gid', '-E', '--setenv', '--working-directory', '--slice'):
                if not separator or not option.startswith('--'):
                    value = option_value(value, separator, queue)
                match option:
                    case '-u' | '--unit':
                        name = _unit_name(value)
                    case '-p' | '--property':
                        key, _, setting = value.partition('=')
                        settings[key] = setting
                    case '--service-type':
                        settings['Type'] = value
            elif option in ('-r', '--remain-after-exit'):
                settings['RemainAfterExit'] = 'yes'
            elif option in ('-G', '--collect'):
                settings['CollectMode'] = 'inactive-or-failed'
            elif option == '--no-block':
                block = False
            elif option == '--wait':
                wait = True
            elif option not in ('-q', '--quiet', '--no-ask-password', '--system', '--no-pager'):
                raise Unsupported(f'systemd-run option {option!r}')
        self._counter += 1
        return name or f'run-u{self._counter}.service', block, wait, settings, queue

    def _can_execute(self, program: str) -> bool:
        if program in self.programs or not program.startswith('/'):
            return True
        return bool(re.fullmatch(r'(/usr)?/s?bin/(sh|bash|dash|systemctl|sleep|true|false|env|timeout|echo)',
                                 program))

    def _new_unit(self, name: str, settings: dict[str, str], actor: Actor, *, transient: bool,
                  has_timer: bool, job: str) -> Unit:
        self._counter += 1
        invocation = hashlib.sha256(f'{self.boot_id} {name} {self._counter}'.encode()).hexdigest()[:32]
        unit = Unit(name, job, settings, transient, has_timer, actor, invocation, self.truth.now)
        self.units[name] = unit
        return unit

    def _begin(self, unit: Unit, steps: Steps) -> None:
        unit.main_pid = unit.last_pid = 1000 + self._counter
        if unit.kind != 'oneshot':
            unit.active, unit.sub = 'active', 'running'
        key = f'{self.name}:{unit.name}'
        unit.run = self.truth.begin_run(key if unit.transient else f'{key}:{unit.invocation}', unit.job,
                                        unit.actor, self.place)
        limit = unit.settings.get('TimeoutStartSec' if unit.kind == 'oneshot' else 'RuntimeMaxSec')
        if limit is not None and math.isfinite(seconds := time_span(limit)):
            unit.limit = self.truth.after(seconds, lambda: self._terminate(unit, timed_out=True))
        unit.process = _Process(self.truth, self._guarded(unit, steps),
                                lambda status: self._main_exited(unit, status))
        unit.process.step()

    def _guarded(self, unit: Unit, steps: Steps) -> Steps:
        try:
            return (yield from steps)
        except Unsupported as problem:
            self.truth.not_supported(f'{self.name}, unit {unit.name}: {problem}')
            return 203

    def start_service(self, name: str, actor: Actor = Actor.OUTSIDER) -> Unit | None:
        """Start a unit that has a unit file, as its timer or a person would. A unit that is
        already running is joined; None means there is no such unit."""
        service = self.services.get(name)
        if service is None:
            return None
        present = self.units.get(name)
        if present is not None and not present.settled:
            return present
        unit = self._new_unit(name, {'Type': service.kind}, actor, transient=False,
                              has_timer=service.timer, job=f'{self.name}:{name}')
        if not service.condition:
            unit.condition = False
            unit.active, unit.sub, unit.invocation = 'inactive', 'dead', ''
            return unit
        self._begin(unit, self._service_main(unit, service.program))
        return unit

    @staticmethod
    def _service_main(unit: Unit, program: Program) -> Steps:
        unit.program = program
        yield program.duration_s
        return program.exit_code

    # --- systemd: ending

    def _main_exited(self, unit: Unit, status: int) -> None:
        if unit.abandoned:
            unit.abandoned = False
            self._all_gone(unit, ok=False)
            return
        unit.main_pid, unit.code, unit.status, unit.ended = 0, EXITED, status, self.truth.now
        self._cancel_limit(unit)
        if status == 0 and unit.remains:
            unit.active, unit.sub = 'active', 'exited'
        else:
            self._leaves_active(unit, 'success' if status == 0 else 'exit-code')
        child_s = unit.program.child_s if unit.program is not None else 0.0
        if child_s == 0:
            self._all_gone(unit, ok=status == 0)
            return
        unit.children_until = self.truth.now + child_s
        if math.isfinite(child_s):
            self.truth.after(child_s, lambda: self._all_gone(unit, ok=status == 0))

    @staticmethod
    def _leaves_active(unit: Unit, result: str) -> None:
        unit.result = result
        unit.active, unit.sub = ('inactive', 'dead') if result == 'success' else ('failed', 'failed')

    def _all_gone(self, unit: Unit, *, ok: bool) -> None:
        """Nothing is left in the control group: only now has the run ended."""
        unit.children_until = 0.0
        if unit.run is not None:
            self.truth.end_run(unit.run, left_result=ok)
        self._collect(unit)

    def _collect(self, unit: Unit) -> None:
        """systemd forgets a unit that is over, unless it failed or something refers to it."""
        over = unit.active == 'inactive' or (unit.active == 'failed'
                                             and unit.settings.get('CollectMode') == 'inactive-or-failed')
        if (self.units.get(unit.name) is not unit or not over or unit.has_timer or self._processes(unit)
                or any(unit.name in _references(other) for other in self.units.values())):
            return
        del self.units[unit.name]
        for name in _references(unit):
            if name in self.units:
                self._collect(self.units[name])

    def _terminate(self, unit: Unit, *, timed_out: bool) -> None:
        """KillSignal to the control group, then SIGKILL after TimeoutStopSec if that is allowed. A
        child that still worked after the main process had ended dies as well, and its work with it."""
        if unit.settled or unit.sub == 'stop-sigterm':
            return
        self._cancel_limit(unit)
        running = unit.main_pid != 0
        stubborn = running and unit.program is not None and unit.program.ignores_term
        if stubborn:
            unit.active, unit.sub = 'deactivating', 'stop-sigterm'
            allowance = time_span(unit.settings.get('TimeoutStopSec', '90'))
            self.truth.after(allowance, lambda: self._stop_timed_out(unit))
        elif running:
            # systemd takes only some signals for a clean end, and from a oneshot none.
            clean = unit.kind != 'oneshot' and unit.kill_signal != KILL_SIGNALS['SIGUSR1']
            self._killed(unit, unit.kill_signal, 'timeout' if timed_out else 'success' if clean else 'signal')
        else:
            finished = unit.code == EXITED and self.truth.now >= unit.children_until
            self._leaves_active(unit, 'timeout' if timed_out else 'success')
            self._all_gone(unit, ok=finished and not timed_out)

    def _stop_timed_out(self, unit: Unit) -> None:
        if self.units.get(unit.name) is not unit or unit.settled:
            return
        if unit.settings.get('SendSIGKILL', 'yes') in ('no', 'false', '0', 'off'):
            unit.main_pid, unit.abandoned = 0, True
            self._leaves_active(unit, 'timeout')
        else:
            self._killed(unit, SIGKILL, 'timeout')

    def _killed(self, unit: Unit, signal: int, result: str) -> None:
        self._stop_process(unit)
        unit.main_pid, unit.code, unit.status, unit.ended = 0, KILLED, signal, self.truth.now
        self._leaves_active(unit, result)
        self._all_gone(unit, ok=False)

    def _stop_process(self, unit: Unit) -> None:
        self._cancel_limit(unit)
        if unit.process is not None:
            unit.process.kill()

    @staticmethod
    def _cancel_limit(unit: Unit) -> None:
        if unit.limit is not None:
            unit.limit.cancel()

    # --- systemctl

    def _systemctl(self, words: list[str], output: Output, actor: Actor, caller: Unit | None) -> Steps:
        """``caller`` is the unit whose command this is, if it is one."""
        flags = [word for word in words if word.startswith('-')]
        plain = _without_options(words)
        for flag in flags:
            if flag.partition('=')[0] not in ('-p', '--property', '--value', '--no-block', '--wait', '-q',
                                              '--quiet', '--no-pager', '--no-ask-password', '--system'):
                raise Unsupported(f'systemctl option {flag!r}')
        if not plain:
            raise Unsupported('systemctl without a command')
        verb, names = plain[0], [_unit_name(name) for name in plain[1:]]
        match verb:
            case 'show':
                self._show(names, words, output)
                return 0
            case 'is-active':
                states = [self._state(name) for name in names]
                output.out += [] if {'-q', '--quiet'} & set(flags) else [state + '\n' for state in states]
                return 0 if 'active' in states else 3
            case 'is-enabled':
                return self._is_enabled(names, output)
            case 'is-system-running':
                output.say(self.system_state)
                return 0 if self.system_state == 'running' else 1
            case 'start':
                return (yield from self._start(names, output, actor, caller, block='--no-block' not in flags,
                                               wait='--wait' in flags))
            case 'stop':
                return (yield from self._stop(names, output, block='--no-block' not in flags))
            case 'reset-failed':
                return self._reset_failed(names, output)
        raise Unsupported(f'systemctl {verb}')

    def _state(self, name: str) -> str:
        unit = self.units.get(name)
        return unit.active if unit is not None else 'inactive'

    def _is_enabled(self, names: list[str], output: Output) -> int:
        status = 0
        for name in names:
            base = name.removesuffix('.timer') + '.service' if name.endswith('.timer') else name
            service = self.services.get(base)
            if service is None:
                output.complain(f'Failed to get unit file state for {name}: No such file or directory')
                return 1
            enabled = service.timer and name.endswith('.timer')
            output.say('enabled' if enabled else 'static')
            status = 0
        return status

    def _start(self, names: list[str], output: Output, actor: Actor, caller: Unit | None, *, block: bool,
               wait: bool) -> Steps:
        status = 0
        for name in names:
            unit = self.start_service(name, actor)
            if unit is None:
                output.complain(f'Failed to start {name}: Unit {name} not found.')
                return 5
            if caller is not None and caller.run is not None:
                caller.run.parts.append(unit.run or self._skipped(unit))
            if block:
                status = max(status, (yield from self._wait_for_start(unit, output)))
            while wait and not unit.settled:
                yield POLL_S
            if wait and unit.active == 'failed':
                status = 1
        return status

    def _skipped(self, unit: Unit) -> Run:
        """The truth about a unit whose condition was not met: systemd calls that a success, but
        nothing was done. It stays out of the records, because nothing was started either."""
        now = self.truth.now
        return Run(f'{self.name}:{unit.name}', unit.job, unit.actor, now, self.place, ended=now)

    @staticmethod
    def _wait_for_start(unit: Unit, output: Output) -> Steps:
        while unit.active == 'activating':
            yield POLL_S
        if unit.active == 'failed':
            output.complain(f'Job for {unit.name} failed because the control process exited with error '
                            f'code.\nSee "systemctl status {unit.name}" for details.')
            return 1
        return 0

    def _stop(self, names: list[str], output: Output, *, block: bool) -> Steps:
        for name in names:
            unit = self.units.get(name)
            if unit is None:
                if name in self.services:
                    continue
                output.complain(f'Failed to stop {name}: Unit {name} not loaded.')
                return 5
            self._terminate(unit, timed_out=False)
            while block and not unit.settled:
                yield POLL_S
        return 0

    def _reset_failed(self, names: list[str], output: Output) -> int:
        for name in names:
            unit = self.units.get(name)
            if unit is None:
                if name in self.services:
                    continue
                output.complain(f'Failed to reset failed state of unit {name}: Unit {name} not loaded.')
                return 1
            if unit.active == 'failed':
                unit.active, unit.sub, unit.result = 'inactive', 'dead', 'success'
                unit.code, unit.status = 0, 0
                self._collect(unit)
        return 0

    def _show(self, names: list[str], words: list[str], output: Output) -> None:
        wanted: set[str] = set()
        queue = list(words)
        while queue:
            option, separator, value = queue.pop(0).partition('=')
            if option in ('-p', '--property'):
                wanted |= set(option_value(value, separator, queue).split(','))
        for index, name in enumerate(names):
            if index:
                output.say('')
            for key, value in self.properties(name):
                if not wanted or key in wanted:
                    output.say(value if '--value' in words else f'{key}={value}')

    def properties(self, name: str) -> Iterator[tuple[str, str]]:
        """What ``systemctl show`` prints, in systemd's order and not in the order of the request.
        A unit that is not loaded has the same fields with defaults that look like success."""
        unit = self.units.get(name)
        service = self.services.get(name)
        pids = self._processes(unit) if unit else []
        yield 'Type', unit.kind if unit else (service.kind if service else 'simple')
        yield 'TimeoutStopUSec', '1min 30s'
        yield 'RemainAfterExit', 'yes' if unit and unit.remains else 'no'
        yield 'MainPID', str(unit.main_pid if unit else 0)
        yield 'Result', unit.result if unit else 'success'
        yield 'NRestarts', '0'
        yield 'ExecMainStartTimestamp', _timestamp(unit.started if unit and unit.last_pid else None)
        yield 'ExecMainExitTimestamp', _timestamp(unit.ended if unit else None)
        yield 'ExecMainExitTimestampMonotonic', str(self._since_boot(unit.ended if unit else None))
        yield 'ExecMainPID', str(unit.last_pid if unit else 0)
        yield 'ExecMainCode', str(unit.code if unit else 0)
        yield 'ExecMainStatus', str(unit.status if unit else 0)
        yield 'ControlGroup', f'/system.slice/{name}' if pids else ''
        yield 'TasksCurrent', str(len(pids)) if pids else '[not set]'
        yield 'Id', name
        yield 'Names', name
        yield 'LoadState', 'loaded' if unit or service else 'not-found'
        yield 'ActiveState', unit.active if unit else 'inactive'
        yield 'SubState', unit.sub if unit else 'dead'
        yield 'FragmentPath', self._fragment(name, unit)
        yield 'UnitFileState', 'transient' if unit and unit.transient else ('static' if service else '')
        yield 'TriggeredBy', name.removesuffix('.service') + '.timer' if service and service.timer else ''
        began = self._since_boot(unit.started if unit else None)
        yield 'InactiveExitTimestampMonotonic', str(began if unit and unit.last_pid else 0)
        yield 'ConditionResult', 'yes' if unit and unit.condition else 'no'
        yield 'ConditionTimestampMonotonic', str(began)
        yield 'Transient', 'yes' if unit and unit.transient else 'no'
        yield 'InvocationID', unit.invocation if unit else ''

    def _since_boot(self, when: float | None) -> int:
        """In microseconds, as systemd shows its monotonic times. 0 is "never"."""
        return 0 if when is None else int((when - self._booted_at()) * 1e6)

    @staticmethod
    def _fragment(name: str, unit: Unit | None) -> str:
        if unit is not None and unit.transient:
            return f'/run/systemd/transient/{name}'
        return f'/etc/systemd/system/{name}' if unit is not None else ''

    def _processes(self, unit: Unit) -> list[int]:
        pids = [unit.main_pid] if unit.main_pid else []
        if unit.abandoned or self.truth.now < unit.children_until:
            pids.append(unit.last_pid + 1)
        return pids


# --- small parsers

def option_value(value: str, separator: str, queue: list[str]) -> str:
    """The value of an option written as ``--name=value``, ``-n value`` or ``--name value``."""
    if separator:
        return value
    if not queue:
        raise Unsupported('an option without its value')
    return queue.pop(0)


def _without_options(words: list[str]) -> list[str]:
    plain, queue = [], list(words)
    while queue:
        word = queue.pop(0)
        if word in ('-p', '--property') and queue:
            queue.pop(0)
        elif not word.startswith('-'):
            plain.append(word)
    return plain


def _references(unit: Unit) -> set[str]:
    """The units that this one names. A reference keeps them loaded. systemd takes one level of
    backslashes away."""
    return {name.replace('\\\\', '\\') for setting in _REFERENCES
            for name in unit.settings.get(setting, '').split()}


def _unit_name(name: str) -> str:
    known = ('.service', '.timer', '.scope', '.target', '.mount', '.socket')
    return name if name.endswith(known) else name + '.service'


def _shell_script(words: list[str], stdin: str) -> str:
    match words:
        case ['-c' | '-lc', script, *_]:
            return script
        case ['-s', *_] | ['-']:
            return stdin
        case []:
            return stdin
    raise Unsupported(f'sh {shlex.join(words)}')


def _printf(words: list[str]) -> str:
    if not words:
        raise Unsupported('printf without a format')
    form = words[0].replace('\\n', '\n').replace('\\t', '\t')
    values = words[1:]
    holes = form.count('%s')
    if form.count('%') != holes:
        raise Unsupported(f'printf format {words[0]!r}')
    if not holes:
        return form
    text = ''
    while True:
        batch, values = values[:holes], values[holes:]
        text += form.replace('%s', '\0') if batch or not text else ''
        for value in batch + [''] * (holes - len(batch)):
            text = text.replace('\0', value, 1)
        if not values:
            return text


_UNITS = {'us': 1e-6, 'ms': 1e-3, 's': 1.0, 'sec': 1.0, 'min': 60.0, 'm': 60.0, 'h': 3600.0, 'hr': 3600.0,
          'd': 86400.0, 'day': 86400.0, 'w': 604800.0}


def time_span(text: str) -> float:
    """A systemd time span in seconds: '90', '2h', '1h 30min', 'infinity'."""
    if text == 'infinity':
        return math.inf
    pieces = re.findall(r'(\d+(?:\.\d+)?)\s*([a-z]*)', text)
    if not pieces or re.sub(r'\d+(?:\.\d+)?\s*[a-z]*|\s', '', text) \
            or any(unit and unit not in _UNITS for _, unit in pieces):
        _refuse(f'time span {text!r}')
    return sum(float(number) * _UNITS[unit or 's'] for number, unit in pieces)


def _refuse(what: str) -> NoReturn:
    raise Unsupported(what)


def _timestamp(when: float | None) -> str:
    if when is None:
        return ''
    return datetime.fromtimestamp(when, UTC).strftime('%a %Y-%m-%d %H:%M:%S UTC')
