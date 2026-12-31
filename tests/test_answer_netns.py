"""The answerer against a real kernel. Two network namespaces joined by a veth pair stand in for
the LAN:

* ``hn-controller``: the controller. ``claim0`` is one end of the pair and carries the claimed
  addresses; ``mgmt0`` is a dummy that holds the controller's own address, so a reply that leaves
  through the main table instead of the claim table goes nowhere, and the test sees that.
* ``hn-lan``: a client on ``lan0``.

tests/netns_answer.py runs the real claim manager and the real Linux operations in
``hn-controller``, with a verdict that always says the owner is off.

These tests need root, the program ``ip`` and the right to make namespaces. They carry no skip:
where they cannot run they fail. The ordinary test run leaves this file out, and the CI job
``answer-netns`` runs it alone.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

HARNESS = str(Path(__file__).resolve().parent / 'netns_answer.py')
CONTROLLER, LAN = 'hn-controller', 'hn-lan'
NET = '192.0.2.0/24'
OWN, CLIENT, ADDRESS, LEFT = '192.0.2.90', '192.0.2.50', '192.0.2.41', '192.0.2.99'
TABLE = '2070'
SETTINGS = {'all/arp_ignore': 1, 'all/arp_announce': 2, 'all/rp_filter': 2,
            'mgmt0/arp_ignore': 1, 'mgmt0/arp_announce': 2,
            'claim0/arp_ignore': 8, 'claim0/arp_announce': 2, 'claim0/rp_filter': 2}
GUEST_LIFE_S = 8     # valid_lft of a claim in guest scope: the kernel drops the address after it


def sh(*argv: str, ns: str | None = None, check: bool = True) -> str:
    done = subprocess.run((['ip', 'netns', 'exec', ns] if ns else []) + list(argv),
                          capture_output=True, text=True, timeout=30)
    if check and done.returncode != 0:
        raise RuntimeError(f'{" ".join(argv)} failed: {done.stderr.strip() or done.stdout.strip()}')
    return done.stdout


def can_make_namespaces() -> bool:
    made = subprocess.run(['ip', 'netns', 'add', 'hn-try'], capture_output=True, text=True, timeout=30)
    subprocess.run(['ip', 'netns', 'del', 'hn-try'], capture_output=True, text=True, timeout=30)
    return made.returncode == 0


class TheRealKernel(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not sys.platform.startswith('linux') or os.geteuid() != 0 or shutil.which('ip') is None \
                or not can_make_namespaces():
            needs = 'The netns tests need Linux, root, the program "ip" (iproute2) and CAP_SYS_ADMIN.'
            if os.environ.get('HOSTNAP_NETNS'):     # the CI job that exists for them may not skip them
                raise RuntimeError(needs)
            raise unittest.SkipTest(needs)

    def setUp(self) -> None:
        for ns in (CONTROLLER, LAN):
            sh('ip', 'netns', 'del', ns, check=False)
            sh('ip', 'netns', 'add', ns)
            self.addCleanup(sh, 'ip', 'netns', 'del', ns, check=False)
        sh('ip', 'link', 'add', 'claim0', 'netns', CONTROLLER, 'type', 'veth',
           'peer', 'name', 'lan0', 'netns', LAN)
        sh('ip', 'link', 'add', 'mgmt0', 'type', 'dummy', ns=CONTROLLER)
        sh('ip', 'addr', 'add', f'{OWN}/24', 'dev', 'mgmt0', ns=CONTROLLER)
        for name in ('lo', 'mgmt0', 'claim0'):
            sh('ip', 'link', 'set', name, 'up', ns=CONTROLLER)
        self.settings(SETTINGS)
        sh('ip', 'addr', 'add', f'{CLIENT}/24', 'dev', 'lan0', ns=LAN)
        for name in ('lo', 'lan0'):
            sh('ip', 'link', 'set', name, 'up', ns=LAN)
        self.process: subprocess.Popen[str] | None = None
        self.said: queue.Queue[dict] = queue.Queue()
        self.addCleanup(self.stop)

    def settings(self, values: dict[str, int]) -> None:
        for name, value in values.items():
            sh('sh', '-c', f'echo {value} > /proc/sys/net/ipv4/conf/{name}', ns=CONTROLLER)

    def start(self, scope: str = 'guest') -> None:
        self.process = subprocess.Popen(
            ['ip', 'netns', 'exec', CONTROLLER, sys.executable, HARNESS, 'run', 'claim0', 'mgmt0', NET,
             ADDRESS, scope], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out = self.process.stdout
        assert out is not None

        def read() -> None:
            for line in out:
                self.said.put(json.loads(line))

        threading.Thread(target=read, daemon=True).start()

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGCONT)
            self.process.kill()
            self.process.wait(10)
        for stream in (self.process.stdout, self.process.stderr) if self.process else ():
            if stream is not None:
                stream.close()

    def wait_for(self, cause: str, within_s: float = 20.0) -> dict:
        end = time.monotonic() + within_s
        seen = []
        while time.monotonic() < end:
            try:
                note = self.said.get(timeout=0.2)
            except queue.Empty:
                continue
            seen.append(note)
            if note['cause'] == cause:
                return note
        errors = self.process.stderr.read() if self.process and self.process.poll() is not None \
            and self.process.stderr else ''
        self.fail(f'no {cause} within {within_s:g} s; said: {seen} {errors[-800:]}')

    def claimed(self) -> list[str]:
        rows = json.loads(sh('ip', '-j', '-4', 'addr', 'show', 'dev', 'claim0', ns=CONTROLLER) or '[]')
        return sorted(info['local'] for row in rows for info in row.get('addr_info', ()))

    def gone_within(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if ADDRESS not in self.claimed():
                return True
            time.sleep(0.2)
        return False

    def client(self, port: int) -> str:
        return sh(sys.executable, HARNESS, 'connect', ADDRESS, str(port), ns=LAN).strip()

    def card(self, interface: str, ns: str) -> str:
        return sh('cat', f'/sys/class/net/{interface}/address', ns=ns).strip()

    # --- the tests -------------------------------------------------------------------------------

    def test_a_held_claim_answers_arp_and_its_replies_leave_through_the_claim_interface(self) -> None:
        self.start()
        claimed = self.wait_for('address-claimed')
        self.assertEqual(claimed['detail']['address'], ADDRESS)
        self.assertEqual(self.claimed(), [ADDRESS])
        self.assertEqual(self.client(8080), 'said asleep', 'the listener behind the address answers')
        # The answer came from the card of the claim interface: hostnap answered the ARP question,
        # and the reply left through claim0. Through mgmt0, a dummy, it would have gone nowhere.
        neighbour = sh('ip', 'neigh', 'show', ADDRESS, 'dev', 'lan0', ns=LAN)
        self.assertIn(self.card('claim0', CONTROLLER), neighbour)

    def test_a_port_without_a_listener_is_refused_at_once(self) -> None:
        self.start()
        self.wait_for('address-claimed')
        began = time.monotonic()
        self.assertEqual(self.client(8081), 'refused')
        self.assertLess(time.monotonic() - began, 3.0, 'a refusal, not a wait')

    def test_the_address_has_a_finite_life_and_is_never_the_controllers_own_source(self) -> None:
        self.start()
        self.wait_for('address-claimed')
        shown = sh('ip', '-4', 'addr', 'show', 'dev', 'claim0', ns=CONTROLLER)
        self.assertRegex(shown, rf'inet {ADDRESS}/32 .*\n\s+valid_lft [1-8]sec preferred_lft 0sec')
        self.assertIn('noprefixroute', shown)
        route = sh('ip', '-4', 'route', 'get', CLIENT, ns=CONTROLLER)
        self.assertIn(f'src {OWN}', route, 'the controller speaks from its own address')
        self.assertIn(f'from {ADDRESS} lookup {TABLE}', sh('ip', '-4', 'rule', 'show', ns=CONTROLLER))
        time.sleep(GUEST_LIFE_S + 2)
        self.assertEqual(self.claimed(), [ADDRESS], 'the life is renewed while the claim is held')

    def test_a_killed_hostnap_loses_the_address(self) -> None:
        self.start()
        self.wait_for('address-claimed')
        assert self.process is not None
        self.process.kill()
        self.process.wait(10)
        self.assertTrue(self.gone_within(GUEST_LIFE_S + 4), 'the kernel drops the address by itself')
        sh('ip', 'neigh', 'flush', 'dev', 'lan0', ns=LAN)
        self.assertTrue(self.client(8080).startswith('nothing'), 'nobody answers for it any more')

    def test_a_hostnap_that_hangs_loses_the_address(self) -> None:
        self.start()
        self.wait_for('address-claimed')
        assert self.process is not None
        self.process.send_signal(signal.SIGSTOP)
        self.assertTrue(self.gone_within(GUEST_LIFE_S + 4))

    def test_the_probe_of_a_booting_owner_is_not_answered_and_ends_the_claim(self) -> None:
        self.start()
        self.wait_for('address-claimed')
        sh(sys.executable, HARNESS, 'probe', 'lan0', ADDRESS, ns=LAN)
        conflict = self.wait_for('address-conflict', 5.0)
        self.assertTrue(conflict['detail']['address'] == ADDRESS)
        self.assertTrue(self.gone_within(2.0), 'the address is handed back at once')

    def test_a_kernel_that_would_answer_arp_itself_is_refused(self) -> None:
        self.settings({'claim0/arp_ignore': 1})
        self.start()
        failed = self.wait_for('answer-failed')
        self.assertIn('arp_ignore', failed['text'])
        assert self.process is not None
        self.assertEqual(self.process.wait(10), 3)
        self.assertEqual(self.claimed(), [])

    def test_a_start_removes_what_the_last_run_left_and_a_release_removes_everything(self) -> None:
        sh('ip', '-4', 'addr', 'add', f'{LEFT}/32', 'dev', 'claim0', ns=CONTROLLER)
        sh('ip', '-4', 'rule', 'add', 'from', f'{LEFT}/32', 'table', TABLE, ns=CONTROLLER)
        self.start()
        self.wait_for('address-claimed')
        self.assertEqual(self.claimed(), [ADDRESS], 'what a previous run left is gone')
        assert self.process is not None
        self.process.kill()
        self.process.wait(10)
        sh(sys.executable, HARNESS, 'release', 'claim0', 'mgmt0', NET, ADDRESS, ns=CONTROLLER)
        self.assertEqual(self.claimed(), [])
        self.assertNotIn(f'lookup {TABLE}', sh('ip', '-4', 'rule', 'show', ns=CONTROLLER))


if __name__ == '__main__':
    unittest.main()
