"""The real ports: clock, processes, network and HTTPS.

Only this module (and ``pve.py``, ``remote.py`` and ``power/`` through it) touches the world.
Everything here has a time limit that covers the whole call, and nothing here retries an
action that may have taken effect.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import math
import os
import re
import selectors
import signal
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlencode, urlsplit

from .config import AnswerConfig
from .model import BadConfig, HostnapError, Refused, Unavailable
from .ports import Answer, Finished, Runner

CONNECT_S = 4.0            # a machine that is on accepts within a second; one that is off never does
LOOKUP_FAILED = 'the name could not be looked up'
IDLE_REUSE_S = 4.0         # pveproxy closes an idle connection after 5 s
MAX_ANSWER_BYTES = 2_000_000
MAX_OUTPUT_BYTES = 1_000_000
CHILD_ENVIRONMENT = {
    'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
    'LC_ALL': 'C.UTF-8',
}


class _Deadline:
    """One time limit for a whole call. A socket timeout alone starts again with every byte."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        remaining = self._end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining


# --- connecting -------------------------------------------------------------------------------

_Address = tuple[socket.AddressFamily, socket.SocketKind, int, str, Any]     # as from getaddrinfo


class _Lookup:
    """One name lookup in a thread of its own. The resolver has no time limit that a caller could
    set, and the name server may be a guest of the very host that sleeps."""

    def __init__(self, host: str, port: int) -> None:
        self._where = (host, port)
        self._addresses: Sequence[_Address] = ()
        self._error: OSError = socket.gaierror(socket.EAI_AGAIN, LOOKUP_FAILED)
        self.done = threading.Event()
        threading.Thread(target=self._run, name=f'lookup {host}', daemon=True).start()

    def _run(self) -> None:
        try:
            self._addresses = socket.getaddrinfo(*self._where, type=socket.SOCK_STREAM)
        except UnicodeError:
            pass    # a name that cannot be written in DNS; the error above says it
        except OSError as error:
            self._error = error
        finally:
            self.done.set()

    def addresses(self) -> Sequence[_Address]:
        if not self._addresses:
            raise self._error
        return self._addresses


_lookups: dict[tuple[str, int], _Lookup] = {}
_lookups_lock = threading.Lock()


def _resolve(host: str, port: int, deadline: _Deadline) -> Sequence[_Address]:
    """The addresses of a host, or ``socket.gaierror``, also when the time is up: that must not
    pass for the silence of the host itself. A lookup that still hangs is shared by all who ask
    for the same name, so that their threads do not pile up."""
    try:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except (socket.gaierror, UnicodeError):
        pass    # a name and not an address
    with _lookups_lock:
        lookup = _lookups.get((host, port))
        if lookup is None or lookup.done.is_set():
            lookup = _lookups[host, port] = _Lookup(host, port)
    with contextlib.suppress(TimeoutError):
        lookup.done.wait(deadline.left())
    return lookup.addresses()


def _connect(addresses: Sequence[_Address], deadline: _Deadline) -> socket.socket:
    """A connection to the first address that accepts one, else the error of the last. Each address
    gets an equal share of the time left, so that a silent one does not hide the next."""
    last: OSError = TimeoutError()
    for index, (family, kind, protocol, _, address) in enumerate(addresses):
        share = deadline.left() / (len(addresses) - index)
        try:
            sock = socket.socket(family, kind, protocol)
        except OSError as error:    # this machine has no IPv6, for example
            last = error
            continue
        try:
            sock.settimeout(share)
            sock.connect(address)
            return sock
        except OSError as error:
            sock.close()
            last = error
    raise last


# --- clock ------------------------------------------------------------------------------------

class _Timex(ctypes.Structure):
    """The head of the kernel's ``struct timex``; ``rest`` leaves room for all of it."""
    _fields_ = [
        ('modes', ctypes.c_uint), ('offset', ctypes.c_long), ('freq', ctypes.c_long),
        ('maxerror', ctypes.c_long), ('rest', ctypes.c_char * 512)]


UNSYNCHRONISED_ERROR_US = 16_000_000  # systemd's own limit; the kernel's error estimate grows to it


def _clock_error_us() -> int | None:
    """The kernel's estimate of the clock error. None if it may not be asked, for example
    under ``ProtectClock=`` in a systemd unit."""
    try:
        timex = _Timex()     # modes = 0: only read, which needs no privilege
        if ctypes.CDLL(None, use_errno=True).adjtimex(ctypes.byref(timex)) < 0:
            return None
        return int(timex.maxerror)
    except (OSError, AttributeError):
        return None


TIMESYNCD_MARK = '/run/systemd/timesync/synchronized'    # systemd-timesyncd: set once since this boot


class SystemClock:
    def __init__(self, runner: Runner) -> None:
        self._runner = runner
        self._was_synchronised = False

    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def boot_id(self) -> str:
        """Kernel boot id. A container shares it, and the monotonic clock, with its host, so
        the two stay consistent there as well."""
        try:
            with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as file:
                return parse_boot_id(file.read())
        except (OSError, ValueError) as error:
            raise HostnapError('The boot id of this machine cannot be read.',
                               'hostnap needs Linux with /proc mounted.') from error

    def synchronised(self) -> bool:
        """Whether the clock was set from a time source since this machine started. Once it was, it
        stays right enough for times of day: the kernel calls a clock unsynchronised again after
        about nine hours without its source, for example while the internet is away, and no
        backup should wait for that."""
        if not self._was_synchronised:
            self._was_synchronised = self._is_synchronised_now() or os.path.exists(TIMESYNCD_MARK)
        return self._was_synchronised

    def _is_synchronised_now(self) -> bool:
        """The rule of ``timedatectl``, asked directly where possible: it is read every tick."""
        error_us = _clock_error_us()
        if error_us is not None:
            return error_us < UNSYNCHRONISED_ERROR_US
        try:
            answer = self._runner.run(['timedatectl', 'show', '--property=NTPSynchronized', '--value'],
                                      timeout_s=5.0)
        except Unavailable:
            return False
        return answer.code == 0 and answer.out.strip() == 'yes'


def parse_boot_id(text: str) -> str:
    """32 lowercase hex digits. Anything else is an error, never "another boot"."""
    plain = text.strip().replace('-', '').lower()
    if not re.fullmatch(r'[0-9a-f]{32}', plain):
        raise ValueError('not a boot id')
    return plain


# --- processes --------------------------------------------------------------------------------

class ProcessRunner:
    """Runs one program at a time per call, each in a process group of its own."""

    def run(self, argv: Sequence[str], *, stdin: str = '', env: Mapping[str, str] | None = None,
            timeout_s: float = 20.0) -> Finished:
        deadline = _Deadline(timeout_s)
        child = _start(argv, stdin, {**CHILD_ENVIRONMENT, **(env or {})})
        try:
            capture = _Capture(child)
            in_time = capture.until_exit(deadline)
        finally:
            _end_group(child)
        out, err = capture.rest()
        if capture.overflowed:
            raise Unavailable(f'{argv[0]} printed more than {MAX_OUTPUT_BYTES} bytes and was stopped.')
        return Finished(child.returncode if in_time else None, out, err)


def _start(argv: Sequence[str], stdin: str, env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    source = os.memfd_create('stdin')   # memory, so a large input cannot block on a full pipe
    try:
        with os.fdopen(os.dup(source), 'wb') as file:
            file.write(stdin.encode())
        os.lseek(source, 0, os.SEEK_SET)
        return subprocess.Popen(list(argv), stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=dict(env), cwd='/', start_new_session=True)
    except (OSError, ValueError) as error:
        # Only the program is named: arguments and environment may be private.
        reason = error.strerror if isinstance(error, OSError) else 'invalid argument'
        raise Unavailable(f'{argv[0]} could not be started: {reason}.',
                          'Check that the program is installed and may be run by the hostnap user.',
                          sent=False) from None
    finally:
        os.close(source)


class _Capture:
    """Collects the output of a child until the child itself ends.

    Waiting for the pipes to close instead would wait for every background process that
    inherited them.
    """

    def __init__(self, child: subprocess.Popen[bytes]) -> None:
        assert child.stdout is not None and child.stderr is not None
        self._child = child
        self._pipes = {child.stdout.fileno(): bytearray(), child.stderr.fileno(): bytearray()}
        self.overflowed = False
        for fd in self._pipes:
            os.set_blocking(fd, False)

    def until_exit(self, deadline: _Deadline) -> bool:
        """True if the child ended by itself before the deadline."""
        ended = os.pidfd_open(self._child.pid)
        try:
            with selectors.DefaultSelector() as selector:
                for fd in (*self._pipes, ended):
                    selector.register(fd, selectors.EVENT_READ)
                while not self.overflowed:
                    ready = [key.fd for key, _ in selector.select(deadline.left())]
                    for fd in ready:
                        if fd != ended and not self._read(fd):
                            selector.unregister(fd)
                    if ended in ready:
                        return True
        except TimeoutError:
            pass
        finally:
            os.close(ended)
        return False

    def _read(self, fd: int) -> bool:
        """False when nobody can write to the pipe any more."""
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return True
        self._pipes[fd] += chunk
        self.overflowed = self.overflowed or len(self._pipes[fd]) > MAX_OUTPUT_BYTES
        return bool(chunk)

    def rest(self) -> tuple[str, str]:
        """What is still in the pipes, without waiting for a process that left the group."""
        for fd, data in self._pipes.items():
            before = -1
            while not self.overflowed and len(data) != before:
                before = len(data)
                self._read(fd)
        out, err = (data.decode(errors='replace') for data in self._pipes.values())
        for pipe in (self._child.stdout, self._child.stderr):
            assert pipe is not None
            pipe.close()
        return out, err


def _end_group(child: subprocess.Popen[bytes]) -> None:
    """Kills what is left of the group. The child is not reaped yet, so its number cannot
    belong to anybody else."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
    except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
        child.poll()   # it runs as another user (sudo) or hangs in the kernel: nothing more to do


# --- network ----------------------------------------------------------------------------------

SILENCE = {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.EHOSTDOWN, errno.ETIMEDOUT, errno.ECONNRESET}


class SystemNetwork:
    """Reachability. The difference between False and None matters: silence from every probe
    helps to prove that a host is off, a probe that could not be sent proves nothing."""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner

    def ping(self, address: str, timeout_s: float = 2.0) -> bool | None:
        wait = max(1, math.ceil(timeout_s))
        try:
            answer = self._runner.run(['ping', '-n', '-c', '1', '-W', str(wait), '--', address],
                                      timeout_s=wait + 3.0)
        except Unavailable:
            return None
        if answer.code == 0:
            return True
        complaint = answer.err.strip()   # "Operation not permitted", "Network is unreachable", ...
        if answer.code == 1 and (not complaint or 'No route to host' in complaint):
            return False
        return None

    def port_open(self, address: str, port: int, timeout_s: float = 2.0) -> bool | None:
        deadline = _Deadline(timeout_s)
        try:
            _connect(_resolve(address, port, deadline), deadline).close()
        except TimeoutError:
            return False
        except OSError as error:
            return False if error.errno in SILENCE else None
        return True

    def send_udp(self, payload: bytes, address: str, port: int, *, interface: str = '') -> None:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                if interface:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode())
                sock.sendto(payload, (address, port))
        except OSError as error:
            through = f' through {interface}' if interface else ''
            raise Unavailable(f'A packet to {address}:{port}{through} could not be sent: {error.strerror}.',
                              'Check the broadcast address and the interface name.', sent=False) from error


# --- answering for sleeping machines -------------------------------------------------------------

IP_TIMEOUT_S = 5.0          # an "ip" command that takes longer is stuck, not slow
FRAME_MAX = 9000            # room for a jumbo frame and the link-layer header
ETH_P_ALL = 0x0003          # every frame on the interface, in and out
IFF_UP = 0x1                # the administrative state of an interface
# The rule of a claimed address must come before the rule of the main table (32766), or the
# replies would leave through the management interface.
RULE_PRIORITY = 2070
RULES_MAX = 256             # rules removed in one sweep of the claim table; more is a mistake


def _complaint(done: Finished) -> str:
    return (done.err or done.out or '').strip()[:200] or f'exit code {done.code}'


def _read_file(path: str) -> str | None:
    try:
        with open(path, encoding='ascii') as file:
            return file.read().strip()
    except (OSError, ValueError):
        return None


def _conf_value(interface: str, name: str) -> int | None:
    """One value of the kernel's per-interface IPv4 settings."""
    text = _read_file(f'/proc/sys/net/ipv4/conf/{interface}/{name}')
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def answer_settings(interface: str, management: str) -> tuple[tuple[str, str, tuple[int, ...], str], ...]:
    """The kernel settings a claim needs: (interface, setting, the values that pass, what to say).
    The value that counts is the larger of the setting under "all" and the interface's own. Only
    hostnap answers ARP for a claimed address, and only while it holds the address."""
    return (
        (interface, 'arp_ignore', (8,), '8: the kernel must never answer ARP on the claim interface'),
        (management, 'arp_ignore', (1, 2),
         '1 or 2: the kernel must not answer there for an address of another interface'),
        (interface, 'arp_announce', (2,), '2'),
        (management, 'arp_announce', (2,), '2'),
        (interface, 'rp_filter', (0, 2),
         '0 or 2: the strict check drops the traffic of a claimed address'),
    )


def _effective(interface: str, name: str) -> int | None:
    """The value the kernel acts on: the larger of the "all" setting and the interface's own.
    None when either cannot be read: a setting nobody can read is not a setting to rely on."""
    both = (_conf_value('all', name), _conf_value(interface, name))
    if None in both:
        return None
    return max(value for value in both if value is not None)


class AFPacketSource:
    """One AF_PACKET socket on the claim interface: frames out, frames in. The socket is opened
    on the first use, so a controller that never claims anything never holds one. Frames hostnap
    sent come back to it; the answerer knows its own addresses and lets them pass."""

    def __init__(self, interface: str) -> None:
        self._interface = interface
        self._socket: socket.socket | None = None
        self._selector: selectors.DefaultSelector | None = None

    def send(self, frame: bytes) -> None:
        sock = self._open()
        try:
            sock.send(frame)
        except OSError as error:
            raise Unavailable(f'A frame could not be sent on {self._interface}: {error.strerror}.',
                              'Check that the interface is up and that hostnap has CAP_NET_RAW.',
                              sent=False) from error

    def recv(self, timeout_s: float) -> bytes | None:
        """One frame, or None when none came within the time."""
        self._open()
        assert self._selector is not None
        try:
            if not self._selector.select(max(0.0, timeout_s)):
                return None
        except OSError as error:
            raise Unavailable(f'The claim socket of {self._interface} failed: {error.strerror}.',
                              'The interface may be gone; the answerer releases every claim.') from error
        assert self._socket is not None
        try:
            return self._socket.recv(FRAME_MAX)
        except OSError as error:
            raise Unavailable(f'A frame could not be read from {self._interface}: {error.strerror}.',
                              'The interface may be gone; the answerer releases every claim.') from error

    def close(self) -> None:
        if self._selector is not None:
            self._selector.close()
            self._selector = None
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def _open(self) -> socket.socket:
        if self._socket is None:
            try:
                sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
                sock.bind((self._interface, 0))
            except OSError as error:
                raise Unavailable(f'The claim socket could not be opened on {self._interface}: '
                                  f'{error.strerror}.',
                                  'hostnap needs CAP_NET_RAW to answer ARP; check the unit file.') \
                    from error
            selector = selectors.DefaultSelector()
            selector.register(sock, selectors.EVENT_READ)
            self._socket, self._selector = sock, selector
        return self._socket


class LinuxAnswerNet:
    """``ports.AnswerNet`` against a real kernel. The claimed addresses sit on the claim interface
    as /32s with a finite life, so a controller that dies loses them on its own; the frames go
    through one AF_PACKET socket; the policy rules keep the replies of a claimed address on the
    claim interface. Every failure is a ``HostnapError``, and the answerer decides what it means."""

    def __init__(self, config: AnswerConfig, runner: Runner) -> None:
        self._config = config
        self._runner = runner
        self._source: AFPacketSource | None = None

    # --- what the interface is ----------------------------------------------------------------------

    @property
    def _interface(self) -> str:
        interface = self._config.interface
        if not interface:
            raise HostnapError('No claim interface is set.',
                               'Set "interface" in the table [answer] to the interface that carries '
                               'the claimed addresses.')
        return interface

    def claim_mac(self) -> str:
        interface = self._interface
        mac = _read_file(f'/sys/class/net/{interface}/address')
        if mac is None:
            raise HostnapError(f'The claim interface {interface} does not exist.',
                               'Check "interface" in the table [answer].')
        return mac.lower()

    def our_macs(self) -> frozenset[str]:
        found = set()
        try:
            names = os.listdir('/sys/class/net')
        except OSError as error:
            raise HostnapError(f'The network interfaces could not be listed: {error.strerror}.',
                               'The answerer needs to read /sys/class/net.') from error
        for name in names:
            if _read_file(f'/sys/class/net/{name}/type') == '1':    # 1 is Ethernet
                mac = _read_file(f'/sys/class/net/{name}/address')
                if mac:
                    found.add(mac.lower())
        return frozenset(found)

    def selftest(self) -> list[str]:
        """Every reason not to claim, in plain sentences. What cannot be read is a reason too.
        The last step installs the one route of the claim table, which also shows that "ip" is
        there and that hostnap may change routes."""
        config = self._config
        interface, management, lan = config.interface, config.management, config.lan_cidr
        if not interface or not management or lan is None:
            return ['The table [answer] must name the claim interface, the management interface and '
                    'the LAN.']
        problems: list[str] = []
        for name in (interface, management):
            flags = _read_file(f'/sys/class/net/{name}/flags')
            try:
                up = flags is not None and int(flags, 16) & IFF_UP != 0
            except ValueError:
                up = False
            if not up:
                problems.append(f'The interface {name} does not exist or is down.')
        if problems:
            return problems
        claim = _read_file(f'/sys/class/net/{interface}/address')
        own = _read_file(f'/sys/class/net/{management}/address')
        if not claim or not own:
            problems.append(f'The network card address of {interface} or {management} cannot be read.')
        elif claim.lower() == own.lower():
            # With one card address for both, a reply for a claimed address could not be told
            # from the controller's own traffic, and frames of our own would look like the owner's.
            problems.append(f'{interface} and {management} have the same network card address; the '
                            'claim interface needs one of its own, such as a macvlan child.')

        def check(device: str, name: str, allowed: tuple[int, ...], wanted: str) -> None:
            found = _effective(device, name)
            if found is None:
                problems.append(f'net.ipv4.conf.{device}.{name} cannot be read.')
            elif found not in allowed:
                problems.append(f'net.ipv4.conf.{device}.{name} is in effect {found} and must be {wanted}.')

        for device, name, allowed, wanted in answer_settings(interface, management):
            check(device, name, allowed, wanted)
        if not problems:
            try:
                self._ip('-4', 'route', 'replace', str(lan), 'dev', interface, 'table',
                         str(self._config.table))
            except HostnapError as error:
                problems.append(f'The route table of the claimed addresses cannot be installed: {error}')
        return problems

    # --- the addresses ------------------------------------------------------------------------------

    def addresses(self) -> frozenset[str]:
        interface = self._interface
        found = {str(info['local'])
                 for row in self._ip_json('-4', 'addr', 'show', 'dev', interface)
                 for info in row.get('addr_info', ())
                 if isinstance(info, dict) and info.get('family') == 'inet' and 'local' in info}
        return frozenset(found)

    def add_address(self, address: str, valid_lft: int) -> None:
        """The /32 with a finite life, and the rule that sends what comes from it through the
        claim table. ``noprefixroute`` and ``preferred_lft 0`` keep the address out of the
        controller's own traffic: the kernel never chooses it as a source. The finite
        ``valid_lft`` makes the kernel drop it when hostnap stops renewing it."""
        self._check_address(address)
        table = str(self._config.table)
        self._ip('-4', 'addr', 'add', f'{address}/32', 'dev', self._interface, 'noprefixroute',
                 'valid_lft', str(int(valid_lft)), 'preferred_lft', '0')
        rules = self._ip('-4', 'rule', 'show', 'from', f'{address}/32', 'table', table)
        if not rules.out.strip():
            self._ip('-4', 'rule', 'add', 'from', f'{address}/32', 'table', table,
                     'priority', str(RULE_PRIORITY))

    def renew_address(self, address: str, valid_lft: int) -> None:
        self._check_address(address)
        self._ip('-4', 'addr', 'change', f'{address}/32', 'dev', self._interface, 'noprefixroute',
                 'valid_lft', str(int(valid_lft)), 'preferred_lft', '0')

    def remove_address(self, address: str) -> None:
        """The rule first, then the address. Done when the address is gone, whatever "ip" said:
        the kernel may have dropped it at the end of its life a moment earlier."""
        self._check_address(address)
        self._ip('-4', 'rule', 'del', 'from', f'{address}/32', 'table', str(self._config.table),
                 check=False)
        done = self._ip('-4', 'addr', 'del', f'{address}/32', 'dev', self._interface, check=False)
        if done.code != 0 and address in self.addresses():
            raise HostnapError(f'{address} could not be removed from {self._interface}: '
                               f'{_complaint(done)}.',
                               'Check that hostnap has CAP_NET_ADMIN.')

    def remove_all(self) -> None:
        """Every address on the claim interface, and every rule that points at the claim table:
        also the rule of an address whose life has already ended."""
        for address in sorted(self.addresses()):
            self.remove_address(address)
        for _ in range(RULES_MAX):
            if self._ip('-4', 'rule', 'del', 'table', str(self._config.table), check=False).code != 0:
                break

    # --- the frames ---------------------------------------------------------------------------------

    def send(self, frame: bytes) -> None:
        self._open_source().send(frame)

    def recv(self, timeout_s: float = 1.0) -> bytes | None:
        return self._open_source().recv(timeout_s)

    def close(self) -> None:
        if self._source is not None:
            self._source.close()
            self._source = None

    def _open_source(self) -> AFPacketSource:
        if self._source is None:
            self._source = AFPacketSource(self._interface)
        return self._source

    # --- the helpers --------------------------------------------------------------------------------

    def _check_address(self, address: str) -> None:
        """Refuse anything that is not one canonical IPv4 address before it reaches ``ip``."""
        try:
            canonical: str | None = str(ipaddress.IPv4Address(address))
        except ValueError:
            canonical = None
        if canonical != address:
            raise HostnapError(f'{address!r} is not one canonical IPv4 address.',
                               'An [[answer.address]] must be a plain address such as 192.0.2.50.')

    def _ip(self, *args: str, check: bool = True) -> Finished:
        try:
            done = self._runner.run(['ip', *args], timeout_s=IP_TIMEOUT_S)
        except Unavailable:
            raise HostnapError('The program "ip" could not be run.',
                               'Install the package iproute2, which has the program "ip".') from None
        if check and done.code != 0:
            raise HostnapError(f'"ip {" ".join(args)}" failed: {_complaint(done)}.',
                               'Check that hostnap has CAP_NET_ADMIN and that the interface exists.')
        return done

    def _ip_json(self, *args: str) -> list[dict[str, Any]]:
        try:
            done = self._runner.run(['ip', '-j', *args], timeout_s=IP_TIMEOUT_S)
        except Unavailable:
            raise HostnapError('The program "ip" could not be run.',
                               'Install the package iproute2, which has the program "ip".') from None
        if done.code != 0:
            raise HostnapError(f'"ip -j {" ".join(args)}" failed: '
                               f'{(done.err or done.out or "").strip() or f"exit code {done.code}"}.',
                               'Check that the interface exists.')
        try:
            rows = json.loads(done.out or '[]')
        except ValueError:
            raise HostnapError('"ip" did not answer with JSON.',
                               'Check that the program "ip" comes from the package iproute2.') from None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


# --- HTTPS ------------------------------------------------------------------------------------

def normal_fingerprint(text: str) -> str:
    """A SHA-256 certificate fingerprint as 64 lowercase hex digits, from any usual spelling."""
    plain = re.sub(r'^sha-?256[:= ]', '', text.strip().lower()).replace(':', '').replace(' ', '')
    if not re.fullmatch(r'[0-9a-f]{64}', plain):
        raise BadConfig('A certificate fingerprint must be SHA-256: 64 hex digits, with or without colons.',
                        'On Proxmox VE, `pvenode cert info` prints it.')
    return plain


def shown_fingerprint(plain: str) -> str:
    """The spelling Proxmox shows, for comparing by eye."""
    return ':'.join(plain[i:i + 2] for i in range(0, len(plain), 2)).upper()


class HttpsTransport:
    """One HTTPS server.

    The server is trusted by exactly one of: a pinned certificate (``pins``, several so that a
    certificate can be replaced), a CA file, or the CAs of the system. There is no unchecked
    mode. Plain ``http`` is accepted for loopback addresses, and with ``plain_http`` for a device
    that offers nothing else, such as a watt meter; even then no request that carries a password
    or a token leaves the controller. Safe for several threads.
    """

    def __init__(self, url: str, *, pins: Sequence[str] = (), ca_file: str = '',
                 name: str = '', max_answer_bytes: int = MAX_ANSWER_BYTES,
                 plain_http: bool = False) -> None:
        self._host, self._port, self._tls = _parse_url(url, plain_http)
        self._readable = not self._tls and not _is_loopback(self._host)
        if pins and ca_file:
            raise BadConfig('Give either certificate fingerprints or a CA file, not both.')
        self._pins = tuple(normal_fingerprint(pin) for pin in pins)
        self._ca_file = ca_file
        self._max_answer_bytes = max_answer_bytes
        self.name = name or f'{self._host}:{self._port}'
        self.fingerprint = ''   # of the certificate last accepted; tells which pin is in use
        self._idle: tuple[http.client.HTTPConnection, _Wire, float] | None = None
        self._lock = threading.Lock()

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                headers: Mapping[str, str] | None = None, timeout_s: float = 10.0) -> Answer:
        """The header names of the answer are in lower case. Beyond the codes named in the
        port there are 'certificate', 'ca_file', 'tls', 'closed', 'too_large', 'bad_answer' and
        'network'."""
        if self._readable and _shows_a_secret(headers or {}):
            raise Refused(f'{self.name} is reached without encryption, so no password is sent to it.')
        message = _compose(method, path, params, headers or {})
        deadline = _Deadline(timeout_s)
        # Only a GET uses a kept connection. The server may be closing it at this moment, and a
        # lost POST could not be told from one that was acted upon.
        kept = self._take_idle() if method == 'GET' else None
        if kept is not None:
            try:
                return self._exchange(*kept, message, deadline)
            except (ConnectionResetError, BrokenPipeError, ssl.SSLEOFError):
                pass    # closed while idle: once more on a new connection
            except (OSError, http.client.HTTPException) as error:
                raise self._failure(error, sent=True) from None
        try:
            connection, wire = self._open(deadline)
        except OSError as error:
            raise self._failure(error, sent=False) from None
        try:
            return self._exchange(connection, wire, message, deadline)
        except (OSError, http.client.HTTPException) as error:
            raise self._failure(error, sent=True) from None

    def close(self) -> None:
        kept = self._take_idle()
        if kept is not None:
            kept[0].close()

    def _take_idle(self) -> tuple[http.client.HTTPConnection, _Wire] | None:
        with self._lock:
            kept, self._idle = self._idle, None
        if kept is None:
            return None
        connection, wire, since = kept
        if time.monotonic() - since > IDLE_REUSE_S:
            connection.close()
            return None
        return connection, wire

    def _keep(self, connection: http.client.HTTPConnection, wire: _Wire) -> None:
        with self._lock:
            previous, self._idle = self._idle, (connection, wire, time.monotonic())
        if previous is not None:
            previous[0].close()

    def _open(self, deadline: _Deadline) -> tuple[http.client.HTTPConnection, _Wire]:
        """A connection whose certificate has been accepted. Nothing was sent on it yet."""
        addresses = _resolve(self._host, self._port, deadline)
        sock = _connect(addresses, _Deadline(min(CONNECT_S, deadline.left())))
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self._tls:
                sock.settimeout(deadline.left())
                sock = self._secure(sock)
        except BaseException:
            sock.close()
            raise
        connection = http.client.HTTPConnection(self._host, self._port)
        connection.auto_open = 0    # never reconnect behind our back, without the check
        wire = _Wire(sock)
        connection.sock = wire
        return connection, wire

    def _secure(self, sock: socket.socket) -> ssl.SSLSocket:
        if not self._pins:
            secured = self._ca_context().wrap_socket(sock, server_hostname=self._host)
            self.fingerprint = _fingerprint(secured)
            return secured
        secured = _unchecked_context().wrap_socket(sock, server_hostname=self._host)
        seen = _fingerprint(secured)
        if not any([hmac.compare_digest(seen, pin) for pin in self._pins]):
            secured.close()
            raise Unavailable(
                f'{self.name} showed a certificate that you have not confirmed. Nothing was sent to it.',
                f'Its fingerprint is {shown_fingerprint(seen)}. Compare it on the machine itself. If the '
                'certificate was renewed, add this fingerprint to the configuration.',
                sent=False, code='pin_mismatch')
        self.fingerprint = seen
        return secured

    def _ca_context(self) -> ssl.SSLContext:
        """Read for each connection: a Proxmox upgrade replaces the CA file for a moment, and
        that must cost one failed read, not the process."""
        try:
            context = ssl.create_default_context(cafile=self._ca_file or None)
        except OSError:
            raise Unavailable(f'The CA file {self._ca_file} cannot be read or holds no certificate.',
                                 'Copy /etc/pve/pve-root-ca.pem from the host again.',
                                 sent=False, code='ca_file') from None
        # Python 3.13 turned this on. Older Proxmox CAs lack the keyUsage extension it demands.
        # Chain and host name are still checked.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context

    def _exchange(self, connection: http.client.HTTPConnection, wire: _Wire, message: _Message,
                  deadline: _Deadline) -> Answer:
        wire.deadline = deadline
        reusable, response = False, None
        try:
            connection.request(message.method, message.target, message.body, dict(message.headers))
            response = connection.getresponse()
            data = response.read(self._max_answer_bytes + 1)
            if len(data) > self._max_answer_bytes:
                raise Unavailable(f'{self.name} sent an answer larger than {self._max_answer_bytes} bytes.',
                                     sent=True, code='too_large')
            if response.length:
                raise http.client.IncompleteRead(b'', response.length)
            reusable = response.isclosed() and not response.will_close
            return Answer(response.status, response.reason or '', _decode(data),
                          {key.lower(): value for key, value in response.getheaders()})
        finally:
            if reusable:
                self._keep(connection, wire)
            else:
                if response is not None:
                    response.close()    # it may be the last owner of the socket
                connection.close()

    def _failure(self, error: Exception, *, sent: bool) -> Unavailable:
        """The same failure in plain words. ``error`` itself is not quoted: some exceptions of
        the standard library repeat what was sent."""
        hint = ''
        if isinstance(error, TimeoutError):
            code, what = 'timeout', 'did not answer in time'
        elif isinstance(error, ssl.SSLCertVerificationError):
            code, what = 'certificate', f'has a certificate that is not trusted ({error.verify_message})'
            hint = 'Pin its fingerprint, or give the CA file that signed it.'
        elif isinstance(error, ssl.SSLError):
            code, what = 'tls', 'could not agree on an encrypted connection'
            hint = 'Check the address and the port.'
        elif isinstance(error, socket.gaierror):
            code, what = 'unreachable', 'has a name that cannot be looked up'
            hint = 'Use the IP address, or add the name to /etc/hosts.'
        elif isinstance(error, http.client.IncompleteRead | ConnectionResetError | BrokenPipeError):
            code, what = 'closed', 'closed the connection before it had answered'
        elif isinstance(error, http.client.HTTPException):
            code, what = 'bad_answer', 'did not answer in HTTP'
            hint = 'Check the address and the port.'
        elif isinstance(error, ConnectionRefusedError):
            code, what = 'unreachable', 'refused the connection'
        elif isinstance(error, OSError) and error.errno in {errno.EHOSTUNREACH, errno.ENETUNREACH}:
            code, what = 'unreachable', 'cannot be reached'
        else:
            code, what = 'network', 'could not be used because of a network error'
        return Unavailable(f'{self.name} {what}.', hint, sent=sent, code=code)


def server_fingerprint(url: str, timeout_s: float = 10.0) -> str:
    """The certificate fingerprint a server shows now, for its owner to confirm. Sends nothing."""
    host, port, _ = _parse_url(url)
    deadline = _Deadline(timeout_s)
    try:
        with _connect(_resolve(host, port, deadline), deadline) as sock:
            sock.settimeout(deadline.left())
            with _unchecked_context().wrap_socket(sock, server_hostname=host) as secured:
                return shown_fingerprint(_fingerprint(secured))
    except OSError as error:
        raise Unavailable(f'The certificate of {host}:{port} could not be read.',
                          'Check the address and the port.', sent=False) from error


def _parse_url(url: str, plain_http: bool = False) -> tuple[str, int, bool]:
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port, parts = None, None, urlsplit('')
    if (not host or parts.scheme not in {'https', 'http'} or parts.path not in {'', '/'}
            or parts.query or parts.fragment or '@' in parts.netloc):
        raise BadConfig('A server address must look like https://192.0.2.20:8006.')
    if parts.scheme == 'http' and not plain_http and not _is_loopback(host):
        raise BadConfig(f'http://{host} would send passwords unencrypted.', 'Use https.')
    return host, port or (443 if parts.scheme == 'https' else 80), parts.scheme == 'https'


def _shows_a_secret(headers: Mapping[str, str]) -> bool:
    """True for every login but digest, whose answer does not contain the password."""
    return any(name.lower() in {'cookie', 'x-auth-token'}
               or (name.lower() == 'authorization' and not value.lower().startswith('digest '))
               for name, value in headers.items())


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == 'localhost'


def _unchecked_context() -> ssl.SSLContext:
    """For pins: the caller compares the certificate itself, before it sends anything."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _fingerprint(sock: ssl.SSLSocket) -> str:
    return hashlib.sha256(sock.getpeercert(binary_form=True) or b'').hexdigest()


class _Wire:
    """A connected socket as ``http.client`` wants it, with one deadline for all reads and writes."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self.deadline = _Deadline(0)

    def sendall(self, data: bytes) -> None:
        self._sock.settimeout(self.deadline.left())
        self._sock.sendall(data)

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(_TimedReader(self._sock, self.deadline))

    def close(self) -> None:
        self._sock.close()


class _TimedReader(io.RawIOBase):
    def __init__(self, sock: socket.socket, deadline: _Deadline) -> None:
        self._sock = sock
        self._deadline = deadline
        self._raw = sock.makefile('rb', buffering=0)   # keeps the socket open until the body is read

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(self._deadline.left())
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _Message:
    """A request, checked and encoded before anything is opened."""

    def __init__(self, method: str, target: str, body: bytes | None, headers: Mapping[str, str]) -> None:
        self.method = method
        self.target = target
        self.body = body
        self.headers = headers


def _compose(method: str, path: str, params: Mapping[str, Any] | None,
             headers: Mapping[str, str]) -> _Message:
    if not re.fullmatch(r'/[!-~]*', path):
        raise BadConfig('A request path must start with "/" and hold no spaces or control characters.')
    for name, value in headers.items():
        if not re.fullmatch(r'[!-~](?:[ -~]*[!-~])?', value):
            # http.client would raise an error that quotes the value, which may be a secret.
            raise BadConfig(f'The value for the header {name} is empty or holds characters '
                            'that are not allowed.', 'Look for a line break in the secret file.')
    everything = {'Accept': 'application/json', 'User-Agent': 'hostnap', **headers}
    if params is None:
        return _Message(method, path, None, everything)
    kind = next((value for name, value in headers.items() if name.lower() == 'content-type'), '')
    if method != 'GET' and kind.startswith('application/json'):
        return _Message(method, path, json.dumps(dict(params), allow_nan=False).encode(), everything)
    given = {key: int(value) if isinstance(value, bool) else value
             for key, value in params.items() if value is not None}
    form = urlencode(given, doseq=True)
    if method == 'GET':
        return _Message(method, f'{path}?{form}' if form else path, None, everything)
    return _Message(method, path, form.encode(),
                    {**everything, 'Content-Type': 'application/x-www-form-urlencoded'})


def _decode(data: bytes) -> Any:
    try:
        return json.loads(data, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        return None


def _refuse_constant(name: str) -> float:
    raise ValueError(f'{name} is not JSON')
