"""``hostnap claim run``: the command never runs without its claim, and the claim is never given back
while the command runs."""
from __future__ import annotations

import os
import pty
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Sequence
from pathlib import Path

import hostnap
from hostnap.claim_run import LocalProcesses, run_with_claim
from hostnap.claims import ClaimRequest, ClaimStatus
from hostnap.model import Claim, HostnapError, Refused, Unavailable
from hostnap.store import StoreBusy

LOST = Unavailable('The answer got lost.')
DOWN = Unavailable('hostnap does not run.', sent=False)
TTL = 600.0


class Bench:
    """A daemon with one claim and a machine with one command, on one clock."""

    def __init__(self, *, granted_after_s: float = 0.0, runs_s: float = 100.0, code: int = 0) -> None:
        self.now = 1000.0
        self.log: list[str] = []
        self.said: list[str] = []
        # the daemon
        self.granted_after_s, self.ttl_s = granted_after_s, TTL
        self.requests: set[str] = set()
        self.made_at = self.expires = 0.0
        self.granted = False
        self.ended = ''
        self.fails: dict[str, list[Exception]] = {}
        self.down_from = self.down_until = float('inf')
        self.answers_after_s = 0.0          # how long an answer is on its way
        # the machine
        self.runs_s, self.code = runs_s, code
        self.started_at: float | None = None
        self.exited: int | None = None
        self.child_until = 0.0              # what the command leaves behind
        self.wants_terminal_from = float('inf')     # from then on it stands still
        self.stops_after_s: float | None = 5.0  # None: ignores the request
        self.kills_work = True
        self.signals: list[tuple[float, int]] = []

    # ClaimClient

    def answer(self, name: str) -> ClaimStatus:
        if self.down_from <= self.now < self.down_until:
            raise DOWN
        if not self.granted and not self.ended and self.now >= self.made_at + self.granted_after_s:
            self.granted, self.expires = True, self.now + self.ttl_s
        if self.granted and self.now >= self.expires:
            self.ended = 'expired'
        if queue := self.fails.get(name):
            raise queue.pop(0)
        state = self.ended or ('granted' if self.granted else 'preparing')
        until = self.expires if self.granted else self.made_at + 3600
        return ClaimStatus(Claim('c-1', ('card0',), 'alice', 'render', 0, 0, until, None, state),
                           '' if self.granted else 'bob has card0', max(0.0, until - self.now), None)

    def acquire(self, request: ClaimRequest) -> ClaimStatus:
        if self.down_from <= self.now < self.down_until:
            raise DOWN
        if request.op_id not in self.requests:
            self.made_at = self.now
        self.requests.add(request.op_id)
        return self.late(self.answer('acquire'))

    def find(self, claim_id: str) -> ClaimStatus:
        return self.late(self.answer('find'))

    def renew(self, claim_id: str, ttl_s: float) -> ClaimStatus:
        self.answer('renew')
        if self.ended:
            raise Refused('This claim has ended.')
        self.expires = max(self.expires, self.now + ttl_s)
        return self.late(self.answer('renewed'))

    def late(self, status: ClaimStatus) -> ClaimStatus:
        """It was true when it was sent."""
        self.now += self.answers_after_s
        return status

    def release(self, claim_id: str) -> ClaimStatus:
        status = self.answer('release')
        self.log.append('released' if self.gone() else 'released too early')
        self.ended = self.ended or 'released'
        return status

    # Processes

    def check(self, command: Sequence[str]) -> None:
        if command[0] == 'missing':
            raise Refused('There is no program missing.')

    def start(self, command: Sequence[str]) -> None:
        if command[0] == 'broken':
            raise Refused('It could not be started.')
        self.log.append('started' if self.granted and not self.ended else 'started without a claim')
        self.started_at = self.now

    def wait(self, timeout_s: float) -> int | None:
        for at, number in self.signals:
            if at <= self.now + timeout_s:
                self.signals.remove((at, number))
                self.now = max(self.now, at)
                if self.started_at is not None:
                    self.log.append(f'signal {number}')
                return number
        end = self.now + max(timeout_s, 0.001)
        if self.started_at is not None and self.exited is None:
            end = min(end, max(self.now, self.started_at + self.runs_s))
        self.now = end
        return None

    def exit_code(self) -> int | None:
        if self.started_at is not None and self.exited is None and self.now >= self.started_at + self.runs_s:
            self.exited = self.code
        return self.exited

    def waits_for_terminal(self) -> bool:
        return self.now >= self.wants_terminal_from

    def gone(self) -> bool:
        return self.started_at is None or (self.exit_code() is not None and self.now >= self.child_until)

    def stop(self) -> None:
        self.log.append('asked to stop')
        if self.stops_after_s is not None and self.started_at is not None:
            self.runs_s = min(self.runs_s, self.now + self.stops_after_s - self.started_at)
            self.child_until = min(self.child_until, self.now + self.stops_after_s)

    def kill(self) -> None:
        self.log.append('killed')
        if self.kills_work and self.started_at is not None:
            self.runs_s, self.child_until = min(self.runs_s, self.now - self.started_at), 0.0
            self.code = 137

    def run(self, *command: str) -> int:
        request = ClaimRequest(('card0',), 'alice', 'render', TTL)
        return run_with_claim(self, request, command or ('render',), self, lambda: self.now, self.said.append)


class Deciding(unittest.TestCase):
    def test_the_command_starts_with_the_grant_and_its_exit_code_is_returned(self) -> None:
        bench = Bench(granted_after_s=400, code=7)
        self.assertEqual(bench.run(), 7)
        self.assertEqual(bench.log, ['started', 'released'])
        self.assertEqual(bench.said, ['bob has card0', 'card0 granted.'])

    def test_a_long_command_keeps_its_claim(self) -> None:
        bench = Bench(runs_s=10 * TTL)
        self.assertEqual((bench.run(), bench.log), (0, ['started', 'released']))

    def test_no_claim_no_command(self) -> None:
        bench = Bench()
        with self.assertRaises(Refused):
            bench.run('missing')
        self.assertEqual(bench.requests, set(), 'a typing error does not wake a server')
        bench.ended = 'failed'
        with self.assertRaisesRegex(HostnapError, 'not granted'):
            bench.run()
        self.assertNotIn('started', bench.log)

    def test_a_command_that_cannot_start_gives_the_claim_back(self) -> None:
        bench = Bench()
        with self.assertRaises(Refused):
            bench.run('broken')
        self.assertEqual(bench.log, ['released'])

    def test_a_daemon_that_does_not_run_is_an_error_at_once(self) -> None:
        bench = Bench()
        bench.down_from = 0
        with self.assertRaises(Unavailable):
            bench.run()
        self.assertEqual(bench.now, 1000)

    def test_a_lost_answer_is_asked_for_again_with_the_same_request_id(self) -> None:
        bench = Bench()
        bench.fails = {'acquire': [LOST, DOWN, LOST], 'find': [LOST], 'renew': [LOST],
                       'release': [LOST, DOWN]}
        bench.runs_s = 500
        self.assertEqual(bench.run(), 0)
        self.assertEqual(len(bench.requests), 1)
        self.assertEqual(bench.log, ['started', 'released'])

    def test_a_lost_answer_is_not_asked_for_without_end(self) -> None:
        bench = Bench()
        bench.fails['acquire'] = [LOST] * 1000
        with self.assertRaises(Unavailable):
            bench.run()
        self.assertLessEqual(bench.now, 1000 + 65)
        self.assertEqual(bench.log, [])
        self.assertIn('may have made a claim', bench.said[-1])

    def test_a_claim_that_was_granted_long_ago_is_renewed_before_the_command_starts(self) -> None:
        for lost in ([], [LOST, DOWN]):
            with self.subTest(lost=len(lost)):
                bench = Bench(runs_s=250)
                bench.ttl_s = 200.0             # so much is left when the caller hears of it
                bench.fails['renew'] = list(lost)
                self.assertEqual(bench.run(), 0)
                self.assertEqual(bench.log, ['started', 'released'])

    def test_a_signal_while_waiting_gives_the_claim_back(self) -> None:
        for lost in ([], [LOST, LOST]):
            with self.subTest(lost=len(lost)):
                bench = Bench(granted_after_s=900)
                bench.fails['acquire'] = list(lost)
                bench.signals = [(1001, signal.SIGINT)]
                self.assertEqual(bench.run(), 130)
                self.assertEqual(bench.log, ['released'])

    def test_a_restart_of_hostnap_does_not_disturb_the_command(self) -> None:
        bench = Bench(runs_s=2 * TTL)
        bench.down_from, bench.down_until = 1150, 1390
        self.assertEqual((bench.run(), bench.log), (0, ['started', 'released']))

    def test_the_command_is_gone_before_a_claim_that_cannot_be_renewed_ends(self) -> None:
        for stops_after_s, log in ((5.0, ['started', 'asked to stop']),
                                   (None, ['started', 'asked to stop', 'killed'])):
            with self.subTest(stops_after_s):
                bench = Bench(runs_s=10 * TTL)
                bench.stops_after_s = stops_after_s
                bench.down_from, bench.down_until = 1150, float('inf')
                self.assertNotEqual(bench.run(), 0, 'it did not finish its work')
                self.assertEqual(bench.log, log)
                assert bench.started_at is not None
                self.assertLess(bench.started_at + bench.runs_s, bench.expires)
                self.assertIn('did not confirm', bench.said[-1])

    def test_a_slow_answer_does_not_make_the_claim_look_longer(self) -> None:
        bench = Bench(runs_s=10 * TTL)
        bench.answers_after_s = 100.0           # far longer than the reserve before the end
        bench.stops_after_s = None
        bench.down_from, bench.down_until = 1150, float('inf')
        bench.run()
        assert bench.started_at is not None
        self.assertEqual(bench.log, ['started', 'asked to stop', 'killed'])
        self.assertLess(bench.started_at + bench.runs_s, bench.expires)

    def test_trouble_inside_hostnap_is_not_the_end_of_the_claim(self) -> None:
        bench = Bench(runs_s=2 * TTL)
        bench.fails = {'renew': [StoreBusy('Somebody else holds the database.')],
                       'release': [StoreBusy('Somebody else holds the database.')]}
        self.assertEqual((bench.run(), bench.log), (0, ['started', 'released']))

    def test_a_claim_that_was_taken_away_ends_the_command_at_once(self) -> None:
        bench = Bench(runs_s=10 * TTL)
        bench.fails['renew'] = [Refused('This claim has ended.')]
        self.assertEqual(bench.run(), 1)
        self.assertEqual(bench.log, ['started', 'asked to stop', 'released'])
        self.assertLess(bench.now, 1000 + TTL / 2)

    def test_a_command_that_waits_for_a_terminal_it_cannot_have_does_not_keep_the_card(self) -> None:
        bench = Bench(runs_s=10 * TTL)
        bench.wants_terminal_from = 1100
        self.assertEqual(bench.run(), 1)
        self.assertEqual(bench.log, ['started', 'asked to stop', 'released'])
        self.assertIn('wants to use the terminal', bench.said[-1])

    def test_a_signal_reaches_the_command_which_ends_in_its_own_time(self) -> None:
        bench = Bench(runs_s=300, code=3)
        bench.signals = [(1100, signal.SIGTERM)]
        self.assertEqual(bench.run(), 3)
        self.assertEqual(bench.log, ['started', f'signal {signal.SIGTERM}', 'released'])

    def test_what_the_command_left_behind_is_stopped_before_the_release(self) -> None:
        bench = Bench()
        bench.child_until = float('inf')
        self.assertEqual(bench.run(), 0)
        self.assertEqual(bench.log, ['started', 'asked to stop', 'released'])

    def test_a_claim_is_not_given_back_while_something_still_runs(self) -> None:
        bench = Bench()
        bench.child_until = float('inf')
        bench.stops_after_s, bench.kills_work = None, False
        bench.run()
        self.assertEqual(bench.log, ['started', 'asked to stop', 'killed'])
        self.assertIn('not given back', bench.said[-1])

    def test_a_command_that_survives_a_kill_is_not_waited_for_a_second_time(self) -> None:
        bench = Bench(runs_s=10 * TTL)
        bench.stops_after_s, bench.kills_work = None, False
        bench.fails['renew'] = [Refused('This claim has ended.')]
        self.assertEqual(bench.run(), 1)
        self.assertEqual(bench.log, ['started', 'asked to stop', 'killed'])


class Output:
    """What a process writes. Reading waits for it, but not for ever."""

    def __init__(self, file: int) -> None:
        self._file, self._text = file, ''

    def until(self, text: str) -> str:
        while text not in self._text:
            if not select.select([self._file], [], [], 10)[0]:
                raise AssertionError(f'{text!r} never came after {self._text!r}')
            data = os.read(self._file, 4096)
            if not data:
                raise AssertionError(f'the output ended with {self._text!r}')
            self._text += data.decode()
        return self._text


class RealProcesses(unittest.TestCase):
    """Real ones, in a second Python, because signals are blocked for a whole process."""

    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        # Each child would compile hostnap again where the source folder cannot be written to.
        shutil.copytree(hostnap.__path__[0], Path(folder.name) / 'hostnap')
        cls.env = {**os.environ, 'PYTHONPATH': folder.name, 'PYTHONDONTWRITEBYTECODE': ''}

    def wrapper(self, script: str) -> tuple[subprocess.Popen[bytes], Output]:
        child = subprocess.Popen(
            [sys.executable, '-c', WRAPPER, script], start_new_session=True, env=self.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert child.stdout is not None
        self.addCleanup(child.stdout.close)
        self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait()))
        return child, Output(child.stdout.fileno())

    def patient(self, number: signal.Signals) -> tuple[subprocess.Popen[bytes], Output]:
        """A command that writes its process id and a full stop, and ends with 9 after the signal. Not a
        shell with a child: a signal to the child in the moment of its start would be lost."""
        return self.wrapper(f'exec {sys.executable} -c {shlex.quote(PATIENT)} {number.value}')

    def test_exit_codes(self) -> None:
        for script, code in (('exit 7', 7), ('kill -TERM $$', 143)):
            with self.subTest(script):
                self.assertEqual(self.wrapper(script)[0].wait(10), code)

    def test_signals_are_passed_on_and_the_wrapper_outlives_them(self) -> None:
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(number):
                child, output = self.patient(number)
                output.until('.')
                child.send_signal(number)
                self.assertEqual(child.wait(10), 9)
                self.assertEqual(output.until('got').count('got'), 1)

    def test_ctrl_z_does_not_stop_the_wrapper_of_a_command_that_would_go_on(self) -> None:
        child = subprocess.Popen([sys.executable, '-c', WRAPPER, 'echo ready; sleep 1; exit 3'], env=self.env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, process_group=0)
        self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait()))
        assert child.stdout is not None
        with child.stdout as output:
            Output(output.fileno()).until('ready')
            child.send_signal(signal.SIGTSTP)
            self.assertEqual(child.wait(10), 3)

    def test_a_stopped_command_can_still_be_ended(self) -> None:
        """A signal waits until a stopped process goes on, and nobody else would let it."""
        child, output = self.patient(signal.SIGTERM)
        stat = Path(f'/proc/{output.until(".").strip()[:-1]}/stat')
        os.killpg(int(stat.parent.name), signal.SIGSTOP)
        time.sleep(1)
        self.assertIn(') T', stat.read_text(), 'a pause that somebody wanted')
        child.send_signal(signal.SIGTERM)
        self.assertEqual(child.wait(10), 9)
        output.until('got')

    def test_a_command_that_asks_at_the_terminal_without_having_it_ends(self) -> None:
        """Its input is elsewhere, so it is not in front of the terminal, and the kernel stops it."""
        for asks in ('read line < /dev/tty', 'stty -echo < /dev/tty'):
            with self.subTest(asks):
                pid, terminal = pty.fork()
                if pid == 0:
                    os.dup2(os.open('/dev/null', os.O_RDONLY), 0)
                    os.execve(sys.executable, [sys.executable, '-c', WRAPPER, f'echo ready; {asks}; exit 0'],
                              self.env)
                self.addCleanup(os.close, terminal)
                Output(terminal).until('ready')
                for _ in range(100):
                    if (ended := os.waitpid(pid, os.WNOHANG))[0]:
                        break
                    time.sleep(0.1)
                else:       # then the kernel ends the command as well: nobody could let it go on
                    os.kill(pid, signal.SIGKILL)
                    ended = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(ended[1]), 128 + signal.SIGTERM)

    def test_a_wrapper_that_was_stopped_for_longer_than_it_waits_sees_no_signal(self) -> None:
        with subprocess.Popen([sys.executable, '-c', WAITS], env=self.env, stdout=subprocess.PIPE) as child:
            assert child.stdout is not None
            output = Output(child.stdout.fileno())
            output.until('ready')
            child.send_signal(signal.SIGSTOP)
            time.sleep(1)
            child.send_signal(signal.SIGCONT)
            self.assertEqual(output.until('.').split(), ['ready', 'None.'])

    def test_a_command_that_ends_between_two_questions_does_not_wait_for_a_terminal(self) -> None:
        processes = LocalProcesses()
        processes._shares_group = False
        processes.start(['true'])
        assert processes._child is not None
        os.waitid(os.P_PID, processes._child.pid, os.WEXITED | os.WNOWAIT)      # ended, and not collected
        self.assertFalse(processes.waits_for_terminal())
        self.assertEqual(processes.exit_code(), 0)

    def test_a_signal_under_nohup_and_one_after_the_end_change_nothing(self) -> None:
        child = subprocess.run([sys.executable, '-c', SIGNALS], env=self.env, timeout=20, check=False,
                               stdout=subprocess.PIPE)
        self.assertEqual((child.stdout.decode().strip(), child.returncode), ('None', 7))

    def test_what_a_command_leaves_running_is_stopped_too(self) -> None:
        child, output = self.wrapper('sleep 60 & echo "$!."')
        left = output.until('.').strip('.\n')
        self.assertEqual(child.wait(10), 0)
        stat = Path(f'/proc/{int(left)}/stat')
        if stat.exists():       # nobody collects orphans in a small container
            self.assertIn(') Z', stat.read_text())

    def test_ctrl_c_at_a_terminal_arrives_once(self) -> None:
        script = 'trap "echo got" INT; echo ready; read line || read line; echo "said $line"; exit 4'
        # Two signals in a row can look like one to a shell, so the wrapper itself ends if it sends one.
        wrapper = WRAPPER.replace('with Local', 'LocalProcesses._send = lambda *_: os._exit(99)\nwith Local')
        pid, terminal = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, '-c', wrapper, script], self.env)
        self.addCleanup(os.close, terminal)
        output = Output(terminal)
        output.until('ready')
        time.sleep(0.3)         # until the shell reads: just before that, it would only take note of a signal
        os.write(terminal, b'\x03')
        output.until('got')
        os.write(terminal, b'hello\n')      # it can still read from the terminal
        self.assertEqual(output.until('said hello').count('got'), 1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 4)

    def test_a_terminal_that_goes_away_ends_the_command(self) -> None:
        """The kernel tells only the first process of the session, and that is the wrapper here."""
        with tempfile.TemporaryDirectory() as folder:
            told = Path(folder) / 'told'
            script = f'trap "touch {told}; exit 0" HUP; echo ready; while :; do sleep 0.1; done'
            pid, terminal = pty.fork()
            if pid == 0:
                os.execve(sys.executable, [sys.executable, '-c', WRAPPER, script], self.env)
            Output(terminal).until('ready')
            os.close(terminal)
            for _ in range(100):
                if os.waitpid(pid, os.WNOHANG)[0]:
                    break
                time.sleep(0.1)
            else:
                os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            self.assertTrue(told.exists())

    def test_programs_that_do_not_exist(self) -> None:
        for command in ((), ('/no/such/program',)):
            with self.subTest(command), self.assertRaises(Refused):
                LocalProcesses().check(command)
        with self.assertRaisesRegex(Refused, 'could not be started'):
            LocalProcesses().start(['/etc/hostname'])


WRAPPER = '''
import os, sys, time
from hostnap.claim_run import LocalProcesses, run_with_claim
from hostnap.claims import ClaimRequest, ClaimStatus
from hostnap.model import Claim

class Client:
    def answer(self, *_):
        return ClaimStatus(Claim("c-1", ("card0",), "alice", "x", 0, 0, 0, None, "granted"), "", 600.0, 0.0)
    acquire = find = renew = release = answer

with LocalProcesses() as processes:
    code = run_with_claim(Client(), ClaimRequest(("card0",), "alice", "x", 600.0),
                          ["sh", "-c", sys.argv[1]], processes, time.monotonic,
                          lambda text: None)
sys.exit(code)
'''

PATIENT = '''
import os, signal, sys, time

def got(number, frame):
    os.write(1, b"got")     # print() must not be interrupted by itself
    sys.exit(9)

signal.signal(int(sys.argv[1]), got)
os.write(1, b"%d." % os.getpid())
while True:
    time.sleep(0.1)
'''

WAITS = '''
from hostnap.claim_run import LocalProcesses
with LocalProcesses() as processes:
    print("ready", flush=True)
    print(processes.wait(0.5), end=".", flush=True)
'''

SIGNALS = '''
import os, signal, sys
from hostnap.claim_run import LocalProcesses

signal.signal(signal.SIGHUP, signal.SIG_IGN)
with LocalProcesses() as processes:
    os.kill(os.getpid(), signal.SIGHUP)
    print(processes.wait(0), flush=True)
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(7)
'''


if __name__ == '__main__':
    unittest.main()
