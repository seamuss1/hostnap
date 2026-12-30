"""``hostnap.remote`` and connections that fail, against a real SSH server.

What matters is one word, ``sent``. If it is false, nothing was started, and hostnap may try again. If
it is true, nobody knows, and ``look`` has to find out.
"""
from __future__ import annotations

import contextlib
import socket
import subprocess
import threading
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from machines import KEY, KNOWN_HOSTS, TARGET, RealMachine, Work, as_root, outside

from hostnap.model import Unavailable
from hostnap.remote import Handle, RemoteHost, RunState, unit_name
from hostnap.system import ProcessRunner

LIMITS = {'max_runtime_s': 60.0, 'stop_timeout_s': 1.0}


PATIENT = '/etc/ssh/sshd_config.d/patient.conf'


def setUpModule() -> None:
    """The server must bear many connections that go wrong. That it usually does not has its own test."""
    as_root(f'''echo "MaxStartups 200" > {PATIENT}
        if sshd -T | grep -q persourcepenalties; then echo "PerSourcePenalties no" >> {PATIENT}; fi''')
    reload_server()


def reload_server() -> None:
    as_root('systemctl restart ssh')


def target(**changes: object) -> RemoteHost:
    return RemoteHost(ProcessRunner(), replace(TARGET, **changes))     # type: ignore[arg-type]


def new_key(name: str) -> str:
    path = Path('/contract', name)
    if not path.exists():
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', path], check=True)
    return str(path)


class Refused(unittest.TestCase):
    """Connections that never got as far as to a command."""

    def failure(self, name: str, **changes: object) -> Unavailable:
        with self.assertRaises(Unavailable) as caught:
            target(**changes).start_command(name, ['true'], **LIMITS)
        self.assertIs(target().look(Handle(unit_name(name))).state, RunState.ABSENT)
        return caught.exception

    def test_the_machine_has_another_key(self) -> None:
        kind, key, *_ = Path(f'{new_key("other")}.pub').read_text().split()
        Path('/contract/changed').write_text(f'target {kind} {key}\n')
        found = self.failure('changed-key', known_hosts_file='/contract/changed')
        self.assertEqual((found.sent, found.code), (False, 'pin_mismatch'))
        self.assertIn('not the confirmed one', str(found))

    def test_the_key_of_the_machine_was_never_confirmed(self) -> None:
        found = self.failure('unknown-key', known_hosts_file='/contract/no-such-file')
        self.assertEqual((found.sent, found.code), (False, 'pin_mismatch'))
        self.assertIn('not confirmed yet', str(found))
        self.assertFalse(Path('/contract/no-such-file').exists(), 'a key is never learned')

    def test_the_login_is_refused(self) -> None:
        Path('/contract/broken').write_text('no key\n')
        Path('/contract/broken').chmod(0o600)
        for name, changes in (('user', {'user': 'nobody-here'}),
                              ('no-key', {'key_file': '/contract/missing'}),
                              ('other-key', {'key_file': new_key('stranger')}),
                              ('broken-key', {'key_file': '/contract/broken'})):
            with self.subTest(name):
                found = self.failure(f'refused-{name}', **changes)
                self.assertEqual((found.sent, found.code), (False, 'login_refused'))

    def test_nobody_listens(self) -> None:
        for name, changes in (('port', {'port': 2222}), ('name', {'address': 'nowhere'}),
                              ('address', {'address': '192.0.2.99'})):
            with self.subTest(name):
                found = self.failure(f'nobody-{name}', **changes)
                self.assertEqual((found.sent, found.code), (False, 'unreachable'))

    def test_a_server_that_has_had_enough_of_failed_logins(self) -> None:
        if 'persourcepenalties' not in as_root('sshd -T'):
            self.skipTest('this version does not do that')
        as_root(f'rm {PATIENT}')
        reload_server()
        with self.assertRaises(Unavailable) as caught:
            for _ in range(20):
                try:
                    target(key_file=new_key('stranger')).boot_id()
                except Unavailable as error:
                    if error.code != 'login_refused':
                        raise
        self.assertEqual(caught.exception.code, 'unreachable')
        self.assertIn('After failed logins', caught.exception.hint)
        for _ in range(60):     # also the good login has to wait
            with contextlib.suppress(Unavailable):
                target().boot_id()
                break
            time.sleep(1)
        setUpModule()

    def test_a_login_shell_that_talks(self) -> None:
        as_root('echo "echo Good morning" > /home/backup1/.bashrc')
        self.addCleanup(as_root, 'rm /home/backup1/.bashrc')
        with self.assertRaises(Unavailable) as caught:
            target(user='backup1').boot_id()
        self.assertIn('login shell', caught.exception.hint)


class Hanging(unittest.TestCase):
    """The machine answers the network and nothing else, as with a dying disk."""

    def test_a_start_while_the_machine_hangs(self) -> None:
        outside('pause')
        try:
            begun = time.monotonic()
            with self.assertRaises(Unavailable) as caught:
                target().start_command('hanging', ['true'], **LIMITS)
            self.assertLess(time.monotonic() - begun, TARGET.timeout_s + 2)
        finally:
            outside('unpause')
        self.assertFalse(caught.exception.sent)
        time.sleep(2)       # what the machine finds in its queue when it goes on
        self.assertIs(target().look(Handle('hostnap-hanging.service')).state, RunState.ABSENT)

    def test_a_run_that_was_only_frozen_goes_on(self) -> None:
        at = RealMachine('frozen')
        run = at.start(at.command(Work(4)))
        at.see(run, RunState.RUNNING)
        outside('pause')
        try:
            with self.assertRaises(Unavailable):
                at.host.look(run)
        finally:
            outside('unpause')
        at.settle(run)
        at.see(run, RunState.ENDED, 'success', 0)
        self.assertEqual(at.runs(), 1)


class Wire:
    """A connection to the target that fails after so many bytes in one direction. From then on nothing
    passes in either direction. If it is ``loud`` both sides hear of it, otherwise only silence."""

    def __init__(self, up: int | None = None, down: int | None = None, *, loud: bool = True) -> None:
        self._limit = {'up': up, 'down': down}
        self._loud = loud
        self._broken = threading.Event()
        self.passed = {'up': 0, 'down': 0}
        self._listener = socket.create_server(('127.0.0.1', 0))
        self.port = int(self._listener.getsockname()[1])
        self._thread = threading.Thread(target=self._serve)
        self._thread.start()

    def __enter__(self) -> Wire:
        return self

    def __exit__(self, *_: object) -> None:
        self._thread.join()
        self._listener.close()

    def _serve(self) -> None:
        near, _ = self._listener.accept()
        far = socket.create_connection((TARGET.address, 22))
        with near, far:
            copies = [threading.Thread(target=self._copy, args=way)
                      for way in (('up', near, far), ('down', far, near))]
            for copy in copies:
                copy.start()
            if self._limit != {'up': None, 'down': None}:
                while any(copy.is_alive() for copy in copies) and not self._broken.wait(0.05):
                    pass
                if self._broken.is_set() and self._loud:
                    for end in (near, far):
                        with contextlib.suppress(OSError):
                            end.shutdown(socket.SHUT_RDWR)
            for copy in copies:
                copy.join()

    def _copy(self, way: str, source: socket.socket, sink: socket.socket) -> None:
        limit = self._limit[way]
        with contextlib.suppress(OSError):
            while data := source.recv(65536):       # also when broken: ssh itself gives up in the end
                if limit is not None and self.passed[way] + len(data) >= limit:
                    data = data[:max(0, limit - self.passed[way])]
                    sink.sendall(data)
                    self._broken.set()
                if not self._broken.is_set():
                    sink.sendall(data)
                    self.passed[way] += len(data)
            if way == 'up' or not self._broken.is_set():
                sink.shutdown(socket.SHUT_WR)

    def host(self) -> RemoteHost:
        """The target through this wire. The key of the machine is the same."""
        known = Path(f'/contract/known-{self.port}')
        known.write_text(Path(KNOWN_HOSTS).read_text().replace('target ', f'[127.0.0.1]:{self.port} '))
        return target(address='127.0.0.1', port=self.port, known_hosts_file=str(known))


class CutAtEveryMoment(unittest.TestCase):
    """A start whose connection fails at one of many moments, of a command and of a service."""

    def sweep(self, name: str, start: Callable[[RemoteHost, str, str], Handle], steps: int,
              *, loud: bool) -> None:
        with Wire() as whole:
            start(whole.host(), f'{name}-whole', 'whole')
        # The command and its answer are in the last few hundred bytes.
        cuts = [{way: at} for way, total in whole.passed.items()
                for at in {*(total * step // steps for step in range(steps + 1)),
                           *(total - left for left in (1, 40, 80, 120, 160, 240, 320))}]
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda cut: self.one(name, start, cut, loud), cuts))
        self.assertIn((True, 0), results, 'no cut came before the start')
        self.assertIn((True, 1), results, 'no answer to a start got lost')

    def one(self, name: str, start: Callable[[RemoteHost, str, str], Handle], cut: dict[str, int],
            loud: bool) -> tuple[bool | None, int]:
        way, at = next(iter(cut.items()))
        attempt = f'{name}-{way}-{at}'
        sent: bool | None = None
        handle = None
        with Wire(**cut, loud=loud) as wire:
            try:
                handle = start(wire.host(), attempt, attempt)
            except Unavailable as error:
                sent = error.sent
        time.sleep(2)           # the machine may only now begin with what it has received
        found = target().look(Handle(unit_name(attempt)))
        ran = int(as_root(f'cat /var/tmp/cut/{attempt} 2>/dev/null | wc -l'))
        where = f'{attempt}: sent={sent}, {found}, {ran} runs'
        with self.subTest(where):
            self.assertEqual(ran, 0 if found.state is RunState.ABSENT else 1)
            if sent is False:
                self.assertEqual(ran, 0)
            if handle is not None:
                self.assertEqual((handle.boot_id, ran), (found.boot_id, 1))
            if sent and ran:        # nobody should start it again, but it would do no harm
                self.assertEqual(start(target(), attempt, attempt).boot_id, found.boot_id)
                self.assertEqual(int(as_root(f'wc -l < /var/tmp/cut/{attempt}')), 1)
        return sent, ran

    def setUp(self) -> None:
        as_root('mkdir -p /var/tmp/cut')

    @staticmethod
    def command(host: RemoteHost, attempt: str, mark: str) -> Handle:
        return host.start_command(attempt, ['sh', '-c', f'echo x >> /var/tmp/cut/{mark}'], **LIMITS)

    @staticmethod
    def service(host: RemoteHost, attempt: str, mark: str) -> Handle:
        return host.start_service(attempt, f'cut@{mark}.service', **LIMITS)

    def test_the_connection_is_closed(self) -> None:
        self.sweep('closed', self.command, 24, loud=True)

    def test_the_connection_falls_silent(self) -> None:
        self.sweep('silent', self.command, 12, loud=False)

    def test_a_service(self) -> None:
        RealMachine.unit_file('cut@.service', '[Service]\nType=oneshot\n'
                              'ExecStart=/bin/sh -c "echo x >> /var/tmp/cut/%i"\n')
        self.sweep('service', self.service, 24, loud=True)


class Asking(unittest.TestCase):
    def test_a_question_gives_its_answer_whatever_its_exit_status(self) -> None:
        found = target().ask('echo here; echo there >&2; exit 3')
        self.assertEqual((found.code, found.out, found.err), (3, 'here\n', 'there\n'))

    def test_the_login_works_with_the_key_alone(self) -> None:
        self.assertRegex(target().boot_id(), '^[0-9a-f]{32}$')
        self.assertTrue(Path(KEY).exists())


if __name__ == '__main__':
    unittest.main()
