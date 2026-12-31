"""hostnapd: the threads around the engine, the signals, and what systemd is told.

One thread runs the engine, one reads each power source, one delivers alerts; the wake fronts and
the API have their own. The main thread only watches: it tells systemd how things are and waits
for a signal or for trouble.

Stopping changes nothing on the host. The engine finishes the tick it is in, and whatever was under
way is in the journal and goes on after the restart. That holds as well for a kill or a power cut,
so there is nothing to clean up and no state in which the daemon may not be stopped.

A thread that ends when it should not, or a tick that never comes back, ends the daemon with an
error. systemd starts it again, and a fresh process is the one repair that always works.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import logging
import math
import os
import select
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from functools import partial
from pathlib import Path
from typing import Protocol

from . import __version__
from .alerts import heartbeat
from .answer import FRESH_S
from .api import ApiServer, hide_ids
from .config import Config, ConfigProblems, ControllerConfig, Problem, advice, file_problems, load
from .engine import Snapshot
from .model import BadConfig, HostnapError, Mode, Phase, Refused
from .store import Severity, Store
from .web.page import about_drill, said
from .wiring import DATABASE, App, Ports, assemble, real_ports

log = logging.getLogger('hostnap')
event_log = logging.getLogger('hostnap.events')

DEFAULT_CONFIG = Path('/etc/hostnap/hostnap.toml')
LOCK_FILE = 'hostnapd.lock'
HEARTBEAT_FILE = 'hostnap.prom'

# Exit codes. After REFUSED another start at once is of no use, so systemd tries again only every minute:
# the owner may repair it meanwhile, a disk may come late, another hostnapd may end.
DONE, FAILED, REFUSED = 0, 1, 2

SLOWEST_POWER_LOOK_S = 60.0     # a reading counts for 150 s, so one may be missed
REPORT_S = 10.0                 # how often the main thread looks when nobody rings
LATE_S = 60.0                   # an engine that should have woken this long ago hangs
STOP_WAIT_S = 45.0              # one request that changes something on the host takes 40 s at most
LINGER_S = 2.0                  # for the threads that only read or send messages
RELOCK_S = 60.0                 # until a state directory that could not be used is tried again
ALERTS_AGAIN_S = 60.0           # after the alerts could not even be read
SAME_LINE_S = 3600.0            # the same complaint is written once in this time

NOTICE = 25     # between INFO and WARNING, as in the journal
logging.addLevelName(NOTICE, 'NOTICE')
_LEVELS = {Severity.INFO: logging.INFO, Severity.NOTICE: NOTICE, Severity.ALERT: logging.WARNING}


class Server(Protocol):
    """The API server. ``start`` returns once it listens; ``stop`` ends its threads."""

    def start(self) -> None: ...

    def stop(self) -> None: ...


# --- the log ------------------------------------------------------------------------------------

class LineFormatter(logging.Formatter):
    """One line per record. For the journal it begins with the priority as ``<6>``, for a terminal
    with the level in words. The text of an exception is left out, because it may quote anything."""

    def __init__(self, *, journal: bool) -> None:
        super().__init__()
        self._journal = journal

    def format(self, record: logging.LogRecord) -> str:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1]:
            text += f' ({where(record.exc_info[1])})'
        line = ' '.join(''.join(char if char.isprintable() else ' ' for char in text).split())
        if self._journal:
            return f'<{_priority(record.levelno)}>{line}'
        return f'{logging.getLevelName(record.levelno).lower()}: {line}'


class NoRepeats(logging.Filter):
    """A complaint that comes with every tick is written once an hour. Events pass: each of them
    happened, even if two read the same."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        super().__init__()
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._written: dict[str, float] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == event_log.name:
            return True
        now, text = self._monotonic(), record.getMessage()
        with self._lock:
            self._written = {one: at for one, at in self._written.items() if now - at < SAME_LINE_S}
            if text in self._written:
                return False
            self._written[text] = now
        return True


def _priority(level: int) -> int:
    for at_least, priority in ((logging.CRITICAL, 2), (logging.ERROR, 3), (logging.WARNING, 4), (NOTICE, 5),
                               (logging.INFO, 6)):
        if level >= at_least:
            return priority
    return 7


def set_up_logging(environ: Mapping[str, str]) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(LineFormatter(journal=_is_journal(environ)))
    handler.addFilter(NoRepeats())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def _is_journal(environ: Mapping[str, str]) -> bool:
    """Whether standard error leads to the journal itself, and not to a pipe or a file."""
    try:
        found = os.fstat(sys.stderr.fileno())
    except (OSError, ValueError):
        return False
    return environ.get('JOURNAL_STREAM') == f'{found.st_dev}:{found.st_ino}'


def where(error: BaseException) -> str:
    """The kind and place of an unexpected failure, without its text."""
    frames = traceback.extract_tb(error.__traceback__)
    place = f' at {Path(frames[-1].filename).name}:{frames[-1].lineno}' if frames else ''
    return f'{type(error).__name__}{place}'


# --- systemd ------------------------------------------------------------------------------------

class Systemd:
    """The notify protocol of systemd: datagrams to a socket named in the environment. Without that
    socket nothing is sent."""

    def __init__(self, address: str = '', watchdog_s: float | None = None) -> None:
        self._address = f'\0{address[1:]}' if address.startswith('@') else address
        self.watchdog_s = watchdog_s

    @classmethod
    def from_environment(cls, environ: MutableMapping[str, str]) -> Systemd:
        """Takes the variables out, so that no child process can speak for the daemon."""
        address = environ.pop('NOTIFY_SOCKET', '')
        after, whom = environ.pop('WATCHDOG_USEC', ''), environ.pop('WATCHDOG_PID', '')
        ours = not whom or whom == str(os.getpid())
        return cls(address, int(after) / 1e6 if after.isdecimal() and int(after) and ours else None)

    def tell(self, *messages: str) -> bool:
        """False if systemd could not take the message now, for example because it is busy starting
        the machine. A lost READY would end the daemon, so the caller has to repeat it."""
        if not self._address:
            return True
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1.0)
                sock.sendto('\n'.join(messages).encode(), self._address)
        except OSError:
            return False
        return True


def status_line(snapshot: Snapshot) -> str:
    """The present state in one line, for ``systemctl status``."""
    if not snapshot.failing and (drill := about_drill(snapshot)) is not None:
        line = '. '.join(filter(None, drill)).rstrip('.') + '.'
    else:
        line = _present_state(snapshot)
        if snapshot.mode is Mode.OBSERVE:
            line = f'Only observing. {line}'
    if snapshot.problem:
        line += f' Trouble: {snapshot.problem}'
    return for_everybody(' '.join(line.split()))


def for_everybody(text: str) -> str:
    """A sentence for the journal and for ``systemctl status``, which more people read than may use
    hostnap. The id of a lease or claim is the key to it, so none may stand there."""
    return str(hide_ids(said(text), ()))


def _present_state(snapshot: Snapshot) -> str:
    host = snapshot.host
    if snapshot.failing:
        return f'hostnap cannot check {host} at the moment.'
    if snapshot.phase is Phase.ASLEEP:
        wake = snapshot.next_wake
        return f'{host} is asleep.' + (f' It is to wake {_clock_time(wake.at)}.' if wake else '')
    if snapshot.phase is Phase.UNKNOWN:
        return f'It is not certain whether {host} is on. {snapshot.power_text}'
    if snapshot.phase is not Phase.AWAKE:
        does = {Phase.DRAINING: 'is going to sleep', Phase.POWERING_OFF: 'is switching off',
                Phase.WAKING: 'is waking up', Phase.RESTORING: 'is getting its guests back'}
        return f'{host} {does[snapshot.phase]}. {snapshot.step}'.strip()
    reasons = [reason.text for reason in snapshot.reasons if reason.counts]
    if reasons:
        more = f' There are {len(reasons) - 1} more reasons.' if len(reasons) > 2 else (
            ' There is one more reason.' if len(reasons) == 2 else '')
        return f'{host} is awake. {said(reasons[0])}{more}'
    if snapshot.virtual_sleep is not None:
        return f'{host} is not used and would be asleep now.'
    return f'{host} is awake and not used.' + (
        f' It may sleep {_clock_time(snapshot.sleeps_at)}.' if snapshot.sleeps_at is not None else '')


def _clock_time(at: float) -> str:
    return time.strftime('on %a at %H:%M' if at - time.time() > 86400 else 'at %H:%M', time.localtime(at))


# --- the state directory ------------------------------------------------------------------------

def find_state_dir(config: Config, environ: Mapping[str, str]) -> Path:
    """What the owner wrote counts most, then the directory that systemd has made for us."""
    from_systemd = environ.get('STATE_DIRECTORY', '').partition(':')[0]
    if from_systemd and 'controller.state_dir' not in config.given:
        return Path(from_systemd)
    return config.controller.state_dir


def state_dir_problem(folder: Path) -> Problem | None:
    """Why hostnapd could not keep its records there, as far as the user who asks can see. It would start
    all the same and wake the host, but never let it sleep, so no check may call that fine."""
    try:
        mode = folder.stat().st_mode
    except FileNotFoundError:
        # systemd makes the usual one, and hostnapd any other, but not the folders above it.
        if folder == ControllerConfig().state_dir or os.access(folder.parent, os.W_OK | os.X_OK):
            return None
        why = 'does not exist'
    except OSError as error:
        why = f'cannot be opened ({error.strerror})'
    else:
        files = [file for name in (DATABASE, LOCK_FILE) if (file := folder / name).exists()] \
            if os.access(folder, os.R_OK | os.W_OK | os.X_OK) else [folder]
        closed = [file for file in files if not os.access(file, os.R_OK | os.W_OK)]
        if not stat.S_ISDIR(mode):
            why = 'is not a folder'
        elif _others_may_change(mode):
            why = 'can be changed by other users'
        elif closed:
            why = f'cannot be used by this user, because of the rights of {closed[0]}'
        else:
            return None
    return Problem('controller.state_dir', f'cannot be used: {folder} {why}',
                   'The folder and everything in it must belong to the user hostnap. To make one: '
                   f'"sudo install -d -o hostnap -g hostnap -m 0700 {folder}".')


def _others_may_change(mode: int) -> bool:
    return bool(stat.S_IMODE(mode) & 0o022)


class StateLock:
    """At most one daemon works with a state directory. The kernel drops the lock when the process
    ends, however it ends.

    A directory that cannot be used at all, because its disk is missing, is no reason to stop:
    without its records hostnap still wakes the host, and never switches it off. ``keep`` tries
    again later. Whoever does use the records must have the lock: see ``insist``."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._file: int | None = None
        self._tried_at = -math.inf

    @property
    def held(self) -> bool:
        return self._file is not None

    def keep(self) -> None:
        """Take the lock if it is not held and can be had. Raises Refused if another daemon has it, and
        BadConfig if others can change what is in the directory."""
        if self.held or time.monotonic() - self._tried_at < RELOCK_S:
            return
        self._tried_at = time.monotonic()
        try:
            self._take()
        except OSError as error:
            log.warning('The state directory %s cannot be locked: %s. hostnap tries again every minute.',
                        self._folder, error.strerror)

    def insist(self) -> None:
        """For a database that is in use. The directory may work well while only the lock file in it
        does not, and then nothing else would keep a second daemon away from the same host."""
        if self.held:
            return
        try:
            self._take()
        except OSError as error:
            raise HostnapError(f'The file {self._folder / LOCK_FILE} cannot be used: {error.strerror}. It '
                               'keeps a second hostnapd away from the same records.',
                               'Make sure that no other hostnapd runs, then delete this file.') from error

    def _take(self) -> None:
        # Not its parents: they are missing when a disk is, and must not be made up.
        with contextlib.suppress(FileExistsError):
            self._folder.mkdir(mode=0o700)
        if _others_may_change(self._folder.stat().st_mode):
            raise BadConfig(f'The state directory {self._folder} can be changed by other users.',
                            'Run "chmod go-w" on it, or name another one as state_dir in [controller].')
        file = os.open(self._folder / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            who = _process_in(file)
            os.close(file)
            if not isinstance(error, BlockingIOError):
                raise
            raise Refused(f'Another hostnapd{who} already works with {self._folder}.',
                          'Only one may run. "systemctl status hostnapd" shows whether it is the service.'
                          ) from None
        # Only for the message above. A full disk has no room for it, and the lock holds all the same.
        with contextlib.suppress(OSError):
            os.ftruncate(file, 0)
            os.pwrite(file, f'{os.getpid()}\n'.encode(), 0)
        self._file = file

    def release(self) -> None:
        if self._file is not None:
            os.close(self._file)
            self._file = None


def _process_in(file: int) -> str:
    with contextlib.suppress(OSError):
        number = os.pread(file, 20, 0).decode(errors='replace').strip()
        if number.isdecimal():
            return f' (process {number})'
    return ''


def write_heartbeat(path: Path, text: str) -> None:
    """Replaced as a whole, so that a monitor never reads half of it. It holds only times and
    counts, so everybody may read it; nobody else may write it."""
    fresh = path.with_name(f'{path.name}.new')
    file = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(file, 'w', encoding='utf-8') as out:
        os.fchmod(file, 0o644)
        out.write(text)
    fresh.replace(path)


# --- threads ------------------------------------------------------------------------------------

class Bell:
    """Wakes the main thread. Unlike the locks of ``threading`` it may be rung in a signal handler."""

    def __init__(self) -> None:
        self._ear, self._rope = socket.socketpair()
        self._ear.setblocking(False)
        self._rope.setblocking(False)

    def ring(self) -> None:
        with contextlib.suppress(OSError):      # full: it has been rung often enough; closed: too late
            self._rope.send(b'x')

    def wait(self, seconds: float) -> None:
        if select.select([self._ear], [], [], seconds)[0]:
            with contextlib.suppress(BlockingIOError):
                self._ear.recv(4096)

    def close(self) -> None:
        self._ear.close()
        self._rope.close()


class Pulse:
    """Whether the engine makes progress. Before each tick and each pause the engine says until
    when it will be heard of again.

    A tick gets ``App.tick_limit_s``, which follows from the configuration: it is the sum of the
    longest waits that one tick can meet. The watchdog in the systemd unit can therefore stay
    short and the same for everybody; it only has to notice that this process as a whole hangs."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self._due = math.inf

    def expect_within(self, seconds: float) -> None:
        self._due = self._monotonic() + seconds

    @property
    def beats(self) -> bool:
        return self._monotonic() <= self._due


class EventLog:
    """Writes every event to the log, once and in order, whoever recorded it."""

    def __init__(self, store: Store, since: float) -> None:
        """``since``: events from then on belong to this process, also those of the opening of the
        database."""
        self._store = store
        with store.read() as tx:
            ours = [event.seq for event in tx.latest_events(20) if event.at >= since]
            self._seq = min([tx.last_seq(), *(seq - 1 for seq in ours)])

    def write(self) -> None:
        with self._store.read() as tx:
            if tx.last_seq() < self._seq:       # a new file whose numbers begin lower
                self._seq = 0
            events = tx.events_after(self._seq)
        for event in events:
            event_log.log(_LEVELS[event.severity], '%s: %s', event.cause, for_everybody(event.text))
            self._seq = event.seq


class Daemon:
    """One running hostnap. ``run`` returns the exit code after ``stop`` or a failure."""

    def __init__(self, config: Config, ports: Ports, *, state_dir: Path, make_server: Callable[[App], Server],
                 systemd: Systemd | None = None, heartbeat_dir: Path | None = None,
                 speed: float = 1.0) -> None:
        """Takes the lock and builds everything; nothing runs yet. ``speed``: how many seconds of
        ``ports.clock`` pass in a real one, for simulated worlds."""
        self._systemd = systemd or Systemd()
        self._heartbeat = (heartbeat_dir or state_dir) / HEARTBEAT_FILE
        self._speed = speed
        self._lock = StateLock(state_dir)
        self._lock.keep()
        try:
            since = ports.clock.now()
            self.app = assemble(config, ports, state_dir=state_dir)
        except BaseException:
            self._lock.release()
            raise
        try:
            if self.app.store.durable:
                self._lock.insist()
            self._events = EventLog(self.app.store, since)
            self._server = make_server(self.app)
        except BaseException:
            self.app.close()
            self._lock.release()
            raise
        self._bell = Bell()
        self._pulse = Pulse()
        self._stopping = threading.Event()      # for the threads
        # Plain values, because signal handlers set them.
        self._stop_asked = False
        self._reload_asked = False
        self._failure = ''
        self._ticked = False
        self._told: set[str] = set()            # what systemd knows
        self._engine_thread = self._thread('engine', self._run_engine)
        self._look_now = {name: threading.Event() for name in self.app.panel.names}
        self._threads = [self._engine_thread, self._thread('alerts', self._deliver_alerts)]
        self._threads += [self._thread(f'power-{name}', partial(self._watch_power, name))
                          for name in self._look_now]

    # --- the main thread --------------------------------------------------------------------

    def stop(self) -> None:
        """Ask ``run`` to end. For signal handlers and other threads."""
        self._stop_asked = True
        self._bell.ring()

    def reload(self) -> None:
        """There is none; the log says so."""
        self._reload_asked = True
        self._bell.ring()

    @property
    def is_over(self) -> bool:
        """After ``run``: False if the engine was still in a tick when the time was up. The process
        must then end without waiting for its threads."""
        return not self._engine_thread.is_alive()

    def run(self) -> int:
        previous, threading.excepthook = threading.excepthook, self._thread_failed
        try:
            self._start()
            while not (self._stop_asked or self._failure):
                self._report()
                if self._reload_asked:
                    self._reload_asked = False
                    log.warning('hostnapd does not reload its configuration. Restart it instead: that '
                                'changes nothing on the host.')
                self._bell.wait(min(REPORT_S, (self._systemd.watchdog_s or math.inf) / 3))
            return self._end()
        finally:
            self._shut_down()
            threading.excepthook = previous

    def _start(self) -> None:
        app = self.app
        if app.store.problem:
            log.error('%s', app.store.problem)
        self._record('controller-started', f'hostnapd {__version__} has started.')
        app.fronts.start()      # before the first tick, which would find them out of service
        app.answer.start()      # after the fronts: a claim that comes at once opens its listeners
        try:
            self._server.start()
        except OSError as error:
            raise HostnapError(f'The API cannot be opened: {error.strerror or "unknown reason"}.',
                               'Look at "socket" and "listen" in the table [api].') from error
        for thread in self._threads:
            thread.start()

    def _report(self) -> None:
        """Tell systemd how things are, and notice an engine that hangs."""
        if not self._pulse.beats:
            self._fail(f'The engine has not come back for {self.app.tick_limit_s:.0f} s.')
            return
        if self.app.answer.configured and not self.app.answer.fresh:
            # A tick that never comes back means the answerer hangs; systemd starts a fresh one
            # that reconciles whatever the last one left on the claim interface.
            self._fail(f'The answerer has not ticked for more than {FRESH_S:g} s.')
            return
        news = set()
        if self._ticked:
            news.add('READY=1')
        else:
            # The first look at a host that hangs takes longer than systemd's patience at a start.
            self._systemd.tell(f'EXTEND_TIMEOUT_USEC={int(3 * REPORT_S * 1e6)}')
        news.add(f'STATUS={status_line(self.app.engine.snapshot)}')
        if news != self._told and self._systemd.tell(*sorted(news - self._told)):
            self._told = news
        if self._systemd.watchdog_s is not None:
            self._systemd.tell('WATCHDOG=1')

    def _end(self) -> int:
        if self._failure:
            self._systemd.tell('STOPPING=1', f'STATUS=hostnapd ends because of a mistake. {self._failure}')
            log.critical('hostnapd ends because of a mistake. %s', self._failure)
            self._record_failure('daemon', f'hostnapd had to start again. {self._failure}')
            return FAILED
        self._systemd.tell('STOPPING=1', 'STATUS=hostnapd is stopping. The host stays as it is.')
        self._record('controller-stopped', 'hostnapd was asked to stop. The host stays as it is.')
        return DONE

    def _shut_down(self) -> None:
        self._stopping.set()
        for event in self._look_now.values():
            event.set()
        self.app.engine.nudge()
        deadline = time.monotonic() + STOP_WAIT_S
        for name, stop in (('API', self._server.stop), ('claim answers', self.app.answer.stop),
                           ('wake fronts', self.app.fronts.stop)):
            try:
                stop()
            except Exception as error:
                log.warning('The %s did not end properly (%s).', name, where(error))
        if self._engine_thread.ident is not None:
            self._engine_thread.join(max(0.0, deadline - time.monotonic()))
        try:
            if self.is_over:
                self._wait_for_the_others()
                self._write_events()
            else:
                log.warning('A step still waits for an answer. It is in the journal and goes on after the '
                            'next start.')
        finally:
            if self.is_over:
                self.app.store.close()
                self._lock.release()
            self._bell.close()

    def _wait_for_the_others(self) -> None:
        """Alerts and power sources may still wait for a device. They change nothing, so they get only
        a moment. A message that was sent but not noted is sent again after the next start."""
        deadline = time.monotonic() + LINGER_S
        for thread in self._threads:
            if thread.ident is not None:
                thread.join(max(0.0, deadline - time.monotonic()))

    # --- what the threads do ----------------------------------------------------------------

    def _run_engine(self) -> None:
        app, was_busy = self.app, True
        while not self._stopping.is_set():
            self._pulse.expect_within(app.tick_limit_s)
            if app.store.durable:
                self._lock.insist()
            else:
                self._lock.keep()
            delay_s = app.engine.tick() / self._speed
            busy = app.engine.snapshot.busy
            if busy and not was_busy:
                for event in self._look_now.values():
                    event.set()
            was_busy = busy
            self._write_events()
            self._write_heartbeat()
            self._ticked = True
            self._bell.ring()
            self._pulse.expect_within(delay_s + LATE_S)
            app.engine.wait(delay_s)

    def _watch_power(self, name: str) -> None:
        """Read one source, often while the host goes up or down. A failure costs one reading; the
        panel itself reports a source that stays silent."""
        controller, app, look_now = self.app.config.controller, self.app, self._look_now[name]
        while not self._stopping.is_set():
            try:
                app.panel.refresh(name)
            except Exception as error:
                log.error('Reading the power source "%s" failed (%s).', name, where(error))
            pause_s = controller.step_every_s if app.engine.snapshot.busy else controller.check_every_s
            look_now.wait(min(pause_s, SLOWEST_POWER_LOOK_S) / self._speed)
            look_now.clear()

    def _deliver_alerts(self) -> None:
        while not self._stopping.is_set():
            pause_s = ALERTS_AGAIN_S
            with self._survives('alerts', 'deliver alerts'):
                pause_s = self.app.alerts.deliver()
            self._stopping.wait(pause_s / self._speed)

    def _write_events(self) -> None:
        with self._survives('event-log', 'write all events to this log'):
            self._events.write()

    def _write_heartbeat(self) -> None:
        """Without the alerts there is none: a monitor that misses it is then the only one left to tell
        somebody."""
        with self._survives('heartbeat', f'write {self._heartbeat} for your monitoring'):
            write_heartbeat(self._heartbeat, heartbeat(self.app.engine.snapshot, len(self.app.alerts.open())))

    @contextlib.contextmanager
    def _survives(self, name: str, work: str) -> Iterator[None]:
        """For all that goes on around the ticks. Whatever fails there, for example over one damaged
        record that every restart would find again, must not keep hostnap from waking the host."""
        try:
            yield
        except (OSError, HostnapError) as error:
            log.warning('hostnapd could not %s: %s', work, getattr(error, 'strerror', None) or error)
        except Exception as error:
            trouble = f'hostnapd could not {work} ({where(error)}). One of its records may be damaged.'
            log.error('%s', trouble)
            self._record_failure(name, trouble)

    # --- threads that fail ------------------------------------------------------------------

    def _thread(self, name: str, work: Callable[[], None]) -> threading.Thread:
        def guarded() -> None:
            try:
                work()
            except HostnapError as error:
                self._fail(str(error))
            except BaseException as error:
                self._fail(f'The thread "{name}" has failed ({where(error)}).')
        return threading.Thread(target=guarded, name=name, daemon=True)

    def _thread_failed(self, failed: threading.ExceptHookArgs) -> None:
        """For the threads of the fronts, the answerer and the API. Those that serve one client may
        fail alone."""
        name = failed.thread.name if failed.thread else 'unknown'
        place = where(failed.exc_value) if failed.exc_value else 'no details'
        fronts = self.app.fronts
        known = {'api', 'answer-capture', 'answer-tick',
                 *(f'front-{one.name}' for one in (*fronts.listeners, *fronts.claim_listeners()))}
        if name in known:
            self._fail(f'The thread "{name}" has failed ({place}).')
        else:
            log.error('The thread "%s" has failed (%s).', name, place)

    def _fail(self, why: str) -> None:
        """The first failure counts; others only follow from it."""
        self._failure = self._failure or why
        self._bell.ring()

    # --- records ----------------------------------------------------------------------------

    def _record(self, cause: str, text: str) -> None:
        with self._survives('records', 'save an event'), self.app.store.tx() as tx:
            tx.event(cause, text)

    def _record_failure(self, name: str, text: str) -> None:
        """As a fault, so that a failure that comes back again and again alerts only once. The engine
        reports that it is over when it was not seen for a while."""
        try:
            with self.app.store.tx() as tx:
                fault = tx.fault_seen(f'tick:{name}', text)
                if fault.tolerated_at is None:
                    tx.fault_tolerated(fault.key)
                    tx.event('tick-failed', text, {'key': fault.key})
        except Exception as error:
            log.error('A failure could not be recorded (%s).', where(error))


# --- the command --------------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None, *, make_server: Callable[[App], Server] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='hostnapd', description='Lets a Proxmox VE host sleep when nobody uses it, and wakes it. It '
        'runs in the foreground; systemd starts and stops it. After a change of the configuration, restart '
        'it: that never changes anything on the host.')
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG, metavar='FILE',
                        help='the configuration file (default: %(default)s)')
    parser.add_argument('--check', action='store_true',
                        help='check the configuration and the files it names, then exit. Contacts nobody')
    parser.add_argument('--version', action='version', version=f'hostnapd {__version__}')
    options = parser.parse_args(argv)
    os.umask(0o077)     # whatever is created without a mode of its own is private
    set_up_logging(os.environ)
    try:
        config = _load(options.config)
        if options.check:
            return _check(config)
        return _serve(config, make_server or _api_server)
    except ConfigProblems as found:
        for problem in found.problems:
            log.error('%s: %s', options.config, problem)
        return REFUSED
    except HostnapError as error:
        log.error('%s', f'{error} {error.hint}'.strip())
        return REFUSED if isinstance(error, BadConfig | Refused) else FAILED
    except Exception as error:
        # Python would print the text of the error, and that may quote anything.
        log.critical('hostnapd ends because of a mistake (%s). Please report it.', where(error))
        return FAILED


def _load(path: Path) -> Config:
    config = load(path)
    problems = file_problems(config)
    if problems:
        raise ConfigProblems(str(path), problems)
    logging.getLogger().setLevel(config.controller.log_level.upper())
    return config


def _check(config: Config) -> int:
    """Build everything once, with a database that is thrown away: that reads every secret and
    judges every value, and asks nobody."""
    if problem := state_dir_problem(config.controller.state_dir):
        raise ConfigProblems(config.source, [problem])
    with tempfile.TemporaryDirectory(prefix='hostnapd-check-') as folder:
        assemble(config, real_ports(), state_dir=Path(folder)).close()
    for note in advice(config):
        print(f'Note: {note}')
    print(f'{config.source} is fine.')
    return DONE


def _serve(config: Config, make_server: Callable[[App], Server]) -> int:
    runtime_dir = os.environ.get('RUNTIME_DIRECTORY', '').partition(':')[0]
    daemon = Daemon(config, real_ports(), state_dir=find_state_dir(config, os.environ),
                    make_server=make_server, systemd=Systemd.from_environment(os.environ),
                    heartbeat_dir=Path(runtime_dir) if runtime_dir else None)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: daemon.stop())
    # Its usual effect is to end the process, which nobody means who asks for a reload.
    signal.signal(signal.SIGHUP, lambda *_: daemon.reload())
    code = daemon.run()
    if not daemon.is_over:
        logging.shutdown()
        os._exit(code)      # Python would wait for the thread that hangs
    return code


def _api_server(app: App) -> Server:
    return ApiServer(app, app.config.api)


if __name__ == '__main__':
    sys.exit(main())
