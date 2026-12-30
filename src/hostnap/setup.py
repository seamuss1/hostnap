"""The guided setup behind ``hostnap setup``.

It asks for what hostnap cannot find out, tries each answer against the real machines, and writes
a commented configuration with the secrets in files of their own. Nothing is written before the last
question, and then all of it or nothing, so setup can be ended at any time.

It also works without questions, from an answers file (``hostnap setup --answers FILE``). That is a
configuration file with gaps: whatever it leaves out is found out or keeps its default, and what
can be neither is an error. One table is for setup alone and does not end up in the configuration:

    [setup]
    token_from = "/root/token"                  # file with the API token; it is copied
    power_password_from = "/root/bmc-password"  # the same for the password in [host.power]
    meter_password_from = "/root/plug-password" # and in [host.power.meter]
    webhook_from = "/root/webhook"              # and for the address of the webhook in [notify]
    overwrite = true                            # replace a configuration that is there already

Without questions nobody can compare a certificate, so the answers must say how to recognise the
servers. If they do not, the error shows the fingerprints that the servers have now.
"""
from __future__ import annotations

import copy
import difflib
import getpass
import json
import os
import pwd
import re
import shlex
import stat
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import time
from itertools import count
from pathlib import Path
from typing import Any, Protocol, cast

from . import __version__
from .config import (
    Config,
    ConfigProblems,
    FileFacts,
    NotifyConfig,
    Shown,
    describe,
    format_bytes,
    format_duration,
    parse,
    public_file_problem,
    secret_file_problem,
)
from .doctor import (
    TOKEN,
    USER,
    Controller,
    Dumps,
    GuestSheet,
    Level,
    identity,
    look_at_controller,
    looked_up,
    power_checkup,
    proxmox_commands,
    read_sheets,
    rights_remedy,
    unseen_storages,
)
from .model import BadConfig, HostnapError, Refused, Role, Unavailable
from .ports import Transport
from .power.common import DriverError
from .power.meter import DEVICE_INFO, parse_device_mac
from .pve import PveClient, PveView
from .system import server_fingerprint
from .wiring import METER, Ports, Server, notifier_for, proxmox_client

CONFIG_FILE = Path('/etc/hostnap/hostnap.toml')
SERVICE_USER = 'hostnap'

SECRETS = ('host.proxmox.token_file', 'host.power.password_file', 'host.power.meter.password_file',
           'notify.webhook_url_file')
TRUST = ('fingerprints', 'ca_file', 'system_trust')     # exactly one of them recognises a server
SETUP_KEYS = frozenset({'token_from', 'power_password_from', 'meter_password_from', 'webhook_from',
                        'overwrite'})
DRIVERS = {'ipmi': 'a management controller with IPMI, as server boards have (BMC, iDRAC, iLO)',
           'redfish': 'a newer management controller with Redfish',
           'wol': 'Wake-on-LAN, which ordinary computers have',
           'command': 'a program of your own'}
ROLES = {Role.SERVICE: 'sleeps and wakes with the host, and its traffic counts as use',
         Role.ON_DEMAND: 'keeps the host awake for as long as it runs',
         Role.IGNORE: 'goes down with the host, and its traffic does not count'}

Table = dict[str, Any]


class SetupEnded(HostnapError):
    """The owner stopped, or said no. Nothing was changed."""


# --- the terminal and the files -----------------------------------------------------------------

class Console(Protocol):
    def say(self, text: str) -> None:
        """One paragraph or line for the person."""

    def ask(self, question: str) -> str:
        """The answer without its line end. EOFError if there is nobody to answer."""

    def ask_secret(self, question: str) -> str:
        """The same, without showing what is typed."""


class Terminal:
    def say(self, text: str) -> None:
        print(text, flush=True)

    def ask(self, question: str) -> str:
        return input(question)

    def ask_secret(self, question: str) -> str:
        return getpass.getpass(question)


@dataclass(frozen=True)
class NewFile:
    path: Path
    content: str = field(repr=False)
    secret: bool = False        # only the user that hostnapd runs as may read it


class Files(Protocol):
    def check(self, path: Path) -> None:
        """Raises HostnapError if this file could not be written later."""

    def read(self, path: Path) -> str | None:
        """None if there is no such file."""

    def problem(self, path: Path, *, secret: bool) -> str:
        """Why hostnapd cannot use this file with the rights it has, or should not. It continues "it ...".
        Empty if nothing is wrong, and if there is no such file."""

    def write_all(self, files: Sequence[NewFile]) -> None:
        """All of them or none, even if this is cut off, as long as only the last one replaces a file:
        it is what makes the others count."""


class SystemFiles:
    """The real files. Root gives the secrets to the user of the service; anybody else keeps them."""

    def __init__(self, owner: str = SERVICE_USER) -> None:
        self._owner = owner

    def check(self, path: Path) -> None:
        if os.geteuid() == 0:
            self._ids()
        existing = next(folder for folder in path.parents if folder.exists())
        if not os.access(existing, os.W_OK | os.X_OK, effective_ids=True):
            raise HostnapError(f'{path} cannot be written.', 'Run "sudo hostnap setup".')
        closed = self._closed_folder(path)
        if closed:
            raise HostnapError(f'The user {self._owner} could not read {path}: the folder {closed} is closed '
                               'to other users.', f'Use a place in {CONFIG_FILE.parent}, or open that folder '
                               f'with "chmod o+x {closed}".')

    def problem(self, path: Path, *, secret: bool) -> str:
        try:
            found = path.lstat() if secret else path.stat()
        except FileNotFoundError:
            return ''
        as_root = os.geteuid() == 0
        facts = FileFacts(stat.S_ISREG(found.st_mode), stat.S_ISLNK(found.st_mode),
                          stat.S_IMODE(found.st_mode), found.st_uid)
        wrong = (secret_file_problem if secret else public_file_problem)(
            facts, self._ids()[0] if as_root else os.geteuid())
        if wrong:
            return str(wrong)
        if as_root and (not self._may(found, os.R_OK) or self._closed_folder(path)):
            return f'cannot be read by the user {self._owner}'
        return ''

    def _closed_folder(self, path: Path) -> Path | None:
        """Only root can write a file where the user of the service cannot get to it."""
        if os.geteuid() != 0:
            return None
        nearest = path.parent.resolve()
        return next((folder for folder in (nearest, *nearest.parents)
                     if folder.exists() and not self._may(folder.stat(), os.X_OK)), None)

    def _may(self, found: os.stat_result, right: int) -> bool:
        user, group = self._ids()
        if user == 0:
            return True
        shift = 6 if found.st_uid == user else \
            3 if found.st_gid in os.getgrouplist(self._owner, group) else 0
        return bool(found.st_mode >> shift & right)

    def _ids(self) -> tuple[int, int]:
        try:
            user = pwd.getpwnam(self._owner)
        except KeyError:
            raise HostnapError(f'There is no user {self._owner} on this machine, whom the secret files '
                               'should belong to.', 'The package of hostnap creates it. By hand it is '
                               f'"useradd --system {self._owner}".') from None
        return user.pw_uid, user.pw_gid

    def read(self, path: Path) -> str | None:
        try:
            return path.read_text('utf-8')
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as error:
            reason = error.strerror if isinstance(error, OSError) else 'it is not text'
            raise HostnapError(f'{path} cannot be read: {reason}.') from None

    def write_all(self, files: Sequence[NewFile]) -> None:
        """Each file is prepared beside its place. A rename then either has happened or has not. Until
        the last one, whatever is new is taken back if anything goes wrong."""
        drafts = {file.path: file.path.with_name(f'.{file.path.name}.new') for file in files}
        last = drafts[files[-1].path]
        new: list[Path] = []
        prepared = False
        try:
            for file in files:
                file.path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                drafts[file.path].unlink(missing_ok=True)       # left behind by a power cut
                self._prepare(drafts[file.path], file)
            new = [path for path in drafts if not path.exists()]
            prepared = True
            for path, draft in drafts.items():
                draft.replace(path)
        except BaseException as error:
            if not prepared or last.exists():       # else all is in place, and Ctrl-C came too late
                for path in new:
                    path.unlink(missing_ok=True)
                if isinstance(error, OSError):
                    raise HostnapError(f'The files could not be written: {error.strerror}. Nothing was '
                                       'changed.', 'Look at the free space and at the rights of the '
                                       'folder.') from None
                raise
        finally:
            for draft in drafts.values():
                draft.unlink(missing_ok=True)
        for folder in {path.parent for path in drafts}:
            _sync(folder)

    def _prepare(self, draft: Path, file: NewFile) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(draft, flags, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as out:
            if file.secret and os.geteuid() == 0:
                os.fchown(descriptor, *self._ids())
            os.fchmod(descriptor, 0o600 if file.secret else 0o644)
            out.write(file.content)
            out.flush()
            os.fsync(descriptor)


def _sync(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


# --- the outside --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Done:
    """``written`` is empty if everything was in place already."""
    config_file: Path
    config: Config
    written: tuple[Path, ...]


def read_answers(path: str) -> Table:
    try:
        return tomllib.loads(Path(path).read_text('utf-8'))
    except FileNotFoundError:
        raise BadConfig(f'There is no answers file {path}.') from None
    except OSError as error:
        raise BadConfig(f'{path} cannot be read: {error.strerror}.') from None
    except (ValueError, RecursionError) as error:
        raise BadConfig(f'{path} is not valid TOML: {error}.', 'Texts need quotes.') from None


def setup(answers: Mapping[str, Any] | None, ports: Ports, files: Files, console: Console, *,
          unattended: bool = False, config_file: Path = CONFIG_FILE,
          fingerprint: Callable[[str], str] = server_fingerprint) -> Done:
    """Writes the configuration and returns it. ``answers`` has the form of an answers file; what it
    holds is not asked. With ``unattended`` nothing is asked at all.

    ``fingerprint`` tells which certificate a server shows now. Raises ``SetupEnded`` when the owner
    stops, ``Refused`` or ``BadConfig`` when it cannot go on; nothing has been written then."""
    try:
        return _Setup(answers or {}, ports, files, console, unattended, config_file, fingerprint).run()
    except (EOFError, KeyboardInterrupt):
        raise SetupEnded('Setup was ended. Nothing was changed.', 'Run "hostnap setup" to begin again.') \
            from None


# --- the conversation ---------------------------------------------------------------------------

class _Setup:
    """``draft`` grows into the configuration, in the form of the file. Each answer is judged by
    loading the draft: the rules of the configuration are written down in one place only."""

    def __init__(self, answers: Mapping[str, Any], ports: Ports, files: Files, console: Console,
                 unattended: bool, config_file: Path, fingerprint: Callable[[str], str]) -> None:
        self.answers: Table = {key: copy.deepcopy(value) for key, value in answers.items() if key != 'setup'}
        self.orders = _orders(answers.get('setup', {}))
        self.files = files
        self.console = console
        self.unattended = unattended
        self.config_file = config_file
        self.fingerprint = fingerprint
        self.draft: Table = {}
        self.there: Table = {}                  # the configuration that is there
        self.before: Table = {}                 # the same as suggestions, later with what was typed
        self.decided: set[str] = set()          # what must not be taken over from it any more
        self.notes: dict[str, str] = {}         # comments for the file, by setting
        self.secrets: dict[Path, str] = {}
        self.places: dict[str, Path] = {}       # the file of each secret, by setting
        self.ports = replace(ports, secret=self._secret_in)
        self.controller = Controller()
        self.pve: PveClient | None = None
        self.address_before = ''                # the host's address when the API servers were settled
        self.power_failed = False
        self.sheets: tuple[GuestSheet, ...] = ()

    def run(self) -> Done:
        self.files.check(self.config_file)
        if not self.unattended:
            self._welcome()
        self.controller = look_at_controller(self.ports.runner)
        self._access()
        self._token()
        self._look()
        self._power()
        self._guests()
        self._times()
        self._alerts()
        return self._finish()

    def _welcome(self) -> None:
        self.console.say('This sets hostnap up. Every question has a line that says why it is asked, and '
                         'Enter takes the value in brackets.\nNothing is written before the end, and Ctrl-C '
                         'stops without a trace. Afterwards hostnap only watches: it switches nothing off '
                         'until you have run a drill and armed it.')
        there = self.files.read(self.config_file)
        if there is None:
            return
        try:        # now, because no answer to a question could correct a mistake somewhere else in it
            parse(there, str(self.config_file))
        except BadConfig as wrong:
            raise BadConfig(str(wrong), 'Setup takes over what is in this file. Correct it first, or move it '
                            'away to begin from nothing.') from None
        self.there = tomllib.loads(there)
        self.before = copy.deepcopy(self.there)
        self.address_before = str(_at(self.there, 'host.address'))
        self.console.say(f'\n{self.config_file} exists already. Its values are suggested, and before it '
                         'is replaced you see the difference.')

    @property
    def name(self) -> str:
        return str(self.draft['host']['name'])

    # --- asking ---

    def setting(self, path: str, question: str, why: str, *, default: Any = None, suggest: Any = None,
                read: Callable[[str], Any] = str, required: bool = True, empty: str = '') -> Any:
        """One setting of the configuration, from the answers or from the person. ``default`` is right
        for everybody; ``suggest`` is a guess that a person has to confirm. Without questions, a
        setting that has a default stays out of the file. ``empty``: how Enter is read if nothing is
        suggested."""
        given = _at(self.answers, path)
        if given is not None and path not in self.decided:
            self._decide(path, given)
            problem = self._problem_with(path)
            if problem is None:
                return given
            if self.unattended:
                raise BadConfig(f'In the answers, {path} {problem}', why)
            self.console.say(f'\n{path} {problem}')
            self._decide(path, None)
        if self.unattended:
            if default is None and required:
                raise BadConfig(f'The answers do not say {path}.', f'{question} {why}')
            return default
        now = next((value for value in (_at(self.draft, path), _at(self.before, path), suggest, default)
                    if value is not None), None)
        self.console.say(f'\n{question}\n  {why}')
        while True:
            offered = _shown(now) if now is not None else empty
            typed = self.console.ask(f'  [{offered}] ' if offered else '  > ').strip()
            try:
                value = read(typed) if typed else now
            except ValueError:
                self.console.say('  That has a quote that does not end.')
                continue
            if value is None and not required:
                self._decide(path, None)
                return None
            if value is None:
                self.console.say('  This one is needed.')
                continue
            self._decide(path, value)
            problem = self._problem_with(path)
            if problem is None:
                return value
            self.console.say(f'  That {problem}')

    def yes(self, question: str, why: str = '', *, default: bool) -> bool:
        """Only for a conversation: without questions the answers must have settled it."""
        self.console.say(f'\n{question}' + (f'\n  {why}' if why else ''))
        while True:
            typed = self.console.ask(f'  [{"Y/n" if default else "y/N"}] ').strip().lower()
            if typed in {'', 'y', 'yes', 'n', 'no'}:
                return typed.startswith('y') or (not typed and default)
            self.console.say('  Please answer y or n.')

    def pick(self, count: int) -> int:
        """One of the numbered choices that were just shown. Enter takes the first."""
        while True:
            typed = self.console.ask('  [1] ').strip() or '1'
            if typed in map(str, range(1, count + 1)):
                return int(typed)
            self.console.say(f'  Please answer with a number from 1 to {count}.')

    def secret(self, path: str, file_name: str, order: str, what: str, ask: Callable[[], str]) -> None:
        """A secret and the file it will be in. It never becomes part of the draft."""
        named, source = _at(self.answers, path), self.orders.get(order)
        used = _at(self.before, path) if named is None else named
        kept = self._stored(Path(str(used))) if used is not None and source is None else None
        if source is not None:
            content = self.files.read(Path(source))
            if content is None:
                raise BadConfig(f'There is no file {source}, which {order} names.')
        elif kept is not None and path not in self.decided and (
                self.unattended or self.yes(f'Keep {what} that hostnap uses now?', default=True)):
            content = kept
        elif self.unattended:
            raise BadConfig(f'The answers do not say where {what} is.',
                            f'Put it into a file with mode 0600, and name that file as {order} in the table '
                            '[setup].')
        else:
            content = ask()
        content = content.strip()
        if not content or not content.isprintable():
            raise BadConfig(f'{_capital(what)} must be one line of text.')
        place = Path(str(named)) if named is not None else self._place(file_name, content)
        if self._to_write([_secret_file(place, content)]):
            self.files.check(place)
        self.secrets[place] = content
        self.places[path] = place
        self._decide(path, str(place))

    def _stored(self, path: Path) -> str | None:
        return self.secrets.get(path) or self.files.read(path)

    def _place(self, name: str, content: str) -> Path:
        """A file that is not there yet, or holds this already. The old configuration goes on with its
        old secrets until the new one takes its place, which happens in one moment."""
        for number in count(1):
            place = self.config_file.with_name(name if number == 1 else f'{name}-{number}')
            there = self.files.read(place)
            if there is None or there.strip() == content:
                return place
        raise AssertionError('count() does not end')

    def _typed_secret(self, question: str, why: str) -> Callable[[], str]:
        def ask() -> str:
            self.console.say(f'\n{question}\n  {why} It is not shown while you type.')
            while True:
                typed = self.console.ask_secret('  > ').strip()
                if typed and typed.isprintable():
                    return typed
                self.console.say('  It must be one line of ordinary characters.' if typed
                                 else '  This one is needed.')
        return ask

    def _retry(self, error: HostnapError) -> None:
        """Without questions a failure is the end. A person may correct what is wrong."""
        if self.unattended:
            raise error
        self.console.say(f'\n{error}' + (f'\n{error.hint}' if error.hint else ''))

    # --- the draft ---

    def _decide(self, path: str, value: Any) -> None:
        self.decided.add(path)
        _put(self.draft, path, value)

    def _whole(self) -> Table:
        """The draft, with everything that setup does not ask for: from the answers, and in a
        conversation from the configuration that is there."""
        whole = _merged(_merged(self.draft, self.answers, self.decided), self.before, self.decided)
        return copy.deepcopy(whole)

    def _host_so_far(self) -> Config:
        """The host with its API and its power, to try them. What else is not settled yet is left out;
        a power table that nobody has filled in yet is replaced by one that is never used."""
        host = self._whole().get('host', {})
        ready = {key: host[key] for key in ('name', 'address', 'api_port', 'proxmox') if key in host}
        ready['power'] = host.get('power') if 'host.power.driver' in self.decided else {
            'driver': 'wol', 'mac': '00:00:5E:00:53:01', 'presumed_off': True}
        return parse('\n'.join(_plain({'host': ready})), 'What has been answered so far')

    def _problem_with(self, path: str) -> str | None:
        """What is wrong with this one setting. That others are still missing does not matter here."""
        try:
            parse('\n'.join(_plain(self._whole())))
        except ConfigProblems as wrong:
            for problem in wrong.problems:
                if problem.path == path or problem.path.startswith((f'{path}.', f'{path}[')):
                    return f'{problem.message}. {problem.hint}'.strip()
        return None

    def _secret_in(self, path: Path) -> str:
        """What the parts under test read instead of the files, which are not written yet."""
        content = self._stored(path)
        if content is None:
            raise BadConfig(f'There is no file {path}.')
        return content.strip()

    # --- the host and the way to its API ---

    def _access(self) -> None:
        while True:
            self._machine()
            try:
                self._trust('host.proxmox', self._endpoints())
                return
            except Unavailable as error:
                self._retry(error)

    def _machine(self) -> None:
        self.setting('host.name', 'What is the Proxmox machine called that is to sleep?',
                     'Its node name, as the list on the left in Proxmox shows it.')
        self.setting('host.address', f'What is the network address of {self.name}?',
                     'hostnap looks there to see whether it is on. Best is a number such as 192.0.2.20: '
                     'names may stop working while it sleeps.')

    def _endpoints(self) -> list[str]:
        path = 'host.proxmox.endpoints'
        if _at(self.answers, path) is not None or self.unattended:
            self.setting(path, 'Where does the Proxmox API answer?', 'For example https://192.0.2.20:8006.')
            return [str(url) for url in _at(self.draft, path)]
        address, before = str(self.draft['host']['address']), self.address_before
        earlier = [str(url) for url in _at(self.draft, path) or _at(self.before, path) or ()]
        others = [url for url in earlier if _host_of(url) not in {address, before}]
        own = next((url for url in earlier if _host_of(url) == address), _as_url(address, 8006))
        suggested = earlier if earlier and address == before else [*others, own]
        self.address_before = address
        self.console.say('\nIs there another machine in the same Proxmox cluster that stays on? Its address, '
                         f'or "none".\n  It can tell how the cluster is while {self.name} sleeps. Several '
                         'addresses are possible.')
        while True:
            typed = self.console.ask(f'  [{" ".join(others) or "none"}] ').strip()
            named = [] if typed == 'none' else [_as_url(one, 8006) for one in re.split(r'[,\s]+', typed)]
            self._decide(path, list(dict.fromkeys([*named, own])) if typed else suggested)
            problem = self._problem_with(path)
            if problem is None:
                return [str(url) for url in _at(self.draft, path)]
            self.console.say(f'  That {problem}')

    def _trust(self, table: str, urls: Sequence[str]) -> None:
        """How to recognise the servers. The password goes only to a server that passes."""
        given = [way for way in TRUST if _at(self.answers, f'{table}.{way}') is not None]
        for way in given:
            self._decide(f'{table}.{way}', _at(self.answers, f'{table}.{way}'))
            problem = self._problem_with(f'{table}.{way}')
            if problem:
                raise BadConfig(f'In the answers, {table}.{way} {problem}')
        if given:
            self.decided |= {f'{table}.{way}' for way in TRUST}
            return
        if self._keeps_authority(table):
            return
        seen = {url: self.fingerprint(url) for url in urls}
        if self.unattended:
            shown = '\n'.join(f'{url} shows {mark}' for url, mark in seen.items())
            raise BadConfig(f'The answers do not say how to recognise the servers in {table}.',
                            f'{shown}\nCompare with the machines themselves, then set {table}.fingerprints.')
        confirmed = {_plain_mark(mark) for mark in _at(self.before, f'{table}.fingerprints') or ()}
        for url, mark in seen.items():
            if _plain_mark(mark) in confirmed:
                self.console.say(f'\n{url} shows the certificate that you confirmed before.')
            elif not self._is_right(url, mark, proxmox=table == 'host.proxmox'):
                raise SetupEnded(f'The certificate of {url} was not confirmed, so nothing was sent to it and '
                                 'nothing was changed.', 'Check the address. No other machine may have it.')
        self.decided |= {f'{table}.{way}' for way in TRUST}
        self._decide(f'{table}.fingerprints', self._all_marks(table, urls, list(seen.values())))

    def _keeps_authority(self, table: str) -> bool:
        """An authority goes on fitting when a certificate is renewed. A fingerprint does not."""
        way = next((way for way in ('ca_file', 'system_trust') if _at(self.before, f'{table}.{way}')), None)
        if way is None or self.unattended:
            return False
        value = _at(self.before, f'{table}.{way}')
        server = 'Proxmox' if table == 'host.proxmox' else 'the management controller'
        known = f'the certificate authority in {value}' if way == 'ca_file' else \
            'the certificate authorities that this machine trusts'
        if not self.yes(f'So far hostnap recognises {server} by {known}. Keep it like this?',
                        'Otherwise you confirm the fingerprint of each certificate.', default=True):
            return False
        self.decided |= {f'{table}.{way}' for way in TRUST}
        self._decide(f'{table}.{way}', value)
        return True

    def _all_marks(self, table: str, urls: Sequence[str], seen: Sequence[str]) -> list[str]:
        """The certificates confirmed now, and those that the file has beside them, for example for a
        renewal. They are only kept as long as the same servers are meant."""
        there = _at(self.there, table) or {}
        same = {_host_of(str(url)) for url in there.get('endpoints') or [there.get('url', '')]} \
            & {_host_of(url) for url in urls}
        marks = {_plain_mark(mark): mark for mark in (there.get('fingerprints') or () if same else ())}
        spare = len(marks.keys() - {_plain_mark(mark) for mark in seen})
        if spare:
            self.console.say(f'\nAlso kept from before: {spare} in {table}.fingerprints that no server shows '
                             'now. Remove there what you no longer need.')
        for mark in seen:
            marks.setdefault(_plain_mark(mark), mark)
        return list(marks.values())

    def _is_right(self, url: str, mark: str, *, proxmox: bool) -> bool:
        where = ('On that machine, "pvenode cert info" shows it as well. If it has several certificates, '
                 'pveproxy-ssl.pem counts before pve-ssl.pem.') if proxmox else \
            'Its own web page shows it in the details of the certificate.'
        return self.yes(f'{url} shows a certificate with this SHA-256 fingerprint:\n  {mark}\nIs it the '
                        'right one?', 'This makes sure that hostnap logs in to the right machine only. '
                        f'{where}', default=False)

    def _dumps(self) -> Dumps:
        """What Proxmox is to back up for hostnap, and where to: only for that the token needs rights. This
        is asked before anybody has judged the jobs, so whatever does not look like one is passed over. The
        mistake is told when the whole configuration is read."""
        windows = _tables(_at(self._whole(), 'backup.window'))
        jobs = [job for window in windows for job in _tables(window.get('job'))
                if job.get('kind') == 'vzdump' and job.get('enabled') is not False]
        guests = {vmid for job in jobs if isinstance(job.get('guests'), list) for vmid in job['guests']
                  if isinstance(vmid, int)}
        return Dumps(tuple(sorted(guests)),
                     tuple(dict.fromkeys(str(job['storage']) for job in jobs if 'storage' in job)))

    def _token(self) -> None:
        self.secret('host.proxmox.token_file', 'proxmox-token', 'token_from', 'the API token',
                    self._new_token)

    def _new_token(self) -> str:
        commands = '\n'.join(f'  {line}' for line in proxmox_commands(self._node(), self._dumps()))
        self.console.say(f'\nhostnap needs a user of its own in Proxmox, with only the rights it uses. It '
                         f'never needs the password of root.\nPaste this into a root shell of a Proxmox '
                         f'machine (Shell, in its web page):\n\n{commands}\n\nThe command "token add" prints '
                         'a value, once.\nIf Proxmox says that the token exists already and you do not have '
                         f'its value any more, run\n\n  pveum user token remove {USER} {TOKEN}\n\nand then '
                         'paste all of the above again. That a role or the user exists already does not '
                         'matter.')
        ask = self._typed_secret('What is the value of the token?', 'hostnap logs in with it.')
        while True:
            typed = ask()
            if re.fullmatch(r'[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', typed):
                return f'{USER}!{TOKEN}={typed}'
            if re.fullmatch(r'\S+@\S+!\S+=\S+', typed):
                return typed
            self.console.say('  That is not the value of a token. It looks like '
                             '12345678-1234-1234-1234-123456789abc.')

    def _node(self) -> str:
        return str(_at(self._whole(), 'host.proxmox.node') or self.name)

    def _look(self) -> None:
        """Until everything can be read. The next questions are about what is found there."""
        while True:
            try:
                pve = proxmox_client(self._host_so_far().host.proxmox, self.ports)
                view = self._see(pve)
                break
            except ConfigProblems:
                raise       # in a setting that no question is about, so asking again cannot help
            except HostnapError as error:
                self._retry(error)
                self._correct_access()
        self.sheets = read_sheets(pve, view.guests or ())
        self.pve = pve
        address = looked_up(self.ports.runner, str(self.draft['host']['address']))
        place = identity(self.controller, self.ports.clock, self.name, address,
                         booted_at=view.booted_at, sheets=self.sheets)
        if place.level is Level.FAIL:
            raise Refused(place.text, place.remedy)
        if place.level is Level.WARN:
            self.console.say(f'\n{place.text} {place.remedy}')

    def _see(self, pve: PveClient) -> PveView:
        release = pve.version().release
        pve.cluster()       # knows whether there is a node of this name
        dumps = self._dumps()
        missing = pve.missing_privileges(backed_up=dumps.guests, storages=dumps.storages)
        if missing:
            lacks = '\n'.join(f'- {right}' for right in missing)
            remedies = '\n'.join(dict.fromkeys(
                rights_remedy(right, pve.token_id, self._node(), dumps) for right in missing))
            raise Refused(f'The API token lacks rights:\n{lacks}', remedies)
        view = pve.view()
        if not view.api or view.guests is None:
            raise Unavailable(f'{self.name} itself does not answer.',
                              'Switch it on if it is off: setup has to see its guests.')
        unseen = unseen_storages(pve)
        self.console.say(f'\nConnected to Proxmox VE {release}. The token has every right it needs'
                         f'{" to do its work" if unseen else ""}.')
        for right in unseen:
            self.console.say(f'\nThe token lacks {right}. Without this hostnap cannot tell for every '
                             'storage whether it goes dark. '
                             f'{rights_remedy(right, pve.token_id, self._node(), dumps)}')
        return view

    def _correct_access(self) -> None:
        self.console.say('\nWhat do you want to do?\n  1  try again\n  2  enter the token again\n'
                         '  3  enter the machine and its address again')
        choice = self.pick(3)
        if choice == 2:
            self._token()
        elif choice == 3:
            self._access()

    # --- power ---

    def _power(self) -> None:
        while True:
            options = '\n'.join(f'  {name:<9}{text}' for name, text in DRIVERS.items())
            question = f'How can {self.name} be switched on from here?\n{options}'
            driver = self.setting('host.power.driver', question,
                                  'Something has to wake it. A management controller is the surest way, '
                                  'because it also shows whether the machine is off.', suggest='wol')
            {'ipmi': self._ipmi, 'redfish': self._redfish, 'wol': self._wake_on_lan,
             'command': self._command}[driver]()
            self._meter()
            self._accept_silence()
            if self._power_works():
                return
            self._forget_power()

    def _ipmi(self) -> None:
        self.setting('host.power.address', 'What is the address of the management controller?',
                     f'It has an address of its own, not the one of {self.name}.')
        self._power_login()

    def _redfish(self) -> None:
        self.setting('host.power.url', 'What is the address of the management controller?',
                     f'It has an address of its own, not the one of {self.name}.',
                     read=lambda typed: _as_url(typed, 443))
        try:
            self._trust('host.power', [str(_at(self.draft, 'host.power.url'))])
        except Unavailable as error:
            self._retry(error)
            self._redfish()
            return
        if _at(self.answers, 'host.power.system') is None and self.power_failed:
            self.setting('host.power.system', f'Which of its machines is {self.name}? Enter if it has only '
                         'one.', 'Some of these controllers look after several machines.', required=False)
        self._power_login()

    def _power_login(self) -> None:
        self.setting('host.power.user', 'Which user may hostnap log in as there?',
                     'A user of its own with the role "operator" is enough: hostnap only reads the state and '
                     'switches on.', suggest='hostnap')
        self.secret('host.power.password_file', 'power-password', 'power_password_from',
                    'the password for the management controller',
                    self._typed_secret('What is the password of that user?', 'hostnap logs in with it.'))

    def _wake_on_lan(self) -> None:
        address = str(self.draft['host']['address'])
        self.setting('host.power.mac', f'What is the hardware address of the network card of {self.name}?',
                     'The magic packet is addressed to it. "ip link" there shows it; take the physical card, '
                     'not a bridge.', suggest=self._card_of(address))
        path, network = 'host.power.broadcast', self.controller.network_of(address)
        found = str(network.network.broadcast_address) if network and network.version == 4 else None
        broadcast = self.setting(
            path, f'What is the broadcast address of the network of {self.name}?',
            'A machine that is off has no address, so the packet goes to everybody in its network.',
            default=found or '255.255.255.255')
        if self.unattended:
            self._decide(path, broadcast)
        else:
            self.console.say(f'\n{self.name} must be ready for this: Wake-on-LAN is on in its firmware, and '
                             f'"ethtool" on {self.name} shows "Wake-on: g" for the card. The drill will show '
                             'whether it works.')

    def _card_of(self, address: str) -> str | None:
        """What the owner has told Proxmox, else the card that answers for the address."""
        assert self.pve is not None
        with suppress(HostnapError):
            config = self.pve.read('read the settings of the node', f'/nodes/{self._node()}/config')
            found = re.search(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', str(config.get('wakeonlan', '')))
            if found:
                return found[0]
        return self.controller.neighbours.get(address)

    def _command(self) -> None:
        self.setting('host.power.turn_on', f'Which command switches {self.name} on?',
                     'Its full path and arguments. It must be harmless to repeat, and there is no shell.',
                     read=shlex.split)
        self.setting('host.power.read', 'Which command prints "on" or "off"? Enter if there is none.',
                     f'With it hostnap can be sure that {self.name} is off.', read=shlex.split,
                     required=False)

    def _meter(self) -> None:
        """A second witness, and the only one for a machine that is woken by Wake-on-LAN."""
        table = 'host.power.meter'
        if _at(self.answers, table) is None and self.unattended:
            return
        url = self.setting(f'{table}.url', f'Does a Shelly plug measure the power of {self.name}? Its '
                           'address, or "none".', 'Watts show for certain whether a machine '
                           'is off. hostnap only reads the plug and cannot switch it.',
                           read=lambda typed: None if typed == 'none' else _as_url(typed, 80, 'http'),
                           required=_at(self.answers, table) is not None, empty='none')
        if url is None:
            self.decided.add(table)
            self.draft['host']['power'].pop('meter', None)
            return
        mac, has_login = self._plug_at(str(url))
        self.setting(f'{table}.mac', 'What is the hardware address of the plug?',
                     'hostnap checks it at each reading, so that it never measures another appliance.',
                     suggest=mac)
        if has_login or self.orders.get('meter_password_from') or _at(self.answers, f'{table}.password_file'):
            self.secret(f'{table}.password_file', 'plug-password', 'meter_password_from',
                        'the password of the plug',
                        self._typed_secret('What is the password of the plug?', 'The plug asks for it.'))

    def _plug_at(self, url: str) -> tuple[str | None, bool]:
        """What the plug says about itself, which it tells everybody."""
        plug: Transport = self.ports.connect(Server(METER, url, plain_http=True))
        try:
            about = plug.request('GET', f'/rpc/{DEVICE_INFO}', timeout_s=5.0).body
        except Unavailable:
            return None, False      # the check at the end of this part says so
        if not isinstance(about, dict):
            return None, False
        try:
            return parse_device_mac(about).hex(':'), about.get('auth_en') is True
        except DriverError:
            return None, False

    def _accept_silence(self) -> None:
        """Only where nothing can read the power; elsewhere the configuration refuses it."""
        path, power = 'host.power.presumed_off', self._whole()['host']['power']
        readable = power['driver'] in {'ipmi', 'redfish'} or power.get('read') or power.get('meter')
        if _at(self.answers, path) is not None:
            self._decide(path, _at(self.answers, path))
        elif readable:
            self.decided.add(path)
        elif not self.unattended:
            if not self.yes(f'Nothing can show whether {self.name} is off. May hostnap take three minutes of '
                            'silence after its own shutdown for it?',
                            'It has to know when a sleep has begun. Without this, hostnap is of no use here.',
                            default=True):
                raise SetupEnded(f'hostnap needs a way to tell whether {self.name} is off. Nothing was '
                                 'changed.',
                                 'A Shelly plug that measures watts would do.')
            self._decide(path, True)

    def _power_works(self) -> bool:
        checkup = power_checkup(self._host_so_far(), self.ports)
        # That no drill has proven anything yet is no news here.
        findings = [finding for finding in checkup.findings if finding.key != 'power-proof']
        self.console.say('')
        for finding in findings:
            self.console.say(f'  {finding.level}  {finding.text}')
        failed = [finding for finding in findings if finding.level is Level.FAIL]
        if not failed:
            return True
        self._retry(HostnapError(failed[0].text, failed[0].remedy))
        return not self.yes('Do you want to correct this now?',
                            f'hostnap could not wake {self.name} like this. "hostnap power check" repeats '
                            'this test later.', default=True)

    def _forget_power(self) -> None:
        """Ask again, with what was typed as suggestions. What nobody asks about stays as it was."""
        self.power_failed = True
        self.before.setdefault('host', {})['power'] = self._whole()['host']['power']
        self.draft['host'].pop('power')
        self.answers.get('host', {}).pop('power', None)
        self.orders.pop('power_password_from', None)
        self.orders.pop('meter_password_from', None)
        self.decided = {path for path in self.decided if not path.startswith('host.power')}

    # --- guests ---

    def _guests(self) -> None:
        listed: list[Table] = copy.deepcopy(_at(self.answers, 'host.guest') or [])
        self._decide('host.guest', listed or None)
        problem = self._problem_with('host.guest')
        if problem:
            raise BadConfig(f'In the answers, a [[host.guest]] {problem}')
        known = {row.get('vmid') for row in listed}
        earlier = {row.get('vmid'): row for row in _at(self.before, 'host.guest') or ()}
        orders = _stop_orders(self.sheets)
        reasons: dict[int, str] = {}
        for sheet in self.sheets:
            vmid = sheet.state.vmid
            if vmid in known:
                continue
            if vmid in earlier:
                listed.append(copy.deepcopy(earlier[vmid]))
                reasons[vmid] = 'as before'
            elif self.unattended and not sheet.known:
                raise Unavailable(f'The settings of {sheet.state.name} ({vmid}) could not be read, so no '
                                  'role can be proposed for it.', 'Try again, or give it a role in a '
                                  '[[host.guest]] table of the answers.')
            else:
                role, reasons[vmid] = proposed_role(sheet)
                order = {'stop_order': orders[vmid]} if vmid in orders else {}
                listed.append({'vmid': vmid, 'name': sheet.state.name, 'role': str(role), **order})
        here = {sheet.state.vmid for sheet in self.sheets}
        for absent in sorted(known - here, key=str):
            self.console.say(f'\nGuest {absent} from the answers is not on {self.name}.')
        self._show_guests(listed, reasons)
        if not self.unattended:
            self._change_guests(listed, reasons)
        self._decide('host.guest', listed or None)
        for number, row in enumerate(listed, 1):
            if reasons.get(row['vmid']):
                self.notes[f'host.guest[{number}].role'] = reasons[row['vmid']]

    def _show_guests(self, listed: Sequence[Table], reasons: Mapping[int, str]) -> None:
        if not listed:
            self.console.say(f'\n{self.name} has no guests yet. Add them to the configuration later: one '
                             'that is not in it keeps the host awake while it runs.')
            return
        self.console.say(f'\nThe guests of {self.name}, and what each means for its sleep:')
        for row in listed:
            why = f': {reasons[row["vmid"]]}' if row['vmid'] in reasons else ''
            role = row.get('role', Role.SERVICE)
            self.console.say(f'  {row["vmid"]:<7}{row.get("name", ""):<20}{role}{why}')
        self.console.say('\n'.join(f'  {role} = {text}' for role, text in ROLES.items()))

    def _change_guests(self, listed: Sequence[Table], reasons: dict[int, str]) -> None:
        rows = {str(row['vmid']): row for row in listed}
        while rows:
            typed = self.console.ask('  Number of a guest to change, or Enter if this is right: ').strip()
            if not typed:
                return
            if typed not in rows:
                self.console.say('  There is no guest with this number in the list.')
                continue
            role = self.console.ask(f'  Its role ({", ".join(ROLES)}): ').strip()
            if role not in list(ROLES):
                self.console.say('  That is not one of the roles.')
                continue
            rows[typed]['role'] = role
            reasons[int(typed)] = 'your choice'

    # --- times and alerts ---

    def _times(self) -> None:
        self.setting('host.sleep.idle', f'How long must {self.name} be unused before it may sleep?',
                     'Shorter saves more, longer means fewer interruptions. Write 45m or 2h.', default='30m')
        path = 'host.wake.schedule'
        if not self.unattended and _at(self.answers, path) is None and not _at(self.before, path):
            self._schedules(path)
        whole = self._whole()
        if _at(whole, path) or _at(whole, 'backup.window'):
            self._time_zone()

    def _schedules(self, path: str) -> None:
        question = f'Should {self.name} also wake by itself at fixed times?'
        for number in count(1):
            if not self.yes(question, 'It always wakes when somebody asks for it. This is for being ready '
                            'beforehand.', default=False):
                return
            self._time_zone()
            one = f'{path}[{number}]'
            self.setting(f'{one}.name', 'What is this wake time called?',
                         'The status and the history show it.',
                         suggest='daily' if number == 1 else f'wake-{number}')
            self.setting(f'{one}.at', 'At what time?', 'Hours and minutes, such as 07:00.', suggest='07:00')
            self.setting(f'{one}.until', 'Until when must it stay on, used or not? Enter for no fixed end.',
                         'Without an end it sleeps again once nobody uses it.', required=False)
            self.setting(f'{one}.days', 'On which days?', 'Such as: mon, tue, wed. Enter means every day.',
                         read=lambda typed: re.split(r'[,\s]+', typed), required=False)
            question = 'Is there another wake time?'

    def _time_zone(self) -> None:
        path = 'controller.time_zone'
        if _at(self.draft, path) is None:
            zone = self._zone_here()
            self.setting(path, 'In which time zone are the times of day?',
                         'Such as Europe/Oslo or UTC. Then they stay right when the clocks change.',
                         suggest=zone, required=zone is None)
            if self.unattended and _at(self.draft, path) is None:
                self._decide(path, zone)

    def _zone_here(self) -> str | None:
        try:
            told = self.ports.runner.run(['timedatectl', 'show', '--property=Timezone', '--value'],
                                         timeout_s=5.0)
        except Unavailable:
            return None
        return told.out.strip() or None if told.code == 0 else None

    def _alerts(self) -> None:
        setting = 'notify.webhook_url_file'
        if self.orders.get('webhook_from') or _at(self.answers, setting):
            self._webhook()
        elif _at(self._whole(), setting):
            self._keep_webhook(Path(str(_at(self.before, setting))))
        elif not (self.unattended or _at(self.answers, 'notify') or _at(self.before, 'notify')):
            self.console.say(f'\nHow should hostnap tell you when something needs you?\n  1  not at all; '
                             '"hostnap status" shows it\n  2  a webhook, an address that takes messages\n  3 '
                             f' a program of your own\n  For example when {self.name} did not wake.')
            choice = self.pick(3)
            if choice == 2:
                self._webhook()
            elif choice == 3:
                self.setting('notify.command', 'Which command?', 'Its full path and arguments. It gets the '
                             'message as JSON on its input.', read=shlex.split)

    def _webhook(self) -> None:
        """Until it is an address that hostnapd will start with."""
        setting = 'notify.webhook_url_file'
        while True:
            self.secret(setting, 'webhook-url', 'webhook_from', 'the address of the webhook',
                        self._typed_secret('What is the address of the webhook?', 'It is kept like a '
                                           'password, because whoever knows it can send you messages.'))
            wrong = self._webhook_problem(self.secrets[self.places[setting]])
            if wrong is None:
                return
            self._retry(wrong)
            self.orders.pop('webhook_from', None)

    def _keep_webhook(self, place: Path) -> None:
        """The one in the configuration that is there. It is only talked about if it is of no use."""
        setting, content = 'notify.webhook_url_file', self._stored(place)
        wrong = BadConfig(f'There is no file {place}, which {setting} names.') if content is None else \
            self._webhook_problem(content.strip())
        if wrong is None and content is not None:
            self.secrets[place] = content.strip()
            self.places[setting] = place
        elif wrong is not None:
            self._retry(wrong)
            self._decide(setting, None)
            self._webhook()

    def _webhook_problem(self, address: str) -> BadConfig | None:
        """The rule is asked where it is. Nothing is sent."""
        try:
            notifier_for(NotifyConfig(webhook_url_file=self.config_file),
                         replace(self.ports, notifier=None, secret=lambda _: address))
        except BadConfig as wrong:
            return BadConfig('The address of the webhook is not one that hostnap can use.', wrong.hint)
        return None

    # --- writing ---

    def _finish(self) -> Done:
        whole = self._whole()
        text = render(whole, self.notes)
        config = parse(text, str(self.config_file))
        there = self.files.read(self.config_file)
        used = [place for setting, place in self.places.items() if _at(whole, setting) == str(place)]
        new = self._to_write([*(_secret_file(place, self.secrets[place]) for place in used),
                              NewFile(self.config_file, text)])
        if not new:
            self.console.say('\nEverything is in place already. Nothing was changed.')
            return Done(self.config_file, config, ())
        self._agree(there, text, new)
        self.files.write_all(new)
        self._say_what_next(used, config)
        return Done(self.config_file, config, tuple(file.path for file in new))

    def _to_write(self, files: Sequence[NewFile]) -> list[NewFile]:
        """Those that are not in place yet. The right content in a file that everybody can read, or that
        hostnapd cannot read, is not in place."""
        return [file for file in files if not self._holds(file)
                or self.files.problem(file.path, secret=file.secret)]

    def _holds(self, file: NewFile) -> bool:
        there = self.files.read(file.path)
        return there is not None and there.removesuffix('\n') == file.content.removesuffix('\n')

    def _agree(self, there: str | None, text: str, new: Sequence[NewFile]) -> None:
        """What is there already is only replaced after the owner has seen what changes."""
        mended = {file.path: self.files.problem(file.path, secret=file.secret) for file in new
                  if self._holds(file)}
        replaced = [file.path for file in new
                    if file.path not in mended and self.files.read(file.path) is not None]
        if there is not None and there != text:
            change = difflib.unified_diff(there.splitlines(), text.splitlines(), 'the file now',
                                          'the new one', lineterm='')
            self.console.say(f'\nThis would change in {self.config_file}:\n' + '\n'.join(change))
        self.console.say('\nThese files will be written:\n' + '\n'.join(
            f'  {file.path}' + (' (secret: only hostnap can read it)' if file.secret else '')
            + (' (replaces the one that is there)' if file.path in replaced else '')
            + (f' (keeps its content; now it {mended[file.path]})' if file.path in mended else '')
            for file in new))
        if any(file.secret and file.path in mended for file in new):
            self.console.say('\nIf somebody else could read a secret file until now, change that secret too.')
        if self.unattended:
            if replaced and self.orders.get('overwrite') is not True:
                raise Refused(f'{replaced[-1]} exists already and is different. Nothing was changed.',
                              'Look at the difference. To replace it, set overwrite = true in the table '
                              '[setup] of the answers.')
        elif not self.yes('Replace what is there?' if replaced else 'Write them?', default=not replaced):
            raise SetupEnded('Nothing was changed.')

    def _say_what_next(self, used: Sequence[Path], config: Config) -> None:
        old = [str(place) for setting in SECRETS if (place := _at(self.there, setting))
               and Path(str(place)) not in used]
        if old:
            self.console.say(f'\nNo longer used: {", ".join(old)}. You can delete this once hostnap works.')
        steps = {f'sudo -u {SERVICE_USER} hostnap check': 'looks at everything, and lists what goes dark',
                 'sudo systemctl restart hostnapd': 'begins to watch; nothing is switched off',
                 'hostnap why': f'says what keeps {config.host.name} awake'}
        self.console.say('\nDone. What comes next:\n' + '\n'.join(
            f'  {command:<33}{meaning}' for command, meaning in steps.items()))


def _secret_file(place: Path, content: str) -> NewFile:
    return NewFile(place, f'{content}\n', secret=True)


def _orders(given: Any) -> Table:
    if not isinstance(given, Mapping):
        raise BadConfig('In the answers, setup is not a table.', 'Write its settings below a line [setup].')
    for key, value in given.items():
        if key not in SETUP_KEYS:
            raise BadConfig(f'In the answers, setup.{key} is not known.',
                            f'Use {", ".join(sorted(SETUP_KEYS))}.')
        if not isinstance(value, bool if key == 'overwrite' else str):
            raise BadConfig(f'In the answers, setup.{key} is not usable.',
                            'overwrite is true or false; the others are paths in quotes.')
    return dict(given)


def proposed_role(sheet: GuestSheet) -> tuple[Role, str]:
    """What a guest probably means for the sleep of its host, with the reason. Somebody who had a
    guest start by itself wants it always; one that is started by hand is started to be used."""
    if not sheet.known:
        return Role.ON_DEMAND, 'its settings could not be read, so to be careful it counts as used'
    if sheet.onboot:
        return Role.SERVICE, 'it starts with the host, so it can sleep and wake with it'
    if sheet.state.running:
        return Role.ON_DEMAND, 'it was started by hand, so somebody uses it while it runs'
    return Role.ON_DEMAND, 'it is off and does not start with the host, so it runs only when it is needed'


def _stop_orders(sheets: Sequence[GuestSheet]) -> dict[int, int]:
    """The reverse of the order in which Proxmox starts them, as Proxmox itself would stop them.
    Guests without a number start last. Nothing if the owner has given no order at all."""
    numbers = {sheet.state.vmid: sheet.start_order for sheet in sheets if sheet.start_order is not None}
    if not numbers:
        return {}
    ranks = {order: rank for rank, order in enumerate(sorted(set(numbers.values()), reverse=True), 2)}
    return {sheet.state.vmid: 10 * ranks[numbers[sheet.state.vmid]] if sheet.state.vmid in numbers else 10
            for sheet in sheets}


# --- small tools --------------------------------------------------------------------------------

def _steps(path: str) -> Iterator[tuple[str, int]]:
    """'host.guest[2].role' to ('host', 0), ('guest', 2), ('role', 0)."""
    for name, number in re.findall(r'([^.\[\]]+)(?:\[(\d+)\])?', path):
        yield name, int(number or 0)


def _at(table: Any, path: str) -> Any:
    for name, number in _steps(path):
        table = table.get(name) if isinstance(table, dict) else None
        if number:
            table = table[number - 1] if isinstance(table, list) and len(table) >= number else None
    return table


def _tables(value: Any) -> list[Table]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _put(table: Table, path: str, value: Any) -> None:
    """None removes the setting."""
    *way, (last, _) = _steps(path)
    for name, number in way:
        inner = table.setdefault(name, [] if number else {})
        if number:
            inner += [{} for _ in range(number - len(inner))]
            inner = inner[number - 1]
        table = cast(Table, inner)
    if value is None:
        table.pop(last, None)
    else:
        table[last] = value


def _merged(first: Table, second: Table, without: set[str], path: str = '') -> Table:
    """``first``, and from ``second`` what it lacks, except what has been decided."""
    whole = dict(first)
    for key, value in second.items():
        place = f'{path}.{key}' if path else key
        if isinstance(value, dict) and isinstance(first.get(key, {}), dict):
            if place not in without and _same_kind(place, first.get(key, {}), value):
                inner = _merged(first.get(key, {}), value, without, place)
                if inner or key in first:
                    whole[key] = inner
        elif key not in first and place not in without:
            whole[key] = copy.deepcopy(value)
    return whole


def _same_kind(place: str, first: Table, second: Table) -> bool:
    """Settings of another power driver would be refused in the new one."""
    return place != 'host.power' or 'driver' not in first or first['driver'] == second.get('driver')


def _as_url(typed: str, port: int, scheme: str = 'https') -> str:
    """'192.0.2.20' to 'https://192.0.2.20:8006'. What has a scheme is taken as it is."""
    if '://' in typed:
        return typed
    if typed.count(':') > 1 and not typed.startswith('['):
        typed = f'[{typed}]'
    return f'{scheme}://{typed}' if re.search(r':\d+$', typed) else f'{scheme}://{typed}:{port}'


def _host_of(url: str) -> str:
    return re.sub(r'^\w+://|:\d+/?$|/$', '', url).strip('[]')


def _plain_mark(fingerprint: str) -> str:
    return str(fingerprint).replace(':', '').lower()


def _shown(value: Any) -> str:
    return ' '.join(map(str, value)) if isinstance(value, list) else \
        ('yes' if value else 'no') if isinstance(value, bool) else str(value)


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


# --- the file -----------------------------------------------------------------------------------

_ORDER = ('controller', 'host', 'backup', 'front', 'api', 'notify',
          'proxmox', 'power', 'sleep', 'wake', 'ssh', 'guest', 'gpu', 'check', 'target', 'window', 'job')
_EXPLAINED = ('controller', 'host', 'host.proxmox', 'host.power', 'host.sleep', 'host.wake', 'api', 'notify')
_ELSEWHERE = {
    'host.gpu': 'graphics cards that can be claimed for a time',
    'host.check': 'your own programs that say whether the host is busy',
    'host.wake.schedule': 'times at which the host wakes by itself',
    'backup.window': 'backups that hostnap wakes the host for',
    'front': 'addresses of this machine that wake the host when somebody uses them'}


def _value(value: Any) -> str:
    """A value as TOML writes it."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, list | tuple):
        return f'[{", ".join(map(_value, value))}]'
    if isinstance(value, time):
        value = value.strftime('%H:%M')
    return json.dumps(str(value), ensure_ascii=False).replace('\x7f', '\\u007f')


def _is_rows(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(row, dict) for row in value)


def _parts(table: Table) -> tuple[Table, Table]:
    """Settings, and tables below, which TOML wants after them."""
    below = {key: value for key, value in table.items() if isinstance(value, dict) or _is_rows(value)}
    places = {name: number for number, name in enumerate(_ORDER)}
    return ({key: value for key, value in table.items() if key not in below},
            dict(sorted(below.items(), key=lambda item: places.get(item[0], len(places)))))


def _plain(table: Table, path: str = '') -> Iterator[str]:
    """The same content as ``render`` without a word of explanation."""
    settings, below = _parts(table)
    yield from (f'{_key(key)} = {_value(value)}' for key, value in settings.items())
    for key, value in below.items():
        place = f'{path}.{_key(key)}' if path else _key(key)
        for row in value if isinstance(value, list) else [value]:
            yield f'[[{place}]]' if isinstance(value, list) else f'[{place}]'
            yield from _plain(row, place)


def _key(name: str) -> str:
    return name if re.fullmatch(r'[A-Za-z0-9_-]+', name) else _value(name)


def render(whole: Table, notes: Mapping[str, str]) -> str:
    """The configuration file: what was chosen, each with its meaning, and the settings that were not
    touched as comments with their defaults. ``notes`` replace the explanation of a setting."""
    config = parse('\n'.join(_plain(whole)), 'The configuration')
    return _Page(config, notes).write(copy.deepcopy(whole))


class _Page:
    def __init__(self, config: Config, notes: Mapping[str, str]) -> None:
        self.config = config
        self.notes = notes
        self.shown = {one.path: one for one in describe(config)}
        self.lines = [f'# The configuration of hostnap, written by "hostnap setup" {__version__}.',
                      '# You can change everything here. "hostnap config check" looks for mistakes, and',
                      '# "hostnap config show" prints every setting with its meaning.']

    def write(self, whole: Table) -> str:
        for name in _EXPLAINED:     # these are there even if nothing in them was chosen
            table = whole
            for key in name.split('.'):
                table = table.setdefault(key, {})
        self._table(whole, '')
        unused = [f'#   [[{name}]]  {text}' for name, text in _ELSEWHERE.items() if not _at(whole, name)]
        if unused:
            self.lines += ['', '# Not used yet. The examples that come with hostnap show how:', *unused]
        return '\n'.join(self.lines) + '\n'

    def _table(self, table: Table, path: str) -> None:
        settings, below = _parts(table)
        for key, value in settings.items():
            place = f'{path}.{key}' if path else key
            about = self.notes.get(place) or ('' if ']' in place else self._doc(place))
            self.lines.append(f'{_key(key)} = {_value(value)}' + (f'  # {about}' if about else ''))
        if path in _EXPLAINED:
            self._defaults(path, settings)
        for key, value in below.items():
            place = f'{path}.{key}' if path else key
            header = re.sub(r'\[\d+\]', '', place)
            if isinstance(value, dict):
                self.lines += ['', f'[{header}]']
                self._table(value, place)
                continue
            for number, row in enumerate(value, 1):
                self.lines += ['', f'[[{header}]]']
                self._table(row, f'{place}[{number}]')
            if key == 'guest':
                self._more_for_guests(place, value)

    def _doc(self, place: str) -> str:
        found = self.shown.get(place)
        return found.doc if found else ''

    def _defaults(self, path: str, chosen: Table) -> None:
        """What was not chosen. Without the "#" at its beginning, each line is a valid setting."""
        rest = [one for place, one in self.shown.items()
                if place.rpartition('.')[0] == path and place.rpartition('.')[2] not in chosen]
        lines, unset = [], []
        for one in rest:
            key, value = one.path.rpartition('.')[2], _default(self.config, one)
            if value:
                lines.append(f'# {key} = {value}  # {one.doc}')
            else:
                unset.append(f'# {key}: not set  # {one.doc}')
        lines += unset
        if lines:
            self.lines += ['# Not chosen, so these defaults hold:', *lines]

    def _more_for_guests(self, place: str, rows: Sequence[Table]) -> None:
        used = {key for row in rows for key in row}
        more = [one for path, one in self.shown.items()
                if path.startswith(f'{place}[1].') and path.rpartition('.')[2] not in used]
        self.lines += ['', '# Every guest may also have:']
        self.lines += [f'#   {one.path.rpartition(".")[2]}  {one.doc}' for one in more]


def _default(config: Config, one: Shown) -> str:
    """The value in effect as it would be written in the file; empty if there is none."""
    value: Any = config
    for key in one.path.split('.'):
        value = getattr(value, key) if hasattr(value, key) else getattr(value, f'{key}_s')
    if value is None or value in ('', ()):
        return ''

    def written(item: Any) -> Any:
        if one.unit == 'duration':
            return format_duration(item)
        if one.unit.startswith('bytes'):
            return format_bytes(item) + one.unit.removeprefix('bytes')
        return item
    return _value([written(item) for item in value] if isinstance(value, tuple) else written(value))
