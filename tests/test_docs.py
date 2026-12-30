"""The manual says nothing that is not so: its commands exist, its configurations load, its links lead
somewhere, the answers of the HTTP interface look as they are shown, and every setting, metric and
alert is explained.

``python -m tests.test_docs`` prints the real output for the README, to be copied after a change.
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import io
import json
import logging
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import cache
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

from hostnap import cli, daemon
from hostnap.alerts import HEADLINES
from hostnap.api import ApiLimits, ApiServer
from hostnap.config import ApiConfig, ApiToken, HostPort, describe, parse
from hostnap.doctor import Dumps, grants, proxmox_commands
from hostnap.model import Mode, Phase
from hostnap.ports import Finished
from hostnap.setup import SETUP_KEYS, _put, render
from hostnap.sim import demo
from hostnap.sim.controller import simulate
from hostnap.sim.systemd import Program
from hostnap.wiring import assemble, simulated_ports

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'docs'))

import generate_configuration  # noqa: E402

MEMORY = Path('/dev/shm')
PAGES = tuple(sorted([ROOT / name for name in ('README.md', 'SECURITY.md', 'CONTRIBUTING.md',
                                               'CODE_OF_CONDUCT.md')]
                     + [page for page in (ROOT / 'docs').glob('*.md') if page.name != 'DESIGN.md']
                     + [page for page in (ROOT / '.github').rglob('*.md')]))
FORMS = tuple(sorted((ROOT / '.github' / 'ISSUE_TEMPLATE').glob('*.yml')))
REPOSITORY = 'https://github.com/seamuss1/hostnap'
DUMPS = Dumps((4001, 4101), ('backup1',))       # the job in docs/backups.md


@dataclass(frozen=True)
class Block:
    """A fenced block. ``kind`` is what stands behind the fence, for example 'json answer'."""
    page: Path
    line: int
    kind: str
    text: str

    @property
    def place(self) -> str:
        return f'{self.page.relative_to(ROOT)}:{self.line}'


@cache
def blocks(page: Path) -> tuple[Block, ...]:
    """Also those that are indented, as in a list."""
    found: list[Block] = []
    indent, kind, start, lines = '', None, 0, []
    for number, line in enumerate(page.read_text('utf-8').splitlines(), 1):
        fence = re.fullmatch(r'( *)```(.*)', line)
        if fence and kind is None:
            indent, kind, start, lines = fence[1], fence[2].strip(), number, []
        elif fence:
            found.append(Block(page, start, kind or '', '\n'.join(lines) + '\n'))
            kind = None
        elif kind is not None:
            lines.append(line.removeprefix(indent))
    assert kind is None, f'{page} has a block without an end'
    return tuple(found)


def prose(page: Path) -> str:
    return re.sub(r'(?ms)^ *```.*?^ *```$', '', page.read_text('utf-8'))


def page_text(name: str) -> str:
    return (ROOT / 'docs' / name).read_text('utf-8')


def all_blocks(*kinds: str) -> Iterator[Block]:
    return (block for page in PAGES for block in blocks(page) if block.kind in kinds)


# --- commands -------------------------------------------------------------------------------------

# What may stand in front of the name of the program.
BEFORE = re.compile(r'(?:sudo (?:-u hostnap )?|docker exec -it hostnap-demo |PYTHONPATH=src python3 -m )?'
                    r'(?=hostnapd?(?: |$))')


def commands_in(block: Block) -> Iterator[list[str]]:
    """The words of each call of hostnap or hostnapd in a block of commands."""
    lines = block.text.replace('\\\n', ' ').splitlines()
    if block.kind == 'console':
        lines = [line.removeprefix('$ ') for line in lines if line.startswith('$ ')]
    for line in lines:
        if found := BEFORE.match(line):
            yield shlex.split(line[found.end():], comments=True)


def options_of(parser: argparse.ArgumentParser,
               words: list[str]) -> tuple[argparse.ArgumentParser, list[str]]:
    """The parser for as many words as are names of commands, and the words that are left."""
    while words:
        groups = [one for one in parser._actions if isinstance(one, argparse._SubParsersAction)]
        if not groups or words[0] not in groups[0].choices:
            break
        parser, words = groups[0].choices[words[0]], words[1:]
    return parser, words


def not_understood(parser: argparse.ArgumentParser, words: list[str]) -> list[str]:
    """What the program would not take from the words of a command that a sentence names. The command may
    be cut short: its arguments are not needed."""
    found, left = options_of(parser, [word for word in words if word != '--json'])
    known = {name for action in found._actions for name in action.option_strings}
    wrong = [word for word in left if word[:2] == '--' and word not in known]
    if left and left[0][0] != '-' and any(isinstance(one, argparse._SubParsersAction)
                                          for one in found._actions):
        wrong.append(left[0])       # it stands where only the name of a command can
    return wrong


class Commands(unittest.TestCase):
    def test_every_command_that_is_shown_is_understood(self) -> None:
        parser, count = cli.build_parser(), 0
        for block in all_blocks('sh', 'console'):
            for name, *words in commands_in(block):
                with self.subTest(block.place, words=words):
                    count += 1
                    if name == 'hostnapd':
                        self.assertLessEqual({one for one in words if one[0] == '-'}, self.daemon_options())
                        continue
                    own = words[:words.index('--')] if '--' in words else words
                    if own in (['--help'], ['--version']):
                        continue
                    options = parser.parse_args(own)
                    self.assertEqual(getattr(options, 'takes_command', False), '--' in words)
        self.assertGreater(count, 40)

    def test_every_command_in_a_sentence_exists(self) -> None:
        parser, count = cli.build_parser(), 0
        for page in PAGES:
            for text in re.findall(r'`(?:sudo (?:-u hostnap )?)?(hostnapd? [^`\n]+)`', prose(page)):
                with self.subTest(page.name, text=text):
                    count += 1
                    name, *words = text.split()
                    if name == 'hostnapd':
                        self.assertLessEqual({one for one in words if one[0] == '-'}, self.daemon_options())
                        continue
                    self.assertEqual(not_understood(parser, words), [])
        self.assertGreater(count, 40)

    def test_a_misspelt_command_in_a_sentence_would_be_found(self) -> None:
        parser = cli.build_parser()
        for text, wrong in (('power check', []), ('lease acquire 3h', []), ('claim', []), ('--version', []),
                            ('power chekc', ['chekc']), ('lease taek', ['taek']), ('wkae', ['wkae']),
                            ('wake --wiat', ['--wiat'])):
            self.assertEqual(not_understood(parser, text.split()), wrong, text)

    def test_every_option_in_a_sentence_exists(self) -> None:
        def everything(parser: argparse.ArgumentParser) -> Iterator[str]:
            for action in parser._actions:
                yield from action.option_strings
                if isinstance(action, argparse._SubParsersAction):
                    for one in action.choices.values():
                        yield from everything(one)
        known = {*everything(cli.build_parser()), *self.daemon_options(), '--build-arg'}     # one is Docker's
        for page in PAGES:
            for option in re.findall(r'`(--[a-z-]+)[^`]*`', prose(page)):
                self.assertIn(option, known, page.name)

    def test_every_command_is_mentioned(self) -> None:
        text = '\n'.join(page.read_text('utf-8') for page in PAGES)
        actions = cli.build_parser()._actions
        group = next(one for one in actions if isinstance(one, argparse._SubParsersAction))
        for name in group.choices:
            self.assertIn(f'hostnap {name}', text)

    @staticmethod
    @cache
    def daemon_options() -> set[str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            daemon.main(['--help'])
        return set(re.findall(r'--[a-z]+', out.getvalue()))


# --- configurations -------------------------------------------------------------------------------

BASE = tomllib.loads("""
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.20:8006"]
token_file = "/etc/hostnap/proxmox-token"
system_trust = true
[host.power]
driver = "wol"
mac = "00:00:5E:00:53:20"
presumed_off = true
""")


def completed(part: Mapping[str, Any]) -> dict[str, Any]:
    """A piece of a configuration with what every configuration needs. Power and the way to recognise
    Proxmox are taken as a whole from the piece, because their settings depend on each other."""
    whole = json.loads(json.dumps(BASE))
    given = part.get('host', {}).get('proxmox', {})
    host = {**whole['host'], **part.get('host', {}), 'proxmox': {**whole['host']['proxmox'], **given}}
    if given.keys() & {'fingerprints', 'ca_file'}:
        del host['proxmox']['system_trust']
    whole |= {**part, 'host': host}
    listed = {guest['vmid'] for guest in host.get('guest', [])}
    named = {int(one) for one in re.findall(r'\b4\d{3}\b', json.dumps(part))} - listed
    host['guest'] = [*host.get('guest', []), *({'vmid': vmid} for vmid in sorted(named))]
    return whole


class Configurations(unittest.TestCase):
    def test_every_one_that_is_shown_loads(self) -> None:
        count = 0
        for block in all_blocks('toml'):
            with self.subTest(block.place):
                count += 1
                parse(render(completed(tomllib.loads(block.text)), {}))
        self.assertGreater(count, 15)

    def test_the_answers_for_a_setup_without_questions(self) -> None:
        for block in all_blocks('toml answers'):
            answers = tomllib.loads(block.text)
            self.assertLessEqual(answers.pop('setup').keys(), SETUP_KEYS)
            _put(answers, 'host.power.password_file', '/etc/hostnap/power-password')
            parse(render(completed(answers), {}))

    def test_a_mistake_in_a_piece_would_be_found(self) -> None:
        with self.assertRaisesRegex(Exception, 'idel'):
            parse(render(completed({'host': {'sleep': {'idel': '30m'}}}), {}))

    def test_no_kind_of_toml_block_is_forgotten(self) -> None:
        kinds = {block.kind for page in PAGES for block in blocks(page)}
        self.assertLessEqual(kinds, {'sh', 'console', 'text', 'toml', 'toml answers', 'json', 'json request',
                                     'json answer', 'yaml', 'python', 'mermaid'})

    def test_the_page_of_settings_is_up_to_date(self) -> None:
        self.assertEqual(generate_configuration.PAGE.read_text('utf-8'), generate_configuration.page(),
                         'Run: PYTHONPATH=src python3 docs/generate_configuration.py')

    def test_every_setting_is_on_it(self) -> None:
        page = generate_configuration.PAGE.read_text('utf-8')
        for example in sorted((ROOT / 'examples').glob('*.toml')):
            for one in describe(parse(example.read_text('utf-8'))):
                table, _, key = re.sub(r'\[\d+\]', '', one.path).rpartition('.')
                section = re.search(rf'(?ms)^## `\[+{re.escape(table)}\]+`$(.*?)(?=^## |\Z)', page)
                self.assertIsNotNone(section, table)
                self.assertRegex(section[1] if section else '', rf'`{key}`', one.path)


class Proxmox(unittest.TestCase):
    """What the reader pastes into a root shell, and what it opens."""

    @staticmethod
    def commands(name: str) -> list[str]:
        return [line for block in blocks(ROOT / 'docs' / name) if block.kind == 'text'
                for line in block.text.splitlines() if line.startswith('pveum ')]

    def test_the_commands_are_those_of_the_setup(self) -> None:
        self.assertEqual(self.commands('install.md'), list(proxmox_commands('titan')))
        everything = proxmox_commands('titan', DUMPS)
        self.assertEqual(self.commands('backups.md'),
                         [line for line in everything if line not in proxmox_commands('titan')])

    def test_whoever_gives_rights_over_backups_learns_what_a_thief_could_do_with_them(self) -> None:
        """Proxmox lets these two rights together read and delete the backups of a guest."""
        given = {right for grant in grants('titan', DUMPS) for right in grant.privileges}
        self.assertLessEqual({'VM.Backup', 'Datastore.AllocateSpace'}, given)
        row = re.search(r'(?m)^\| the Proxmox token \|.*$', page_text('safety.md'))
        self.assertRegex(row[0] if row else '', r'read and delete the backups of exactly the guests')
        part = page_text('backups.md').partition('### Backups by Proxmox (vzdump)')[2]
        part = ' '.join(part.partition('\n### ')[0].split())
        self.assertRegex(part, r'read and delete the backups .* second copy')

    def test_a_container_is_restarted_after_a_change_of_its_features(self) -> None:
        """Until then nothing has changed, and the reader looks for the mistake elsewhere."""
        found = [block for block in all_blocks('sh', 'text') if 'pct set ' in block.text]
        self.assertTrue(found)
        for block in found:
            self.assertRegex(block.text, r'pct set (\d+) --features .*\npct reboot \1\n', block.place)


# --- links, addresses and names -------------------------------------------------------------------

def anchors(page: Path) -> set[str]:
    """As GitHub makes them from the headings."""
    found: set[str] = set()
    for heading in re.findall(r'(?m)^#+ (.+)$', prose(page)):
        text = re.sub(r'[^\w\- ]', '', heading.replace('`', '').lower()).replace(' ', '-')
        found.add(text)
    return found


class Links(unittest.TestCase):
    def test_every_link_inside_leads_somewhere(self) -> None:
        count = 0
        for page in PAGES:
            for link in re.findall(r'\]\(([^)\s]+)\)', prose(page)):
                if '://' in link:
                    continue
                with self.subTest(page.name, link=link):
                    count += 1
                    path, _, anchor = link.partition('#')
                    target = (page.parent / path).resolve() if path else page
                    self.assertTrue(target.exists(), 'there is no such file')
                    if anchor:
                        self.assertIn(anchor, anchors(target))
        self.assertGreater(count, 60)

    def test_every_page_can_be_found_from_the_readme(self) -> None:
        text = (ROOT / 'README.md').read_text('utf-8')
        for page in (ROOT / 'docs').glob('*.md'):
            self.assertIn(f'(docs/{page.name})', text)

    def test_the_repository_has_one_address(self) -> None:
        for page in (*PAGES, *FORMS):
            for link in re.findall(r'https://github\.com/[\w.-]+/hostnap', page.read_text('utf-8')):
                self.assertEqual(link, REPOSITORY, page.name)

    def test_the_forms_that_are_linked_exist(self) -> None:
        for page in PAGES:
            for name in re.findall(r'issues/new\?template=([\w.-]+)', page.read_text('utf-8')):
                self.assertTrue((ROOT / '.github' / 'ISSUE_TEMPLATE' / name).exists(), name)


class Addresses(unittest.TestCase):
    NETWORKS = tuple(ip_network(one) for one in ('192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24',
                                                 '127.0.0.0/8', '2001:db8::/32', '::1/128'))
    NO_MACHINES = ('0.0.0.0', '255.255.255.255')

    def test_only_those_that_belong_to_nobody(self) -> None:
        for page in (*PAGES, *FORMS):
            text = page.read_text('utf-8')
            for found in re.findall(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\d)', text):
                if found not in self.NO_MACHINES:
                    self.assertTrue(any(ip_address(found) in network for network in self.NETWORKS
                                        if network.version == 4), f'{page.name}: {found}')
            for found in re.findall(r'(?i)(?<![\w:])(?:[0-9a-f]{2}:){5}[0-9a-f]{2}(?![\w:])', text):
                self.assertTrue(found.upper().startswith('00:00:5E:00:53:'), f'{page.name}: {found}')
            for found in re.findall(r'(?i)[\w.+-]+@([\w-]+(?:\.[\w-]+)+)', text):
                self.assertRegex(found, r'(^|\.)example\.(org|com|net)$', page.name)


class Wording(unittest.TestCase):
    def test_files_have_plain_line_ends_and_no_loose_ends(self) -> None:
        for page in (*PAGES, *FORMS):
            raw = page.read_bytes()
            self.assertNotIn(b'\r', raw, page.name)
            self.assertTrue(raw.endswith(b'\n') and not raw.endswith(b'\n\n'), page.name)
            self.assertNotRegex(raw.decode(), r'TODO|FIXME|TBD|@@', page.name)

    def test_the_words_that_nobody_wants_to_hear(self) -> None:
        for page in PAGES:
            text = re.sub(r'`[^`]*`|!\[', '', prose(page))
            self.assertNotRegex(text, r'(?i)\b(simply|obviously|of course)\b|\w! ', page.name)


# --- a whole hostnap ------------------------------------------------------------------------------

METER = '\n[host.power.meter]\nurl = "http://192.0.2.22"\nmac = "00:00:5E:00:53:02"\n'


class Keyboard(io.StringIO):
    """A person at a terminal, who sees what he types. Without a text there is nobody."""
    echo: io.StringIO

    def isatty(self) -> bool:
        return bool(self.getvalue())

    def readline(self, *limit: Any) -> str:
        line = super().readline(*limit)
        self.echo.write(line)
        return line


class Lab:
    """The real service in this process, looking after a simulated host, with its API on a socket."""

    def __init__(self, folder: Path, photos_limit: str) -> None:
        text = demo.EXAMPLE.format(
            zone='UTC', controller='', host='192.0.2.20', member='192.0.2.10', fingerprint='00' * 32,
            bmc='192.0.2.21', nas='192.0.2.51', folder='/etc/hostnap', power=METER, backup_at='02:30',
            idle='30m', sleep='', more='')
        config = parse(text.replace('max_runtime = "1h"', f'max_runtime = "{photos_limit}"', 1))
        self.world = demo.world_for(config)
        simulation = simulate(self.world)
        simulation.runner.programs['ip'] = lambda *_: Finished(0, demo.ADDRESSES, '')
        self.ports = simulated_ports(simulation, config)
        self.app = assemble(config, self.ports, state_dir=folder)
        self.socket = folder / 'api.sock'
        self.server = ApiServer(self.app, ApiConfig(socket=self.socket),
                                limits=ApiLimits(status_s=0.0, wait_s=0.0))
        self.server.start()
        self.pass_time(60)

    def close(self) -> None:
        self.server.stop()
        self.app.close()

    def pass_time(self, seconds: float) -> None:
        end = self.world.now + seconds
        while self.world.now < end:
            self.app.panel.refresh()
            delay_s = min(self.app.engine.tick(), 60.0)
            self.world.advance(min(delay_s, max(0.1, end - self.world.now)))

    def until(self, done: Callable[[], bool]) -> None:
        end = self.world.now + 6 * 3600
        while not done():
            assert self.world.now < end, self.app.engine.snapshot
            self.pass_time(30)

    def hostnap(self, *words: str, typed: str = '', code: int = 0) -> str:
        """The output, together with what a person ``typed`` at the terminal."""
        out, keyboard = io.StringIO(), Keyboard(typed)
        keyboard.echo = out
        environ = {'HOSTNAP_SERVER': str(self.socket), 'COLUMNS': '88', 'SUDO_USER': 'ann'}
        ended = cli.main(words, cli.Outside(
            out, out, keyboard, environ,
            sleep=lambda seconds: self.pass_time(max(seconds, 5.0)), now=lambda: self.world.now,
            monotonic=lambda: self.world.now, ports=lambda: self.ports))
        assert ended == code, out.getvalue()
        return out.getvalue()

    def arm(self) -> None:
        self.hostnap('drill', '--confirm', 'titan')
        self.until(lambda: self.app.engine.snapshot.virtual_sleep is not None)
        self.hostnap('arm', '--confirm', 'titan')

    def ask(self, method: str, path: str, body: Any = None) -> tuple[int, str]:
        connection = http.client.HTTPConnection('localhost', timeout=20)
        connection.sock = socket.socket(socket.AF_UNIX)
        connection.sock.connect(str(self.socket))
        with contextlib.closing(connection):
            connection.request(method, path, None if body is None else json.dumps(body),
                               {'Content-Type': 'application/json'})
            answer = connection.getresponse()
            return answer.status, answer.read().decode()


@contextlib.contextmanager
def lab(photos_limit: str = '1h') -> Iterator[Lab]:
    """``photos_limit``: the longest time that the first backup job may take."""
    log = logging.getLogger('hostnap')
    before = log.level
    log.setLevel(logging.CRITICAL)
    with tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None) as folder:
        found = Lab(Path(folder), photos_limit)
        try:
            yield found
        finally:
            found.close()
            log.setLevel(before)


def readme_scene(found: Lab) -> str:
    """Somebody watches a film, ann has taken a lease, and the watt meter is out of reach."""
    found.arm()
    assert found.world.plug is not None
    found.world.plug.reachable = False
    found.pass_time(600)
    found.world.person_arrives(4001, 110_000.0)
    found.pass_time(23 * 60)
    found.hostnap('lease', 'acquire', '2h', '--reason', 'long download')
    found.pass_time(120)
    return '$ hostnap why\n' + found.hostnap('why')


def api_answers(found: Lab, requests: Mapping[str, Any]) -> dict[str, tuple[int, str]]:
    """What the real service answers to each request, asked in an order that makes sense. ``requests``
    maps 'POST /v1/wake' to the body that the manual shows."""
    ids: dict[str, str] = {}
    answers: dict[str, tuple[int, str]] = {}

    def ask(name: str, query: str = '') -> None:
        method, _, path = name.partition(' ')
        for kind, one in ids.items():
            path = path.replace(f'/v1/{kind}/<id>', f'/v1/{kind}/{one}')
        answers[name] = found.ask(method, path + query, requests.get(name, {} if method == 'POST' else None))
        if method == 'POST' and answers[name][0] == 200:
            made = json.loads(answers[name][1])
            made = made.get('demand') or made.get('claim') or made
            if 'id' in made and '<id>' not in name:
                ids[path.removeprefix('/v1/').replace('wake', 'demands')] = made['id']

    found.arm()
    found.world.person_arrives(4001, 110_000.0)
    found.pass_time(300)
    ask('GET /')
    ask('GET /healthz')
    ask('GET /metrics')
    ask('GET /v1/status')
    ask('GET /v1/events', '?limit=2')
    ask('GET /v1/report', '?days=1')
    ask('GET /v1/config')
    ask('POST /v1/notify/test')
    ask('POST /v1/wake')
    ask('GET /v1/demands/<id>')
    ask('POST /v1/leases')
    ask('GET /v1/leases')
    ask('POST /v1/leases/<id>/renew')
    ask('DELETE /v1/leases/<id>')
    ask('POST /v1/claims')
    found.pass_time(300)
    ask('GET /v1/claims/<id>', '?wait_s=50')
    ask('GET /v1/claims')
    ask('POST /v1/claims/<id>/renew')
    ask('DELETE /v1/claims/<id>')
    ask('POST /v1/pause')
    ask('POST /v1/resume')
    ask('POST /v1/backup/run')
    found.pass_time(1200)
    ask('GET /v1/backup/windows', '?limit=1')
    ask('POST /v1/arm')
    ask('POST /v1/sleep')
    ask('POST /v1/disarm')
    ask('POST /v1/drill')
    return answers


def api_page() -> dict[str, dict[str, Any]]:
    """'POST /v1/wake' -> its parts in the manual: 'right', and 'request' and 'answer' as data."""
    page = ROOT / 'docs' / 'api.md'
    found = {}
    for part in re.split(r'(?m)^### ', page.read_text('utf-8'))[1:]:
        if heading := re.match(r'`((?:GET|POST|DELETE) /\S*)`\n', part):
            right = re.search(r'(?m)^Right: `(\w+)`', part)
            entry: dict[str, Any] = {'right': right[1] if right else ''}
            for kind, text in re.findall(r'(?ms)^```json (\w+)\n(.*?)^```$', part):
                entry[kind] = json.loads(text)
            found[heading[1]] = entry
    return found


def differences(shown: Any, real: Any, place: str = '') -> Iterator[str]:
    """Where two answers do not have the same form. Their values may differ."""
    if place.rpartition('.')[2] in ('detail', 'ignored', 'phases_s', 'awake_for_s'):
        return      # its keys are data
    if isinstance(shown, dict) and isinstance(real, dict):
        for key in shown.keys() ^ real.keys():
            yield f'{place}.{key} is {"only shown" if key in shown else "not shown"}'
        for key in shown.keys() & real.keys():
            yield from differences(shown[key], real[key], f'{place}.{key}')
    elif isinstance(shown, list) and isinstance(real, list):
        if shown and real:
            yield from differences(shown[0], real[0], f'{place}[]')
    elif shown is not None and real is not None:
        numbers = (int, float)
        alike = type(shown) is type(real) or (type(shown) in numbers and type(real) in numbers)
        if not alike:
            yield f'{place} is shown as {type(shown).__name__} and is {type(real).__name__}'


class Interface(unittest.TestCase):
    def test_the_requests_and_answers_are_the_real_ones(self) -> None:
        page = api_page()
        with lab() as found:
            routes = {f'{one.method} {one.path}': one.right for one in found.server._api.routes}
            self.assertEqual({name: entry['right'] for name, entry in page.items()}, routes)
            answers = api_answers(found, {name: entry['request'] for name, entry in page.items()
                                          if 'request' in entry})
        self.assertEqual(answers.keys(), page.keys())
        for name, (status, text) in answers.items():
            with self.subTest(name):
                self.assertEqual(status, 200, text)
                if 'answer' not in page[name]:
                    self.assertIn(name, ('GET /', 'GET /metrics'))
                    continue
                self.assertEqual(list(differences(page[name]['answer'], json.loads(text))), [])

        metrics = set(re.findall(r'(?m)^# TYPE (\w+)', answers['GET /metrics'][1])) | {'hostnap_front_up'}
        monitoring = (ROOT / 'docs' / 'monitoring.md').read_text('utf-8')
        self.assertEqual(set(re.findall(r'(?m)^\| `(hostnap_\w+)`', monitoring)), metrics)
        self.assertLessEqual(set(re.findall(r'\bhostnap_\w+', monitoring)), metrics)

    def test_a_wrong_form_would_be_found(self) -> None:
        shown = {'a': 1, 'b': [{'c': 'x'}], 'detail': {'d': 1}}
        self.assertEqual(list(differences(shown, {'a': 2.5, 'b': [{'c': 'y'}], 'detail': {}})), [])
        self.assertEqual(len(list(differences(shown, {'a': '1', 'b': [{'e': 'y'}]}))), 4)

    def test_every_alert_is_explained(self) -> None:
        text = (ROOT / 'docs' / 'monitoring.md').read_text('utf-8').partition('### All alerts')[2]
        rows = dict(re.findall(r'(?m)^\| `([a-z-]+)` \| ([^|]+) \|', text))
        del rows['cause']       # the head of the table
        self.assertEqual(rows, HEADLINES)

    def test_every_phase_is_explained(self) -> None:
        for page in ('api.md', 'monitoring.md'):
            for word in (*Phase, *Mode):
                self.assertIn(f'`{word}`', (ROOT / 'docs' / page).read_text('utf-8'))

    def test_the_programs_that_are_shown_can_be_read(self) -> None:
        for block in all_blocks('python'):
            compile(block.text, block.place, 'exec')
        for block in all_blocks('json'):
            json.loads(block.text)


class Warnings(unittest.TestCase):
    """Where hostnap cannot protect its owner, he has to read it. Each test shows first that it is so."""

    def test_a_backup_on_a_silent_machine_can_be_cut_off(self) -> None:
        with lab(photos_limit='8h') as found:
            machine = found.world.machines['nas']
            machine.programs['/usr/local/bin/save-photos'] = Program(6 * 3600.0)
            found.arm()
            found.hostnap('backup', 'run', 'nightly', 'photos')
            found.pass_time(60)
            machine.reachable = False
            ran = False
            while found.app.engine.snapshot.phase is Phase.AWAKE:
                ran = 'running' in [unit.sub for unit in machine.units.values()]
                found.pass_time(30)
            self.assertTrue(ran, 'it ran until the host began to go to sleep')
            found.until(lambda: found.app.engine.snapshot.phase is Phase.ASLEEP)
            self.assertIn('gave up waiting for the backup job "photos"', found.hostnap('events'))
        link = '(backups.md#if-a-target-falls-silent)'
        promise = page_text('safety.md').partition('\n6. ')[2].partition('\n7. ')[0]
        self.assertIn(link, promise)
        self.assertRegex(page_text('monitoring.md'), rf'(?m)^\| `job-lost` .*{re.escape(link)}')
        self.assertIn('(docs/backups.md#if-a-target-falls-silent)', (ROOT / 'SECURITY.md').read_text('utf-8'))
        advice = page_text('backups.md').partition('### If a target falls silent')[2]
        self.assertRegex(' '.join(advice.split()), r'it is cut off.*hostnap pause')

    def test_a_proxy_on_the_controller_opens_the_page_unless_it_says_that_it_is_one(self) -> None:
        def status(server: ApiServer, path: str, headers: Mapping[str, str]) -> int:
            assert server.address is not None
            connection = http.client.HTTPConnection(server.address.host, server.address.port, timeout=20)
            with contextlib.closing(connection):
                connection.request('GET', path, headers=headers)
                return connection.getresponse().status

        # Any address of this machine that is not a loopback address; nothing is sent to it.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('192.0.2.1', 9))
            own = str(probe.getsockname()[0])
        token = ApiToken(name='panel', sha256='ab' * 32, rights=('read',))
        with lab() as found:
            for host, tokens, neighbour in (('127.0.0.1', (), 200), ('127.0.0.1', (token,), 401),
                                            (own, (), 401)):
                api = ApiConfig(socket=found.socket.with_name('second.sock'), listen=HostPort(host, 0),
                                tokens=tokens)
                server = ApiServer(found.app, api)
                server.start()
                try:
                    for path in ('/', '/metrics'):
                        self.assertEqual(status(server, path, {}), neighbour, (host, path))
                        self.assertEqual(status(server, path, {'X-Forwarded-For': '192.0.2.9'}), 401)
                finally:
                    server.stop()
        text = page_text('api.md')
        self.assertIn('proxy_set_header X-Forwarded-For $remote_addr;', text)
        for name in ('GET /metrics', 'GET /'):
            part = text.partition(f'\n### `{name}`\n')[2].partition('\n## ')[0].partition('\n### ')[0]
            self.assertNotIn('or a program on the controller', part)
        self.assertRegex(' '.join(text.split()), r'needs no token if it asks at a loopback address')
        self.assertIn('As soon as there is one, everybody needs one', ' '.join(text.split()))
        safety = page_text('safety.md')
        self.assertIn('(api.md#behind-a-proxy)', safety)
        self.assertRegex(safety, r'(?m)^\| other users of the controller \| .*loopback.*status page')

    def test_the_check_that_is_shown_asks_the_guest(self) -> None:
        """A program that looks at the controller always says "not busy", and the host sleeps under the
        work."""
        script = next(block.text for block in blocks(ROOT / 'docs' / 'faq.md')
                      if block.text.startswith('#!/bin/sh'))
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / 'ssh'
            for code, answer in ((0, '{"busy": true}'), (1, '{"busy": false}'), (255, '')):
                fake.write_text(f'#!/bin/sh\nexit {code}\n', 'utf-8')
                fake.chmod(0o755)
                done = subprocess.run(['sh', '-c', script], env={'PATH': f'{folder}:/usr/bin:/bin'},
                                      capture_output=True, text=True, timeout=20)
                self.assertEqual((done.stdout.strip(), done.returncode == 0), (answer, code != 255))

    def test_who_asked_for_a_sleep_is_where_the_manual_says(self) -> None:
        with lab() as found:
            found.arm()
            found.hostnap('sleep')
            found.pass_time(60)
            events = found.hostnap('events', '--cause', 'drain-started')
        self.assertIn('titan goes to sleep because root asked for it.', events)
        self.assertIn('say "titan goes to sleep because ann asked for it"',
                      ' '.join(page_text('troubleshooting.md').split()))


class Readme(unittest.TestCase):
    def test_what_why_says_is_what_it_really_says(self) -> None:
        with lab() as found:
            real = readme_scene(found)
        shown = [block.text for block in blocks(ROOT / 'README.md') if block.kind == 'console']
        self.assertIn(real, shown, 'Copy the output of: python -m tests.test_docs')

    def test_the_other_commands_say_what_the_manual_shows(self) -> None:
        def plain(text: str) -> str:
            # The user of the test container is not ann, and measured times differ from run to run.
            text = re.sub(r'\broot\b', 'ann', re.sub(r'\b[lc]-[0-9a-f]{24}\b', 'ID', text))
            text = re.sub(r'\b\d+ (?=seconds\b)', 'SOME ', ' '.join(text.split()))
            return ' '.join(re.sub(r'\b\d\d:\d\d(:\d\d)?\b', 'TIME', text).split())
        manual = plain('\n'.join(block.text for block in all_blocks('console')))

        def is_shown(text: str) -> None:
            for line in filter(None, map(plain, text.splitlines())):
                self.assertIn(line, manual)
        with lab() as found:
            is_shown(found.hostnap('arm', '--confirm', 'titan', code=2))
            is_shown(found.hostnap('drill', typed='titan\n'))
            found.until(lambda: found.app.engine.snapshot.virtual_sleep is not None)
            is_shown(found.hostnap('arm', typed='titan\n'))
            is_shown(found.hostnap('backup', 'run', 'nightly', 'photos', '--wait'))
            is_shown(found.hostnap('claim', 'acquire', '--gpu', 'card0', '--ttl', '2h', '--reason',
                                   'render a film', '--wait'))
            found.pass_time(120)
            is_shown(found.hostnap('claim', 'acquire', '--gpu', 'card0', '--ttl', '1h', '--reason', 'tests',
                                   '--owner', 'ben'))
            is_shown(found.hostnap('claim', 'list'))


if __name__ == '__main__':
    with lab() as shown_lab:
        print(readme_scene(shown_lab), end='')
