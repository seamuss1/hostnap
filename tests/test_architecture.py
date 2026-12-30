"""Rules about the source itself: who may reach outside the process, who may change the host, and what
must not exist at all. They read the code and run none of it, so a rule holds also where no test comes by.

That the repository names no real machine is checked in test_packaging.py.
"""
from __future__ import annotations

import ast
import re
import sys
import unittest
from collections.abc import Iterator
from functools import cache
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / 'src' / 'hostnap'

# These neither read nor change anything outside the process. sqlite3 is here for the types of its rows
# and errors; who may open a database is a rule of its own.
HARMLESS = frozenset(name for line in (
    '__future__ abc base64 collections concurrent.futures contextlib copy dataclasses datetime difflib',
    'enum errno fnmatch functools hashlib heapq hmac html ipaddress itertools json logging math operator',
    'pathlib posixpath re secrets shlex sqlite3 string struct textwrap threading tomllib traceback types',
    'typing urllib.parse zoneinfo') for name in line.split())

# The adapters of DESIGN section 2, and what each needs for it. Everything else asks through ports.py.
ADAPTERS = {
    'system.py': 'ctypes http.client io os selectors signal socket ssl subprocess time',
    'store.py': 'os',
    'config.py': 'os stat',                             # the settings and the secret files
    'claim_run.py': 'os shutil signal subprocess',      # the command that a claim is for
    'client.py': 'http.client io socket time',
    'api.py': 'http os pwd select socket stat',
    'daemon.py': 'argparse fcntl os select signal socket stat sys tempfile time',
    'cli.py': 'argparse io os pwd shutil signal sys tempfile time',
    'setup.py': 'getpass os pwd stat',
    'doctor.py': 'gzip importlib.resources io platform tarfile',
    'fronts/http.py': 'socket',
    'fronts/listener.py': 'select socket',
    'fronts/relay.py': 'select socket ssl',
    'fronts/service.py': 'socket',
    'fronts/tcp.py': 'socket',
    'fronts/wol.py': 'socket',
    'web/page.py': 'importlib.resources',
    # The simulator stands in for the world outside, in process or behind real sockets.
    'sim/demo.py': 'sys tempfile time',
    'sim/ipmi.py': '',                                  # reads the password file for ipmitool -f
    'sim/lab.py': 'tempfile',
    'sim/servers.py': 'argparse http.server signal socket socketserver ssl sys time',
    'sim/tools.py': 'http.client os sys',
}
SUBMODULES = frozenset({'concurrent.futures', 'importlib.resources'})     # also written "from x import y"
FILE_CALLS = frozenset(name for line in (
    'open read_text read_bytes write_text write_bytes touch mkdir rmdir unlink rename chmod symlink_to',
    'hardlink_to exists is_file is_dir is_symlink stat lstat iterdir glob rglob resolve expanduser cwd home',
    'input print') for name in line.split())
CLOCK_CALLS = frozenset({('datetime', 'now'), ('datetime', 'today'), ('datetime', 'utcnow'),
                         ('date', 'today')})

# Only the engine's thread changes the host (DESIGN section 2): the engine itself and its parts.
CHANGES_THE_HOST = {
    'shutdown_host': {'engine.py'},
    'shutdown_guest': {'engine.py', 'claims.py', 'idle_stop.py'},
    'start_guest': {'engine.py', 'claims.py', 'fronts/part.py'},
    'soft_off': {'engine.py', 'power/panel.py'},
    'turn_on': {'engine.py', 'power/panel.py'},
    'vzdump': {'backup.py'},
    'stop_task': {'backup.py'},
    'start_command': {'backup.py'},
    'start_service': {'backup.py'},
}
# Ways to cut something off, or to bend the rules of a cluster. hostnap has none of them (promise 1).
FORCE = re.compile(r'ForceOff|ForceRestart|GracefulRestart|PowerCycle|PushPowerButton|\bNmi\b|Switch\.Set|'
                   r'Switch\.Toggle|status/(stop|reset|suspend)|pvecm expected|sysrq|\breset\b.*chassis')
FORCING_WORDS = frozenset({'cycle', 'reset', 'diag', 'reboot', 'force-off'})


@cache
def modules() -> tuple[tuple[str, ast.Module], ...]:
    return tuple((path.relative_to(SOURCE).as_posix(), ast.parse(path.read_text(encoding='utf-8')))
                 for path in sorted(SOURCE.rglob('*.py')))


def absolute_imports(tree: ast.AST) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {name.name for name in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            module = str(node.module)
            found |= {full if (full := f'{module}.{name.name}') in SUBMODULES else module
                      for name in node.names}
    return found


def own_imports(tree: ast.AST) -> set[str]:
    """The first word of what is imported from this package, as written: 'sim', 'power', 'store'."""
    return {str(node.module or node.names[0].name).partition('.')[0] for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level > 0}


def calls(tree: ast.AST) -> Iterator[tuple[str, str, ast.Call]]:
    """What stands before the dot, the name called, and the call."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                owner = node.func.value
                yield owner.id if isinstance(owner, ast.Name) else '', node.func.attr, node
            elif isinstance(node.func, ast.Name):
                yield '', node.func.id, node


def needs_an_adapter(name: str) -> bool:
    return not any(name == fine or name.startswith(f'{fine}.') for fine in HARMLESS)


class Outside(unittest.TestCase):
    maxDiff = None

    def test_only_the_adapters_reach_outside_and_only_as_far_as_they_need(self) -> None:
        wanted = {name: {one for one in absolute_imports(tree) if needs_an_adapter(one)}
                  for name, tree in modules()}
        # Also an exception that nobody needs any more is wrong: it would hide the next mistake.
        self.assertEqual({name: sorted(found) for name, found in wanted.items() if found},
                         {name: allowed.split() for name, allowed in ADAPTERS.items() if allowed})

    def test_nothing_else_opens_files_reads_the_clock_or_talks_to_the_terminal(self) -> None:
        for name, tree in modules():
            if name not in ADAPTERS:
                found = [f'{owner}.{called} in line {call.lineno}' for owner, called, call in calls(tree)
                         if called in FILE_CALLS or (owner, called) in CLOCK_CALLS]
                self.assertEqual(found, [], name)

    def test_there_is_one_database(self) -> None:
        self.assertEqual({name for name, tree in modules() for owner, called, _ in calls(tree)
                          if (owner, called) == ('sqlite3', 'connect')}, {'store.py'})

    def test_nothing_is_needed_but_python(self) -> None:
        for name, tree in modules():
            foreign = {one for one in absolute_imports(tree)
                       if one.partition('.')[0] not in sys.stdlib_module_names}
            self.assertEqual(foreign, set(), name)

    def test_no_code_is_made_at_run_time(self) -> None:
        for name, tree in modules():
            found = {called for _, called, _ in calls(tree)} & {'eval', 'exec', '__import__', 'import_module'}
            self.assertEqual(found, set(), name)


class Shape(unittest.TestCase):
    def test_the_shared_words_depend_on_nothing(self) -> None:
        trees = dict(modules())
        self.assertEqual(own_imports(trees['model.py']), set())
        self.assertEqual(own_imports(trees['ports.py']), {'model'})
        self.assertLessEqual(own_imports(trees['parts.py']), {'model'})

    def test_the_program_does_not_need_the_simulator(self) -> None:
        """Only "hostnap simulate" does, and it loads it when it is used."""
        users = set()
        for name, tree in modules():
            if not name.startswith('sim/'):
                for node in tree.body:      # a type checker's imports are inside an "if"
                    if isinstance(node, ast.ImportFrom) and node.level and 'sim' in own_imports(node):
                        users.add(name)
        self.assertEqual(users, set())

    def test_only_the_thread_of_the_engine_changes_the_host(self) -> None:
        found: dict[str, set[str]] = {}
        for name, tree in modules():
            if not name.startswith('sim/'):
                for _, called, _ in calls(tree):
                    if called in CHANGES_THE_HOST:
                        found.setdefault(called, set()).add(name)
        self.assertEqual(found, CHANGES_THE_HOST)

    def test_there_is_no_way_to_force_anything(self) -> None:
        for name, tree in modules():
            if name.startswith('sim/'):
                continue            # it has to notice them
            words = [node.value for node in ast.walk(tree)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str)]
            found = [word for word in words if FORCE.search(word) or word in FORCING_WORDS]
            self.assertEqual(found, [], name)

    def test_a_guest_is_never_killed_for_taking_too_long(self) -> None:
        tree = dict(modules())['pve.py']
        given = [ast.unparse(value) for node in ast.walk(tree) if isinstance(node, ast.Dict)
                 for key, value in zip(node.keys, node.values, strict=True)
                 if isinstance(key, ast.Constant) and key.value == 'forceStop']
        self.assertEqual(given, ['0'])


class Events(unittest.TestCase):
    """Alerts and the log go by the cause of an event, so an unknown one would be lost quietly."""

    def causes(self) -> dict[str, str]:
        from hostnap.store import CAUSES
        return dict(CAUSES)

    def test_every_cause_that_is_written_is_registered(self) -> None:
        for name, tree in modules():
            for owner, called, call in calls(tree):
                if called == 'event' and call.args and isinstance(call.args[0], ast.Constant):
                    self.assertIn(call.args[0].value, self.causes(), f'{name}:{call.lineno} {owner}')

    def test_every_registered_cause_is_used(self) -> None:
        """Some reach ``event`` through a variable, so any mention counts. What only tells people about
        events has words for all of them."""
        words = {call.args[0].value for _, tree in modules() for _, called, call in calls(tree)
                 if called == 'event' and call.args and isinstance(call.args[0], ast.Constant)}
        words |= {node.value for name, tree in modules()
                  if not name.startswith(('sim/', 'web/')) and name not in ('alerts.py', 'render.py')
                  for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
                  and not (name == 'store.py' and node.lineno in self.registry(tree))}
        self.assertEqual(self.causes().keys() - words, set())

    @staticmethod
    def registry(tree: ast.Module) -> range:
        """The lines of the table itself."""
        table = next(node for node in tree.body if isinstance(node, ast.AnnAssign)
                     and isinstance(node.target, ast.Name) and node.target.id == 'CAUSES')
        return range(table.lineno, (table.end_lineno or 0) + 1)


if __name__ == '__main__':
    unittest.main()
