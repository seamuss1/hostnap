"""Processes the controller starts: ``ipmitool``, ``ssh``, ``ping`` and whatever a test adds.

``SimRunner`` is ``ports.Runner`` in process. ``tools`` puts it behind real executables.
"""
from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from posixpath import basename

from ..model import Unavailable
from ..ports import Finished
from .faults import Effect, Fault
from .shell import Output, Steps, Unsupported
from .systemd import Machine
from .truth import Actor
from .world import World

PASSWORD_VARIABLES = ('IPMITOOL_PASSWORD', 'IPMI_PASSWORD')
_NO_SESSION = 'Error: Unable to establish IPMI v2 / RMCP+ session\n'

# A program of the test: (argv, stdin, env) -> what it printed and how it ended.
LocalProgram = Callable[[Sequence[str], str, Mapping[str, str]], Finished]


@dataclass(frozen=True)
class Started:
    """One process the controller started. Values of ``env`` are left out on purpose."""
    at: float
    argv: tuple[str, ...]
    env: tuple[str, ...]


class SimRunner:
    def __init__(self, world: World) -> None:
        self.world = world
        self.started: list[Started] = []
        self.programs: dict[str, LocalProgram] = {}

    def run(self, argv: Sequence[str], *, stdin: str = '', env: Mapping[str, str] | None = None,
            timeout_s: float = 20.0) -> Finished:
        name = basename(argv[0])
        environment = dict(env or {})
        self.started.append(Started(self.world.now, tuple(argv), tuple(sorted(environment))))
        self._look_for_secrets(argv)
        output = Output()
        if name in self.programs:
            return self.programs[name](argv, stdin, environment)
        try:
            if name == 'ipmitool':
                steps = self._ipmitool(argv[1:], environment, output)
            elif name == 'ssh':
                steps = self._ssh(argv[1:], stdin, output)
            elif name == 'ping':
                steps = self._ping(argv[1:], output)
            else:
                raise Unavailable(f'{argv[0]} cannot be started: there is no such program.', sent=False)
            return self._drive(steps, output, timeout_s)
        except Unsupported as problem:
            self.world.not_supported(f'{name}: {problem}')
            return Finished(2, '', f'{name}: {problem}\n')

    def _drive(self, steps: Steps, output: Output, timeout_s: float) -> Finished:
        """Wait for a program. At the time limit only the local process dies: what it started on
        the other side goes on. The same holds when nobody waits any more (inside an event)."""
        if self.world.inside_event:
            self._abandoned(steps)
            return Finished(None, '', '')
        deadline = self.world.now + timeout_s
        while True:
            try:
                delay_s = next(steps)
            except StopIteration as end:
                return Finished(int(end.value or 0), ''.join(output.out), ''.join(output.err))
            left_s = deadline - self.world.now
            if delay_s >= left_s:
                if delay_s < float('inf'):
                    self.world.after(delay_s, lambda: self._abandoned(steps))
                self.world.wait(left_s)
                return Finished(None, ''.join(output.out), ''.join(output.err))
            self.world.wait(delay_s)

    def _abandoned(self, steps: Steps) -> None:
        try:
            delay_s = next(steps)
        except StopIteration:
            return
        if delay_s < float('inf'):
            self.world.after(delay_s, lambda: self._abandoned(steps))

    def _look_for_secrets(self, argv: Sequence[str]) -> None:
        for secret in self.world.secrets:
            if any(secret in word for word in argv):
                self.world.violate('secret_in_argv', f'the arguments of {argv[0]} contained a secret')

    # --- ipmitool

    def _ipmitool(self, words: Sequence[str], env: Mapping[str, str], output: Output) -> Steps:
        options, command = _split_options(words, with_value='IHUPLCNRpfotkya', plain='EvVhcSK')
        fault = self.world.faults.take('ipmi ' + ' '.join(command))
        effect = fault.effect if fault is not None else None
        bmc = self.world.bmc
        wait_s, tries = float(options.get('N', 1)), int(options.get('R', 4))
        silent = bmc is None or options.get('H') != bmc.address or not self.world.bmc_answers
        if silent or effect in (Effect.REFUSE, Effect.DROP):
            yield sum(wait_s + attempt for attempt in range(tries + 1))
            output.err.append(_NO_SESSION)
            return 1
        assert bmc is not None
        yield bmc.delay_s + (fault.seconds if fault is not None and effect is Effect.SLOW else 0.0)
        if not self.world.bmc_answers:      # it lost its power meanwhile
            output.err.append(_NO_SESSION)
            return 1
        if effect is Effect.GARBAGE:
            output.out.append('ipmitool version 1.8.19\n')
            return 0
        if effect is Effect.STATUS:
            output.err.append(f'Get {" ".join(command).title()} failed: Node busy\n')
            return 1
        refusal = self._ipmi_login(options, env)
        if refusal:
            output.err.append(refusal)
            return 1
        status = self._chassis(list(command), output)
        if effect is Effect.LOSE_REPLY:
            output.out.clear()
            output.err.append(_NO_SESSION)
            return 1
        return status

    def _ipmi_login(self, options: Mapping[str, str], env: Mapping[str, str]) -> str:
        bmc = self.world.bmc
        assert bmc is not None
        if options.get('I') != 'lanplus':
            raise Unsupported('only -I lanplus reaches this BMC')
        password = ''
        if 'E' in options:
            password = next((env[name] for name in PASSWORD_VARIABLES if env.get(name)), '')
        elif 'f' in options:
            password = Path(options['f']).read_text(encoding='utf-8').partition('\n')[0][:20]
        if (options.get('U'), password) != (bmc.user, bmc.password):
            return _NO_SESSION
        if options.get('L', 'ADMINISTRATOR') == 'ADMINISTRATOR' and bmc.privilege != 'ADMINISTRATOR':
            return 'Set Session Privilege Level to ADMINISTRATOR failed: Unknown (0x81)\n' + _NO_SESSION
        return ''

    def _chassis(self, command: list[str], output: Output) -> int:
        world, bmc = self.world, self.world.bmc
        assert bmc is not None
        state = bmc.says or ('on' if world.chassis_on else 'off')
        match command[1:] if command[:1] == ['chassis'] else command:
            case ['status']:
                output.say(f'System Power         : {state}')
            case ['power', 'status']:
                output.say(f'Chassis Power is {state}')
            case ['power', 'on']:
                output.say('Chassis Power Control: Up/On')
                if 'on' not in bmc.ignores:
                    world.power_on(Actor.CONTROLLER, 'ipmi')
            case ['power', 'soft']:
                output.say('Chassis Power Control: Soft')
                if 'soft' not in bmc.ignores:
                    world.request_shutdown(Actor.CONTROLLER, 'ipmi')
            case ['power', 'off' | 'cycle' | 'reset' as verb]:
                output.say({'off': 'Chassis Power Control: Down/Off', 'cycle': 'Chassis Power Control: Cycle',
                            'reset': 'Chassis Power Control: Reset'}[verb])
                world.force_off(Actor.CONTROLLER, f'ipmitool power {verb}', and_on=verb != 'off')
            case _:
                raise Unsupported(f'ipmitool {shlex.join(command)}')
        return 0

    # --- ssh

    def _ssh(self, words: Sequence[str], stdin: str, output: Output) -> Steps:
        takes_value, plain = 'opliFJScmEbeWLRDIOQw', 'TtnNqvxa46ACfgKkMsXYy'
        options, rest = _split_options(words, with_value=takes_value, plain=plain)
        if not rest:
            raise Unsupported('ssh without a destination')
        # ssh looks for options again after the destination: "host -- command" works.
        later, command = _split_options(rest[1:], with_value=takes_value, plain=plain)
        options = {**later, **options}
        destination, script = rest[0], ' '.join(command)
        address = destination.rpartition('@')[2]
        port = int(options.get('p', 22))
        settings = _ssh_settings(words)
        if settings.get('stricthostkeychecking', '').lower() in ('no', 'off', 'accept-new'):
            self.world.violate('host_key_unchecked', f'ssh to {address} would accept any host key')
        machine = next((machine for machine in self.world.machines.values()
                        if address in (machine.address, machine.name) and machine.port == port), None)
        fault = self.world.faults.take(f'ssh {machine.name if machine else address} {script}')
        effect = fault.effect if fault is not None else None
        if machine is None or not self._connects(machine) or effect in (Effect.REFUSE, Effect.DROP):
            yield float(settings.get('connecttimeout', 130))
            output.complain(f'ssh: connect to host {address} port {port}: Connection timed out')
            return 255
        if machine.host_key_changed:
            output.complain('Host key verification failed.')
            return 255
        if machine.refuses_login or effect is Effect.STATUS:
            user = destination.rpartition('@')[0] or options.get('l', 'root')
            output.complain(f'{user}@{address}: Permission denied (publickey).')
            return 255
        if not script:
            raise Unsupported('ssh without a command')
        delay_s = 0.2 + (fault.seconds if fault is not None and effect is Effect.SLOW else 0.0)
        return (yield from self._session(machine, script, stdin, output, delay_s, lost=fault))

    @staticmethod
    def _connects(machine: Machine) -> bool:
        return machine.reachable and machine.is_up()

    def _session(self, machine: Machine, script: str, stdin: str, output: Output, delay_s: float,
                 lost: Fault | None) -> Steps:
        """The connection ends with the machine, and then nobody learns how the command ended. A
        machine that is up again by the next look is another one: it does not go on."""
        steps = machine.execute(script, output, stdin=stdin)
        boot = machine.boot
        while True:
            yield delay_s
            if not machine.is_up() or machine.boot != boot:
                output.complain(f'Connection to {machine.address} closed by remote host.')
                return 255
            try:
                delay_s = next(steps)
            except StopIteration as end:
                status = int(end.value or 0)
                break
        if lost is not None and lost.effect is Effect.LOSE_REPLY:
            output.out.clear()
            output.complain(f'client_loop: send disconnect: Broken pipe ({machine.address})')
            return 255
        return status

    # --- ping

    def _ping(self, words: Sequence[str], output: Output) -> Steps:
        options, rest = _split_options(words, with_value='cWwiIst', plain='nqO46v')
        if len(rest) != 1:
            raise Unsupported(f'ping {shlex.join(words)}')
        if not self.world.probes_work:
            output.complain('ping: socket: Operation not permitted')
            return 2
        fault = self.world.faults.take(f'ping {rest[0]}')
        if fault is None and self.world.answers_ping(rest[0]):
            output.say('1 packets transmitted, 1 received, 0% packet loss')
            return 0
        yield float(options.get('W', 10))
        output.say('1 packets transmitted, 0 received, 100% packet loss')
        return 1


def _split_options(words: Sequence[str], *, with_value: str, plain: str) -> tuple[dict[str, str], list[str]]:
    """getopt for one-letter options; everything from the first plain word on is returned."""
    options: dict[str, str] = {}
    queue = list(words)
    while queue and queue[0].startswith('-') and len(queue[0]) > 1:
        word = queue.pop(0)
        if word == '--':
            break
        letters = word[1:]
        while letters:
            letter, letters = letters[0], letters[1:]
            if letter in with_value:
                if not letters and not queue:
                    raise Unsupported(f'option -{letter} without a value')
                options[letter], letters = letters or queue.pop(0), ''
            elif letter in plain:
                options[letter] = ''
            else:
                raise Unsupported(f'option -{letter}')
    if queue and queue[0] == '--':
        queue.pop(0)
    return options, queue


def _ssh_settings(words: Sequence[str]) -> dict[str, str]:
    """All ``-o Name=value`` settings; the first one of a name wins, as in ssh."""
    settings: dict[str, str] = {}
    for index, word in enumerate(words):
        text = words[index + 1] if word == '-o' and index + 1 < len(words) else (
            word[2:] if word.startswith('-o') and len(word) > 2 else '')
        name, _, value = text.replace(' ', '=', 1).partition('=')
        if name:
            settings.setdefault(name.lower(), value.strip())
    return settings
