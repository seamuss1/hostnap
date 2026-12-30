"""``hostnap claim run`` as a real process: as a service of a real systemd and at a real terminal, with
the real ``hostnapd``. Only the server with the graphics card is simulated."""
from __future__ import annotations

import json
import os
import pty
import select
import shlex
import signal
import subprocess
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

FOLDER = Path('/simulated')
HOSTNAP = Path('/usr/local/bin/hostnap')
WORKER = Path('/usr/local/bin/worker')
PROCESS = f'^/usr/bin/python3 {WORKER} '      # and not the wrapper, which names it as well
LOG = Path('/var/tmp/worker.log')
TTL_S = 60.0            # the shortest that hostnap allows

# Works for some seconds and writes down every signal. Asked to end, it needs two more seconds.
WORK = '''#!/usr/bin/python3
import signal, sys, time
log = open("/var/tmp/worker.log", "a", buffering=1)
def note(number, frame):
    global end
    log.write(f"{signal.Signals(number).name}\\n")
    end = time.monotonic() + 2
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
    signal.signal(number, note)
end = time.monotonic() + float(sys.argv[1])
log.write("begin\\n")
while (left := end - time.monotonic()) > 0:
    time.sleep(min(left, 0.1))
log.write("end\\n")
sys.exit(int(sys.argv[2]))
'''


def run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=60).stdout


def claims() -> list[dict[str, Any]]:
    return [one['claim'] for one in json.loads(run(str(HOSTNAP), '--json', 'claim', 'list'))['claims']]


def until(what: str, condition: Callable[[], object], seconds: float = 20.0) -> float:
    """Returns how long it took."""
    begun = time.monotonic()
    while not condition():
        if time.monotonic() - begun > seconds:
            raise AssertionError(f'{what}: not within {seconds:.0f} s. The worker: {log()}')
        time.sleep(0.1)
    return time.monotonic() - begun


def log() -> list[str]:
    return LOG.read_text().split() if LOG.exists() else []


def works() -> bool:
    return subprocess.run(['pgrep', '-f', PROCESS], capture_output=True, check=False).returncode == 0


def daemon(verb: str) -> None:
    run('systemctl', verb, 'hostnapd')
    if verb != 'stop':
        until('hostnapd', lambda: subprocess.run([HOSTNAP, 'why'], capture_output=True,
                                                 check=False).returncode == 0)


def setUpModule() -> None:
    HOSTNAP.write_text('#!/bin/sh\n'
                       f'PYTHONPATH=/repo/src exec python3 -m hostnap --server {FOLDER}/api.sock "$@"\n')
    WORKER.write_text(WORK)
    for program in (HOSTNAP, WORKER):
        program.chmod(0o755)
    run('systemd-run', '--quiet', '--unit=simulator', '--setenv=PYTHONPATH=/repo/src', 'python3', '-m',
        'hostnap', 'simulate', '--serve', '--folder', str(FOLDER))
    starter = FOLDER / 'start-hostnapd'
    until('the simulator', starter.exists, 60)
    with (FOLDER / 'hostnap.toml').open('a') as settings:
        settings.write('\n[host.wake]\nautostart_grace = "1s"\n')
    unit = Path('/etc/systemd/system/hostnapd.service')
    unit.write_text(f'[Service]\nExecStart={starter}\nRestart=always\nRestartSec=1\n')
    run('systemctl', 'daemon-reload')
    daemon('start')


def command(*work: str) -> list[str]:
    return [str(HOSTNAP), 'claim', 'run', '--gpu', 'card0', '--ttl', '1m', '--reason', 'contract', '--',
            *(work or (str(WORKER), '600', '0'))]


class Case(unittest.TestCase):
    def setUp(self) -> None:
        LOG.unlink(missing_ok=True)
        until('the card is free', lambda: not claims(), TTL_S + 20)      # after a test that has failed


class Service(Case):
    """Started by systemd: no terminal, and systemd itself sends signals."""

    UNIT = 'work.service'

    def start(self, *work: str, settings: str = '') -> None:
        Path('/etc/systemd/system', self.UNIT).write_text(
            f'[Service]\nType=exec\nTimeoutStopSec=20\n{settings}\nExecStart={" ".join(command(*work))}\n')
        run('systemctl', 'daemon-reload')
        run('systemctl', 'start', self.UNIT)
        self.addCleanup(subprocess.run, ['systemctl', 'reset-failed', self.UNIT], capture_output=True)

    def show(self, key: str) -> str:
        return run('systemctl', 'show', '--value', f'--property={key}', self.UNIT).strip()

    def ended(self, seconds: float = 20.0) -> tuple[str, str]:
        until('the service ends', lambda: self.show('ActiveState') in ('inactive', 'failed'), seconds)
        return self.show('Result'), self.show('ExecMainStatus')

    def test_the_exit_code_reaches_systemd(self) -> None:
        for work, expected in (((str(WORKER), '1', '0'), ('success', '0')),
                               ((str(WORKER), '1', '7'), ('exit-code', '7')),
                               (('/bin/sh', '-c', "'kill -KILL $$$$'"), ('exit-code', '137'))):
            with self.subTest(work):
                self.start(*work)
                self.assertEqual(self.ended(), expected)
                self.assertEqual(claims(), [])

    def test_systemctl_stop(self) -> None:
        """systemd sends its signal to all processes of the unit, and the wrapper passes on its own one.
        With KillMode=mixed only the wrapper gets it, so the command hears it once."""
        for mode, signals in (('control-group', {1, 2}), ('mixed', {1})):
            with self.subTest(mode):
                LOG.unlink(missing_ok=True)
                self.start(str(WORKER), '600', '5', settings=f'KillMode={mode}')
                until('it works', lambda: log() == ['begin'])
                run('systemctl', 'stop', '--no-block', self.UNIT)
                until('the signal arrives', lambda: 'SIGTERM' in log())
                self.assertEqual(len(claims()), 1, 'the claim is held while the command still works')
                self.assertEqual(self.ended(), ('exit-code', '5'))
                self.assertIn(log().count('SIGTERM'), signals)
                self.assertEqual(log()[-1], 'end', 'it was not given the time to end')
                self.assertEqual(claims(), [])

    def test_the_wrapper_is_killed(self) -> None:
        """systemd ends the command as well. The claim then costs the rest of its time and no more."""
        self.start()
        until('it works', lambda: log() == ['begin'])
        run('systemctl', 'kill', '--kill-whom=main', '--signal=KILL', self.UNIT)
        self.assertEqual(self.ended(), ('signal', '9'))
        self.assertFalse(works())
        self.assertEqual(len(claims()), 1)
        until('the claim ends', lambda: not claims(), TTL_S + 10)

    def test_hostnapd_restarts_and_is_killed_meanwhile(self) -> None:
        self.start(str(WORKER), '80', '3')
        until('it works', lambda: log() == ['begin'])
        first = claims()[0]
        daemon('restart')
        time.sleep(15)
        run('systemctl', 'kill', '--kill-whom=main', '--signal=KILL', 'hostnapd')
        time.sleep(TTL_S - 5)       # longer than the claim would have lasted
        later = claims()
        self.assertEqual([one['id'] for one in later], [first['id']])
        self.assertGreater(later[0]['expires'], first['expires'] + 30)
        self.assertEqual(self.ended(40), ('exit-code', '3'))
        self.assertEqual(log(), ['begin', 'end'])
        self.assertEqual(claims(), [])

    def test_hostnapd_stays_away(self) -> None:
        """The command has to be gone before the claim ends."""
        self.start(str(WORKER), '600', '0')
        until('it works', lambda: log() == ['begin'])
        ends = claims()[0]['expires']
        daemon('stop')
        try:
            until('the command ends', lambda: not works(), TTL_S)
            left = ends - time.time()
            self.assertGreater(left, 0)
            self.assertEqual(log(), ['begin', 'SIGTERM', 'end'])
            self.assertEqual(self.ended(60), ('exit-code', '1'), 'it was stopped, so its work is not done')
        finally:
            daemon('start')
        until('the claim ends', lambda: not claims(), TTL_S + 20)


class Terminal(Case):
    """Typed by a person at a terminal, which sends signals of its own to everybody in front of it."""

    def type(self, *work: str) -> None:
        """As with "ssh -t machine hostnap claim run ...", without a shell in between."""
        self.open(command(*work))

    def open(self, program: list[str]) -> None:
        self.pid, self.terminal = pty.fork()
        if self.pid == 0:
            os.execv(program[0], program)
        self.shown = ''
        self.addCleanup(self.hang_up)

    def type_in_a_shell(self, *work: str, redirected: str = '') -> None:
        self.open(['/bin/bash', '--norc', '--noprofile', '-i'])
        os.write(self.terminal, f'{shlex.join(command(*work))}{redirected}; echo "code=$?."\n'.encode())
        until('it works', lambda: log() == ['begin'])

    def hang_up(self) -> None:
        if self.terminal >= 0:
            os.close(self.terminal)
            self.terminal = -1

    def read_until(self, text: str, seconds: float = 20.0) -> None:
        end = time.monotonic() + seconds
        while text not in self.shown:
            if not select.select([self.terminal], [], [], max(0.0, end - time.monotonic()))[0]:
                raise AssertionError(f'{text!r} never came after {self.shown!r}')
            self.shown += os.read(self.terminal, 4096).decode()

    def exit_code(self, seconds: float = 20.0) -> int:
        code: list[int] = []

        def ended() -> bool:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                code.append(os.waitstatus_to_exitcode(status))
            return bool(pid)
        until('the wrapper ends', ended, seconds)
        return code[0]

    def test_ctrl_c_arrives_once(self) -> None:
        self.type(str(WORKER), '600', '4')
        until('it works', lambda: log() == ['begin'])
        os.write(self.terminal, b'\x03')
        until('the signal arrives', lambda: 'SIGINT' in log())
        self.assertEqual(len(claims()), 1)
        self.assertEqual(self.exit_code(), 4)
        self.assertEqual(log(), ['begin', 'SIGINT', 'end'])
        self.assertEqual(claims(), [])

    def test_the_command_can_ask_the_person(self) -> None:
        self.type('/bin/bash', '-c', 'read -rp "Name? " name; echo "Hello $name"; exit 6')
        self.read_until('Name?')
        os.write(self.terminal, b'ann\n')
        self.read_until('Hello ann')
        self.assertEqual(self.exit_code(), 6)

    def test_ctrl_c_while_waiting_for_the_card(self) -> None:
        held = json.loads(run(str(HOSTNAP), '--json', 'claim', 'acquire', '--gpu', 'card0', '--ttl', '1m',
                              '--reason', 'other', '--wait'))['claim']
        self.addCleanup(run, str(HOSTNAP), 'claim', 'release', held['id'])
        self.type()
        self.read_until('has card0')
        os.write(self.terminal, b'\x03')
        self.assertEqual(self.exit_code(), 130)
        self.assertEqual([one['id'] for one in claims()], [held['id']])
        self.assertEqual(log(), [])

    def test_the_terminal_is_closed(self) -> None:
        self.type()
        until('it works', lambda: log() == ['begin'])
        self.hang_up()
        self.exit_code()
        self.assertFalse(works())
        self.assertIn('SIGHUP', log())
        self.assertEqual(claims(), [])

    def test_the_terminal_of_a_shell_is_closed(self) -> None:
        self.type_in_a_shell()
        self.hang_up()
        until('the command ends', lambda: not works())
        self.assertIn('SIGHUP', log())
        until('the claim is given back', lambda: not claims(), 5)

    def test_ctrl_z_and_fg(self) -> None:
        """Both stop and go on together. Later than the claim, the command is not allowed to go on."""
        for seconds, code, noted in ((3, 2, ['begin', 'end']), (TTL_S + 5, 2, ['begin', 'SIGTERM', 'end'])):
            with self.subTest(seconds):
                LOG.unlink(missing_ok=True)
                self.type_in_a_shell(str(WORKER), '10' if seconds < TTL_S else '600', '2')
                os.write(self.terminal, b'\x1a')
                self.read_until('Stopped')
                worker = run('pgrep', '-f', PROCESS).strip()
                self.assertEqual(run('ps', '-o', 'state=', '-p', worker).strip(), 'T')
                time.sleep(seconds)
                self.assertEqual(len(claims()), 1 if seconds < TTL_S else 0)
                os.write(self.terminal, b'fg; echo "code=$?."\n')
                self.read_until(f'code={code}.')
                self.assertEqual(log(), noted)
                self.assertEqual(claims(), [])
                self.hang_up()

    def test_a_command_that_does_not_read_from_the_terminal(self) -> None:
        """It has a group of its own, so the terminal tells only the wrapper."""
        self.type_in_a_shell(str(WORKER), '600', '4', redirected=' < /dev/null')
        os.write(self.terminal, b'\x1a')        # would stop hostnap alone, and is ignored
        time.sleep(2)
        self.assertNotIn('Stopped', self.shown)
        os.write(self.terminal, b'\x03')
        self.read_until('code=4.')
        self.assertEqual(log(), ['begin', 'SIGINT', 'end'])
        self.assertEqual(claims(), [])

    def test_a_command_that_wants_a_terminal_it_cannot_have(self) -> None:
        """Its input is elsewhere, so the kernel stops it as soon as it asks at the terminal. As the person
        cannot answer, it has to end and give the card back."""
        self.open(['/bin/bash', '--norc', '--noprofile', '-i'])
        asks = 'stty -echo < /dev/tty; read -rp "Password: " word < /dev/tty; exit 0'
        os.write(self.terminal, f'{shlex.join(command("/bin/bash", "-c", asks))} < /dev/null; '
                                'echo "code=$?."\n'.encode())
        self.read_until('code=143.')
        self.assertIn('wants to use the terminal', self.shown)
        self.assertEqual(claims(), [])

    def test_ctrl_c_ends_a_command_that_stands_still(self) -> None:
        """Some programs, such as ssh, stop only themselves when they may not ask, and the script around
        them waits."""
        script = f"echo begin > {LOG}; bash -c 'kill -TTIN $$'; exit 0"
        self.type_in_a_shell('/bin/bash', '-c', script, redirected=' < /dev/null')
        time.sleep(2)
        self.assertEqual(len(claims()), 1)
        os.write(self.terminal, b'\x03')
        self.read_until('code=130.')
        self.assertEqual(claims(), [])

    def test_the_wrapper_is_killed(self) -> None:
        """Nobody is left who could stop the command. docs/gpu-claims.md says so."""
        self.type()
        until('it works', lambda: log() == ['begin'])
        os.kill(self.pid, signal.SIGKILL)
        self.assertEqual(self.exit_code(), -9)
        self.assertTrue(works())
        run('pkill', '-KILL', '-f', PROCESS)
        self.assertEqual(len(claims()), 1)
        until('the claim ends', lambda: not claims(), TTL_S + 10)

    def test_nobody_reads_the_output_any_more(self) -> None:
        script = f'{" ".join(command(str(WORKER), "2", "5"))} 2>&1 | true; echo "${{PIPESTATUS[0]}}"'
        self.assertEqual(run('bash', '-c', script).strip(), '5')
        self.assertEqual(log(), ['begin', 'end'])


if __name__ == '__main__':
    unittest.main()
