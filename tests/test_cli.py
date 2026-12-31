"""The ``hostnap`` command: exit codes, one JSON document for everything, and commands that say
"done" only when it is true.

``Lab`` is a whole hostnap in this process, with its real API on a socket and a simulated host. Time
passes only while the command waits.
"""
from __future__ import annotations

import argparse
import errno
import io
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest import mock

from hostnap import cli, holds
from hostnap.api import ApiLimits, ApiServer
from hostnap.claims import ClaimRequest, ClaimStatus, Effect
from hostnap.client import (
    Client,
    DrillStatus,
    EventPage,
    NotReachable,
    SleepStatus,
    Status,
)
from hostnap.config import ApiConfig
from hostnap.doctor import Checkup, Finding, Level
from hostnap.holds import DemandState
from hostnap.model import BadConfig, Claim, Demand, HostnapError, Lease, Mode, Phase, Refused, Unavailable
from hostnap.ports import Finished
from hostnap.sim import demo
from hostnap.sim.controller import simulate
from hostnap.wiring import App, assemble, simulated_ports
from tests.test_render import NOW
from tests.test_render import state as seen

MEMORY = Path('/dev/shm')
NOBODY = '/nowhere/api.sock'
EXAMPLE = Path(__file__).parent.parent / 'examples' / 'wake-on-lan.toml'
SECRET = 'hunter2-hunter2'


class Time:
    """It passes only while the command waits, and it ends: what waits for ever fails."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now > 3600:
            raise AssertionError('this waits for ever')


class Typed(io.StringIO):
    """What somebody types, at a terminal or not."""

    def __init__(self, text: str = '', terminal: bool = False) -> None:
        super().__init__(text)
        self._terminal = terminal

    def isatty(self) -> bool:
        return self._terminal


@dataclass
class Ran:
    code: int
    out: str
    err: str

    @property
    def json(self) -> Any:
        return json.loads(self.out)


def hostnap(*argv: str, typed: Typed | None = None, environ: Mapping[str, str] | None = None,
            **outside: Any) -> Ran:
    out, err = io.StringIO(), io.StringIO()
    given = {'HOSTNAP_SERVER': NOBODY} if environ is None else environ
    time = Time()
    outside = {'sleep': time.sleep, 'monotonic': lambda: time.now, **outside}
    code = cli.main(argv, cli.Outside(out, err, typed or Typed(), given, **outside))
    return Ran(code, out.getvalue(), err.getvalue())


class Case(unittest.TestCase):
    def setUp(self) -> None:
        logging.getLogger('hostnap').setLevel(logging.CRITICAL)
        self.addCleanup(logging.getLogger('hostnap').setLevel, logging.NOTSET)
        folder = tempfile.TemporaryDirectory(dir=MEMORY if MEMORY.is_dir() else None)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)


class Lab(Case):
    def setUp(self) -> None:
        super().setUp()
        config = demo.example()
        # Fewer looks at the host, because they are what these tests spend their time on.
        config = replace(config, controller=replace(config.controller, step_every_s=20.0))
        self.world = demo.world_for(config)
        self.simulation = simulate(self.world)
        self.simulation.runner.programs['ip'] = lambda *_: Finished(0, demo.ADDRESSES, '')
        self.ports = simulated_ports(self.simulation, config)
        self.app: App = assemble(config, self.ports, state_dir=self.folder)
        self.addCleanup(self.app.close)
        self.socket = self.folder / 'api.sock'
        server = ApiServer(self.app, ApiConfig(socket=self.socket), limits=ApiLimits(status_s=0.0))
        server.start()
        self.addCleanup(server.stop)
        self.wishes: list[Callable[[], object]] = []    # done one by one, each time the command waits
        self.latest = self.world.now + 3 * 86400
        self.pass_time(60)

    def pass_time(self, seconds: float) -> None:
        if self.wishes:
            self.wishes.pop(0)()
        end = self.world.now + seconds
        self.assertLess(end, self.latest, 'this waits for ever')
        while self.world.now < end:
            self.app.panel.refresh()
            delay_s = min(self.app.engine.tick(), 60.0)
            self.world.advance(min(delay_s, max(0.1, end - self.world.now)))

    def run_cli(self, *argv: str, typed: Typed | None = None,
                environ: Mapping[str, str] | None = None) -> Ran:
        return hostnap(*argv, typed=typed, environ={'HOSTNAP_SERVER': str(self.socket), **(environ or {})},
                       sleep=lambda seconds: self.pass_time(max(seconds, 30.0)), now=lambda: self.world.now,
                       monotonic=lambda: self.world.now, ports=lambda: self.ports)

    @property
    def phase(self) -> Phase:
        return self.app.engine.snapshot.phase

    def arm(self) -> None:
        self.assertEqual(self.run_cli('drill', '--confirm', 'titan').code, 0)
        while self.app.engine.snapshot.virtual_sleep is None:
            self.pass_time(600)
        ran = self.run_cli('arm', '--confirm', 'titan')
        self.assertEqual(ran.code, 0, ran.err)


class DrillAndArming(Lab):
    def test_the_drill_explains_asks_and_reports(self) -> None:
        ran = self.run_cli('drill', typed=Typed('titan\n', terminal=True))
        self.assertEqual(ran.code, 0, ran.out + ran.err)
        explained, _, happened = ran.out.partition('The drill is under way.')
        self.assertRegex(explained, r'(?s)shuts? down.*media, nas.*wakes titan')
        self.assertIn('Type the name of the host (titan)', ran.err)
        parts = [happened.index(part) for part in ('nas (4101) has shut down', 'titan is off after',
                                                   'The drill wakes titan', 'The drill passed.')]
        self.assertEqual(parts, sorted(parts))
        self.assertEqual(self.world.host.boots, 2)
        self.assertEqual(self.world.violations, [])

    def test_a_wrong_name_and_nobody_to_ask_change_nothing(self) -> None:
        for argv, typed in ((('drill',), Typed('atlas\n', terminal=True)),
                            (('drill',), Typed('', terminal=True)),
                            (('drill',), Typed('titan\n')), (('drill', '--confirm', 'atlas'), Typed()),
                            (('arm', '--confirm', ''), Typed())):
            with self.subTest(argv=argv):
                ran = self.run_cli(*argv, typed=typed)
                self.assertEqual(ran.code, 2)
                self.assertNotIn('under way', ran.out)
        self.assertIn('which is titan. Nothing was done.', self.run_cli('drill', '--confirm', 'atlas').err)
        self.pass_time(600)
        self.assertIsNone(self.app.engine.snapshot.drill)

    def test_a_hostnap_that_may_run_on_the_host_itself_neither_drills_nor_arms(self) -> None:
        """It would go off with the host, and nobody would be left to wake it."""
        self.arm()
        self.assertEqual(self.run_cli('disarm').code, 0)
        ours = f'[{{"link_type": "ether", "address": "00:00:5E:00:53:05", "addr_info": ' \
            f'[{{"local": "{self.world.host.address}", "prefixlen": 24}}]}}]'
        for out, insists, words in (
                (ours, False, 'This machine runs on titan itself: it has the address 192.0.2.20 of titan.'),
                (ours, True, 'This machine runs on titan itself'),      # and no option helps
                (None, False, 'Not known: the addresses of this machine. Nothing was done.')):
            self.simulation.runner.programs['ip'] = \
                lambda *_, out=out: Finished(1, '', '') if out is None else Finished(0, out, '')
            for command in ('drill', 'arm'):
                with self.subTest(command, words=words):
                    ran = self.run_cli(command, '--confirm', 'titan',
                                       *(['--confirm-other-machine'] if insists else []))
                    self.assertEqual(ran.code, 2)
                    self.assertIn(words, ran.err)
                    self.assertEqual('--confirm-other-machine' in ran.err, out is None)
        self.assertEqual((self.world.host.boots, self.app.engine.snapshot.mode), (2, Mode.OBSERVE))
        ran = self.run_cli('arm', '--confirm', 'titan', '--confirm-other-machine')
        self.assertEqual(ran.code, 0, ran.err)

    def test_arming_while_the_host_is_asleep_needs_no_overruling(self) -> None:
        """Nothing can be compared with a host that is off, but hostnap is still there."""
        self.arm()
        self.assertEqual(self.run_cli('sleep', '--wait').code, 0)
        self.assertEqual(self.run_cli('disarm').code, 0)
        self.pass_time(600)
        self.assertIs(self.phase, Phase.ASLEEP)
        ran = self.run_cli('drill', '--confirm', 'titan')
        self.assertEqual(ran.code, 2)
        self.assertIn('titan is not awake', ran.err)
        ran = self.run_cli('arm', '--confirm', 'titan')
        self.assertEqual(ran.code, 0, ran.err)

    def test_a_second_drill_hears_of_the_first_one(self) -> None:
        said: dict[Phase, str] = {}

        def again() -> None:
            phase = self.phase
            ran = self.run_cli('drill', '--confirm', 'titan')
            self.assertEqual(ran.code, 2)
            said[phase] = ran.err
        self.wishes = [again] * 40
        self.assertEqual(self.run_cli('drill', '--confirm', 'titan').code, 0)
        self.wishes = []
        self.assertIn(Phase.ASLEEP, said)
        for phase, text in said.items():
            self.assertIn('A drill is under way already.', text, phase)

    def test_ctrl_c_while_hostnap_still_looks_does_not_promise_that_nothing_happened(self) -> None:
        for command in ('drill', 'arm'):
            with self.subTest(command), \
                    mock.patch(f'hostnap.client.Client.{command}', side_effect=KeyboardInterrupt):
                ran = self.run_cli(command, '--confirm', 'titan')
                self.assertEqual(ran.code, 130)
                self.assertIn('"hostnap status" shows whether', ran.err)

    def test_the_status_right_after_arming_says_armed(self) -> None:
        """The engine learns it with its next look, but whoever asks now wants to know whether it worked."""
        self.arm()
        self.assertIs(self.app.engine.snapshot.mode, Mode.OBSERVE)      # it has not looked yet
        self.assertEqual(self.run_cli('status', '--json').json['mode'], 'armed')
        text = self.run_cli('status').out
        self.assertNotIn('OBSERVE', text)
        self.assertNotIn('If hostnap were armed', text)
        self.assertIn('not yet; 30 minutes are needed', text)
        self.assertEqual(self.run_cli('disarm').code, 0)
        self.assertIn('OBSERVE', self.run_cli('why').out)

    def test_a_drill_that_fails_says_what_to_do(self) -> None:
        assert self.world.bmc is not None
        self.world.bmc.ignores = ('on',)
        ran = self.run_cli('drill', '--confirm', 'titan', '--json')
        self.assertEqual((ran.code, ran.json['state']), (1, 'failed'))
        self.assertIn('titan did not', ran.json['note'])
        self.world.bmc.ignores = ()

    def test_a_drill_that_ends_before_the_host_goes_off_takes_nothing_away(self) -> None:
        self.arm()
        self.world.guests[4001].ignores_shutdown = True
        ran = self.run_cli('drill', '--confirm', 'titan')
        self.assertEqual(ran.code, 1)
        self.assertIn('the drill that passed before it still counts', ran.out)
        self.assertNotIn('will not switch titan off by itself', ran.out)
        self.assertEqual(self.run_cli('disarm').code, 0)
        self.assertIn('then run "hostnap arm"', self.run_cli('status').out)
        ran = self.run_cli('arm', '--confirm', 'titan')
        self.assertEqual(ran.code, 0, ran.err)

    def test_arming_is_refused_until_it_is_earned(self) -> None:
        ran = self.run_cli('arm', '--confirm', 'titan')
        self.assertEqual(ran.code, 2)
        self.assertIn('hostnap drill', ran.err)
        self.assertIs(self.app.engine.snapshot.mode, Mode.OBSERVE)


class SleepingAndWaking(Lab):
    def test_from_sleep_to_wake(self) -> None:
        self.assertEqual(self.run_cli('sleep').code, 2)     # not while it only observes
        self.arm()
        ran = self.run_cli('sleep', '--wait')
        self.assertEqual((ran.code, self.phase), (0, Phase.ASLEEP), ran.out + ran.err)
        self.assertTrue(ran.out.rstrip().endswith('titan is asleep.'))
        self.assertIn('titan has been asleep since', self.run_cli('status').out)

        paused = self.run_cli('pause', '1h')
        self.assertEqual(paused.code, 1)            # somebody counts on the host being there
        self.assertIn('does not wake it', paused.out)
        self.assertEqual(self.run_cli('resume').code, 0)

        ran = self.run_cli('wake', '--wait')
        self.assertEqual(ran.code, 0, ran.out + ran.err)
        self.assertTrue(self.world.host_ready)
        self.assertTrue(ran.out.rstrip().endswith('titan is ready.'))

        self.pass_time(1200)        # the wake keeps it on for a while
        ran = self.run_cli('sleep', '--wait')       # the answer to the first request is not one to this
        self.assertEqual((ran.code, self.phase), (0, Phase.ASLEEP), ran.out + ran.err)

    def test_a_wake_that_fails_is_no_success(self) -> None:
        self.arm()
        self.assertEqual(self.run_cli('sleep', '--wait').code, 0)
        assert self.world.bmc is not None
        self.world.bmc.ignores = ('on',)
        ran = self.run_cli('wake', '--wait', '--give-up-after', '15m')
        self.assertEqual(ran.code, 1)
        self.assertIn('titan did not wake up. titan did not switch on.', ran.out)

    def test_sleep_tells_what_speaks_against_it(self) -> None:
        self.arm()
        with self.app.store.tx() as tx:
            holds.acquire(tx, 'ada', 'copying disks', 7200)
        self.pass_time(60)
        ran = self.run_cli('sleep')
        self.assertEqual(ran.code, 1)       # hostnap does not wait until ada is done
        self.assertIn('titan does not go to sleep. ada keeps the host on: copying disks', ran.out)
        request = self.app.engine.snapshot.sleep_request
        self.assertEqual(request and request.state, 'refused')
        ran = self.run_cli('sleep', '--wait')
        self.assertEqual((ran.code, self.phase), (1, Phase.AWAKE))
        self.assertIn('titan did not go to sleep', ran.out)

    def test_sleep_without_waiting_ends_once_it_is_accepted(self) -> None:
        self.arm()
        self.pass_time(600)
        ran = self.run_cli('sleep')
        self.assertEqual(ran.code, 0)
        self.assertIn('titan goes to sleep now.', ran.out)
        self.assertIn(self.phase, (Phase.DRAINING, Phase.POWERING_OFF))

    def test_a_pause_without_an_end(self) -> None:
        ran = self.run_cli('pause', '--until-resumed', '--json')
        self.assertIsNone(ran.json['lease']['expires'])
        self.pass_time(4 * 3600)
        self.assertIn('until you run "hostnap resume"', self.run_cli('pause', '--until-resumed').out)
        with self.app.store.read() as tx:
            self.assertEqual([one.expires for one in holds.live_leases(tx)], [None])

    def test_during_a_drill_the_status_does_not_deny_it(self) -> None:
        said: list[str] = []
        look = lambda: said.append(self.run_cli('status').out)      # noqa: E731
        self.wishes = [look] * 40
        self.assertEqual(self.run_cli('drill', '--confirm', 'titan').code, 0)
        self.wishes = []
        off = [text for text in said if 'is off for a drill, which wakes it again' in text]
        self.assertTrue(off, said)
        for text in said:
            if 'under way.' in text:
                self.assertNotIn('will not switch anything off', text)
        self.assertFalse([text for text in said if 'It wakes at' in text])

    def test_ctrl_c_only_stops_watching(self) -> None:
        def ctrl_c() -> None:
            raise KeyboardInterrupt
        self.wishes = [ctrl_c]
        ran = self.run_cli('drill', '--confirm', 'titan')
        self.assertEqual(ran.code, 130)
        self.assertIn('The drill goes on', ran.err)
        self.assertNotIn('Traceback', ran.err)


class Asking(Lab):
    def test_every_question_gives_text_or_one_json_document(self) -> None:
        for argv in ('status', 'why', 'events', 'report', 'lease list', 'claim list', 'backup status',
                     'backup history', 'config show --running', 'wake', 'pause', 'resume', 'disarm',
                     'notify test',
                     'lease acquire 5m --reason x', 'claim acquire --gpu card0 --ttl 5m --reason x'):
            with self.subTest(argv=argv):
                self.assertTrue(self.run_cli(*argv.split()).out.strip())
                ran = self.run_cli(*argv.split(), '--json')
                self.assertEqual((ran.code, ran.err), (0, ''))
                self.assertIsInstance(ran.json, dict)
                self.assertEqual(self.run_cli('--json', *argv.split()).code, 0)     # in front as well

    def test_a_lease_from_taking_to_giving_back(self) -> None:
        taken = self.run_cli('lease', 'acquire', '2h', '--reason', 'copying', environ={'SUDO_USER': 'ada'})
        lease_id = re.findall(r'l-\w+', taken.out)[0]
        self.pass_time(60)
        self.assertIn('ada keeps the host on: copying', self.run_cli('why').out)
        self.assertEqual(self.run_cli('lease', 'renew', lease_id, '5h').code, 0)
        self.assertEqual(self.run_cli('lease', 'release', lease_id).code, 0)
        self.assertIn('There is no lease', self.run_cli('lease', 'list').out)
        ran = self.run_cli('lease', 'release', lease_id, '--json')
        self.assertEqual((ran.code, ran.json['error']['code']), (2, 'refused'))

    def test_waiting_for_a_card(self) -> None:
        argv = ('claim', 'acquire', '--gpu', 'card0', '--ttl', '1h', '--reason', 'render', '--wait', '--json')
        # The API holds the question back while the claim waits, and here no time passes meanwhile.
        with mock.patch.object(Client, 'find', lambda client, claim_id, wait_s=0.0, find=Client.find: find(
                client, claim_id)):
            ran = self.run_cli(*argv)
            self.assertEqual((ran.code, ran.json['claim']['state']), (0, 'granted'))
            second = self.run_cli(*argv, '--give-up-after', '5m')
            self.assertEqual((second.code, second.json['claim']['state']), (1, 'failed'))
        waiting = self.run_cli('claim', 'acquire', '--gpu', 'card0', '--ttl', '1h', '--reason', 'render')
        self.assertEqual(waiting.code, 0)
        self.assertIn('You are waiting for card0.', waiting.out)
        self.assertNotIn('You have', waiting.out)
        released = self.run_cli('claim', 'release', ran.json['claim']['id'])
        self.assertIn('card0 has been given back', released.out)

    def test_claim_release_cannot_confirm_a_missing_demand_record(self) -> None:
        acquired = self.run_cli('claim', 'acquire', '--gpu', 'card0', '--ttl', '1h',
                                '--reason', 'render', '--json')
        self.assertEqual(acquired.code, 0, acquired.err)
        claim = acquired.json['claim']
        self.assertIn(claim['state'], ('queued', 'preparing'))
        with self.app.store.tx() as tx:
            demand = tx.query_one('SELECT id FROM demands WHERE source = ?', f'claim:{claim["id"]}')
            self.assertIsNotNone(demand)
            tx.execute('DELETE FROM demands WHERE id = ?', demand['id'])

        released = self.run_cli('claim', 'release', claim['id'], '--json')
        self.assertEqual(released.code, 1, released.err)
        self.assertEqual(released.json['claim']['state'], 'released')
        self.assertEqual(released.json['given'], [{'effect': 'demand', 'state': 'unconfirmed'}])

    def test_backups_by_hand_wait_for_the_result(self) -> None:
        ran = self.run_cli('backup', 'run', 'nightly', '--wait')
        self.assertEqual(ran.code, 0, ran.out)
        self.assertIn('all backups made, 4 of 4', ran.out)
        for guest in self.world.guests.values():
            guest.backup_fault = 'error'
        ran = self.run_cli('backup', 'run', 'nightly', 'guests', '--wait', '--json')
        self.assertEqual((ran.code, ran.json['result']), (1, 'failed'))

    def test_following_events_ends_well_with_ctrl_c(self) -> None:
        def ctrl_c() -> None:
            raise KeyboardInterrupt

        def happen() -> None:
            with self.app.store.tx() as tx:
                holds.acquire(tx, 'ada', 'copying disks', 7200)
        self.wishes = [happen, lambda: None, ctrl_c]
        ran = self.run_cli('events', '--follow')
        self.assertEqual((ran.code, ran.err), (0, ''))
        self.assertEqual(ran.out.count('ada keeps the host on: copying disks'), 1)

    def test_the_support_bundle(self) -> None:
        file, output = self.folder / 'hostnap.toml', self.folder / 'report.tar.gz'
        file.write_text('[host]\nname = "titan"\n')
        with self.app.store.tx() as tx:
            lease = holds.acquire(tx, 'ada', 'private matter', 7200)
        argv = ('support-bundle', '--config', str(file), '--output', str(output))
        self.assertEqual(self.run_cli(*argv).code, 2)       # nobody there to agree
        self.assertEqual(self.run_cli(*argv, typed=Typed('n\n', terminal=True)).code, 1)
        self.assertFalse(output.exists())
        ran = self.run_cli(*argv, '--yes', '--json')
        self.assertEqual((ran.code, ran.json['written']), (0, str(output)), ran.err)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        with tarfile.open(output) as tar:
            files = [tar.extractfile(one) for one in tar if one.isfile()]
            content = b''.join(file.read() for file in files if file is not None)
        token = self.simulation.pve.tokens[0].secret
        for private in (lease.id, 'private matter', token, 'ada'):
            self.assertNotIn(private.encode(), content)
        self.assertEqual(self.run_cli(*argv, '--yes').code, 2)      # never over a file that is there


class FakeClient:
    """Answers what the test says, and remembers what it was asked. The last answer is repeated."""

    def __init__(self, *answers: Any, **by_name: Sequence[Any]) -> None:
        self.answers = list(answers)
        self.by_name = {name: list(some) for name, some in by_name.items()}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def call(*args: Any, **given: Any) -> Any:
            self.calls.append((name, args, given))
            answers = self.by_name.get(name, self.answers)
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return call


def ask(client: FakeClient, *argv: str) -> Ran:
    return hostnap(*argv, connect=lambda server, token: client)


class Truth(Case):
    """Success is said only of what has happened, and a refusal only if nothing has."""
    ASKED = SleepStatus('waiting', NOW, 'ada', '')
    MAY_NOT_READ = Refused('This token does not have the right "read".')

    def answered(self, state: str, note: str = '', **changes: Any) -> Status:
        request = SleepStatus(state, NOW, 'ada', note)
        return seen(**{'looked_at': NOW + 1, 'sleep_request': request, **changes})

    def test_sleep_repeats_what_hostnap_decides(self) -> None:
        old = seen(sleep_request=SleepStatus('done', NOW - 900, 'ada', ''))
        for request, code, words in (
                (('refused', 'media is in use.'), 1, 'titan does not go to sleep. media is in use.'),
                (('waiting', 'A backup runs.'), 0, 'within 15 minutes and nobody uses titan'),
                (('running',), 0, 'titan goes to sleep now.')):
            with self.subTest(request=request):
                client = FakeClient(sleep=[self.ASKED], status=[old, self.answered(*request)])
                ran = ask(client, 'sleep')
                self.assertEqual(ran.code, code)
                self.assertIn(words, ran.out)
                self.assertEqual('15 minutes' in ran.out, request[0] == 'waiting')

    def test_a_name_cannot_give_orders_to_the_terminal(self) -> None:
        note = 'media\x1b[2J is in use.'
        for argv in (['sleep'], ['sleep', '--wait']):
            client = FakeClient(sleep=[self.ASKED], status=[seen(), self.answered('waiting', note),
                                                            self.answered('refused', note)])
            ran = ask(client, *argv)
            self.assertIn('media', ran.out)
            self.assertNotIn('\x1b', ran.out)

    def test_no_decision_is_not_called_one(self) -> None:
        ran = ask(FakeClient(sleep=[self.ASKED], status=[seen()]), 'sleep')
        self.assertEqual((ran.code, ran.out), (0, 'The host was asked to go to sleep. "hostnap status" shows '
                                                  'what becomes of it.\n'))

    def test_a_look_that_failed_tells_nothing_about_this_request(self) -> None:
        """Its time is new, but everything else in it is from before."""
        failed = self.answered('done', looked_at=NOW - 60, failing=True, problem='The look failed.')
        client = FakeClient(sleep=[self.ASKED], status=[seen(), failed, self.answered('refused', 'No.')])
        self.assertEqual(ask(client, 'sleep', '--wait').code, 1)

        passed, broken = (DrillStatus(state, NOW, 'ada', 1, 1, '', 1.0, 1.0, False)
                          for state in ('passed', 'failed'))
        client = FakeClient(drill=[replace(passed, state='waiting')], events=[EventPage((), 1, False)],
                            status=[seen(), seen(at=NOW + 1, drill=passed),
                                    seen(looked_at=NOW + 2, drill=broken)])
        self.assertEqual(ask(client, 'drill', '--confirm', 'titan').code, 1)

    def test_a_token_that_may_not_read(self) -> None:
        client = FakeClient(self.MAY_NOT_READ, sleep=[self.ASKED], backup_run=['w'])
        ran = ask(client, 'sleep')      # it has been accepted, so this is no refusal
        self.assertEqual(ran.code, 0, ran.err)
        self.assertEqual(ask(client, 'backup', 'run', 'nightly').code, 0)
        client.calls.clear()
        self.assertEqual(ask(client, 'sleep', '--wait').code, 2)
        self.assertEqual(ask(client, 'backup', 'run', 'nightly', '--wait').code, 2)
        self.assertEqual([name for name, *_ in client.calls], ['status', 'backup_windows'])

    def test_a_host_that_is_gone_again_was_not_woken(self) -> None:
        demand = Demand('d', 'cli:ada', 'a film', NOW, NOW + 60)
        for ready, code, words in ((True, 0, 'titan is ready.'), (False, 1, 'is not ready any more')):
            client = FakeClient(wake=[DemandState(demand, 'waiting', '')],
                                demand=[DemandState(demand, 'met', '')],
                                status=[seen(now=NOW + 61, ready=ready)])
            ran = ask(client, 'wake', '--wait')
            self.assertEqual(ran.code, code)
            self.assertIn(words, ran.out)

    def test_arming_explains_first(self) -> None:
        client = FakeClient(None, status=[seen()])
        ran = hostnap('arm', typed=Typed('titan\n', terminal=True), connect=lambda server, token: client)
        self.assertEqual(ran.code, 0)
        explained, _, done = ran.out.partition('hostnap is armed.')
        self.assertIn('it switches titan off', explained)
        self.assertIn('After 30 minutes without use', explained)
        self.assertTrue(done)

    def test_claim_release_says_what_it_could_not_confirm(self) -> None:
        """A piece hostnap cannot confirm is not called given back, and neither is a release whose
        answer was lost for long enough."""
        given = ClaimStatus(Claim('c-1', ('card0',), 'ada', 'render', 0, 0, NOW + 600, None, 'released'),
                            '', 0.0, None, (Effect('demand', 'unconfirmed'),))
        ran = ask(FakeClient(release=[given]), 'claim', 'release', 'c-1')
        self.assertEqual(ran.code, 1)
        self.assertIn('card0 has been given back.', ran.out)
        self.assertIn('The demand for the host could not be confirmed.', ran.out)
        shown = ask(FakeClient(release=[given]), 'claim', 'release', 'c-1', '--json')
        self.assertEqual((shown.code, shown.json['given'][0]['state']), (1, 'unconfirmed'))

        silent = ask(FakeClient(NotReachable('Silent.', code='timeout')), 'claim', 'release', 'c-1')
        self.assertEqual(silent.code, 1)
        self.assertIn('hostnap did not confirm that the claim was given back: Silent.', silent.err)
        self.assertEqual(silent.out, '')

    def test_claim_release_tells_a_program_that_no_answer_came(self) -> None:
        ran = ask(FakeClient(NotReachable('Silent.', code='timeout')), 'claim', 'release', 'c-1', '--json')
        self.assertEqual(ran.code, 1)
        self.assertEqual(ran.json['error']['code'], 'timeout')
        self.assertIn('did not confirm', ran.json['error']['message'])

    def test_claim_release_asks_again_only_when_no_answer_came(self) -> None:
        """An answer that turns the release down is an answer: it is told at once, as it is."""
        for error in (Refused('There is no claim with this id.'), BadConfig('The token file is empty.')):
            with self.subTest(error=error):
                client = FakeClient(error)
                ran = ask(client, 'claim', 'release', 'c-1')
                self.assertEqual(ran.code, 2)
                self.assertIn(str(error), ran.err)
                self.assertEqual(len(client.calls), 1)

    def test_claim_release_says_what_hostnap_does_next_about_each_guest(self) -> None:
        given = ClaimStatus(Claim('c-1', ('card0',), 'ada', 'render', 0, 0, NOW + 600, 4202, 'released'),
                            '', 0.0, None, (Effect('guest:4201', 'starts again'),
                                            Effect('guest:4202', 'stops when idle')))
        ran = ask(FakeClient(release=[given]), 'claim', 'release', 'c-1')
        self.assertEqual(ran.code, 0)
        self.assertIn('Guest 4201 starts again when its card is free.', ran.out)
        self.assertIn('Guest 4202 is shut down when it is idle and no other claim wants it.', ran.out)


class Streams(Case):
    """The terminal, a pipe or a disk may fail at any time, and may not know every character."""

    def shell(self, line: str) -> Ran:
        # Compiled once for all of them, or each would need a second to start.
        environ = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '', 'PYTHONPYCACHEPREFIX': str(self.folder)}
        done = subprocess.run(['sh', '-c', line.replace('hostnap', f'"{sys.executable}" -m hostnap', 1)],
                              capture_output=True, text=True, timeout=60, env=environ)
        return Ran(done.returncode, done.stdout, done.stderr)

    def test_closed_and_full_streams(self) -> None:
        show = f'hostnap config show --config {EXAMPLE}'
        for line, code in ((f'{show} >&-', 0), (f'hostnap wake --server {NOBODY} <&-', 3),
                           (f'hostnap status --server {NOBODY} 2>&-', 3), (f'{show} >/dev/full', 1),
                           (f'hostnap status --server {NOBODY} 2>/dev/full', 3)):
            with self.subTest(line=line):
                ran = self.shell(line)
                self.assertEqual(ran.code, code, ran.err)
                self.assertNotIn('mistake', ran.err)
                self.assertNotIn('Exception ignored', ran.err)
        self.assertIn('No space left', self.shell(f'{show} --json >/dev/full').err)

    def test_progress_that_nobody_reads_does_not_end_the_work(self) -> None:
        for error in (BrokenPipeError(), OSError(errno.EIO, 'Input/output error')):
            class Gone(io.StringIO):
                def write(self, text: str, error: OSError = error) -> int:
                    raise error

            def run(client: Any, request: Any, command: Any, processes: Any, monotonic: Any,
                    say: Callable[[str], None]) -> int:
                say('The claim could not be renewed and is tried again.')
                return 7
            with mock.patch('hostnap.claim_run.run_with_claim', run):
                outside = cli.Outside(io.StringIO(), Gone(), Typed(), {'HOSTNAP_SERVER': NOBODY})
                argv = ['claim', 'run', '--gpu', 'card0', '--ttl', '1h', '--reason', 'x', '--', 'ls']
                code = cli.main(argv, outside)
            self.assertEqual(code, 7)

    def test_the_exit_code_survives_a_reader_who_has_left(self) -> None:
        reader, writer = os.pipe()
        os.close(reader)
        try:
            done = subprocess.run([sys.executable, '-m', 'hostnap', 'status', '--server', NOBODY],
                                  stderr=writer, timeout=60)
        finally:
            os.close(writer)
        self.assertEqual(done.returncode, 3)

    def test_an_output_that_does_not_know_every_character(self) -> None:
        lease = Lease('l-1', 'ada', 'B\xfcro \u65e5', NOW, NOW + 60)
        for encoding, shown in (('ascii', 'B?ro ?'), ('latin-1', 'B\xfcro ?'), ('utf-8', lease.reason)):
            for argv in (['lease', 'list'], ['lease', 'list', '--json']):
                raw = io.BytesIO()
                out = io.TextIOWrapper(raw, encoding=encoding)
                outside = cli.Outside(out, io.StringIO(), Typed(), {},
                                      connect=lambda server, token: FakeClient((lease,)))   # type: ignore
                self.assertEqual(cli.main(argv, outside), 0)
                text = raw.getvalue().decode(encoding)
                if '--json' in argv:
                    self.assertEqual(json.loads(text)['leases'][0]['reason'], lease.reason)
                else:
                    self.assertIn(shown, text)


class Errors(Case):
    def test_the_exit_codes_and_the_json_of_each_error(self) -> None:
        for error, code, word in ((Refused('No.', 'Ask ann.'), 2, 'refused'),
                                  (Unavailable('Later.'), 1, 'failed'),
                                  (NotReachable('Silent.', code='timeout'), 3, 'timeout'),
                                  (HostnapError('Hm.'), 1, 'failed'),
                                  (KeyboardInterrupt(), 130, 'interrupted')):
            with self.subTest(error=error):
                def connect(server: str, token: str, error: BaseException = error) -> Any:
                    raise error
                ran = hostnap('status', connect=connect)
                self.assertEqual((ran.code, ran.out), (code, ''))
                self.assertIn(str(error) or 'Stopped.', ran.err)
                ran = hostnap('status', '--json', connect=connect)
                self.assertEqual((ran.code, ran.err, ran.json['error']['code']), (code, '', word))
                self.assertEqual(set(ran.json['error']), {'code', 'message', 'hint'})

    def test_no_daemon(self) -> None:
        with mock.patch.object(cli, 'CONFIG_FILE', EXAMPLE):
            ran = hostnap('status')
            self.assertEqual(ran.code, 3)
            self.assertIn('The hostnap service does not answer.\nIf it was just started or', ran.err)
            ran = hostnap('--json', 'status')       # a script sees at once that this is no status
        self.assertEqual((ran.code, set(ran.json), ran.json['error']['code']), (3, {'error'}, 'unreachable'))

    def test_no_daemon_because_nothing_was_set_up_yet(self) -> None:
        """A newcomer who tries "hostnap why" first was sent to the journal of a service that never ran."""
        with mock.patch.object(cli, 'CONFIG_FILE', self.folder / 'none.toml'):
            ran = hostnap('why')
            self.assertEqual(ran.code, 3)
            self.assertIn('hostnap is not set up on this machine yet', ran.err)
            self.assertIn('Run "sudo hostnap setup".', ran.err)
            self.assertNotIn('journalctl', ran.err)
            ran = hostnap('--json', 'why')
        self.assertEqual(ran.json['error']['code'], 'unreachable')

    def test_wrong_use_is_explained_in_plain_words(self) -> None:
        for argv, words in (
                ('stauts', 'There is no command "stauts" here. Did you mean "status"?'),
                ('lease', 'A command is missing here.\nSee "hostnap lease --help".'),
                ('lease acquire 2h', 'This is missing: --reason.'),
                ('pause 2x', 'TIME: "2x" is not a duration.'),
                ('pause 2h --until-resumed', 'either a length or --until-resumed'),
                ('status --colour', 'Unrecognized arguments: --colour.'),
                ('simulate --fault fire', '"fire" is not possible for --fault. Choose one of refusing'),
                ('simulate --serve --days 3', 'belong to the diary'),
                ('simulate --folder x', 'belongs to --serve'),
                ('events --follow --json', 'exclude each other'),
                ('status -- ls', 'Only "hostnap claim run" takes'),
                ('claim run --gpu a --ttl 1h --reason x', 'There is no command to run.'),
                ('claim run --gpu a --ttl 1h --reason x --json -- ls', 'has no --json')):
            with self.subTest(argv=argv):
                ran = hostnap(*argv.split())
                self.assertEqual(ran.code, 2)
                said = ran.json['error']['message'] if '--json' in argv else ran.err
                self.assertIn(words, said)
                if '--json' not in argv:
                    self.assertEqual(hostnap('--json', *argv.split()).json['error']['code'], 'wrong_use')

    def test_a_mistake_of_hostnap_shows_no_traceback_and_no_secret(self) -> None:
        def connect(server: str, token: str) -> Any:
            raise RuntimeError(f'the password is {SECRET}')
        with mock.patch.dict(os.environ, {'TMPDIR': str(self.folder)}), \
                mock.patch.object(tempfile, 'tempdir', str(self.folder)):
            ran = hostnap('status', connect=connect)
        self.assertEqual(ran.code, 1)
        self.assertNotIn('Traceback', ran.err)
        self.assertIn('Please report it', ran.err)
        file = Path(re.findall(r'/\S+\.txt', ran.err)[0])
        content = file.read_text()
        self.assertIn('RuntimeError', content)
        self.assertIn('test_cli.py', content)
        self.assertNotIn(SECRET, content + ran.err)
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)

    def test_a_reader_who_leaves_ends_it_quietly(self) -> None:
        class Closed(io.StringIO):
            def write(self, text: str) -> int:
                raise BrokenPipeError
        err = io.StringIO()
        argv = ['config', 'show', '--config', str(EXAMPLE)]
        self.assertEqual(cli.main(argv, cli.Outside(Closed(), err)), 1)
        self.assertEqual(err.getvalue(), '')

    def test_a_daemon_that_is_restarted_is_waited_for_but_not_for_ever(self) -> None:
        now = [0.0]
        silent = NotReachable('Silent.', code='closed')

        def session(*answers: Any) -> tuple[cli.Session, FakeClient, io.StringIO]:
            out, client = io.StringIO(), FakeClient(*answers)

            def sleep(seconds: float) -> None:
                now[0] += seconds
                self.assertLess(now[0], 10 * cli.PATIENCE_S, 'this waits for ever')
            outside = cli.Outside(out, sleep=sleep, monotonic=lambda: now[0])
            return cli.Session(argparse.Namespace(), (), outside), client, out
        one, client, out = session(silent, silent, 'back')
        self.assertEqual(one.follow(client.look, str, lambda found: True, ''), 'back')
        self.assertEqual(out.getvalue().count('does not answer'), 1)
        # Two short silences are not one long one.
        short = [silent] * int(0.6 * cli.PATIENCE_S / cli.FOLLOW_S)
        one, client, _ = session(*short, 'here', *short, 'back')
        self.assertEqual(one.follow(client.look, str, lambda found: found == 'back', ''), 'back')
        one, client, _ = session(silent)
        began = now[0]
        with self.assertRaises(NotReachable):
            one.follow(client.look, str, lambda found: True, '')
        self.assertAlmostEqual(now[0] - began, cli.PATIENCE_S, delta=cli.FOLLOW_S)


class Details(Case):
    def test_every_command_has_help_with_an_example(self) -> None:
        def every(parser: argparse.ArgumentParser) -> Iterator[argparse.ArgumentParser]:
            yield parser
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for one in action.choices.values():
                        yield from every(one)
        found = list(every(cli.build_parser()))
        self.assertGreater(len(found), 30)
        for parser in found:
            with self.subTest(command=parser.prog):
                example = re.findall(r'Example:\n  (.+)', parser.format_help())[0]
                self.assertTrue(re.search(r'(^|\s)hostnap ', example))
                # The example is itself a correct command line.
                words = [word.strip('"') for word in re.findall(r'"[^"]*"|\S+', example.partition(' -- ')[0])]
                cli.build_parser().parse_args(words[len(words) - words[::-1].index('hostnap'):])

    def test_help_and_version_end_with_success(self) -> None:
        for argv in (['--help'], ['wake', '--help'], ['--version']):
            with redirect_stdout(io.StringIO()) as shown:
                self.assertEqual(hostnap(*argv).code, 0)
            self.assertIn('hostnap', shown.getvalue())
        ran = hostnap()
        self.assertEqual(ran.code, 2)
        self.assertIn('usage: hostnap', ran.out)

    def test_only_somebody_at_a_terminal_counts_as_a_person(self) -> None:
        for terminal in (True, False):
            client = FakeClient(Unavailable('enough'))
            hostnap('wake', '--reason', 'a film', typed=Typed(terminal=terminal),
                    connect=lambda server, token, client=client: client)
            self.assertEqual(client.calls, [('wake', ('a film', None), {'person': terminal})])

    def test_the_token_comes_from_a_file_and_is_never_shown(self) -> None:
        file = self.folder / 'token'
        file.touch(mode=0o600)
        file.write_text(SECRET)
        asked: list[tuple[str, str]] = []

        def connect(server: str, token: str) -> Any:
            asked.append((server, token))
            return FakeClient(Refused('No.'))
        environ = {'HOSTNAP_SERVER': 'http://192.0.2.5:8420', 'HOSTNAP_TOKEN_FILE': str(file)}
        ran = hostnap('status', connect=connect, environ=environ)
        self.assertNotIn(SECRET, ran.out + ran.err)
        hostnap('status', '--server', '/run/x', connect=connect, environ=environ)
        self.assertEqual(asked, [('http://192.0.2.5:8420', SECRET), ('/run/x', SECRET)])
        file.chmod(0o644)
        ran = hostnap('status', connect=connect, environ=environ)
        self.assertEqual((ran.code, len(asked)), (2, 2))    # a file that others can read is not used

    def test_a_lost_answer_never_leaves_a_claim_behind(self) -> None:
        client = FakeClient(NotReachable('Silent.'), Refused('enough'))
        hostnap('claim', 'acquire', '--gpu', 'card0', '--ttl', '1h', '--reason', 'x',
                connect=lambda server, token: client)
        requests = [args[0] for name, args, _ in client.calls if name == 'acquire']
        self.assertEqual(len(requests), 2)
        self.assertTrue(requests[0].op_id)
        self.assertEqual(requests[0], requests[1])

    def test_claim_run_hands_over_the_command_untouched(self) -> None:
        seen: list[tuple[ClaimRequest, Sequence[str]]] = []

        def run(client: Any, request: ClaimRequest, command: Sequence[str], processes: Any, monotonic: Any,
                say: Callable[[str], None]) -> int:
            seen.append((request, command))
            say('card0 granted.\x1b[2J')
            return 7
        with mock.patch('hostnap.claim_run.run_with_claim', run):
            argv = ('claim run --gpu card0 --gpu card1 --ttl 2h --reason render --priority 5 --guest 4001 '
                    '--no-wake -- ./x --json -- --help')
            ran = hostnap(*argv.split(),
                          connect=lambda server, token: FakeClient(None))
        self.assertEqual((ran.code, ran.out), (7, ''))      # the output is the command's
        self.assertNotIn('\x1b', ran.err)
        request, command = seen[0]
        self.assertEqual(command, ('./x', '--json', '--', '--help'))
        self.assertEqual((request.gpus, request.ttl_s, request.priority, request.guest, request.wake),
                         (('card0', 'card1'), 7200, 5, 4001, False))

    def test_colours_and_width(self) -> None:
        terminal = Typed(terminal=True)
        self.assertTrue(cli._look_of(terminal, {'COLUMNS': '60'}).colour)
        self.assertEqual(cli._look_of(terminal, {'COLUMNS': '60'}).width, 60)
        self.assertLessEqual(cli._look_of(terminal, {'COLUMNS': '400'}).width, cli.WIDEST)
        for environ in ({'NO_COLOR': '1'}, {'TERM': 'dumb'}):
            self.assertFalse(cli._look_of(terminal, environ).colour)
        pipe = cli._look_of(Typed(), {})
        self.assertEqual((pipe.colour, pipe.width), (False, 0))

    def test_checks_and_settings_without_a_daemon(self) -> None:
        missing = str(self.folder / 'none.toml')
        ran = hostnap('config', 'check', '--config', missing, '--json')
        self.assertEqual((ran.code, ran.json['error']['code']), (2, 'bad_config'))
        ran = hostnap('check', '--config', missing, '--json')
        self.assertEqual((ran.code, ran.json['level']), (1, 'fail'))
        shown = hostnap('config', 'show', '--config', str(EXAMPLE), '--json').json['settings']
        self.assertIn({'path': 'host.name', 'value': 'titan', 'origin': 'file'},
                      [{key: one[key] for key in ('path', 'value', 'origin')} for one in shown])

    def test_config_check_looks_at_the_files_that_are_named(self) -> None:
        file = self.folder / 'hostnap.toml'
        file.write_text(EXAMPLE.read_text().replace('/etc/hostnap/', f'{self.folder}/'))
        with mock.patch.object(cli, '_is_service_user', return_value=True):
            ran = hostnap('config', 'check', '--config', str(file))
        self.assertEqual(ran.code, 2)
        self.assertIn(f'{self.folder}/proxmox-token', ran.err)
        with mock.patch.object(cli, '_is_service_user', return_value=False):
            ran = hostnap('config', 'check', '--config', str(file))
        self.assertEqual(ran.code, 0)       # somebody else cannot judge that, and is told so
        self.assertIn('were not looked at', ran.out)

    def test_config_check_reads_the_secrets_like_the_service_does(self) -> None:
        """It used to pass a token file that hostnapd then refused at its start."""
        file = self.folder / 'hostnap.toml'
        file.write_text(EXAMPLE.read_text().replace('/etc/hostnap/', f'{self.folder}/'))
        token = self.folder / 'proxmox-token'
        token.write_text('my-secret-token\n')
        token.chmod(0o600)
        with mock.patch.object(cli, '_is_service_user', return_value=True), \
                mock.patch('socket.socket.connect', side_effect=AssertionError('nobody is asked')):
            ran = hostnap('config', 'check', '--config', str(file))
            self.assertEqual(ran.code, 2)
            self.assertIn('The Proxmox API token is not usable.', ran.err)
            self.assertNotIn('my-secret-token', ran.out + ran.err)
            token.write_text('hostnap@pve!controller=' + '01234567-89ab-cdef-0123-456789abcdef\n')
            ran = hostnap('config', 'check', '--config', str(file))
        self.assertEqual((ran.code, ran.err), (0, ''))
        self.assertIn('can be used.', ran.out)

    def test_config_check_looks_where_the_records_are_to_be_kept(self) -> None:
        file = self.folder / 'hostnap.toml'
        text = EXAMPLE.read_text().replace('[controller]', '[controller]\nstate_dir = "/none/here"')
        file.write_text(text)
        for ours, code in ((True, 2), (False, 0)):
            with mock.patch.object(cli, '_is_service_user', return_value=ours):
                ran = hostnap('config', 'check', '--config', str(file))
            self.assertEqual(ran.code, code)
            self.assertEqual('controller.state_dir cannot be used' in ran.err, ours)

    def test_a_check_that_finds_something_broken_is_a_failure(self) -> None:
        for level, code in ((Level.PASS, 0), (Level.WARN, 0), (Level.FAIL, 1)):
            found = Checkup('titan', NOW, (Finding('Power', 'bmc', level, 'x'),))
            with mock.patch('hostnap.doctor.power_checkup', return_value=found), \
                    mock.patch('hostnap.doctor.check_file', return_value=found):
                for argv in ('power check', 'check'):
                    self.assertEqual(hostnap(*argv.split(), '--config', str(EXAMPLE)).code, code)

    def test_who_checks_as_somebody_else_learns_that_problems_may_be_his_alone(self) -> None:
        """Root does not trust the files of the service, so everything would look broken to him."""
        for level, ours, told in ((Level.FAIL, False, True), (Level.FAIL, True, False),
                                  (Level.PASS, False, False)):
            found = Checkup('titan', NOW, (Finding('Power', 'bmc', level, 'x'),))
            with mock.patch('hostnap.doctor.power_checkup', return_value=found), \
                    mock.patch('hostnap.doctor.check_file', return_value=found), \
                    mock.patch.object(cli, '_is_service_user', return_value=ours):
                for argv in ('power check', 'check'):
                    with self.subTest(level=level, ours=ours, argv=argv):
                        ran = hostnap(*argv.split(), '--config', str(EXAMPLE))
                        self.assertEqual(f'sudo -u hostnap hostnap {argv}' in ran.out, told)

    def test_setup_needs_somebody_or_answers(self) -> None:
        ran = hostnap('setup')
        self.assertEqual(ran.code, 2)
        self.assertIn('--answers', ran.err)


class Simulating(Case):
    OUTCOME = demo.Outcome('titan', 0.0, 86400.0, 43200.0, 0.0, 3, True, 1, 1.0, 2.0, (), (), ())

    def simulate(self, outcome: demo.Outcome, *argv: str) -> Ran:
        def run(config: Any, days: int, trouble: str, tell: Callable[[demo.Line], None]) -> demo.Outcome:
            tell(demo.Line(3600.0, 'cli:ann wakes titan: a film', True))
            return outcome
        with mock.patch.object(demo, 'run', run):
            return hostnap('simulate', *argv)

    def test_the_diary_and_its_summary(self) -> None:
        ran = self.simulate(self.OUTCOME)
        self.assertEqual(ran.code, 0)
        self.assertIn('Thursday 1 January 1970\n  01:00 ! ann wakes titan: a film', ran.out)
        self.assertIn('titan slept 12 of 24 hours, in 3 sleeps.', ran.out)
        self.assertIn('no guest was forced', ran.out)

    def test_an_outage_is_not_praised_as_sleep(self) -> None:
        self.assertNotIn('out of order', self.simulate(self.OUTCOME).out)
        ran = self.simulate(replace(self.OUTCOME, outage_s=7200.0))
        self.assertIn('For 2 hours it was out of order', ran.out)

    def test_with_json_the_diary_is_not_in_the_way(self) -> None:
        self.assertEqual(self.simulate(self.OUTCOME, '--json').json['sleeps'], 3)

    def test_a_broken_promise_is_a_failure(self) -> None:
        ran = self.simulate(replace(self.OUTCOME, broken=('media was forced off',)))
        self.assertEqual(ran.code, 1)
        self.assertIn('media was forced off', ran.out)
        self.assertNotIn('no guest was forced', ran.out)

    def test_a_folder_that_is_there_is_not_touched(self) -> None:
        there, new = self.folder / 'there', self.folder / 'new'
        there.mkdir(mode=0o755)
        self.assertEqual(hostnap('simulate', '--serve', '--folder', str(there)).code, 2)
        self.assertEqual((stat.S_IMODE(there.stat().st_mode), list(there.iterdir())), (0o755, []))
        with cli._private_folder(new) as folder:
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertTrue(new.exists())

    def test_serving_ends_with_ctrl_c_or_sigterm_and_cleans_up(self) -> None:
        folders: list[str] = []

        def end(seconds: float) -> None:
            folders.append(json.loads(out.getvalue())['folder'])
            self.assertTrue(Path(folders[0], 'hostnap.toml').exists())
            os.kill(os.getpid(), signal.SIGTERM)
        before, out = signal.getsignal(signal.SIGTERM), io.StringIO()
        outside = cli.Outside(out, io.StringIO(), Typed(), {}, sleep=end)
        code = cli.main(['simulate', '--serve', '--json'], outside)
        self.assertEqual(code, 0)
        self.assertFalse(Path(folders[0]).exists())
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)


if __name__ == '__main__':
    unittest.main()
