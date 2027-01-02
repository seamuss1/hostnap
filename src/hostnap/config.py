# ruff: noqa: RUF009 -- the calls in dataclass bodies build the fields themselves
"""The configuration file: TOML in, frozen dataclasses out.

Each setting is declared once, as a dataclass field that carries its reader (type and allowed
range), default, unit and explanation. Loading, error messages and ``hostnap config show`` all
come from that one declaration. The key in the file is the field's name without the ending
``_s``: durations are written ``idle = "30m"`` or as a number of seconds, and arrive as ``idle_s``.

Loading collects every problem before it gives up, never repeats a value that might be a secret,
and does not depend on the time, the network or the secret files. Those are looked at by
``file_problems`` and ``read_secret``. Entries of a list are counted from 1 in setting paths.
"""
from __future__ import annotations

import difflib
import errno
import ipaddress
import math
import os
import re
import stat
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import time
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any, ClassVar, TypeVar, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .model import BadConfig, HookMoment, Kind, Role
from .schedule import DAY_NAMES, EVERY_DAY, Schedule, load_zone, parse_days, parse_time

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
KIB = 1024
MIB = 1024 * KIB

RIGHTS = ('read', 'wake', 'lease', 'claim', 'operate')

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
_T = TypeVar('_T')
_Reader = Callable[[Any], Any]


@dataclass(frozen=True)
class Problem:
    """One thing wrong with the configuration, and where."""
    path: str      # 'host.guest[2].role'
    message: str   # continues the path: 'host.guest[2].role' + ' ' + 'is missing'
    hint: str = ''

    def __str__(self) -> str:
        return f'{self.path} {self.message}.' + (f' {self.hint}' if self.hint else '')


class ConfigProblems(BadConfig):
    """Everything wrong with one configuration file: first single settings, then combinations."""

    def __init__(self, source: str, problems: Sequence[Problem]) -> None:
        count = 'one problem' if len(problems) == 1 else f'{len(problems)} problems'
        super().__init__('\n'.join([f'{source} has {count}:', *(f'  {found}' for found in problems)]),
                         'Correct the file, then run "hostnap config check".')
        self.problems = tuple(problems)


@dataclass(frozen=True)
class HostPort:
    """A network address with a port. IPv6 addresses are written in brackets."""
    host: str
    port: int

    def __str__(self) -> str:
        return f'[{self.host}]:{self.port}' if ':' in self.host else f'{self.host}:{self.port}'


# --- Values: each reader takes what TOML gave and returns the value or raises BadConfig whose
# --- message continues the setting's path. None of them repeats the value unless it cannot be a
# --- secret.

_DURATION = re.compile(r'(\d+(?:\.\d+)?) ?([smhd])', re.ASCII)
_SECONDS = {'s': 1, 'm': MINUTE, 'h': HOUR, 'd': DAY}
_AMOUNT = re.compile(r'(\d+(?:\.\d+)?) ?(B|KiB|MiB|GiB|kB|MB|GB)(/s)?', re.ASCII)
_BYTES = {'B': 1, 'kB': 10**3, 'MB': 10**6, 'GB': 10**9, 'KiB': KIB, 'MiB': MIB, 'GiB': 1024 * MIB}
_HOST_NAME = re.compile(r'(?=.{1,253}\Z)[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?', re.ASCII)
_SECRET_WORD = (r'(?:pass(?:word|wd|phrase)?|token|secret|credentials?'
                r'|(?:access|api|auth|encryption|private|secret)[-_]?key)')
_SECRET_KEY = re.compile(rf'(?:.*_)?{_SECRET_WORD}s?', re.IGNORECASE)

# The usual ways to put a secret into a command: within one argument ("--password=x", a header, JSON,
# an address), as an option with its value behind it ("--password", "x"), or as "-u", "name:x".
_SECRET_ARGUMENT = re.compile(
    rf'(?:{_SECRET_WORD}["\']?\s*[=:]\s*\S|\bbearer\s+\S|authorization\s*:|://[^/\s:@]*:[^/\s@]+@)',
    re.IGNORECASE)
_SECRET_OPTION = re.compile(rf'--?(?:[a-z0-9]+[-_])*{_SECRET_WORD}', re.IGNORECASE)
_KEPT_ELSEWHERE = re.compile(r'[/-]|@/|(?:file|env|fd):')   # a path, the next option, openssl's "file:"
_LOGIN = re.compile(r'(?!\d+:\d+\Z)[^\s:/]+:[^\s/]\S*')     # but not "1000:1000" or rsync's "nas:/data"


def parse_duration(value: str | float) -> float:
    """'30m', '2h', '1.5d' or a number of seconds, to seconds."""
    if isinstance(value, str):
        found = _DURATION.fullmatch(value.strip())
        seconds = _finite(float(found[1]) * _SECONDS[found[2]]) if found else None
    else:
        seconds = _finite(value)
    if seconds is None:
        raise BadConfig('is not a duration', 'Write "45s", "30m", "2h", "1d" or a number of seconds.')
    return seconds


def _finite(value: Any) -> float | None:
    """A number as a float; None for anything else and for what no float can hold."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def format_duration(seconds: float) -> str:
    """The shortest exact way to write a duration, in the form ``parse_duration`` reads."""
    for unit in ('d', 'h', 'm'):
        if seconds and seconds % _SECONDS[unit] == 0:
            return f'{int(seconds // _SECONDS[unit])}{unit}'
    return f'{seconds:.15g}s'


def _in_hours(seconds: float) -> str:
    """For sentences about sums, whose exact form may be '14450m'."""
    return f'{round(seconds / HOUR, 1):g} h'


def format_bytes(amount: float) -> str:
    for unit in ('GiB', 'MiB', 'KiB'):
        if amount and amount % _BYTES[unit] == 0:
            return f'{int(amount // _BYTES[unit])} {unit}'
    return f'{amount:g} B'


def _between(low: float, high: float, value: _T, number: float, write: Callable[[float], str]) -> _T:
    if not low <= number <= high:
        raise BadConfig(f'is out of range: {write(number)}',
                        f'It must be from {write(low)} to {write(high)}.')
    return value


def _duration(low: float, high: float) -> _Reader:
    def read(value: Any) -> float:
        seconds = parse_duration(value)
        return _between(low, high, seconds, seconds, format_duration)
    return read


def _amount(low: float, high: float, *, per_second: bool = False) -> _Reader:
    suffix = '/s' if per_second else ''

    def read(value: Any) -> int:
        found = _AMOUNT.fullmatch(value.strip()) if isinstance(value, str) else None
        if found and (found[3] or '') == suffix:
            number = _finite(float(found[1]) * _BYTES[found[2]])
        else:
            number = _finite(value) if isinstance(value, int) else None
        if number is None:
            raise BadConfig('is not an amount of data' + (' per second' if per_second else ''),
                            f'Write "64 KiB{suffix}", "2 MiB{suffix}" or a number of bytes.')
        return _between(low, high, int(number), number, lambda size: format_bytes(size) + suffix)
    return read


def _whole(low: int, high: int) -> _Reader:
    def read(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise BadConfig('is not a whole number', 'Write it without quotes.')
        return _between(low, high, value, value, str)
    return read


def _number(low: float, high: float) -> _Reader:
    def read(value: Any) -> float:
        number = _finite(value)
        if number is None:
            raise BadConfig('is not a number', 'Write it without quotes.')
        return _between(low, high, number, number, lambda size: f'{size:g}')
    return read


def _yes_no(value: Any) -> bool:
    if not isinstance(value, bool):
        raise BadConfig('is neither true nor false', 'Write true or false without quotes.')
    return value


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise BadConfig('is not a text', 'Put it in quotes.')
    if not value.strip() or not value.isprintable():
        raise BadConfig('is empty or contains control characters')
    return value.strip()


def _label(value: Any) -> str:
    text = _string(value)
    if len(text) > 100:
        raise BadConfig('is longer than 100 characters')
    return text


def _matching(pattern: str, message: str, hint: str) -> _Reader:
    compiled = re.compile(pattern, re.ASCII)

    def read(value: Any) -> str:
        text = _string(value)
        if not compiled.fullmatch(text):
            raise BadConfig(message, hint)
        return text
    return read


def _name_up_to(longest: int) -> _Reader:
    return _matching(rf'[A-Za-z0-9][A-Za-z0-9_.-]{{0,{longest - 1}}}', 'is not a usable name',
                     f'Use up to {longest} letters, digits, dots, dashes or underscores, a letter or digit '
                     'first.')


# Names given here also end up inside longer ones: "front:<name>" must stay within the 64 characters
# that ``holds`` allows for the source of a wake.
_name = _name_up_to(40)
_foreign_name = _name_up_to(64)   # given by Proxmox or a device
_node = _matching(r'[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?', 'is not a node name',
                  'Use the name Proxmox shows, without a domain.')
_user = _matching(r'[A-Za-z0-9_][A-Za-z0-9_.@-]{0,63}', 'is not a user name',
                  'Letters, digits and _ . @ - are allowed.')


def _choice(*allowed: str) -> _Reader:
    def read(value: Any) -> str:
        text = _string(value)
        if text not in allowed:
            raise BadConfig('has a value that is not known', f'Use one of: {", ".join(allowed)}.')
        return text
    return read


def _role(value: Any) -> Role:
    return Role(_choice(*Role)(value))


def _check_kind(value: Any) -> Kind:
    # A custom check reports use, work or a danger. 'fault' is hostnap's own finding.
    return Kind(_choice(Kind.IN_USE, Kind.JOB, Kind.UNSAFE)(value))


def _moment(value: Any) -> HookMoment:
    return HookMoment(_choice(*HookMoment)(value))


def _list_of(read_one: _Reader, *, repeats: bool = False) -> _Reader:
    def read(value: Any) -> tuple[Any, ...]:
        if not isinstance(value, list):
            raise BadConfig('is not a list', 'Put the values in square brackets, also a single one.')
        if not value:
            raise BadConfig('is empty', 'Name at least one, or leave the setting out.')
        found = []
        for number, item in enumerate(value, 1):
            try:
                found.append(read_one(item))
            except BadConfig as problem:
                raise BadConfig(f'has a bad entry, number {number}: it {problem}', problem.hint) from None
        if not repeats and len(set(found)) < len(found):
            raise BadConfig('names the same thing twice')
        return tuple(found)
    return read


def _absolute_path(value: Any) -> Path:
    # The value stays out of the message: people put the password itself here.
    text = _string(value)
    if not text.startswith('/') or '..' in text.split('/'):
        raise BadConfig('is not the full path of a file', 'Start it with "/" and do not use "..".')
    return Path(text)


def _ssh_path(value: Any) -> Path:
    path = _absolute_path(value)
    if re.search(r'[\s"\'%\\]', str(path)):
        raise BadConfig('is a path that ssh cannot use', 'Avoid spaces, quotes, "%" and backslashes in it.')
    return path


def _command(value: Any, *, local: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(part, str) for part in value):
        raise BadConfig('is not a command',
                        'Write a list: the program, then each argument, for example '
                        '["/usr/local/bin/check", "--quick"]. There is no shell.')
    if any('\0' in part for part in value) or not value[0].strip() or value[0].startswith('-'):
        raise BadConfig('is not a command that can be started', 'Its first entry must name a program.')
    if local and not value[0].startswith('/'):
        raise BadConfig('does not name its program by the full path', 'Start the first entry with "/".')
    if _shows_secret(value):
        raise BadConfig('contains a password or token',
                        'Every user of the machine can read arguments. Let the program read a file.')
    return tuple(value)


def _shows_secret(command: Sequence[str]) -> bool:
    """Whether a secret can be recognised in the arguments. It cannot always: nothing tells that the
    value of a plain "-P" is one."""
    if any(_SECRET_ARGUMENT.search(part) for part in command):
        return True
    for option, value in pairwise(command):
        if value and _SECRET_OPTION.fullmatch(option) and not _KEPT_ELSEWHERE.match(value):
            return True
        if option in ('-u', '--user') and _LOGIN.fullmatch(value):
            return True
    return False


_remote_command = partial(_command, local=False)


def _host(value: Any) -> str:
    """An IP address or a DNS name; never something a program could take for an option."""
    text = _string(value)
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        if _HOST_NAME.fullmatch(text) and not re.fullmatch(r'[\d.]+', text):
            return text.lower()
    raise BadConfig('is neither an IP address nor a host name',
                    'Leave out "https://", the port and any path.')


def _address(value: Any) -> str:
    try:
        return str(ipaddress.ip_address(_string(value)))
    except ValueError:
        raise BadConfig('is not an IP address', 'Write a numeric address, for example 192.0.2.10.') from None


def _address_v4(value: Any) -> str:
    text = _address(value)
    if ':' in text:
        raise BadConfig('is not an IPv4 address', 'For a host at 192.0.2.10/24 it is 192.0.2.255.')
    return text


def _split_port(value: Any, read_host: _Reader) -> HostPort:
    found = re.fullmatch(r'(?:\[([^\]]+)\]|([^:\[\]]+)):(\d{1,5})', _string(value), re.ASCII)
    if not found or not 1 <= int(found[3]) <= 65535:
        raise BadConfig('is not an address with a port',
                        'Write "192.0.2.10:8080", or "[2001:db8::10]:8080" for IPv6.')
    return HostPort(read_host(found[1] or found[2]), int(found[3]))


def _target(value: Any) -> HostPort:
    return _split_port(value, _host)


def _listen(value: Any) -> HostPort:
    found = _split_port(value, _address)
    if ipaddress.ip_address(found.host).is_unspecified:
        raise BadConfig('listens on every address of the controller',
                        'Name one address of the controller, so that nothing else is opened by accident.')
    return found


def _server(scheme: str, port: int, hint: str) -> _Reader:
    """The address of a server without a path, always written with its port."""
    def read(value: Any) -> str:
        text = _string(value)
        try:
            parts = urlsplit(text)
            given_port = parts.port
        except ValueError:
            raise BadConfig('is not the address of a server', hint) from None
        if '@' in parts.netloc:
            raise BadConfig('contains a login', 'User and password have settings of their own.')
        if parts.scheme != scheme or not parts.hostname or parts.path not in ('', '/') \
                or parts.query or parts.fragment or given_port == 0:
            raise BadConfig(f'is not the address of an {scheme.upper()} server', hint)
        return f'{scheme}://{HostPort(_host(parts.hostname), given_port or port)}'
    return read


_https = _server('https', 443,
                 'Write "https://192.0.2.10:8006", without a path. Plain http is not supported.')
_http = _server('http', 80, 'Write "http://192.0.2.21", without a path.')


def _network(value: Any) -> Network:
    try:
        return ipaddress.ip_network(_string(value))
    except ValueError:
        raise BadConfig('is not a network',
                        'Write "192.0.2.0/24", or "192.0.2.10" for one machine.') from None


def _mac(value: Any) -> str:
    digits = re.sub(r'[:-]', '', _string(value)).lower()
    if not re.fullmatch(r'[0-9a-f]{12}', digits) or int(digits[:2], 16) & 1 or not int(digits, 16):
        raise BadConfig("is not a network card's address", 'Write it as 00:00:5E:00:53:01.')
    return ':'.join(digits[at:at + 2] for at in range(0, 12, 2))


def _sha256(value: Any) -> str:
    digits = _string(value).replace(':', '').lower()
    if not re.fullmatch(r'[0-9a-f]{64}', digits):
        raise BadConfig('is not a SHA-256 value', 'It has 64 hexadecimal digits; colons are allowed.')
    return digits


def _pci(value: Any) -> str:
    text = _string(value).lower()
    found = re.fullmatch(r'(?:([0-9a-f]{4}):)?([0-9a-f]{2}:[01][0-9a-f])(?:\.([0-7]))?', text, re.ASCII)
    if not found:
        raise BadConfig('is not a PCI address', 'Write it as lspci -D shows it: 0000:03:00.0.')
    return f'{found[1] or "0000"}:{found[2]}.{found[3] or "0"}'


def _route(value: Any) -> tuple[str, str]:
    found = re.fullmatch(r'(GET|POST|PUT|PATCH|DELETE) (/[!-~]*)', _string(value), re.ASCII)
    if not found or re.search(r'//|[?#\\%]|/\.{1,2}(/|\Z)', found[2]):
        raise BadConfig('is not a method and a path', 'Write "POST /api/run".')
    return found[1], found[2]


def _header_name(value: Any) -> str:
    text = _string(value)
    if not re.fullmatch(r"[A-Za-z0-9!#$%&'+.^_`|~-]+\*?", text, re.ASCII):
        raise BadConfig('is not the name of an HTTP header',
                        'Write "Remote-User", or "X-Auth-*" for all that begin like this.')
    return text.lower().replace('_', '-')


def _path_only(value: Any) -> str:
    text = _string(value)
    if not re.fullmatch(r'/(?!/)[!-~]*', text, re.ASCII):
        raise BadConfig('is not a path', 'Start it with one "/", for example "/health".')
    return text


def _clock_time(value: Any) -> time:
    if isinstance(value, time) and not value.second and not value.microsecond:
        return value
    if isinstance(value, str):
        return parse_time(value)
    raise BadConfig('is not a time of day', 'Write it as hours and minutes, for example "07:00".')


def _days(value: Any) -> frozenset[int]:
    return parse_days(_list_of(_string)(value))


def _zone(value: Any) -> ZoneInfo:
    return load_zone(_string(value))


# --- The declarations.

@dataclass(frozen=True)
class _Setting:
    read: _Reader
    doc: str
    unit: str = ''
    inherit: str = ''       # the setting whose value counts when this one is left out
    derive: Callable[[Mapping[str, Any]], Any] | None = None  # or worked out from its neighbours
    file: str = ''          # it names a file: 'secret' or 'public'
    hidden: bool = False    # not shown by "config show"


@dataclass(frozen=True)
class _Table:
    """A table in the file, or with ``many`` a list of tables. With ``tag``, the value of that key
    picks the class."""
    kinds: tuple[type[Any], ...]
    key: str = ''
    tag: str = ''
    many: bool = False
    required: bool = False
    defaults: bool = False   # left out, it is filled with its defaults instead of being None


def _setting(read: _Reader, doc: str, **extra: Any) -> Any:
    """A setting; without ``default`` it must be given, inherited or derived."""
    default = {'default': extra.pop('default')} if 'default' in extra else {}
    return field(metadata={'spec': _Setting(read, doc, **extra)}, **default)


def _table(*kinds: type[Any], **extra: Any) -> Any:
    """A nested table that is None when it is left out, unless it is ``required``."""
    spec = _Table(kinds, **extra)
    if spec.many:
        return field(default=(), metadata={'spec': spec})
    return field(metadata={'spec': spec}) if spec.required else field(default=None, metadata={'spec': spec})


def _defaults(kind: type[Any]) -> Any:
    """A nested table that is filled with its defaults when it is left out."""
    return field(metadata={'spec': _Table((kind,), defaults=True)}, default_factory=kind)


@dataclass(frozen=True, kw_only=True)
class ControllerConfig:
    """[controller]: the small machine hostnap runs on."""
    state_dir: Path = _setting(_absolute_path, 'where the database lives', default=Path('/var/lib/hostnap'))
    history_budget: int | None = _setting(
        _amount(MIB, 1024 * 1024 * MIB),
        'warn when the database uses 80% of this space; no size limit is enforced',
        unit='bytes', default=None)
    time_zone: ZoneInfo | None = _setting(
        _zone, 'the zone all times of day are in; needed as soon as there is one', default=None)
    check_every_s: float = _setting(
        _duration(5, 5 * MINUTE), 'time between two looks while nothing is in progress',
        unit='duration', default=60.0)
    step_every_s: float = _setting(
        _duration(1, MINUTE), 'time between two looks while something is in progress',
        unit='duration', default=5.0)
    log_level: str = _setting(_choice('debug', 'info', 'warning', 'error'), 'how much goes to the log',
                              default='info')


@dataclass(frozen=True, kw_only=True)
class ProxmoxConfig:
    """[host.proxmox]: how to reach the Proxmox VE API."""
    node: str = _setting(_node, "the host's node name in Proxmox", inherit='host.name')
    endpoints: tuple[str, ...] = _setting(
        _list_of(_https), 'API servers to ask, first choice first; in a cluster name an always-on member too')
    token_file: Path = _setting(
        _absolute_path, 'file with the API token, as USER@REALM!TOKENID=UUID on one line', file='secret')
    fingerprints: tuple[str, ...] = _setting(
        _list_of(_sha256), 'SHA-256 fingerprints of the certificates to accept', default=())
    ca_file: Path | None = _setting(_absolute_path, 'certificate authority to trust instead', file='public',
                                    default=None)
    system_trust: bool = _setting(_yes_no, "trust the controller's own list of authorities instead",
                                  default=False)
    timeout_s: float = _setting(_duration(2, MINUTE), 'longest wait for one answer', unit='duration',
                                default=10.0)


@dataclass(frozen=True, kw_only=True)
class MeterConfig:
    """[host.power.meter]: a Shelly plug (generation 2 or later) that measures the host. hostnap
    only reads it and has no way to switch it."""
    url: str = _setting(_http, "the plug's address")
    mac: str = _setting(_mac, "the plug's own network address, so that no other appliance is read")
    channel: int = _setting(_whole(0, 15), 'which output of the device', default=0)
    password_file: Path | None = _setting(_absolute_path, "file with the plug's password", file='secret',
                                          default=None)
    off_below_watts: float = _setting(_number(0.1, 5000), 'below this the host is off', unit='watts',
                                      default=15.0)
    on_above_watts: float = _setting(_number(0.1, 5000), 'above this the host is on', unit='watts',
                                     default=30.0)
    timeout_s: float = _setting(_duration(1, 30), 'longest wait for one answer', unit='duration', default=5.0)


@dataclass(frozen=True, kw_only=True)
class PowerConfig:
    """[host.power]: what all drivers share. ``driver`` picks one of the subclasses."""
    driver: ClassVar[str]
    soft_off: str = _setting(
        _choice('proxmox', 'bmc'), 'who asks the host to shut down once its guests have stopped',
        default='proxmox')
    presumed_off: bool = _setting(
        _yes_no, 'count the host as off after our own shutdown and lasting silence; only where nothing '
        'can read its power', default=False)
    presumed_off_after_s: float = _setting(
        _duration(MINUTE, 30 * MINUTE), 'how long that silence must last', unit='duration', default=180.0)
    off_confirm_s: float = _setting(
        _duration(10, 5 * MINUTE), 'least time between the two readings that prove Off', unit='duration',
        default=10.0)
    meter: MeterConfig | None = _table(MeterConfig)


@dataclass(frozen=True, kw_only=True)
class IpmiPower(PowerConfig):
    driver: ClassVar[str] = 'ipmi'
    address: str = _setting(_host, "the management controller's address")
    user: str = _setting(_user, 'its user; operator rights are enough')
    password_file: Path = _setting(_absolute_path, 'file with its password, at most 20 bytes', file='secret')
    privilege: str = _setting(_choice('OPERATOR', 'ADMINISTRATOR'), 'rights to ask for', default='OPERATOR')
    cipher_suite: int = _setting(_whole(3, 17), '17, or 3 for old devices that know nothing better',
                                 default=17)
    program: Path = _setting(_absolute_path, 'the ipmitool program', default=Path('/usr/bin/ipmitool'))
    timeout_s: float = _setting(_duration(5, MINUTE), 'longest run of one command', unit='duration',
                                default=20.0)


@dataclass(frozen=True, kw_only=True)
class RedfishPower(PowerConfig):
    driver: ClassVar[str] = 'redfish'
    url: str = _setting(_https, "the management controller's address")
    user: str = _setting(_user, 'its user')
    password_file: Path = _setting(_absolute_path, 'file with its password', file='secret')
    fingerprints: tuple[str, ...] = _setting(
        _list_of(_sha256), 'SHA-256 fingerprints of the certificates to accept', default=())
    ca_file: Path | None = _setting(_absolute_path, 'certificate authority to trust instead', file='public',
                                    default=None)
    system_trust: bool = _setting(_yes_no, "trust the controller's own list of authorities instead",
                                  default=False)
    system: str = _setting(_foreign_name, 'which system, if the device manages several', default='')
    timeout_s: float = _setting(
        _duration(2, MINUTE), 'longest wait for one answer, or for switching on as a whole', unit='duration',
        default=10.0)


@dataclass(frozen=True, kw_only=True)
class WolPower(PowerConfig):
    driver: ClassVar[str] = 'wol'
    mac: str = _setting(_mac, "address of the host's physical network card")
    broadcast: str = _setting(_address_v4, "broadcast address of the host's network",
                              default='255.255.255.255')
    ports: tuple[int, ...] = _setting(_list_of(_whole(1, 65535)), 'UDP ports to send to', default=(9,))
    interface: str = _setting(_matching(r'[A-Za-z0-9_.-]{1,15}', 'is not a network interface', ''),
                              "the controller's interface to send from; empty lets the system choose",
                              default='')


@dataclass(frozen=True, kw_only=True)
class CommandPower(PowerConfig):
    driver: ClassVar[str] = 'command'
    turn_on: tuple[str, ...] = _setting(_command, 'program that turns the host on; may be repeated')
    read: tuple[str, ...] | None = _setting(_command, 'program that prints "on" or "off"', default=None)
    timeout_s: float = _setting(_duration(1, 2 * MINUTE), 'longest run of one command', unit='duration',
                                default=20.0)


@dataclass(frozen=True, kw_only=True)
class SleepConfig:
    """[host.sleep]: when the host may go to sleep, and how long each part of it may take."""
    idle_s: float = _setting(_duration(MINUTE, DAY), 'how long the host must be unused', unit='duration',
                             default=30.0 * MINUTE)
    traffic_limit: int = _setting(
        _amount(1, 1024 * MIB, per_second=True), "a guest's traffic above this counts as use", unit='bytes/s',
        default=64 * KIB)
    sample_max_age_s: float = _setting(
        _duration(15, 30 * MINUTE), 'older traffic counters are not compared', unit='duration', default=180.0)
    fault_tolerance_s: float = _setting(
        _duration(0, DAY), 'how long something broken may keep the host awake', unit='duration',
        default=float(HOUR))
    skip_before_wake_s: float = _setting(
        _duration(0, 6 * HOUR), 'stay awake if the next scheduled wake is nearer than this', unit='duration',
        default=20.0 * MINUTE)
    max_per_day: int = _setting(_whole(1, 48), 'after this many sleeps in 24 hours stay awake', default=6)
    guest_stop_timeout_s: float = _setting(
        _duration(10, HOUR), 'how long a guest may take to shut down', unit='duration', default=180.0)
    drain_retry_s: tuple[float, ...] = _setting(
        _list_of(_duration(MINUTE, DAY), repeats=True),
        'waits after a sleep that came to nothing, the last one repeating', unit='duration',
        default=(5.0 * MINUTE, 15.0 * MINUTE, float(HOUR), 4.0 * HOUR))
    off_timeout_s: float = _setting(
        _duration(MINUTE, HOUR), 'a shutdown that takes longer is reported', unit='duration', default=240.0)
    lost_after_s: float = _setting(
        _duration(5 * MINUTE, 2 * HOUR), 'a shutdown request without effect for this long was lost',
        unit='duration', default=10.0 * MINUTE)
    awake_alert_s: float = _setting(
        _duration(10 * MINUTE, 7 * DAY), 'alert when awake this long for anything but use', unit='duration',
        default=4.0 * HOUR)
    lease_alert_s: float = _setting(
        _duration(10 * MINUTE, 7 * DAY), 'alert when a lease or claim alone kept the host on this long',
        unit='duration', default=12.0 * HOUR)


class _Timed:
    """What wake times and backup windows share."""
    at: time
    days: frozenset[int]
    time_zone: ZoneInfo | None

    @property
    def schedule(self) -> Schedule:
        # Loading refuses a time without a zone.
        return Schedule(self.at, cast(ZoneInfo, self.time_zone), self.days, getattr(self, 'until', None))


@dataclass(frozen=True, kw_only=True)
class WakeSchedule(_Timed):
    """[[host.wake.schedule]]: wake at a time, and with ``until`` stay on to the end."""
    name: str = _setting(_name, 'a name for status and events')
    at: time = _setting(_clock_time, 'when to wake')
    until: time | None = _setting(_clock_time, 'keep the host on until then', default=None)
    days: frozenset[int] = _setting(_days, 'on which days', default=EVERY_DAY)
    time_zone: ZoneInfo | None = _setting(_zone, 'if not the usual one', inherit='controller.time_zone')
    catch_up_s: float = _setting(_duration(0, DAY), 'how late the wake may still happen', unit='duration',
                                 inherit='host.wake.catch_up')


@dataclass(frozen=True, kw_only=True)
class WakeConfig:
    """[host.wake]: how wakes behave, and the wakes that come by themselves."""
    ready_timeout_s: float = _setting(
        _duration(MINUTE, HOUR), 'a wake that takes longer has failed', unit='duration',
        default=10.0 * MINUTE)
    repeat_s: float = _setting(
        _duration(5, 10 * MINUTE), 'time between two requests to turn on while the host is not up',
        unit='duration', default=30.0)
    linger_s: float = _setting(
        _duration(MINUTE, DAY), 'how long a wake keeps the host on once it is ready', unit='duration',
        default=15.0 * MINUTE)
    autostart_grace_s: float = _setting(
        _duration(0, HOUR), "time for Proxmox's own autostart before missing guests are started",
        unit='duration', default=180.0)
    cooldown_s: float = _setting(
        _duration(0, HOUR), 'least time between two automatic wakes', unit='duration',
        default=5.0 * MINUTE)
    quiet_s: float = _setting(
        _duration(0, HOUR), 'after the host went to sleep unused, automatic wakes are held back this long',
        unit='duration', default=0.0)
    automatic_per_day: int = _setting(
        _whole(1, 200), 'automatic wakes in 24 hours; people are never limited', default=12)
    catch_up_s: float = _setting(
        _duration(0, DAY), 'how late a scheduled wake may still happen', unit='duration', default=2.0 * HOUR)
    schedules: tuple[WakeSchedule, ...] = _table(WakeSchedule, key='schedule', many=True)


@dataclass(frozen=True, kw_only=True)
class ClusterConfig:
    """[host.cluster]: what hostnap does about the cluster while the host sleeps."""
    watch: bool = _setting(
        _yes_no, 'watch the cluster while the host sleeps, and wake the host when the cluster has '
        'lost its quorum and the host\'s vote would bring it back', default=False)
    confirmations: int = _setting(
        _whole(1, 10), 'looks in a row that must confirm the short quorum before a wake is '
        'demanded', default=3)


@dataclass(frozen=True, kw_only=True)
class LoginConfig:
    """How to log in to a machine over SSH, with its host key known beforehand."""
    port: int = _setting(_whole(1, 65535), 'port of the SSH server', default=22)
    user: str = _setting(_user, 'who to log in as; backups need root, or sudo without a password for '
                         'systemd-run and systemctl')
    key_file: Path = _setting(_ssh_path, 'private key, without a passphrase', file='secret')
    known_hosts_file: Path = _setting(_ssh_path, "the machine's host key, in known_hosts form", file='public')
    timeout_s: float = _setting(_duration(5, 2 * MINUTE), 'longest wait for one answer', unit='duration',
                                default=20.0)


@dataclass(frozen=True, kw_only=True)
class SshConfig(LoginConfig):
    """[host.ssh]: optional, to tell one boot of the host from the next beyond doubt."""
    address: str = _setting(_host, 'where to log in', inherit='host.address')


_vmid = _whole(100, 999_999_999)


@dataclass(frozen=True, kw_only=True)
class GuestConfig:
    """[[host.guest]]: a VM or container on the host. A guest that runs without being listed here
    counts as use."""
    vmid: int = _setting(_vmid, 'its number in Proxmox')
    name: str = _setting(_label, 'a name for messages; empty takes it from Proxmox', default='')
    role: Role = _setting(_role, 'service: sleeps and wakes with the host; on_demand: in use while it runs; '
                          'ignore: goes down with the host, its traffic does not count', default=Role.SERVICE)
    stop_order: int = _setting(_whole(0, 10_000), 'lower numbers are stopped first', default=100)
    stop_timeout_s: float = _setting(_duration(10, HOUR), 'how long it may take to shut down',
                                     unit='duration', inherit='host.sleep.guest_stop_timeout')
    traffic_limit: int = _setting(_amount(1, 1024 * MIB, per_second=True), 'traffic above this counts as use',
                                  unit='bytes/s', inherit='host.sleep.traffic_limit')
    expected_onboot: bool | None = _setting(
        _yes_no, 'report when the Proxmox autostart setting differs from this value', default=None)
    reclaimable: bool = _setting(_yes_no, 'a GPU claim may shut it down, never by force', default=False)
    idle_stop_s: float | None = _setting(
        _duration(MINUTE, DAY), 'after this long without traffic above its limit, a console, or a wish, '
        'hostnap asks this guest to shut down; only valid with role = "on_demand"', default=None)


@dataclass(frozen=True, kw_only=True)
class AnswerAddress:
    """[[answer.address]]: an address of a sleeping machine that the controller answers for."""
    address: str = _setting(_address_v4, "the sleeping machine's own address")
    mac: str = _setting(_mac, "the owner's network card; any frame from it ends the claim at once",
                        default='')
    guest: int | None = _setting(
        _vmid, 'the guest whose address this is; left out, it is the host\'s own address', default=None)


@dataclass(frozen=True, kw_only=True)
class AnswerConfig:
    """[answer]: answering for the addresses of sleeping machines, so that clients keep reaching
    them through the controller while the owner is off. The timings of the answering are constants,
    not settings."""
    interface: str | None = _setting(
        _matching(r'[A-Za-z0-9_.-]{1,15}', 'is not a network interface', ''),
        'the controller interface that carries claimed addresses; the kernel must never answer ARP '
        'on it', default=None)
    management: str | None = _setting(
        _matching(r'[A-Za-z0-9_.-]{1,15}', 'is not a network interface', ''),
        "the controller's own LAN interface; replies for claimed addresses must never leave from it",
        default=None)
    lan_cidr: Network | None = _setting(
        _network, 'the LAN the claimed addresses live on; the only route in the claim table',
        default=None)
    table: int = _setting(_whole(1000, 252000), 'the policy-routing table for claimed-address replies',
                          default=2070)
    addresses: tuple[AnswerAddress, ...] = _table(AnswerAddress, key='address', many=True)


@dataclass(frozen=True, kw_only=True)
class GpuConfig:
    """[[host.gpu]]: a card that can be claimed."""
    name: str = _setting(_name, 'the name used in claims')
    pci: str | None = _setting(_pci, "the card's PCI address", default=None)
    mapping: str | None = _setting(_foreign_name, "or the name of Proxmox's resource mapping for it",
                                   default=None)
    guests: tuple[int, ...] = _setting(_list_of(_vmid), 'guests that use the card when they run', default=())


@dataclass(frozen=True, kw_only=True)
class CheckConfig:
    """[[host.check]]: your own program that says whether the host is busy."""
    name: str = _setting(_name, 'a name for status and events')
    command: tuple[str, ...] = _setting(_command, 'the program; it must only look, never change anything')
    kind: Kind = _setting(_check_kind, 'in_use restarts the idle time, job only delays sleep, unsafe keeps '
                          'the host on for as long as the check says so or gives no answer',
                          default=Kind.IN_USE)
    timeout_s: float = _setting(_duration(1, MINUTE), 'no answer by then is a fault', unit='duration',
                                default=20.0)
    guest: int | None = _setting(_vmid, 'a guest that the program asks; it runs only while this guest does',
                                 default=None)
    stuck_after_s: float | None = _setting(
        _duration(HOUR, 7 * DAY), 'a job that is busy for this long without a break counts as stuck: it is '
        'reported and no longer keeps the host on; only valid with kind = "job"', unit='duration',
        default=None)


@dataclass(frozen=True, kw_only=True)
class HookConfig:
    """[[host.hook]]: your own program that runs at a fixed moment of the sleep and the wake."""
    moment: HookMoment = _setting(_moment, 'when the program runs')
    name: str = _setting(_name, 'a name for status and events')
    command: tuple[str, ...] = _setting(_command, 'the program; exit code 0 means "done", anything else, a '
                          'timeout or a start failure is the failure of the moment')
    timeout_s: float = _setting(_duration(1, 5 * MINUTE), 'longer than this the program is stopped and the '
                                'failure of the moment applies', unit='duration', default=20.0)
    guest: int | None = _setting(_vmid, 'run only before this guest is stopped or started', default=None)


@dataclass(frozen=True, kw_only=True)
class HostConfig:
    """[host]: the machine that sleeps."""
    name: str = _setting(_node, 'its name in messages and in Proxmox; a drill asks you to type it')
    address: str = _setting(_host, 'its own network address, for ping and the port check')
    api_port: int = _setting(_whole(1, 65535), 'the port to try on that address', default=8006)
    proxmox: ProxmoxConfig = _table(ProxmoxConfig, required=True)
    power: PowerConfig = _table(IpmiPower, RedfishPower, WolPower, CommandPower, tag='driver', required=True)
    sleep: SleepConfig = _defaults(SleepConfig)
    wake: WakeConfig = _defaults(WakeConfig)
    cluster: ClusterConfig = _defaults(ClusterConfig)
    ssh: SshConfig | None = _table(SshConfig)
    guests: tuple[GuestConfig, ...] = _table(GuestConfig, key='guest', many=True)
    gpus: tuple[GpuConfig, ...] = _table(GpuConfig, key='gpu', many=True)
    checks: tuple[CheckConfig, ...] = _table(CheckConfig, key='check', many=True)
    hooks: tuple[HookConfig, ...] = _table(HookConfig, key='hook', many=True)

    def guest(self, vmid: int) -> GuestConfig | None:
        return next((guest for guest in self.guests if guest.vmid == vmid), None)


@dataclass(frozen=True, kw_only=True)
class TargetConfig(LoginConfig):
    """[[backup.target]]: a machine with systemd that backup commands run on."""
    name: str = _setting(_name, 'the name used in jobs')
    guest: int | None = _setting(_vmid, 'its number in Proxmox, if it is a guest of the host', default=None)
    address: str = _setting(_host, 'where to log in')


@dataclass(frozen=True, kw_only=True)
class JobConfig:
    """[[backup.window.job]]: what all kinds share. ``kind`` picks one of the subclasses."""
    kind: ClassVar[str]
    name: str = _setting(_name, 'a name for status and history')
    max_runtime_s: float = _setting(_duration(MINUTE, 2 * DAY), 'after this it is asked to stop',
                                    unit='duration')
    stop_timeout_s: float = _setting(_duration(10, HOUR), 'how long stopping may take', unit='duration',
                                     default=5.0 * MINUTE)
    retries: int = _setting(
        _whole(0, 3), 'how often a job runs again after a busy or a non-zero exit, and never after a '
        'stop, a timeout, a failed proof, a reboot or a cut-off', default=0)
    retry_backoff_s: float = _setting(
        _duration(MINUTE, HOUR), 'the wait before the first retry; every retry waits twice as long',
        unit='duration', default=MINUTE)
    needs: tuple[str, ...] = _setting(_list_of(_name), 'jobs of this window that must succeed first',
                                      default=())
    slot: str = _setting(_name, 'jobs with the same slot run one after another', default='main')
    enabled: bool = _setting(_yes_no, 'false leaves it out of the next window', default=True)

    @property
    def longest_s(self) -> float:
        """The time after which its slot is free again, whatever happens."""
        return self.max_runtime_s + self.stop_timeout_s


@dataclass(frozen=True, kw_only=True)
class VzdumpJob(JobConfig):
    kind: ClassVar[str] = 'vzdump'
    guests: tuple[int, ...] = _setting(_list_of(_vmid), 'guests to back up, one Proxmox task each')
    storage: str = _setting(_matching(r'[A-Za-z][A-Za-z0-9_.-]{0,99}', 'is not a storage name',
                                      'Use the name Proxmox shows.'), 'the Proxmox storage that takes them')
    mode: str = _setting(_choice('snapshot', 'suspend', 'stop'), "Proxmox's backup mode; stop shuts the "
                         'guest down for a moment', default='snapshot')
    compress: str = _setting(_choice('zstd', 'gzip', 'lzo', '0'), 'compression, "0" for none', default='zstd')

    @property
    def longest_s(self) -> float:
        """Its limits hold for each guest, and the guests are saved one after another."""
        return len(self.guests) * super().longest_s


@dataclass(frozen=True, kw_only=True)
class CommandJob(JobConfig):
    kind: ClassVar[str] = 'command'
    target: str = _setting(_name, 'the backup.target it runs on')
    command: tuple[str, ...] = _setting(_remote_command, 'the program and its arguments')
    verify: tuple[str, ...] | None = _setting(
        _remote_command, 'a second program that succeeds only if the backup is good', default=None)


@dataclass(frozen=True, kw_only=True)
class UnitJob(JobConfig):
    kind: ClassVar[str] = 'unit'
    target: str = _setting(_name, 'the backup.target it runs on')
    unit: str = _setting(
        _matching(r'[A-Za-z0-9][A-Za-z0-9@_.:\\-]{0,200}\.service', 'is not a systemd service',
                  'Write its full name, for example "backup.service".'), 'the service to start and wait for')
    verify: tuple[str, ...] | None = _setting(
        _remote_command, 'a program that succeeds only if the backup is good', default=None)


_LONGEST_WINDOW_S = 4.0 * DAY


def _hard_stop(window: Mapping[str, Any]) -> float:
    """Six hours, or half an hour more than the job that could end last needs. A job that does not fit
    into the longest possible window is refused by ``_check_job_time``."""
    longest = max((job.longest_s for job in window['jobs'] if job.enabled), default=0.0)
    return min(max(6.0 * HOUR, window['start_deadline_s'] + longest + 30 * MINUTE), _LONGEST_WINDOW_S)


@dataclass(frozen=True, kw_only=True)
class WindowConfig(_Timed):
    """[[backup.window]]: wake the host at a time, run the jobs, let it sleep again."""
    name: str = _setting(_name, 'a name for status and history')
    at: time = _setting(_clock_time, 'when it opens')
    days: frozenset[int] = _setting(_days, 'on which days', default=EVERY_DAY)
    time_zone: ZoneInfo | None = _setting(_zone, 'if not the usual one', inherit='controller.time_zone')
    catch_up_s: float = _setting(_duration(0, DAY), 'how late it may still open; less than 5 minutes counts '
                                 'as 5', unit='duration', default=2.0 * HOUR)
    start_deadline_s: float = _setting(
        _duration(5 * MINUTE, DAY), 'jobs not started this long after opening are given up', unit='duration',
        default=2.5 * HOUR)
    lease_s: float = _setting(
        _duration(15 * MINUTE, 6 * HOUR), 'the window ends when nothing has moved for this long',
        unit='duration', default=float(HOUR))
    jobs: tuple[VzdumpJob | CommandJob | UnitJob, ...] = _table(
        VzdumpJob, CommandJob, UnitJob, key='job', tag='kind', many=True)
    hard_stop_s: float = _setting(
        _duration(15 * MINUTE, _LONGEST_WINDOW_S), 'the window never holds the host longer than this',
        unit='duration', derive=_hard_stop)


@dataclass(frozen=True, kw_only=True)
class BackupConfig:
    """[backup]: nothing happens without a window."""
    targets: tuple[TargetConfig, ...] = _table(TargetConfig, key='target', many=True)
    windows: tuple[WindowConfig, ...] = _table(WindowConfig, key='window', many=True)

    def target(self, name: str) -> TargetConfig | None:
        return next((target for target in self.targets if target.name == name), None)


@dataclass(frozen=True, kw_only=True)
class FrontConfig:
    """[[front]]: what all kinds share. ``kind`` picks one of the subclasses."""
    kind: ClassVar[str]
    name: str = _setting(_name, 'a name for status and events')
    allow: tuple[Network, ...] = _setting(_list_of(_network), 'who may use it; nobody else is answered')
    guest: int | None = _setting(_vmid, 'a guest to start as well', default=None)
    claim_s: float | None = _setting(
        _duration(MINUTE, DAY), 'how long a claim lasts when the guest needs a card that is busy; '
        'left out, a busy card keeps the guest waiting', unit='duration', default=None)
    deliberate: bool = _setting(
        _yes_no, 'what its clients ask counts as asked by a person: the cooldown, the quiet time and the '
        'daily limit of [host.wake] do not hold it back', default=False)


@dataclass(frozen=True, kw_only=True)
class RelayFront(FrontConfig):
    """What the fronts that pass connections on share."""
    listen: HostPort = _setting(_listen, "an address of the controller; point your clients at it")
    target: HostPort = _setting(_target, 'where the real service is')
    wait_s: float = _setting(
        _duration(30, HOUR), 'how long a client is kept waiting for the service', unit='duration',
        default=15.0 * MINUTE)


@dataclass(frozen=True, kw_only=True)
class TcpFront(RelayFront):
    kind: ClassVar[str] = 'tcp'
    wake_on: str = _setting(
        _choice('first_bytes', 'rdp', 'tls', 'connect'), 'what a client must send before the host is woken; '
        'connect wakes for any connection and is meant for SSH', default='first_bytes')
    max_connections: int = _setting(_whole(1, 256), 'connections at a time', default=16)


@dataclass(frozen=True, kw_only=True)
class HttpFront(RelayFront):
    kind: ClassVar[str] = 'http'
    mode: str = _setting(_choice('page', 'hold'), 'page shows a "starting" page, hold keeps the request and '
                         'answers it when the service is up', default='page')
    wake_paths: tuple[tuple[str, str], ...] = _setting(
        _list_of(_route), 'requests that wake besides opening a page, as "POST /api/run"', default=())
    ready_path: str = _setting(_path_only, 'the service is ready when this answers below 500', default='/')
    max_body: int = _setting(_amount(0, 64 * MIB), 'largest request that is held', unit='bytes',
                             default=8 * MIB)
    max_connections: int = _setting(_whole(1, 1024), 'connections at a time', default=128)
    strip_headers: tuple[str, ...] = _setting(
        _list_of(_header_name), 'headers that your service takes for a login, besides the usual ones like '
        'Remote-User; they are removed unless a trusted proxy sent them', default=())
    trusted_proxies: tuple[Network, ...] = _setting(
        _list_of(_network), 'your own proxies in front of this one; they may pass on logins and say who the '
        'client is', default=())


@dataclass(frozen=True, kw_only=True)
class WolFront(FrontConfig):
    kind: ClassVar[str] = 'wol'
    macs: tuple[str, ...] = _setting(_list_of(_mac), 'addresses whose magic packets wake the host')
    ports: tuple[int, ...] = _setting(_list_of(_whole(1, 65535)), 'UDP ports to listen on', default=(9,))


@dataclass(frozen=True, kw_only=True)
class ApiToken:
    """[[api.token]]: a program or person that may use the HTTP API."""
    name: str = _setting(_name, 'who it belongs to')
    sha256: str = field(repr=False, metadata={'spec': _Setting(
        _sha256, 'SHA-256 of the token; the token itself is not kept', hidden=True)})
    rights: tuple[str, ...] = _setting(_list_of(_choice(*RIGHTS)), 'what it may do')


@dataclass(frozen=True, kw_only=True)
class ApiConfig:
    """[api]: the local socket, and the optional HTTP address."""
    socket: Path = _setting(_absolute_path, 'socket of the hostnap command',
                            default=Path('/run/hostnap/api.sock'))
    listen: HostPort | None = _setting(
        _listen, 'address and port for HTTP; left out there is none. At a loopback address, and as long as '
        'there is no token, the status page and the metrics are for everybody on the controller',
        default=None)
    tokens: tuple[ApiToken, ...] = _table(ApiToken, key='token', many=True)


@dataclass(frozen=True, kw_only=True)
class NotifyConfig:
    """[notify]: how alerts reach you. Both ways may be used together."""
    command: tuple[str, ...] | None = _setting(_command, 'program that gets the alert as JSON on its input',
                                               default=None)
    webhook_url_file: Path | None = _setting(
        _absolute_path, 'file with an address that gets the alert by POST; such addresses are secrets',
        file='secret', default=None)
    timeout_s: float = _setting(_duration(1, 2 * MINUTE), 'longest wait for either', unit='duration',
                                default=20.0)


@dataclass(frozen=True, kw_only=True)
class Config:
    """A complete, checked configuration. ``given`` holds the paths that the file itself set."""
    controller: ControllerConfig = _defaults(ControllerConfig)
    host: HostConfig = _table(HostConfig, required=True)
    backup: BackupConfig = _defaults(BackupConfig)
    fronts: tuple[TcpFront | HttpFront | WolFront, ...] = _table(
        TcpFront, HttpFront, WolFront, key='front', tag='kind', many=True)
    answer: AnswerConfig = _defaults(AnswerConfig)
    api: ApiConfig = _defaults(ApiConfig)
    notify: NotifyConfig = _defaults(NotifyConfig)
    source: str = ''
    given: frozenset[str] = frozenset()


# --- Loading.

class _SkipCheck(Exception):
    """A check touched a value that could not be read."""


def _skip(*_: Any) -> Any:
    raise _SkipCheck


# Stands in for a value that could not be read. The problem is already noted; any check that uses
# the value ends quietly, and all other checks still run. It never leaves this module.
_UNREAD: Any = type('_Unread', (), dict.fromkeys(
    ('__getattr__', '__eq__', '__hash__', '__bool__', '__iter__', '__len__', '__contains__', '__str__',
     '__lt__', '__le__', '__gt__', '__ge__', '__add__', '__radd__', '__mul__', '__rmul__'), _skip))()


def _specs(kind: type[Any]) -> Iterator[tuple[str, str, _Setting | _Table]]:
    """(attribute, key in the file, declaration) of each field that comes from the file."""
    for item in fields(kind):
        spec = item.metadata.get('spec')
        if spec:
            key = getattr(spec, 'key', '') or item.name.removesuffix('_s')
            yield item.name, key, spec


def _default_of(kind: type[Any], attribute: str) -> Any:
    """The declared default, or ``_UNREAD`` if the file must give a value."""
    default = next(item.default for item in fields(kind) if item.name == attribute)
    return _UNREAD if default is MISSING else default


def _unread_table(spec: _Table) -> Any:
    """Stands in for a table that is missing or no table at all."""
    if spec.many:
        return ()
    if spec.tag:
        return _UNREAD
    kind = spec.kinds[0]
    return kind(**{attribute: _unread_table(part) if isinstance(part, _Table) else _UNREAD
                   for attribute, _, part in _specs(kind)})


class _Loader:
    """Turns tables into dataclasses. Problems are collected, never raised."""

    def __init__(self) -> None:
        self.problems: list[Problem] = []
        self.given: set[str] = set()
        self.values: dict[str, Any] = {}   # by setting path, for settings that inherit

    def note(self, path: str, message: str, hint: str = '') -> None:
        self.problems.append(Problem(path, message, hint))

    def table(self, kind: type[Any], raw: Mapping[str, Any], path: str, *, tag: str = '',
              others: Iterable[type[Any]] = ()) -> Any:
        """One table. ``others`` are the classes that a different ``tag`` value would have picked."""
        found: dict[str, Any] = {}
        known = {tag} if tag else set()
        derived: list[tuple[str, str, _Setting]] = []
        for attribute, key, spec in _specs(kind):
            known.add(key)
            place = f'{path}.{key}' if path else key
            if isinstance(spec, _Table):
                found[attribute] = self.nested(spec, raw, key, place)
            elif key not in raw and spec.derive:
                derived.append((attribute, place, spec))
            else:
                found[attribute] = self.setting(kind, attribute, spec, raw, key, place)
        self.refuse_unknown(kind, raw, path, known, tag, others)
        for attribute, place, spec in derived:
            found[attribute] = self.derived(spec, found)
            self.values[place] = found[attribute]
        return kind(**found)

    def setting(self, kind: type[Any], attribute: str, spec: _Setting, raw: Mapping[str, Any], key: str,
                place: str) -> Any:
        if key in raw:
            self.given.add(place)
            try:
                value = spec.read(raw[key])
            except BadConfig as problem:
                self.note(place, str(problem), problem.hint)
                value = _UNREAD
        elif spec.inherit:
            value = self.values.get(spec.inherit, _UNREAD)
        else:
            value = _default_of(kind, attribute)
            if value is _UNREAD:
                self.note(place, 'is missing', f'Its meaning: {spec.doc}.')
        self.values[place] = value
        return value

    @staticmethod
    def derived(spec: _Setting, found: Mapping[str, Any]) -> Any:
        assert spec.derive
        try:
            return spec.derive(found)
        except _SkipCheck:
            return _UNREAD

    def nested(self, spec: _Table, raw: Mapping[str, Any], key: str, place: str) -> Any:
        given = raw.get(key)
        if spec.many:
            if given is None:
                return ()
            if not isinstance(given, list) or not all(isinstance(row, dict) for row in given):
                self.note(place, 'is not a list of tables', f'Start each entry with [[{_header(place)}]].')
                return ()
            return tuple(self.tagged(spec, row, f'{place}[{number}]') for number, row in enumerate(given, 1))
        if given is None and spec.required:
            self.note(place, 'is missing', f'Add a table [{place}]; the examples show one.')
            return _unread_table(spec)
        if given is None:
            return self.table(spec.kinds[0], {}, place) if spec.defaults else None
        if not isinstance(given, dict):
            self.note(place, 'is not a table', f'Write its settings below a line [{place}].')
            return _unread_table(spec)
        return self.tagged(spec, given, place)

    def tagged(self, spec: _Table, raw: Mapping[str, Any], place: str) -> Any:
        if not spec.tag:
            return self.table(spec.kinds[0], raw, place)
        choices = {str(getattr(kind, spec.tag)): kind for kind in spec.kinds}
        name = raw.get(spec.tag)
        if not isinstance(name, str) or name not in choices:
            message = 'is missing' if name is None else 'has a value that is not known'
            self.note(f'{place}.{spec.tag}', message, f'Use one of: {", ".join(choices)}.')
            return _UNREAD
        others = [kind for kind in spec.kinds if kind is not choices[name]]
        return self.table(choices[name], raw, place, tag=spec.tag, others=others)

    def refuse_unknown(self, kind: type[Any], raw: Mapping[str, Any], path: str, known: set[str], tag: str,
                       others: Iterable[type[Any]]) -> None:
        for key in sorted(raw.keys() - known):
            self.note(f'{path}.{key}' if path else key, *_why_unknown(kind, key, known, tag, others))


def _header(place: str) -> str:
    """'backup.window[2].job' as it is written in the file: 'backup.window.job'."""
    return re.sub(r'\[\d+\]', '', place)


def _why_unknown(kind: type[Any], key: str, known: set[str], tag: str,
                 others: Iterable[type[Any]]) -> tuple[str, str]:
    if _SECRET_KEY.fullmatch(key):
        files = [name for _, name, spec in _specs(kind) if getattr(spec, 'file', '') == 'secret']
        if 'sha256' in known:
            return 'holds a secret', 'Store only its SHA-256, as sha256 = "...".'
        if not files:
            return 'looks like a secret and is not a setting', 'Remove it from this file.'
        return 'holds a secret', ('Put it in a file that only hostnap can read, and give the path as '
                                  f'{files[0]} = "/etc/hostnap/...".')
    for other in others:
        if key in {name for _, name, _ in _specs(other)}:
            return f'does not belong to {tag} = "{getattr(kind, tag)}"', \
                f'It is a setting of {tag} = "{getattr(other, tag)}".'
    close = difflib.get_close_matches(key.removesuffix('_s'), sorted(known), n=1, cutoff=0.7)
    return 'is not a setting', f'Did you mean "{close[0]}"?' if close else 'Check the spelling and the table.'


def load(path: str | os.PathLike[str]) -> Config:
    """The configuration in this file. Raises ``ConfigProblems`` with everything wrong in it."""
    try:
        text = Path(path).read_bytes().decode()
    except FileNotFoundError:
        raise BadConfig(f'There is no configuration file {path}.',
                        'Run "hostnap setup" to write one, or copy one of the examples.') from None
    except UnicodeDecodeError:
        raise BadConfig(f'{path} is not a text file in UTF-8.') from None
    except OSError as problem:
        raise BadConfig(f'{path} cannot be read: {problem.strerror}.') from None
    return parse(text, str(path))


def parse(text: str, source: str = '') -> Config:
    """The configuration in this text. ``source`` is the path of its file, if it has one."""
    named = source or 'The configuration'
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as problem:
        raise BadConfig(f'{named} is not valid TOML: {problem}.',
                        'Texts need quotes, and a table may appear only once.') from None
    except (ValueError, RecursionError):   # what tomllib lets through from the interpreter's own limits
        raise BadConfig(f'{named} cannot be read: it has a number with thousands of digits, or lists '
                        'nested far too deeply.') from None
    loader = _Loader()
    config: Config = loader.table(Config, raw, '')
    for check in _checks(config):
        try:
            for found in check:
                loader.problems.append(found)
        except _SkipCheck:
            continue
    if loader.problems:
        raise ConfigProblems(named, loader.problems)
    return replace(config, source=source, given=frozenset(loader.given))


# --- Settings that are fine alone and wrong together. Each check covers one subject, so that an
# --- unreadable value silences as little as possible.

_Check = Iterator[Problem]


def _numbered(path: str, items: Sequence[_T]) -> Iterator[tuple[str, _T]]:
    for number, item in enumerate(items, 1):
        yield f'{path}[{number}]', item


def _checks(config: Config) -> Iterator[_Check]:
    host = config.host
    yield _check_limits(config.controller, host.sleep)
    yield _check_trust('host.proxmox', host.proxmox)
    yield from _power_checks(host.power)
    yield _check_broadcast(host)
    yield _check_repeats('host.guest', host.guests, 'vmid')
    for path, guest in _numbered('host.guest', host.guests):
        yield _check_idle_stop(path, guest)
    for path, card in _numbered('host.gpu', host.gpus):
        yield _check_gpu(path, card)
        yield _check_guests(f'{path}.guests', card.guests, host)
    for attribute in ('name', 'pci', 'mapping'):
        yield _check_repeats('host.gpu', host.gpus, attribute)
    yield _check_repeats('host.check', host.checks, 'name')
    for path, check in _numbered('host.check', host.checks):
        yield _check_guests(f'{path}.guest', _present(check.guest), host)
        yield _check_stuck_after(path, check)
    yield _check_hook_repeats('host.hook', host.hooks)
    for path, hook in _numbered('host.hook', host.hooks):
        yield _check_hook(path, hook)
        yield _check_guests(f'{path}.guest', _present(hook.guest), host)
    yield _check_repeats('host.wake.schedule', host.wake.schedules, 'name')
    for path, wake in _numbered('host.wake.schedule', host.wake.schedules):
        yield _check_schedule(path, wake)
    yield from _backup_checks(config.backup, host)
    yield _check_repeats('front', config.fronts, 'name')
    for path, front in _numbered('front', config.fronts):
        yield from _front_checks(path, front, host)
    yield _check_magic_packets(config.fronts)
    yield _answer_checks(config)
    yield _check_listeners(config)
    yield _check_repeats('api.token', config.api.tokens, 'name')
    yield _check_repeats('api.token', config.api.tokens, 'sha256')
    yield _check_api(config.api)


def _check_limits(controller: ControllerConfig, sleep: SleepConfig) -> _Check:
    """The narrow limit must act before the wide one, or the wide one is what people meet."""
    if sleep.sample_max_age_s < 2 * controller.check_every_s:
        yield Problem('host.sleep.sample_max_age', 'is too short for controller.check_every',
                      'Traffic is compared between two looks, so allow at least two of them.')
    if controller.step_every_s > controller.check_every_s:
        yield Problem('controller.step_every', 'is longer than controller.check_every')
    if sleep.idle_s < controller.check_every_s:
        yield Problem('host.sleep.idle', 'is shorter than controller.check_every')
    if sleep.lost_after_s <= sleep.off_timeout_s:
        yield Problem('host.sleep.lost_after', 'is not longer than host.sleep.off_timeout',
                      'A slow shutdown would be taken for one that never began.')


def _check_repeats(path: str, items: Sequence[Any], attribute: str) -> _Check:
    seen: dict[Any, str] = {}
    for place, item in _numbered(path, items):
        try:
            value = getattr(item, attribute)
            if value is None:
                continue
            first = seen.setdefault(value, place)
        except _SkipCheck:
            continue
        if first != place:
            yield Problem(f'{place}.{attribute}', f'is the same as in {first}')


def _check_trust(path: str, server: ProxmoxConfig | RedfishPower) -> _Check:
    ways = [bool(server.fingerprints), server.ca_file is not None, server.system_trust]
    if sum(ways) != 1:
        yield Problem(path, 'does not say how to recognise the server' if not any(ways)
                      else 'names more than one way to recognise the server',
                      'Give exactly one of fingerprints, ca_file and system_trust = true. The password or '
                      'token is only sent to a server that passes.')


def _power_checks(power: PowerConfig) -> Iterator[_Check]:
    yield _check_soft_off(power)
    yield _check_presumed_off(power)
    yield _check_meter(power)
    if isinstance(power, RedfishPower):
        yield _check_trust('host.power', power)
    if isinstance(power, IpmiPower):
        yield _check_cipher(power)


def _check_soft_off(power: PowerConfig) -> _Check:
    if power.soft_off == 'bmc' and not isinstance(power, IpmiPower | RedfishPower):
        yield Problem('host.power.soft_off', f'cannot be "bmc" with driver = "{power.driver}"',
                      'Leave it out: Proxmox then shuts the host down.')


def _check_broadcast(host: HostConfig) -> _Check:
    if isinstance(host.power, WolPower) and host.power.broadcast == host.address:
        yield Problem('host.power.broadcast', "is the host's own address",
                      'A sleeping host does not answer for its address, so the packet would soon go nowhere. '
                      "Use the network's broadcast address, for example 192.0.2.255.")


def _check_presumed_off(power: PowerConfig) -> _Check:
    can_read = isinstance(power, IpmiPower | RedfishPower) or power.meter is not None \
        or (isinstance(power, CommandPower) and power.read is not None)
    if power.presumed_off and can_read:
        yield Problem('host.power.presumed_off', 'must not be set, because the power can be read',
                      'Silence proves less than a reading.')
    if not power.presumed_off and not can_read:
        yield Problem('host.power', 'has nothing that can tell whether the host is off',
                      'Add [host.power.meter], or set presumed_off = true to accept lasting silence after '
                      "hostnap's own shutdown.")


def _check_meter(power: PowerConfig) -> _Check:
    if power.meter and power.meter.off_below_watts >= power.meter.on_above_watts:
        yield Problem('host.power.meter.off_below_watts', 'is not below on_above_watts',
                      'Between the two the reading counts as unknown.')


def _check_cipher(power: IpmiPower) -> _Check:
    if power.cipher_suite not in (3, 17):
        yield Problem('host.power.cipher_suite', 'is neither 17 nor 3')


def _check_gpu(path: str, card: GpuConfig) -> _Check:
    if (card.pci is None) == (card.mapping is None):
        yield Problem(path, 'needs either pci or mapping, and not both',
                      'hostnap finds the guests that use the card by it.')


def _check_guests(path: str, vmids: Iterable[int], host: HostConfig) -> _Check:
    """Each guest named elsewhere must be described, or its role is anybody's guess."""
    known = {guest.vmid for guest in host.guests}
    for vmid in vmids:
        if vmid not in known:
            yield Problem(path, f'names guest {vmid}, which has no [[host.guest]] entry')


def _check_stuck_after(path: str, check: CheckConfig) -> _Check:
    """Use and danger never wear off, however long they last."""
    if check.stuck_after_s is None or check.stuck_after_s is _UNREAD or check.kind is _UNREAD:
        return
    if check.kind is not Kind.JOB:
        yield Problem(f'{path}.stuck_after', f'is set for a check whose kind is "{check.kind}"',
                      'Leave stuck_after out for this check, or give it kind = "job".')


def _check_hook_repeats(path: str, hooks: Sequence[HookConfig]) -> _Check:
    """A name tells the failure of one hook apart from every other, in the alerts and in the fault
    ledger. Two hooks with the same name would tell one another's failure as their own, whatever
    their moment and guest."""
    seen: dict[Any, str] = {}
    for place, hook in _numbered(path, hooks):
        try:
            first = seen.setdefault(hook.name, place)
        except _SkipCheck:
            continue
        if first != place:
            yield Problem(f'{place}.name', f'is the same as in {first}',
                          'A hook name must be unique, whatever its moment and guest.')


def _check_hook(path: str, hook: HookConfig) -> _Check:
    if hook.guest is not None and hook.moment in (HookMoment.BEFORE_DRAIN, HookMoment.AFTER_WAKE):
        yield Problem(f'{path}.guest', f'cannot be set for the moment "{hook.moment}"',
                      'That moment runs for the host as a whole, not for one guest. Leave guest out.')


def _check_idle_stop(path: str, guest: GuestConfig) -> _Check:
    """The policy asks a guest to shut down when nobody uses it. Only an on-demand guest has no use
    of its own; the others are meant to run."""
    if guest.idle_stop_s is None or guest.idle_stop_s is _UNREAD:
        return
    if guest.role is not Role.ON_DEMAND:
        yield Problem(f'{path}.idle_stop', f'is set for a guest whose role is "{guest.role}"',
                      'Leave idle_stop out for this guest, or give it role = "on_demand".')


def _check_schedule(path: str, timed: WakeSchedule | WindowConfig) -> _Check:
    if timed.time_zone is None:
        yield Problem(f'{path}.at', 'needs controller.time_zone',
                      'Set it to a name such as "Europe/Berlin", so that times mean your wall clock.')
    if isinstance(timed, WakeSchedule) and timed.until == timed.at:
        yield Problem(f'{path}.until', 'is the time it starts', 'Leave it out to wake without a fixed end.')


def _backup_checks(backup: BackupConfig, host: HostConfig) -> Iterator[_Check]:
    yield _check_repeats('backup.target', backup.targets, 'name')
    for path, target in _numbered('backup.target', backup.targets):
        yield _check_guests(f'{path}.guest', _present(target.guest), host)
    yield _check_repeats('backup.window', backup.windows, 'name')
    for path, window in _numbered('backup.window', backup.windows):
        yield _check_schedule(path, window)
        yield _check_window(path, window)
        yield _check_repeats(f'{path}.job', window.jobs, 'name')
        yield _check_needs(path, window.jobs)
        yield _check_needs_enabled(path, window.jobs)
        for place, job in _numbered(f'{path}.job', window.jobs):
            yield _check_job_time(place, job, window)
            if isinstance(job, VzdumpJob):
                yield _check_guests(f'{place}.guests', job.guests, host)
            elif isinstance(job, CommandJob | UnitJob):
                yield _check_target(place, job, backup)


def _present(vmid: int | None) -> tuple[int, ...]:
    return () if vmid is None else (vmid,)


def _check_window(path: str, window: WindowConfig) -> _Check:
    if window.lease_s >= window.hard_stop_s:
        yield Problem(f'{path}.lease', 'is not shorter than hard_stop')
    if window.start_deadline_s >= window.hard_stop_s:
        yield Problem(f'{path}.start_deadline', 'is not shorter than hard_stop')
    if not window.jobs:
        yield Problem(path, 'has no jobs', 'Add a [[backup.window.job]], or remove the window.')
    elif not any(job.enabled for job in window.jobs):
        yield Problem(path, 'has only jobs with enabled = false',
                      'It would wake the host for nothing. Enable a job, or remove the window.')


def _check_job_time(path: str, job: JobConfig, window: WindowConfig) -> _Check:
    """A job that keeps to its limits must be able to end within the window, also if it starts at the
    last moment. Otherwise the window gives it up, and a good backup is not recorded."""
    if not job.enabled or window.start_deadline_s >= window.hard_stop_s:   # the latter has its own problem
        return
    if window.start_deadline_s + job.longest_s > window.hard_stop_s:
        remedy = 'Raise hard_stop, or leave it out to have it follow from the jobs.'
        if window.hard_stop_s == _LONGEST_WINDOW_S:
            remedy = 'No window may be longer than that, so lower a limit or split the job.'
        guests = ' for all its guests' if isinstance(job, VzdumpJob) else ''
        yield Problem(f'{path}.max_runtime', "does not fit into the window's hard_stop",
                      f'The job may start {_in_hours(window.start_deadline_s)} after the window opens '
                      f'(start_deadline) and then take {_in_hours(job.longest_s)}{guests}, stopping '
                      f'included. hard_stop is {format_duration(window.hard_stop_s)}. {remedy}')


def _check_needs(path: str, jobs: Sequence[JobConfig]) -> _Check:
    needs = {job.name: job.needs for job in jobs}
    for place, job in _numbered(f'{path}.job', jobs):
        for name in job.needs:
            if name not in needs:
                yield Problem(f'{place}.needs', f'names "{name}", which is not a job of this window')
            elif _leads_to(needs, name, job.name):
                yield Problem(f'{place}.needs', f'makes "{job.name}" wait for itself')


def _check_needs_enabled(path: str, jobs: Sequence[JobConfig]) -> _Check:
    """A disabled job never succeeds, so whatever waits for it would silently stop running too."""
    disabled = {job.name for job in jobs if not job.enabled}
    for place, job in _numbered(f'{path}.job', jobs):
        for name in job.needs:
            if job.enabled and name in disabled:
                yield Problem(f'{place}.needs', f'names "{name}", which has enabled = false',
                              f'"{job.name}" could never run. Disable it as well, or remove the need.')


def _leads_to(needs: Mapping[str, Sequence[str]], start: str, goal: str) -> bool:
    seen, ahead = set(), [start]
    while ahead:
        name = ahead.pop()
        if name == goal:
            return True
        if name not in seen:
            seen.add(name)
            ahead.extend(needs.get(name, ()))
    return False


def _check_target(path: str, job: CommandJob | UnitJob, backup: BackupConfig) -> _Check:
    if job.target not in {target.name for target in backup.targets}:
        yield Problem(f'{path}.target', f'names "{job.target}", which has no [[backup.target]] entry')


def _front_checks(path: str, front: FrontConfig, host: HostConfig) -> Iterator[_Check]:
    if front is _UNREAD:
        return
    yield _check_guests(f'{path}.guest', _present(front.guest), host)
    yield _check_claim(path, front, host)
    if isinstance(front, RelayFront):
        yield _check_relay(path, front, host)
    if isinstance(front, TcpFront):
        yield _check_connect(path, front)
    if isinstance(front, HttpFront):
        yield _check_proxies(path, front)


def _check_relay(path: str, front: RelayFront, host: HostConfig) -> _Check:
    if front.listen == front.target:
        yield Problem(f'{path}.target', 'is the front itself')
    if front.listen.host == host.address:
        yield Problem(f'{path}.listen', "is the host's own address",
                      'A front listens on the controller, which stays on.')


def _check_claim(path: str, front: FrontConfig, host: HostConfig) -> _Check:
    """A front claims the cards of the guest it starts, so there must be such a guest, and a card
    that names it."""
    if front.claim_s is None:
        return
    if front.guest is None:
        yield Problem(f'{path}.claim', 'is set, but the front starts no guest',
                      'Name the guest with "guest", or leave "claim" out.')
    elif not any(front.guest in card.guests for card in host.gpus):
        yield Problem(f'{path}.claim', f'is set, but no [[host.gpu]] entry names guest {front.guest}',
                      'Name the guest in the "guests" of its card, or leave "claim" out.')


def _check_connect(path: str, front: TcpFront) -> _Check:
    """A bare connection shows no intent, so only few machines may wake the host with one."""
    widest = {4: 24, 6: 64}
    if front.wake_on == 'connect' and any(net.prefixlen < widest[net.version] for net in front.allow):
        yield Problem(f'{path}.allow', 'is too wide for wake_on = "connect"',
                      'Any scanner in these networks would wake the host. Name single machines, or at most '
                      'a /24 (IPv6: /64).')


def _check_proxies(path: str, front: HttpFront) -> _Check:
    for proxy in front.trusted_proxies:
        if not proxy.prefixlen:
            yield Problem(f'{path}.trusted_proxies', 'trusts everybody',
                          'Whoever is trusted can log in to your service as anybody. Name only your proxy.')
        elif not any(proxy.version == net.version and proxy.overlaps(net) for net in front.allow):
            yield Problem(f'{path}.trusted_proxies', f'names {proxy}, which "allow" does not let in',
                          'Add your proxy to "allow" as well.')


def _check_magic_packets(fronts: Sequence[FrontConfig]) -> _Check:
    seen: dict[tuple[str, int], str] = {}
    for path, front in _numbered('front', fronts):
        if isinstance(front, WolFront):
            for mac in front.macs:
                for port in front.ports:
                    first = seen.setdefault((mac, port), path)
                    if first != path:
                        yield Problem(f'{path}.macs', f'has {mac} on port {port}, as {first} does')


def _check_listeners(config: Config) -> _Check:
    listeners = [(f'{path}.listen', front.listen) for path, front in _numbered('front', config.fronts)
                 if isinstance(front, RelayFront) and front.listen is not _UNREAD]
    if config.api.listen is not None and config.api.listen is not _UNREAD:
        listeners.append(('api.listen', config.api.listen))
    seen: dict[HostPort, str] = {}
    for path, listen in listeners:
        first = seen.setdefault(listen, path)
        if first != path:
            yield Problem(path, f'is already used by {first}')


def _answer_checks(config: Config) -> _Check:
    """The answers are only as good as their fronts: an address nobody listens on would answer
    nothing but refusals, so every address needs a front that targets it."""
    answer = config.answer
    if not answer.addresses:
        return
    for setting in ('interface', 'management', 'lan_cidr'):
        if getattr(answer, setting) is None:
            yield Problem(f'answer.{setting}', 'is missing',
                          'Every [[answer.address]] needs these three settings of [answer].')
    if answer.interface is not None and answer.interface == answer.management:
        yield Problem('answer.interface', 'is the management interface',
                      'Replies for claimed addresses must never leave from the management interface.')
    listeners = {front.listen.host for _, front in _numbered('front', config.fronts)
                 if isinstance(front, RelayFront) and front.listen is not _UNREAD}
    if config.api.listen is not None and config.api.listen is not _UNREAD:
        listeners.add(config.api.listen.host)
    targets = {front.target.host for _, front in _numbered('front', config.fronts)
               if isinstance(front, RelayFront)}
    claimed = {entry.address for entry in answer.addresses if entry.address is not _UNREAD}
    doors: dict[HostPort, str] = {}
    for path, front in _numbered('front', config.fronts):
        if not isinstance(front, RelayFront) or front.target.host not in claimed:
            continue
        door = doors.setdefault(front.target, path)
        if door != path:
            yield Problem(f'{path}.target', f'is the same as in {door}',
                          'While hostnap answers for this address, each front listens on the '
                          'address at the port of its target, and one port has one listener.')
    seen: dict[str, str] = {}
    for path, entry in _numbered('answer.address', answer.addresses):
        try:
            if entry.address is _UNREAD:
                continue
            first = seen.get(entry.address)
            if first is not None:
                yield Problem(f'{path}.address', f'is the same as in {first}',
                              'Every address is claimed once and only once.')
            seen[entry.address] = path
            if entry.address in listeners:
                yield Problem(f'{path}.address', 'is already a listen address',
                              'A claimed address is a client\'s view of a sleeping machine, '
                              'not an address of the controller.')
            if entry.address not in targets:
                yield Problem(path, 'has no front that targets it',
                              'The claim has no listener without a [[front]] whose target is '
                              'this address; clients would only get refusals.')
        except _SkipCheck:
            continue
        try:
            yield from _check_guests(f'{path}.guest', _present(entry.guest), config.host)
        except _SkipCheck:
            continue


def _check_api(api: ApiConfig) -> _Check:
    if api.listen and not api.tokens and not ipaddress.ip_address(api.listen.host).is_loopback:
        yield Problem('api.listen', 'opens the API to the network, but there is no [[api.token]]',
                      'Add a token, or listen on 127.0.0.1.')
    if api.tokens and not api.listen:
        yield Problem('api.token', 'has no use without api.listen',
                      'The hostnap command uses the socket and needs no token.')


def advice(config: Config) -> tuple[Problem, ...]:
    """What is allowed but probably not meant, for ``hostnap config check``."""
    found = []
    for path, window in _numbered('backup.window', config.backup.windows):
        waiting: dict[str, float] = {}
        for place, job in _numbered(f'{path}.job', window.jobs):
            if not job.enabled:
                continue
            before = waiting.get(job.slot, 0.0)
            if before > window.start_deadline_s:
                found.append(Problem(place, 'may never start',
                                     f'The jobs before it in slot "{job.slot}" may take '
                                     f'{_in_hours(before)}, and start_deadline is '
                                     f'{format_duration(window.start_deadline_s)}.'))
            waiting[job.slot] = before + job.longest_s
        if window.hard_stop_s > _shortest_gap(window.days):
            found.append(Problem(f'{path}.hard_stop', 'is longer than the time to the next window',
                                 f'It is {_in_hours(window.hard_stop_s)}, so two of these windows may '
                                 'be open at once. A max_runtime holds for each guest of a vzdump job; '
                                 'perhaps it can be lower.'))
    if config.notify.command is None and config.notify.webhook_url_file is None:
        found.append(Problem('notify', 'is not set up',
                             'Problems then only show in "hostnap status" and in the log.'))
    return tuple(found)


def _shortest_gap(days: frozenset[int]) -> float:
    """The least time between two of these days of the week, in seconds."""
    ordered = sorted(days)
    following = ordered[1:] + ordered[:1]
    return DAY * min((after - day) % 7 or 7 for day, after in zip(ordered, following, strict=True))


# --- Showing.

@dataclass(frozen=True)
class Shown:
    """One line of ``hostnap config show``."""
    path: str
    value: str
    unit: str
    origin: str   # 'file', 'default', 'derived' or the path of the setting it comes from
    doc: str


def describe(config: Config) -> tuple[Shown, ...]:
    """Every setting in effect, with where its value comes from. Secrets are in files, whose paths are
    shown, and the hashes of tokens are left out. Commands are shown as written, except for what follows
    the host in an address: loading refuses the usual ways to put a password into one, but no check can
    know them all."""
    return tuple(_describe(config, '', config.given))


def _describe(table: Any, path: str, given: frozenset[str], tag: str = '') -> Iterator[Shown]:
    if tag:
        yield Shown(f'{path}.{tag}', getattr(table, tag), '', 'file', 'decides which settings this table has')
    for attribute, key, spec in _specs(type(table)):
        value = getattr(table, attribute)
        place = f'{path}.{key}' if path else key
        if isinstance(spec, _Setting):
            origin = 'file' if place in given else spec.inherit or ('derived' if spec.derive else 'default')
            if spec.read in (_command, _remote_command) and value:
                value = tuple(_ADDRESS_PATH.sub(r'\1/(hidden)', part) for part in value)
            yield Shown(place, '(hidden)' if spec.hidden else _written(value, spec.unit), spec.unit, origin,
                        spec.doc)
        elif spec.many:
            for row_place, row in _numbered(place, value):
                yield from _describe(row, row_place, given, spec.tag)
        elif value is not None:
            yield from _describe(value, place, given, spec.tag)


# What follows the host in an address is often all that protects it, like the topic of a push service.
_ADDRESS_PATH = re.compile(r'(\b[a-z][a-z0-9+.-]*://[^/\s?#]+)[/?#]\S+', re.IGNORECASE)


def _written(value: Any, unit: str) -> str:
    if value is None or value == () or value == '':
        return '(not set)'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, frozenset):
        return 'every day' if value == EVERY_DAY else ', '.join(DAY_NAMES[day] for day in sorted(value))
    if isinstance(value, tuple):
        return ', '.join(_written(item, unit) for item in value)
    if isinstance(value, time):
        return value.strftime('%H:%M')
    if unit == 'duration':
        return format_duration(value)
    if unit.startswith('bytes'):
        return format_bytes(value) + unit.removeprefix('bytes')
    return f'{value:g}' if isinstance(value, float) else str(value)


# --- The files that the configuration names.

_LARGEST_SECRET = 4096


@dataclass(frozen=True)
class FileFacts:
    """What must be known about a file to judge it. ``mode`` is the permission bits."""
    regular: bool
    symlink: bool
    mode: int
    owner: int


def secret_file_problem(facts: FileFacts, user: int) -> BadConfig | None:
    """Why a password, token or key must not be read from this file by this user, if it must not."""
    if facts.symlink:
        return BadConfig('is a symbolic link', 'Give the path of the file itself.')
    if not facts.regular:
        return BadConfig('is not a regular file')
    if facts.owner not in (user, 0):
        return BadConfig('belongs to another user', 'It must belong to the user hostnap runs as.')
    if facts.mode & 0o077:
        return BadConfig(f'can be used by other users (mode {facts.mode:04o})',
                         'Run "chmod 600" on it. If others could read it, change the secret as well.')
    return None


def public_file_problem(facts: FileFacts, user: int) -> BadConfig | None:
    """Why a file that is not secret but decides whom to trust or what to run is not safe to use."""
    if not facts.regular:
        return BadConfig('is not a regular file')
    if facts.owner not in (user, 0):
        return BadConfig('belongs to another user, who can change it',
                         'It must belong to root or to the user hostnap runs as.')
    if facts.mode & 0o022:
        return BadConfig(f'can be changed by other users (mode {facts.mode:04o})', 'Run "chmod go-w" on it.')
    return None


def read_secret(path: str | os.PathLike[str]) -> str:
    """The one line in a secret file. The file is judged and read through one open descriptor, so
    it cannot be exchanged in between. No message contains any of its content."""
    with _open_secret(path) as descriptor:
        content = os.read(descriptor, _LARGEST_SECRET + 1)
    try:
        text = content.decode().removesuffix('\n').removesuffix('\r')
    except UnicodeDecodeError:
        raise BadConfig(f'{path} is not text in UTF-8.') from None
    if not text.strip():
        raise BadConfig(f'{path} is empty.', 'Write the password or token into it.')
    if len(content) > _LARGEST_SECRET or not text.isprintable():
        raise BadConfig(f'{path} does not hold one single line of text.')
    return text


@contextmanager
def _open_secret(path: str | os.PathLike[str]) -> Iterator[int]:
    try:
        # O_NONBLOCK: opening a pipe that nobody writes to must not hang the service.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as problem:
        if problem.errno == errno.ELOOP:
            raise BadConfig(f'{path} is a symbolic link.', 'Give the path of the file itself.') from None
        raise BadConfig(f'{path} cannot be read: {problem.strerror}.') from None
    try:
        unsafe = secret_file_problem(_facts(os.fstat(descriptor)), os.geteuid())
        if unsafe:
            raise BadConfig(f'{path} {unsafe}.', unsafe.hint)
        yield descriptor
    finally:
        os.close(descriptor)


def _facts(found: os.stat_result) -> FileFacts:
    return FileFacts(stat.S_ISREG(found.st_mode), stat.S_ISLNK(found.st_mode), stat.S_IMODE(found.st_mode),
                     found.st_uid)


def file_problems(config: Config) -> tuple[Problem, ...]:
    """Looks at the configuration file and at every file it names. For the daemon's start and for
    ``hostnap config check``, run as the user the daemon runs as."""
    found = []
    named = [('the configuration file', Path(config.source), 'public')] if config.source else []
    for place, path, purpose in [*named, *_named_files(config, '')]:
        try:
            if purpose == 'secret':
                with _open_secret(path):
                    pass
            else:
                problem = public_file_problem(_facts(os.stat(path)), os.geteuid())
                if problem:
                    raise BadConfig(f'{path} {problem}.', problem.hint)
        except OSError as failure:
            found.append(Problem(place, f'cannot be used: {path}: {failure.strerror}'))
        except BadConfig as failure:
            found.append(Problem(place, f'cannot be used: {str(failure).removesuffix(".")}', failure.hint))
    return tuple(found)


def _named_files(table: Any, path: str) -> Iterator[tuple[str, Path, str]]:
    for attribute, key, spec in _specs(type(table)):
        value = getattr(table, attribute)
        place = f'{path}.{key}' if path else key
        if isinstance(spec, _Setting):
            if spec.file and value is not None:
                yield place, value, spec.file
        elif spec.many:
            for row_place, row in _numbered(place, value):
                yield from _named_files(row, row_place)
        elif value is not None:
            yield from _named_files(value, place)
