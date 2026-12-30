"""``hostnap claim run -- command``: run a command for as long as it holds its graphics cards.

The command starts once the claim is granted. While it runs the claim is renewed; if that fails, the
command is stopped before the claim ends, because afterwards the cards may be somebody else's. The
claim is given back only when nothing of the command runs any more.

``run_with_claim`` decides and needs no real process. ``LocalProcesses`` is the adapter that starts
one: next to ``system.py`` this is the only place that does, because a command that keeps its
terminal and its signals does not fit behind ``ports.Runner``.
"""
from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self

from .claims import ClaimRequest, ClaimStatus
from .model import HostnapError, Refused, Unavailable
from .store import FINAL_CLAIMS

POLL_S = 3.0                # between two questions whether the claim is granted
RETRY_S = 2.0
PATIENCE_S = 60.0           # how long an answer that was lost is asked for again
RELEASE_PATIENCE_S = 30.0
KILLED_S = 10.0             # what the kernel needs at most to clear away a killed process
SIGNALLED = 128             # shells report a death by signal as this plus its number


class ClaimClient(Protocol):
    """The daemon, as seen by the command line. Raises ``Unavailable`` when it does not answer and
    ``Refused`` when it says no. Each call must come back within a few seconds."""

    def acquire(self, request: ClaimRequest) -> ClaimStatus: ...

    def find(self, claim_id: str) -> ClaimStatus: ...

    def renew(self, claim_id: str, ttl_s: float) -> ClaimStatus: ...

    def release(self, claim_id: str) -> ClaimStatus: ...


class Processes(Protocol):
    """The command, and the signals that people and programs send to hostnap instead of to it."""

    def check(self, command: Sequence[str]) -> None:
        """Raises ``Refused`` if there is no such program."""

    def start(self, command: Sequence[str]) -> None:
        """Raises ``Refused`` if it cannot be started."""

    def wait(self, timeout_s: float) -> int | None:
        """Sleep, but not longer than until the command ends or a signal comes. The signal is passed
        on to the command, if one runs, and its number returned."""

    def exit_code(self) -> int | None:
        """As a shell reports it. None while the command runs."""

    def waits_for_terminal(self) -> bool:
        """True if the command stands still because it wants a terminal that it cannot have."""

    def gone(self) -> bool:
        """True if nothing that the command started runs any more, or it never started."""

    def stop(self) -> None:
        """Ask it to end."""

    def kill(self) -> None:
        """End it without asking."""


def run_with_claim(client: ClaimClient, request: ClaimRequest, command: Sequence[str], processes: Processes,
                   monotonic: Callable[[], float], say: Callable[[str], None]) -> int:
    """Returns the exit code of the command; 128 plus its number if a signal came before the command
    was started; and never 0 if the command had to be stopped. Raises ``HostnapError`` if there was
    no claim, and then the command was not started. ``say`` gets lines for the person who waits."""
    processes.check(command)        # before a big machine is switched on for a typing error
    if not request.op_id:
        request = replace(request, op_id=f'run-{secrets.token_hex(12)}')
    return _Run(client, request, processes, monotonic, say).run(command)


class _Run:
    def __init__(self, client: ClaimClient, request: ClaimRequest, processes: Processes,
                 monotonic: Callable[[], float], say: Callable[[str], None]) -> None:
        self._client = client
        self._request = request
        self._processes = processes
        self._monotonic = monotonic
        self._say = say
        self._claim_id = ''
        self._ends = 0.0            # of the claim, on the monotonic clock; never later than in truth
        self._signal: int | None = None     # the last one that arrived
        self._killed = False
        # The command is asked to end this long before the claim does, and killed a little before.
        self._stop_before_s = min(180.0, request.ttl_s / 3)
        self._kill_before_s = min(15.0, self._stop_before_s / 4)

    def run(self, command: Sequence[str]) -> int:
        status = self._acquire()
        self._claim_id = status.claim.id
        try:
            self._wait_for_cards(status)
            self._wait(0)
            if self._signal is not None:
                return SIGNALLED + self._signal
            self._say(f'{" and ".join(status.claim.gpus)} granted.')
            self._processes.start(command)
            return self._look_after()
        finally:
            if self._end_command():
                self._release()
            else:
                self._say('Something the command started cannot be stopped. The claim is not given back; it '
                          f'ends by itself in {self._left()}.')

    # -- before the command --

    def _acquire(self) -> ClaimStatus:
        """A lost answer may have made a claim. Its id is needed to give it back, so ask again with
        the same request id, even if a signal comes meanwhile."""
        give_up_at = self._monotonic() + PATIENCE_S
        maybe_made = False
        while True:
            try:
                return self._heard(lambda: self._client.acquire(self._request))
            except Unavailable as error:
                maybe_made |= error.sent
                if not maybe_made:
                    raise
                if self._monotonic() >= give_up_at:
                    self._say('hostnap may have made a claim before it fell silent. Such a claim ends by '
                              'itself; "hostnap claim list" shows it.')
                    raise
            self._wait(RETRY_S)

    def _wait_for_cards(self, status: ClaimStatus) -> None:
        """Until the claim is granted or a signal comes. While hostnap does not answer, for example
        because it is restarted, there is no news until the claim itself would have ended."""
        said = ''
        while self._signal is None:
            if status.claim.state in FINAL_CLAIMS:
                raise HostnapError(f'The claim was not granted. {status.note}'.rstrip())
            granted = status.claim.state == 'granted'
            if granted and status.left_s >= self._request.ttl_s / 2:
                return
            if not granted:
                if status.note and status.note != said:
                    self._say(status.note)
                    said = status.note
                self._wait(POLL_S)
            try:
                # One with little time left was granted long ago, while nobody could tell us.
                status = self._renew() if granted else self._heard(lambda: self._client.find(self._claim_id))
            except Refused:
                raise
            except HostnapError:
                if self._monotonic() >= self._ends:
                    raise
                self._wait(RETRY_S)

    # -- while it runs --

    def _look_after(self) -> int:
        renew_every_s = self._request.ttl_s / 3
        retry_s = max(RETRY_S, self._stop_before_s / 10)
        renew_at = self._monotonic() + renew_every_s
        problem = lost = ''
        while (code := self._processes.exit_code()) is None and not lost:
            if self._processes.waits_for_terminal():
                lost = ('The command wants to use the terminal, for example to ask for a password. It can '
                        'only do that if its input comes from the terminal too, without "<" or "|".')
            elif self._monotonic() >= renew_at:
                try:
                    self._renew()
                    renew_at, problem = self._monotonic() + renew_every_s, ''
                except Refused as error:
                    lost = str(error)
                except HostnapError as error:       # no answer, or trouble inside hostnap: not yet a no
                    renew_at = self._monotonic() + retry_s
                    if not problem:
                        self._say(f'The claim could not be renewed and is tried again: {error}')
                    problem = str(error)
            stop_at = self._ends - self._stop_before_s
            if self._monotonic() >= stop_at:
                lost = lost or f'The claim ends in {self._left()} and was not renewed. {problem}'.rstrip()
            if not lost:
                self._wait(min(renew_at, stop_at) - self._monotonic())
        if not lost or code is not None:
            return code or 0
        self._say(f'{lost} The command is stopped.')
        self._end_command()
        return self._processes.exit_code() or 1     # it may call its early end a success

    # -- after it --

    def _end_command(self) -> bool:
        """Whatever still runs has to end now, also what the command left behind. False if even a
        kill did not help."""
        if self._killed or self._processes.gone():
            return self._processes.gone()
        if self._processes.exit_code() is not None:
            self._say('What the command left running is stopped.')
        now = self._monotonic()
        # A claim that is already lost leaves no better limit than the usual time.
        kill_at = now + self._stop_before_s - self._kill_before_s
        if self._ends - self._kill_before_s > now:
            kill_at = min(kill_at, self._ends - self._kill_before_s)
        self._processes.stop()
        if self._gone_by(kill_at):
            return True
        self._say('The command did not end when asked, so it is killed.')
        self._processes.kill()
        self._killed = True
        return self._gone_by(self._monotonic() + KILLED_S)

    def _gone_by(self, when: float) -> bool:
        while not self._processes.gone():
            if (left_s := when - self._monotonic()) <= 0:
                return False
            self._wait(min(1.0, left_s))
        return True

    def _release(self) -> None:
        give_up_at = self._monotonic() + RELEASE_PATIENCE_S
        while True:
            try:
                self._client.release(self._claim_id)
                return
            except Refused:
                return              # there is no such claim any more
            except HostnapError as error:
                if self._monotonic() >= give_up_at:
                    self._say(f'hostnap did not confirm that the claim was given back: {error} It ends by '
                              f'itself in {self._left()}.')
                    return
            self._wait(RETRY_S)

    # -- helpers --

    def _heard(self, ask: Callable[[], ClaimStatus]) -> ClaimStatus:
        """Every answer tells how much time is left. It is counted from before the question."""
        asked_at = self._monotonic()
        status = ask()
        self._ends = asked_at + status.left_s
        return status

    def _renew(self) -> ClaimStatus:
        return self._heard(lambda: self._client.renew(self._claim_id, self._request.ttl_s))

    def _wait(self, seconds: float) -> None:
        number = self._processes.wait(max(0.0, seconds))
        if number is not None:
            self._signal = number

    def _left(self) -> str:
        return f'{max(0.0, self._ends - self._monotonic()):.0f} s'


# -- the real processes --

_ENDING = frozenset({signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT})
_FORWARDED = _ENDING | {signal.SIGUSR1, signal.SIGUSR2}
_WANTS_TERMINAL = frozenset({signal.SIGTTIN, signal.SIGTTOU})
_WAKING = frozenset({signal.SIGCHLD, signal.SIGALRM})       # for us alone: the command changed, time is over
_FROM_KERNEL = 128              # si_code of a signal that comes from the terminal, not from a program


class LocalProcesses:
    """Runs the command with hostnap's own terminal, input and output. Use it in a ``with`` block and
    from the only thread of a process: signals are blocked inside and fetched one by one.

    With a terminal as its input the command shares hostnap's process group, or it could not read
    from it; Ctrl-C then reaches both and is not passed on a second time. Otherwise it gets a group
    of its own, so that everything it starts can be stopped with it. The kernel then stops it as soon
    as it reads from the terminal in another way, as programs do that ask for a password.

    Whoever signals the wrapper and the command alike, as "systemctl stop" does, reaches the command
    twice. Nothing in the signal tells that apart from one that only the wrapper got.
    """

    def __init__(self) -> None:
        # What is ignored, as under nohup, stays ignored.
        self._forwarded = {number for number in _FORWARDED if signal.getsignal(number) != signal.SIG_IGN}
        self._child: subprocess.Popen[bytes] | None = None
        self._shares_group = os.isatty(0)
        # Ctrl-Z would stop only hostnap, and the command would work on while nobody renews the claim.
        self._held_back = self._forwarded | (set() if self._shares_group else {signal.SIGTSTP})
        self._old_mask: set[int] = set()

    def __enter__(self) -> Self:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)   # if it is ignored, exit codes are lost
        self._old_mask = set(signal.pthread_sigmask(signal.SIG_BLOCK, {*self._held_back, *_WAKING}))
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> None:
        while signal.sigtimedwait({*self._held_back, signal.SIGALRM}, 0) is not None:
            pass        # too late to pass it on, and unblocking would let it end or stop hostnap
        signal.pthread_sigmask(signal.SIG_SETMASK, self._old_mask)

    def check(self, command: Sequence[str]) -> None:
        if not command:
            raise Refused('There is no command to run.', 'Write it after "--".')
        if shutil.which(command[0]) is None:
            raise Refused(f'There is no program {command[0]}, or it may not be run.')

    def start(self, command: Sequence[str]) -> None:
        def unblock() -> None:
            signal.pthread_sigmask(signal.SIG_SETMASK, self._old_mask)
        try:
            self._child = subprocess.Popen(list(command), preexec_fn=unblock,
                                           process_group=None if self._shares_group else 0)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reason = error.strerror if isinstance(error, OSError) else 'an argument cannot be passed on'
            raise Refused(f'{command[0]} could not be started: {reason}.') from None

    def wait(self, timeout_s: float) -> int | None:
        # Not with ``sigtimedwait``: if hostnap itself is stopped until the time is over, as with Ctrl-Z,
        # Python gives back random numbers as a signal.
        signal.setitimer(signal.ITIMER_REAL, max(timeout_s, 0.001))     # 0 would mean never
        found = signal.sigwaitinfo({*self._forwarded, *_WAKING})
        signal.setitimer(signal.ITIMER_REAL, 0)
        if found.si_signo in _WAKING:
            return None
        if not self._command_has_it_too(found):
            self._send(found.si_signo)
        return found.si_signo

    def _command_has_it_too(self, found: signal.struct_siginfo) -> bool:
        """A terminal sends its signals to everybody in front of it. But that it is gone, for example
        because a connection broke, it tells only the first process of the session, and with
        "ssh -t machine hostnap claim run ..." that is hostnap."""
        told_alone = found.si_signo == signal.SIGHUP and os.getsid(0) == os.getpid()
        return self._shares_group and found.si_code == _FROM_KERNEL and not told_alone

    def exit_code(self) -> int | None:
        code = None if self._child is None else self._child.poll()
        return SIGNALLED - code if code is not None and code < 0 else code

    def waits_for_terminal(self) -> bool:
        if self._child is None or self._shares_group:       # those who share it stop and go on with us
            return False
        try:        # only looks: an exit status is left for ``poll``
            stopped = os.waitid(os.P_PID, self._child.pid, os.WSTOPPED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:       # it has ended this very moment
            return False
        return stopped is not None and stopped.si_status in _WANTS_TERMINAL

    def gone(self) -> bool:
        if self._child is None:
            return True
        return self._child.poll() is not None and (self._shares_group or not _group_lives(self._child.pid))

    def stop(self) -> None:
        self._send(signal.SIGTERM)

    def kill(self) -> None:
        self._send(signal.SIGKILL)

    def _send(self, number: int) -> None:
        if self._child is None:
            return
        # A stopped process takes note of a signal only when it goes on.
        for each in (number, signal.SIGCONT) if number in _ENDING else (number,):
            if self._shares_group:
                self._child.send_signal(each)
            elif _group_lives(self._child.pid):
                with suppress(ProcessLookupError):
                    os.killpg(self._child.pid, each)


def _group_lives(group: int) -> bool:
    """Does any process of the group still run? One that has ended but was not collected by its
    parent does not count: in a container there may be nobody who ever does that."""
    for stat in Path('/proc').glob('[0-9]*/stat'):
        with suppress(OSError):
            # The name of the program, in brackets, may itself contain spaces and brackets.
            state, _, its_group = stat.read_text(errors='replace').rpartition(')')[2].split()[:3]
            if int(its_group) == group and state not in 'ZX':
                return True
    return False
