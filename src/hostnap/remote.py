"""Commands on another machine that outlive the connection which started them.

A dropped SSH connection says nothing about the command behind it. So a command runs as a
transient systemd unit with a name of its own, chosen and saved before the start: systemd refuses
the same name twice, and keeps the unit with its exit status after the command has ended. A lost
answer is settled by asking for the unit. Nothing needs to be installed on the machine.
"""
from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from .model import BadConfig, HostnapError, Refused, Unavailable
from .ports import Finished, Runner

BOOT_ID_COMMAND = 'cat /proc/sys/kernel/random/boot_id'
SSH_FAILED = 255               # also possible as the exit status of a remote command
CONNECT_S = 5

_SHOWN = ('LoadState', 'ActiveState', 'SubState', 'Result', 'ExecMainCode', 'ExecMainStatus',
          'TasksCurrent', 'InvocationID')
_JOB = 'Job'                   # a start or stop that systemd has queued; empty without one
_BEGAN = 'InactiveExitTimestampMonotonic'       # both in microseconds since the machine started
_MAIN_ENDED = 'ExecMainExitTimestampMonotonic'
_RESTARTS = 'NRestarts'        # how often systemd has started it again by itself since then
_CLD_EXITED = '1'              # ExecMainCode for "ended with an exit status", not by a signal
_NO_TASKS = {'0', '[not set]', str(2**64 - 1)}
# Exit statuses of the script in ``_start_and_judge``. systemctl itself uses none of them.
_SKIPPED, _BUSY, _UNFINISHED = 81, 82, 83
_VERDICTS = {_SKIPPED: 'skipped', _BUSY: 'busy', _UNFINISHED: 'unfinished'}
_ATTEMPT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}')
_SERVICE = re.compile(r'[A-Za-z0-9][A-Za-z0-9@_.:\\-]{0,200}\.service')
_PATH = re.compile(r'/[^\s"\'%\\]*')    # ssh splits these options at spaces and expands "%"
# What ssh itself prints when it never got as far as running anything.
_NOT_CONNECTED = re.compile(
    r'^(?:ssh: |Host key verification failed\.|\S+@\S+: Permission denied \(|kex_exchange_identification: |'
    r'Connection timed out during banner exchange)', re.MULTILINE)
_NEEDED_THERE = 'The machine needs systemd, and a login shell that prints nothing by itself.'
# OpenSSH 9.8 and later. It gives no reason to the one it turns away, so this can only be a hint.
_AFTER_FAILED_LOGINS = 'After failed logins, an SSH server may refuse all connections for some minutes.'


@dataclass(frozen=True)
class SshTarget:
    """Where and how to log in. ``known_hosts_file`` must already hold the machine's key: an
    unknown or changed key is refused and never learned."""
    name: str
    address: str
    user: str
    key_file: str
    known_hosts_file: str
    port: int = 22
    timeout_s: float = 20.0

    def __post_init__(self) -> None:
        if self.address.startswith('-') or self.user.startswith('-') or not self.address or not self.user:
            raise BadConfig(f'The address or user of {self.name} is not usable for SSH.')
        for path in (self.key_file, self.known_hosts_file):
            if not _PATH.fullmatch(path):
                raise BadConfig(f'ssh cannot use the path {path}.',
                                'Use a full path without spaces, quotes, "%" or backslashes.')


@dataclass(frozen=True)
class Handle:
    """Identifies one run; plain data to be saved. ``boot_id`` is empty while it is not known
    whether the start arrived. ``service`` is the service that the run started, if it is one."""
    unit: str
    boot_id: str = ''
    service: str = ''


class RunState(StrEnum):
    ABSENT = 'absent'        # systemd does not know the unit: never started, stopped or cleaned up
    RUNNING = 'running'      # the command or anything it left behind still runs
    ENDED = 'ended'          # nothing runs any more and the outcome is known
    REBOOTED = 'rebooted'    # the machine has started again since; the run ended with the old boot


@dataclass(frozen=True)
class Run:
    state: RunState
    boot_id: str                    # of the machine now
    exit_code: int | None = None    # only for ENDED, and None when a signal ended it
    # systemd's word ('success', 'exit-code', 'timeout', 'oom-kill', ...). For a service also
    # 'skipped': systemd did not run it, because a condition in its unit file was not met;
    # 'busy': it was active already, so this run started nothing; and
    # 'unfinished': systemd is content, but its main process was ended by a signal, or it had none.
    result: str = ''

    @property
    def ok(self) -> bool:
        return self.state is RunState.ENDED and self.result == 'success' and self.exit_code == 0


def unit_name(attempt: str) -> str:
    if not _ATTEMPT.fullmatch(attempt):
        raise ValueError(f'{attempt!r} cannot be part of a unit name')
    return f'hostnap-{attempt}.service'


class RemoteHost:
    """One machine with systemd, reached over SSH. Every method is one short connection or two
    and raises ``Unavailable`` when there was no clear answer."""

    def __init__(self, runner: Runner, target: SshTarget) -> None:
        self._runner = runner
        self.target = target
        self.name = target.name

    def boot_id(self) -> str:
        answer = self._ask(BOOT_ID_COMMAND)
        if answer.code != 0:
            raise self._unclear(answer)
        return self._boot_id_in(answer.out)

    def ask(self, question: str) -> Finished:
        """The answer to a shell script that changes nothing on the machine, whatever its exit status."""
        return self._ask(question)

    def start_command(self, attempt: str, command: Sequence[str], *, max_runtime_s: float,
                      stop_timeout_s: float) -> Handle:
        """Starts ``command`` and does not wait for it. It runs as the user of the connection and
        there is no shell. Raises ``Unavailable(sent=True)`` if it is not known whether it
        started: use ``look`` with ``Handle(unit_name(attempt))``, never start again."""
        if not command:
            raise ValueError('an empty command')
        user = [] if self.target.user == 'root' else [f'--uid={self.target.user}']
        return self._start(attempt, command, user, max_runtime_s, stop_timeout_s, '')

    def start_service(self, attempt: str, service: str, *, max_runtime_s: float,
                      stop_timeout_s: float) -> Handle:
        """Starts an existing service through a unit of hostnap's own, which waits for it and
        keeps the outcome: systemd forgets a service that succeeded. A service that is active
        already is left alone and the run ends as 'busy'; ``service_busy`` tells beforehand. A service
        with ``RemainAfterExit=yes`` never ends for systemd and would only reach the time limit. One that
        ends without a main process, as ``Type=forking`` can, has nothing that proves its success."""
        # Before= is a reference, so systemd does not forget the service while the unit is there.
        # After= would be one as well, but then the unit waits for a service that is starting,
        # looks as if it had never been started meanwhile, and starts the service once more.
        # systemd takes one level of backslashes away, and some names contain them.
        before = _service(service).replace('\\', '\\\\')
        # systemd forgets a unit that SIGTERM ended. After another signal it keeps the unit, and with it the
        # moment from which on a run of the service is not ours.
        return self._start(attempt, ['sh', '-c', _start_and_judge(service)],
                           [f'--property=Before={before}', '--property=KillSignal=SIGUSR1'], max_runtime_s,
                           stop_timeout_s, service)

    def service_busy(self, service: str) -> bool:
        return self._show(_service(service))[1].busy

    def look(self, handle: Handle) -> Run:
        """What is known about a run now. The exit status is only reported from a unit that
        systemd still holds; the defaults it shows for a forgotten one would read as success."""
        boot_id, unit = self._show(handle.unit)
        if handle.boot_id and boot_id != handle.boot_id:
            return Run(RunState.REBOOTED, boot_id)
        if unit.busy:
            return Run(RunState.RUNNING, boot_id)
        arrived = unit.known or bool(handle.boot_id)
        if handle.service and arrived and self._service_still_works(handle.service, unit):
            return Run(RunState.RUNNING, boot_id)
        if not unit.known:
            return Run(RunState.ABSENT, boot_id)
        if handle.service and unit.exit_code in _VERDICTS:
            code = None if unit.exit_code == _UNFINISHED else unit.exit_code
            return Run(RunState.ENDED, boot_id, code, _VERDICTS[unit.exit_code])
        return Run(RunState.ENDED, boot_id, unit.exit_code, unit.result)

    def stop(self, handle: Handle) -> None:
        """Asks a run to stop and does not wait. Once it is gone, ``look`` says ``ABSENT``, or
        ``ENDED`` with a result that is no success. A command that ignores the request is not
        killed and stays ``RUNNING``."""
        if self.look(handle).state is not RunState.RUNNING:
            return      # a service may already be in a later run that is not ours
        # Our unit first: it must not see the service stop and judge that. If systemd does not know it
        # any more, nothing tells whose run the service is in, and that run is left alone.
        units = [handle.unit, handle.service] if handle.service else [handle.unit]
        self._ask(' && '.join(self._privileged(['systemctl', 'stop', '--no-block', unit]) for unit in units))

    def clean_up(self, handle: Handle) -> None:
        """Removes what is kept of a run that has ended. Save the outcome first. May be repeated."""
        run = self.look(handle)
        if run.state is RunState.RUNNING:
            raise Refused(f'{handle.unit} still runs on {self.name}, so its result cannot be removed.')
        if run.state is RunState.ENDED:
            self._ask('; '.join(self._privileged(['systemctl', verb, handle.unit])
                                for verb in ('stop', 'reset-failed')))

    # --- how ---------------------------------------------------------------------------------

    def _start(self, attempt: str, command: Sequence[str], options: Sequence[str], max_runtime_s: float,
               stop_timeout_s: float, service: str) -> Handle:
        unit = unit_name(attempt)
        settings = {
            'Type': 'exec',             # a program that cannot be started is a failed run
            'RemainAfterExit': 'yes',   # keeps the exit status after a success
            'TasksAccounting': 'yes',   # shows processes that the command left behind
            'RuntimeMaxSec': str(int(max_runtime_s)),       # the limit holds with the controller dead
            'TimeoutStopSec': str(int(stop_timeout_s)),
            'SendSIGKILL': 'no',        # a backup is asked to stop, never killed
        }
        script = self._privileged([
            'systemd-run', '--quiet', '--no-block', '--no-ask-password', f'--unit={unit}', *options,
            *(f'--property={key}={value}' for key, value in settings.items()),
            '--', command[0], *(_literal(argument) for argument in command[1:])])
        answer = self._ask(f'{script} && {BOOT_ID_COMMAND}')
        if answer.code == 0:
            return Handle(unit, self._boot_id_in(answer.out), service)
        # Refused, or the name exists because an earlier request did arrive.
        try:
            found = self.look(Handle(unit, service=service))
        except Unavailable as error:    # about the question, whereas the start did arrive
            raise Unavailable(str(error), error.hint, code=error.code) from error
        if found.state is not RunState.ABSENT:
            return Handle(unit, found.boot_id, service)
        raise HostnapError(f'systemd on {self.name} did not start the command (exit status {answer.code}).',
                           f'Check that the program exists there, and that {self.target.user} is root or '
                           'may use systemd-run and systemctl through sudo without a password.')

    def _service_still_works(self, name: str, unit: _Unit) -> bool:
        """Is the service still in the run that ``unit`` started? ``unit`` itself is over. Only what it
        saw itself counts: the service may have run again since, and systemd shows its latest run."""
        if unit.known and unit.exit_code in {_SKIPPED, _BUSY}:
            return False
        service = self._show(name)[1]
        saw_the_end = unit.known and unit.exit_code in {0, _UNFINISHED}
        if saw_the_end or not service.busy or service.left_behind:
            return service.left_behind      # nobody can tell which run left it, so it counts as ours
        return not (unit.known and service.began_anew_after(unit))

    def _show(self, unit: str) -> tuple[str, _Unit]:
        """The boot id and the unit in one connection, so that they belong together."""
        properties = ','.join((*_SHOWN, _JOB, _BEGAN, _MAIN_ENDED, _RESTARTS))
        command = shlex.join(['systemctl', 'show', f'--property={properties}', unit])
        answer = self._ask(f'{BOOT_ID_COMMAND} && {command}')
        if answer.code != 0:
            raise self._unclear(answer)
        first, _, rest = answer.out.partition('\n')
        shown = dict(line.split('=', 1) for line in rest.splitlines() if '=' in line)
        if not all(key in shown for key in _SHOWN):
            raise self._unclear(answer)
        return self._boot_id_in(first), _Unit(shown)

    def _privileged(self, words: Sequence[str]) -> str:
        return shlex.join(words if self.target.user == 'root' else ['sudo', '-n', *words])

    def _ask(self, script: str) -> Finished:
        """The answer of a script that certainly ran to its end."""
        target = self.target
        answer = self._runner.run([
            'ssh', '-F', '/dev/null', '-T', '-x', '-a', *_options({
                'BatchMode': 'yes',
                'StrictHostKeyChecking': 'yes',
                'UserKnownHostsFile': target.known_hosts_file,
                'GlobalKnownHostsFile': '/dev/null',
                'UpdateHostKeys': 'no',
                'IdentitiesOnly': 'yes',
                'IdentityFile': target.key_file,
                'PreferredAuthentications': 'publickey',
                'ClearAllForwardings': 'yes',
                'ControlPath': 'none',
                'LogLevel': 'ERROR',
                'ConnectionAttempts': '1',
                'ConnectTimeout': str(CONNECT_S),
                'ServerAliveInterval': '5',
                'ServerAliveCountMax': '2',
            }), '-p', str(target.port), '-l', target.user, '--', target.address, script],
            timeout_s=target.timeout_s)
        if answer.code is None:
            raise Unavailable(f'{self.name} did not answer over SSH in time.', code='timeout')
        if answer.code == SSH_FAILED:
            raise self._no_session(answer.err)
        return answer

    def _no_session(self, complaint: str) -> Unavailable:
        """``ssh`` ends with 255. Only its own words for "never got in" prove that nothing ran."""
        if not _NOT_CONNECTED.search(complaint):
            return Unavailable(f'The SSH connection to {self.name} broke.', _AFTER_FAILED_LOGINS,
                               code='unreachable')
        if 'host key is known' in complaint:
            return Unavailable(f'The SSH host key of {self.name} is not confirmed yet.',
                               f'Compare it on the machine itself, then write it into '
                               f'{self.target.known_hosts_file}.', sent=False, code='pin_mismatch')
        if 'Host key verification failed' in complaint:
            return Unavailable(f'{self.name} showed an SSH host key that is not the confirmed one.',
                               f'Compare the key on the machine itself, then correct '
                               f'{self.target.known_hosts_file}.', sent=False, code='pin_mismatch')
        if 'Permission denied' in complaint:
            return Unavailable(f'{self.name} refused the SSH login of {self.target.user}.',
                               'Add the public key of hostnap to authorized_keys there, and check that '
                               'the hostnap user can read the private key.', sent=False, code='login_refused')
        if 'kex_exchange_identification' in complaint:
            return Unavailable(f'{self.name} closed the SSH connection before the login.',
                               _AFTER_FAILED_LOGINS, sent=False, code='unreachable')
        return Unavailable(f'{self.name} cannot be reached over SSH.', sent=False, code='unreachable')

    def _boot_id_in(self, text: str) -> str:
        plain = text.strip().replace('-', '').lower()
        if not re.fullmatch(r'[0-9a-f]{32}', plain):
            raise Unavailable(f'{self.name} did not give a usable boot id.', _NEEDED_THERE,
                              code='bad_boot_id')
        return plain

    def _unclear(self, answer: Finished) -> Unavailable:
        return Unavailable(f'{self.name} gave no usable answer over SSH (exit status {answer.code}).',
                           _NEEDED_THERE)


class _Unit:
    """What ``systemctl show`` says about one unit."""

    def __init__(self, shown: Mapping[str, str]) -> None:
        self.known = shown['LoadState'] == 'loaded' and bool(shown['InvocationID'])
        settled = shown['ActiveState'] in {'inactive', 'failed'} or shown['SubState'] == 'exited'
        queued = shown.get(_JOB, '') not in {'', '0'}
        self.left_behind = settled and shown['TasksCurrent'] not in _NO_TASKS
        self.busy = queued or not settled or self.left_behind
        self.result = shown['Result']
        exited = shown['ExecMainCode'] == _CLD_EXITED and shown['ExecMainStatus'].isdigit()
        self.exit_code = int(shown['ExecMainStatus']) if exited else None
        self._began, self._main_ended, self._restarts = (
            int(shown[key]) if shown.get(key, '').isdigit() else 0
            for key in (_BEGAN, _MAIN_ENDED, _RESTARTS))

    def began_anew_after(self, other: _Unit) -> bool:
        """Did somebody start it after the main process of ``other`` had ended? When systemd itself tries
        a run again after a failure (``Restart=on-failure``), that is still the same work."""
        return self._began > other._main_ended and self._restarts == 0


def _service(name: str) -> str:
    if not _SERVICE.fullmatch(name):
        raise BadConfig(f'"{name}" is not the name of a systemd service.')
    return name


def _start_and_judge(service: str) -> str:
    """A shell script that starts a service, waits for it, and fails unless a run of it began and
    ended well. ``systemctl`` calls it a success as well when a condition was not met, the service was
    active already, or somebody stopped a service that is not ``Type=oneshot``. So the script asks:
    a run has a new invocation id, and its main process ended with an exit status. A failed run whose
    main process a signal ended is told apart from one that failed by itself. ``ExecCondition=``
    also gives a new id when it says no, and then has a result of its own.

    The id is read before the state, so a run that somebody else begins between the two shows in the
    state and is left alone. One that begins in the moment after that is joined: its outcome counts,
    because it is a whole run of the service since the intent.
    An old failure is cleared first, or a start that is skipped would report it as its own.
    """
    name = shlex.quote(service)

    def shown(key: str) -> str:
        return f'"$(systemctl show --value --property={key} {name})"'

    return '; '.join([
        f'before={shown("InvocationID")}',
        f'state={shown("ActiveState")}',
        f'[ "$state" = failed ] && systemctl reset-failed {name}',
        f'[ "$state" = inactive ] || [ "$state" = failed ] || exit {_BUSY}',
        f'systemctl start --wait {name}; ended=$?',
        f'after={shown("InvocationID")}',
        f'state={shown("ActiveState")}',
        f'code={shown("ExecMainCode")}',
        # What a signal ended was stopped, cut off or too slow, and did not fail by itself.
        f'[ "$ended" = 0 ] || [ "$after" = "$before" ] || [ "$state" != failed ] || [ "$code" = 0 ] || '
        f'[ "$code" = {_CLD_EXITED} ] || exit {_UNFINISHED}',
        '[ "$ended" = 0 ] || exit "$ended"',
        f'[ -n "$after" ] && [ "$after" != "$before" ] || exit {_SKIPPED}',
        f'result={shown("Result")}',
        f'[ "$result" != exec-condition ] || exit {_SKIPPED}',
        f'[ "$result $code" = "success {_CLD_EXITED}" ] || exit {_UNFINISHED}'])


def _literal(argument: str) -> str:
    """systemd replaces ``$NAME`` in the arguments of a unit, even without a shell."""
    return argument.replace('$', '$$')


def _options(values: Mapping[str, str]) -> list[str]:
    return [word for key, value in values.items() for word in ('-o', f'{key}={value}')]
