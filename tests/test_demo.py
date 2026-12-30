"""``hostnap simulate``: the story is true, keeps to the promises, and fits any configuration."""
from __future__ import annotations

import gc
import os
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import warnings
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest import mock

from hostnap.client import Client, NotReachable, Status
from hostnap.config import CommandPower, Config, load, parse
from hostnap.model import HostnapError, Phase, Refused
from hostnap.sim import demo

EXAMPLES = Path(__file__).parent.parent / 'examples'


def quick(config: Config) -> Config:
    """The same configuration with fewer looks at the host: that is what costs time."""
    host = config.host
    return replace(config, controller=replace(config.controller, check_every_s=300.0, step_every_s=20.0),
                   host=replace(host, sleep=replace(host.sleep, sample_max_age_s=700.0)))


def tell(trouble: str = '', config: Config | None = None, days: int = 1) -> tuple[demo.Outcome, str]:
    found = demo.run(quick(config or demo.example()), days, trouble)
    return found, '\n'.join(f'{"! " if line.alert else ""}{line.text}' for line in found.diary)


class Story(unittest.TestCase):
    def setUp(self) -> None:
        self.worlds: list[demo.World] = []

        def world_for(config: Config, build: Callable[[Config], demo.World] = demo.world_for) -> demo.World:
            self.worlds.append(build(config))
            return self.worlds[-1]
        watched = mock.patch.object(demo, 'world_for', world_for)
        watched.start()
        self.addCleanup(watched.stop)

    def off_s(self, until: float) -> float:
        """How long the host was really off, from the ledger of the world."""
        total, since = 0.0, None
        for entry in self.worlds[-1].ledger:
            if entry.what == 'host.off' or (entry.what == 'mains.cut' and since is None):
                since = entry.at if since is None else since
            elif entry.what == 'host.on' and entry.detail.get('effective') and since is not None:
                total, since = total + entry.at - since, None
        return total + (0.0 if since is None else until - since)

    def check_numbers(self, found: demo.Outcome) -> None:
        # A change is noticed at the next look, which may be a minute later.
        self.assertAlmostEqual(found.asleep_s + found.outage_s, self.off_s(found.until),
                               delta=60 * (found.sleeps + 1))
        watts = self.worlds[-1].plug or demo.Plug()
        rest_s = self.worlds[-1].now - found.since - found.outage_s
        self.assertAlmostEqual(found.kwh_always_on * 3.6e6, rest_s * watts.watts_on,
                               delta=60 * watts.watts_on)
        used = (rest_s - found.asleep_s) * watts.watts_on + found.asleep_s * watts.watts_off
        starting = (found.sleeps + 3) * 60.0 * (watts.watts_boot - watts.watts_on)
        self.assertGreaterEqual(found.kwh * 3.6e6, used - 1)
        self.assertLessEqual(found.kwh * 3.6e6, used + starting)

    def test_an_ordinary_day(self) -> None:
        heard: list[demo.Line] = []
        found = demo.run(quick(demo.example()), 1, tell=heard.append)
        self.check_numbers(found)
        self.assertEqual(found.outage_s, 0)
        text = '\n'.join(line.text for line in heard)
        self.assertEqual(tuple(heard), found.diary)
        self.assertEqual((found.broken, found.gaps, found.alerts), ((), (), 0))
        self.assertTrue(found.armed)
        self.assertGreaterEqual(found.sleeps, 4)
        self.assertGreater(found.asleep_s, 16 * 3600)
        self.assertLess(found.kwh, found.kwh_always_on / 2)
        self.assertEqual([line.at for line in heard], sorted(line.at for line in heard))
        order = [text.index(part) for part in (
            'only observes', 'would have gone to sleep', 'runs "hostnap drill"', 'The drill passed',
            'ann arms', 'goes to sleep.', 'Somebody uses media', 'All 4 backups were made')]
        self.assertEqual(order, sorted(order))
        self.assertLess(text.index('ann arms'), text.index('and goes to sleep'))

    def test_a_guest_that_refuses_is_not_forced(self) -> None:
        found, text = tell('refusing-guest')
        self.assertEqual((found.broken, found.gaps), ((), ()))
        self.assertIn('! titan could not go to sleep: media (4001) did not shut down in time.', text)

    def test_a_lying_bmc_is_caught_and_hostnap_stays_on_the_safe_side(self) -> None:
        found, text = tell('lying-bmc')
        self.assertEqual((found.broken, found.gaps), ((), ()))
        self.assertIn('! The BMC said the host was off while it was running', text)
        self.assertEqual(text.count('The drill passed'), 2)     # the second after the repair

    def test_a_host_that_does_not_wake_is_reported(self) -> None:
        found, text = tell('no-wake')
        self.assertEqual((found.broken, found.gaps), ((), ()))
        self.assertIn('! titan did not wake up within 10 minutes.', text)
        self.assertIn('Whoever wanted to use media has given up.', text)
        after = text[text.index('The owner has found the cause'):]
        self.assertIn('All 4 backups were made', after)         # hostnap has gone on trying
        self.check_numbers(found)
        failed = next(line.at for line in found.diary if 'did not wake up' in line.text)
        repaired = next(line.at for line in found.diary if 'has found the cause' in line.text)
        back = next(one.at for one in self.worlds[-1].ledger
                    if one.what == 'host.on' and one.detail.get('effective') and one.at >= repaired)
        self.assertAlmostEqual(found.outage_s, back - failed, delta=120)

    def test_a_backup_without_a_file_is_no_backup(self) -> None:
        found, text = tell('lost-backup')
        self.assertEqual((found.broken, found.gaps), ((), ()))
        self.assertIn('there is no new backup in the storage', text)
        self.assertRegex(text, r'! The backup window .* 2 of 4 backups made')

    def test_a_power_cut_needs_nobody_afterwards(self) -> None:
        found, text = tell('power-cut')
        self.assertEqual((found.broken, found.gaps), ((), ()))
        after = text[text.index('The power is back'):]
        self.assertIn('and goes to sleep', after)
        self.assertIn('All 4 backups were made', after)
        self.assertAlmostEqual(found.outage_s, demo.POWER_CUT_S, delta=60)

    def test_a_broken_promise_is_not_hidden(self) -> None:
        def force(world: demo.World, host: object) -> str:
            world.violate('guest_forced', 'media was forced off')
            return ''
        with mock.patch.dict(demo.TROUBLES, {'power-cut': demo.Trouble('x', force, force)}), \
                mock.patch.object(demo, 'DAY', 4 * demo.HOUR):
            found, _ = tell('power-cut')
        self.assertIn('media was forced off', found.broken)


class OwnConfiguration(unittest.TestCase):
    def setUp(self) -> None:
        # The morning, and the evening with a guest.
        shorter = mock.patch.object(demo, 'DAY', 14 * demo.HOUR)
        shorter.start()
        self.addCleanup(shorter.stop)

    def test_the_examples(self) -> None:
        for name in ('wake-on-lan', 'gpu-sharing-redfish', 'cluster-ipmi-backup'):
            with self.subTest(name=name):
                found, text = tell(config=load(EXAMPLES / f'{name}.toml'))
                self.assertEqual((found.broken, found.gaps, found.alerts), ((), (), 0), text)
                self.assertTrue(found.armed, text)
                self.assertGreater(found.asleep_s, 6 * 3600, text)

    def test_power_and_checks_by_own_programs(self) -> None:
        text = demo.EXAMPLE.format(
            zone='UTC', controller='', host='192.0.2.20', member='192.0.2.20', fingerprint='00' * 32,
            bmc='192.0.2.21', nas='192.0.2.51', folder='/etc/hostnap', power='', idle='30m', sleep='',
            backup_at='02:30',
            more='[[host.check]]\nname = "queue"\ncommand = ["/usr/local/bin/queue"]\n')
        config = parse(text)
        power = CommandPower(turn_on=('/usr/local/bin/titan', 'on'), read=('/usr/local/bin/titan', 'state'))
        found, diary = tell(config=replace(config, host=replace(config.host, power=power)))
        self.assertEqual((found.broken, found.gaps, found.alerts, found.armed), ((), (), 0, True), diary)

    def test_what_cannot_be_shown_is_refused_with_the_reason(self) -> None:
        config = load(EXAMPLES / 'wake-on-lan.toml')
        for days, trouble, words in ((1, 'lying-bmc', 'no management controller'),
                                     (1, 'lost-backup', 'no backup of the kind'), (0, '', 'from 1 to 31'),
                                     (32, '', 'from 1 to 31')):
            with self.subTest(trouble=trouble), self.assertRaisesRegex(Refused, words):
                demo.run(config, days, trouble)


class Served(unittest.TestCase):
    """The real daemon as a process of its own, against the simulated machines on real sockets."""

    def until(self, look: Callable[[], Status | None]) -> Status:
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if (found := look()) is not None:
                return found
            time.sleep(0.1)
        self.fail('this never happened')

    def test_an_address_in_use_is_an_error_and_not_a_wait_for_ever(self) -> None:
        said: list[str] = []

        def try_it() -> None:
            try:
                with tempfile.TemporaryDirectory() as name, demo.serve(Path(name)):
                    said.append('started')
            except HostnapError as error:
                said.append(f'{error} {error.hint}')
        with socket.create_server(('127.0.2.10', 8006)), warnings.catch_warnings():
            warnings.simplefilter('ignore', ResourceWarning)    # what was open already is left open
            trial = threading.Thread(target=try_it, daemon=True)
            trial.start()
            trial.join(10)
            gc.collect()
        self.assertEqual(len(said), 1, 'it waits for ever')
        self.assertIn('Address already in use', said[0])
        self.assertIn('Look whether another simulation still runs', said[0])

    def test_an_error_while_it_runs_is_not_blamed_on_the_addresses(self) -> None:
        with tempfile.TemporaryDirectory() as name, self.assertRaises(BrokenPipeError), \
                demo.serve(Path(name)):
            raise BrokenPipeError

    def test_the_real_check_finds_no_problem_with_it(self) -> None:
        """The stand-ins have to be found: nobody answers the real ssh at these addresses."""
        with tempfile.TemporaryDirectory() as name, demo.serve(Path(name)) as served:
            done = subprocess.run([served.checker], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('The SSH login on nas works.', done.stdout)
        self.assertNotIn('could not be checked.', done.stdout)

    def test_the_real_daemon_runs_against_it(self) -> None:
        with tempfile.TemporaryDirectory() as name, demo.serve(Path(name)) as served:
            for file in ('proxmox-token', 'ipmi-password', 'ssh-key'):
                self.assertEqual(stat.S_IMODE((served.folder / file).stat().st_mode), 0o600)
            client = Client(served.socket)

            def look() -> Status | None:
                try:
                    found = client.status()
                except NotReachable:
                    return None
                return found if found.phase is Phase.AWAKE and found.guests else None
            with subprocess.Popen([served.starter], stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, 'PYTHONPATH': ''}) as daemon:
                try:
                    found = self.until(look)
                finally:
                    daemon.send_signal(signal.SIGTERM)
                    log = daemon.communicate(timeout=30)[1]
            self.assertEqual(daemon.returncode, 0, log)
            assert found.next_wake is not None
            self.assertGreater(found.next_wake.at - found.now, 11 * 3600)    # so there is time to try things
            self.assertEqual({guest.name for guest in found.guests}, {'media', 'desktop', 'nas'})
            self.assertEqual([one for one in found.power.sources if one.state != 'on'], [], log)


if __name__ == '__main__':
    unittest.main()
