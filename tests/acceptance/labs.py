"""A lab: a controller, a simulated cluster and one more computer, in a network of their own.

The scenarios drive it from outside with ``docker``. Whatever a person would do is done with the
commands of the manual, inside the machine where that person would sit.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LABEL = 'hostnap-acceptance'
CONTROLLER, DESK = '192.0.2.5', '192.0.2.30'
TITAN, ATLAS, BMC, PLUG = '192.0.2.20', '192.0.2.10', '192.0.2.21', '192.0.2.22'
MEDIA, DESKTOP, NAS = 4001, 4002, 4101
SOCKET, CONTROL = '/run/hostnap/api.sock', '127.0.0.1:8099'
_UNTIL = (HERE / 'until.py').read_text(encoding='utf-8')
# Docker gives every network addresses that no other one has. The labs do not use them: inside, all
# have the same addresses of the manual.
_SPARE = [f'{block}.{start}/29' for block in ('198.51.100', '203.0.113') for start in range(0, 256, 8)]
_printing = threading.Lock()
stopping = threading.Event()        # set by Ctrl-C: from then on no lab begins anything new


class Failed(Exception):
    """A promise was not kept. The text says which."""


class Interrupted(Exception):
    """Somebody has ended the test."""


@dataclass(frozen=True)
class Finished:
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return f'{self.out}\n{self.err}'.strip()


def docker(*words: str, stdin: str = '', timeout_s: float = 900.0) -> Finished:
    """Every call is one process. Its output is read as text whatever is in it."""
    if stopping.is_set() and words[0] not in ('ps', 'rm', 'network', 'image'):
        raise Interrupted
    done = subprocess.run(['docker', *words], input=stdin.encode(), capture_output=True, timeout=timeout_s)
    out, err = (text.decode(errors='replace') for text in (done.stdout, done.stderr))
    return Finished(done.returncode, out, err)


def docker_must(*words: str, stdin: str = '') -> str:
    done = docker(*words, stdin=stdin)
    if done.code != 0:
        raise Failed(f'docker {words[0]} did not work: {done.text}')
    return done.out.strip()


@dataclass(frozen=True)
class Machine:
    """One container."""
    name: str

    def run(self, *argv: str, stdin: str = '', timeout_s: float = 900.0) -> Finished:
        return docker('exec', '--interactive', self.name, *argv, stdin=stdin, timeout_s=timeout_s)

    def must(self, *argv: str, stdin: str = '') -> str:
        done = self.run(*argv, stdin=stdin)
        if done.code != 0:
            raise Failed(f'"{" ".join(argv)}" on {self.name} ended with {done.code}: {done.text}')
        return done.out

    def script(self, text: str) -> str:
        return self.must('sh', '-eu', stdin=text)

    def write(self, path: str, content: str, *, mode: str = '0644', owner: str = 'root') -> None:
        self.must('sh', '-euc', f'install -m {mode} -o {owner} /dev/null "$1"; cat > "$1"', 'sh', path,
                  stdin=content)

    def until(self, address: str, path: str, seconds: float, expression: str) -> tuple[bool, Any]:
        """Wait in the container itself. Python gets its program on the standard input."""
        done = self.run('python3', '-', address, path, str(seconds), expression, stdin=_UNTIL,
                        timeout_s=seconds + 60)
        if not done.out:
            raise Failed(f'waiting for {expression} on {self.name} broke: {done.text}')
        return done.code == 0, json.loads(done.out)


class Cluster(Machine):
    """The simulated machines. Their truth is what a claim of hostnap is compared with."""

    def ask(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        program = ('import http.client, sys\n'
                   f'connection = http.client.HTTPConnection("{CONTROL}")\n'
                   'connection.request(sys.argv[1], sys.argv[2], sys.argv[3], '
                   '{"Content-Type": "application/json"})\n'
                   'answer = connection.getresponse()\n'
                   'print(answer.read().decode())\n'
                   'sys.exit(answer.status != 200)\n')
        return json.loads(self.must('python3', '-c', program, method, path, json.dumps(body or {})))

    def state(self) -> dict[str, Any]:
        state: dict[str, Any] = self.ask('GET', '/state')
        return state

    def now(self) -> float:
        """The clock of the containers. That of the computer that runs the test may be another one."""
        return float(self.state()['now'])

    def do(self, verb: str, **arguments: Any) -> None:
        self.ask('POST', '/do', {'verb': verb, **arguments})

    def set(self, thing: str, **values: Any) -> None:
        self.ask('POST', '/set', {'object': thing, 'values': values})

    def requests(self) -> list[dict[str, Any]]:
        requests: list[dict[str, Any]] = self.ask('GET', '/requests')
        return requests

    def changes(self, since: float = 0.0) -> list[dict[str, Any]]:
        """What hostnap has done to the machines."""
        return [entry for entry in self.state()['ledger']
                if entry['actor'] == 'controller' and entry['at'] >= since]


@dataclass(frozen=True)
class Images:
    controller: str
    cluster: str
    desk: str


class Lab:
    """Starts empty. ``network`` and ``name`` are unique, everything else is the same in every lab."""

    def __init__(self, name: str, run_id: str, debian: str, images: Images, logs: Path, *,
                 cluster_options: Sequence[str] = ()) -> None:
        self.title = f'Debian {debian}, {name}'
        self._prefix = f'{LABEL}-{run_id}-{debian}-{name}'
        self._label = f'{LABEL}={run_id}'
        self._images = images
        self._cluster_options = cluster_options
        self._logs = logs / f'debian-{debian}-{name}'
        self.controller = Machine(f'{self._prefix}-controller')
        self.desk = Machine(f'{self._prefix}-desk')
        self.cluster = Cluster(f'{self._prefix}-cluster')
        self.secrets: dict[str, str] = {}       # what must never be seen, and what it is
        self.heard: list[str] = []              # all that the command "hostnap" has printed

    # --- telling

    def say(self, text: str) -> None:
        with _printing:
            print('\n'.join(f'[{self.title}] {line}' for line in text.splitlines()), flush=True)

    def step(self, text: str) -> None:
        self.say(f'=== {text}')

    def ok(self, meaning: str) -> None:
        self.say(f'pass  {meaning}')

    def expect(self, meaning: str, true: object, detail: object = '') -> None:
        if not true:
            raise Failed(f'{meaning}. {detail}'.strip())
        self.ok(meaning)

    # --- the machines

    def start(self) -> None:
        self._make_network()
        # /tmp and /run are empty after every start, as on a real machine.
        as_machine = ('--privileged', '--security-opt', 'seccomp=unconfined', '--tmpfs', '/run',
                      '--tmpfs', '/tmp')
        simulator = ('python3', '/lab/cluster.py', *self._cluster_options)
        for machine, options in (
                (self.cluster, ('--cap-add', 'NET_ADMIN', self._images.cluster, *simulator)),
                (self.controller,
                 (*as_machine, '--env', f'LAB_ADDRESS={CONTROLLER}', self._images.controller)),
                (self.desk, (*as_machine, '--env', f'LAB_ADDRESS={DESK}', self._images.desk))):
            role = machine.name.rpartition('-')[2]
            docker_must('run', '--detach', '--name', machine.name, '--hostname', role, '--label', self._label,
                        '--network', self._prefix, *options)
        for machine in (self.controller, self.desk):
            self.wait_for_systemd(machine)
        self.truth(60, 'the simulated host runs', 'it["ready"]')

    def _make_network(self) -> None:
        for subnet in _SPARE:
            made = docker('network', 'create', '--label', self._label, '--subnet', subnet, self._prefix)
            if made.code == 0:
                return
            if 'overlap' not in made.err:
                break
        raise Failed(f'Docker made no network: {made.err}')

    def wait_for_systemd(self, machine: Machine) -> None:
        end = time.monotonic() + 90
        while time.monotonic() < end:
            state = machine.run('systemctl', 'is-system-running').out.strip()
            if state in ('running', 'degraded'):
                return
            time.sleep(0.5)
        raise Failed(f'systemd has not started on {machine.name}: {state}')

    def cut_controller(self) -> None:
        """Power off, at this instant."""
        docker_must('kill', self.controller.name)

    def start_controller(self) -> None:
        docker_must('start', self.controller.name)
        self.wait_for_systemd(self.controller)

    def remove(self) -> None:
        docker('rm', '--force', '--volumes', self.controller.name, self.desk.name, self.cluster.name)
        docker('network', 'rm', self._prefix)

    # --- asking

    def on_controller(self, *argv: str) -> Finished:
        """A command that prints what hostnap has to say."""
        done = self.controller.run(*argv)
        self.heard.append(done.text)
        return done

    def hostnap(self, *words: str) -> str:
        """The command, as root on the controller. It has to succeed."""
        done = self.on_controller('hostnap', *words)
        if done.code != 0:
            raise Failed(f'"hostnap {" ".join(words)}" ended with {done.code}: {done.text}')
        return done.out

    def status(self) -> dict[str, Any]:
        status: dict[str, Any] = json.loads(self.hostnap('--json', 'status'))
        return status

    def truth(self, seconds: float, meaning: str, expression: str) -> dict[str, Any]:
        """Wait until something is true in the simulated world."""
        return self._wait(self.cluster, CONTROL, '/state', seconds, meaning, expression)

    def shown(self, seconds: float, meaning: str, expression: str) -> dict[str, Any]:
        """Wait until the status of hostnap says something."""
        return self._wait(self.controller, SOCKET, '/v1/status', seconds, meaning, expression)

    def _wait(self, machine: Machine, address: str, path: str, seconds: float, meaning: str,
              expression: str) -> dict[str, Any]:
        began = time.monotonic()
        found, last = machine.until(address, path, seconds, expression)
        if not found:
            raise Failed(f'{meaning}: not within {seconds:.0f} seconds ({expression})')
        self.ok(f'{meaning} (after {time.monotonic() - began:.0f} s)')
        return dict(last)

    def within(self, seconds: float, meaning: str, look: Callable[[], object]) -> None:
        end = time.monotonic() + seconds
        while not look():
            if time.monotonic() >= end:
                raise Failed(f'{meaning}: not within {seconds:.0f} seconds')
            time.sleep(2)
        self.ok(meaning)

    def events(self, *causes: str, after: int = 0) -> list[dict[str, Any]]:
        """The newest 500, oldest first; only of these causes if any are named."""
        found = json.loads(self.hostnap('--json', 'events', '--limit', '500'))
        rows = found['events'] if isinstance(found, dict) else found
        return [event for event in rows if event['seq'] > after and (not causes or event['cause'] in causes)]

    def last_event(self) -> int:
        return int(self.events()[-1]['seq'])

    def alerts(self) -> list[dict[str, Any]]:
        """What the owner's notify command was given."""
        text = self.controller.run('cat', '/var/lib/hostnap/told').out
        return [json.loads(line) for line in text.splitlines()]

    def answers_ping(self, address: str) -> bool:
        """A real ping from the computer of the person."""
        return self.desk.run('ping', '-n', '-c', '1', '-W', '1', address).code == 0

    # --- when it goes wrong

    def keep_logs(self) -> None:
        """Everything goes into a folder, and the end of what matters most is shown."""
        self._logs.mkdir(parents=True, exist_ok=True)
        for name, lines, take in self._evidence():
            try:
                text = take()
            except Exception as problem:        # one that is missing must not hide the others
                text = f'cannot be read: {problem}'
            (self._logs / name).write_text(text, encoding='utf-8')
            if lines:
                self.say(f'--- {name}, the end of it\n' + '\n'.join(text.splitlines()[-lines:]))
        self.say(f'All of it is in {self._logs}')

    def _evidence(self) -> Iterator[tuple[str, int, Callable[[], str]]]:
        controller, cluster = self.controller, self.cluster
        yield 'configuration.toml', 0, lambda: controller.run('cat', '/etc/hostnap/hostnap.toml').text
        yield 'status.json', 0, lambda: controller.run('hostnap', '--json', 'status').text
        yield 'why.txt', 30, lambda: controller.run('hostnap', 'why').text
        yield 'events.txt', 40, lambda: controller.run('hostnap', 'events', '--limit', '200').text
        yield 'journal.txt', 60, lambda: controller.run('journalctl', '--no-pager', '-u', 'hostnapd').text
        yield 'controller-journal.txt', 0, lambda: controller.run('journalctl', '--no-pager').text
        yield 'desk-journal.txt', 0, lambda: self.desk.run('journalctl', '--no-pager').text
        yield 'cluster.json', 0, lambda: json.dumps(cluster.state(), indent=1)
        yield 'cluster-ledger.txt', 40, lambda: '\n'.join(
            f'{time.strftime("%H:%M:%S", time.gmtime(entry["at"]))} {entry["actor"]} {entry["what"]} '
            f'{entry["subject"]} {entry["detail"] or ""}' for entry in cluster.state()['ledger'])
        yield 'cluster-output.txt', 10, lambda: docker('logs', cluster.name).text


@contextmanager
def tidy(run_id: str) -> Iterator[None]:
    """Whatever this run has made is gone afterwards, also after a failure or Ctrl-C."""
    try:
        yield
    finally:
        remove_all(f'{LABEL}={run_id}')


def remove_all(label: str) -> None:
    for kind, find, remove in (
            ('container', ('ps', '--all', '--quiet'), ('rm', '--force', '--volumes')),
            ('network', ('network', 'ls', '--quiet'), ('network', 'rm')),
            ('image', ('image', 'ls', '--quiet'), ('image', 'rm', '--force'))):
        found = set(docker(*find, '--filter', f'label={label}').out.split())
        if found:
            done = docker(*remove, *found)
            if done.code != 0:
                print(f'Docker did not remove every {kind}: {done.err}', file=sys.stderr)
