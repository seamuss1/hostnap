"""The client script of the game streaming page."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

from hostnap.fronts.classify import magic_mac

PATH = Path(__file__).resolve().parents[1] / 'examples' / 'wake-and-wait.py'
spec = importlib.util.spec_from_file_location('wake_and_wait', PATH)
assert spec is not None and spec.loader is not None
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


class Time:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class WakeAndWait(unittest.TestCase):
    def wait(self, up_at: float, wait_s: float = 420.0) -> tuple[bool, list[float]]:
        time, sent = Time(), []
        up = script.wait_until_up(lambda: time.now >= up_at, lambda: sent.append(time.now), wait_s,
                                  clock=lambda: time.now, sleep=time.sleep)
        return up, sent

    def test_the_front_reads_the_packet_as_it_is_sent(self) -> None:
        for written in ('00:00:5E:00:53:43', '00-00-5e-00-53-43'):
            self.assertEqual(magic_mac(script.magic_packet(written)), '00:00:5e:00:53:43')

    def test_what_is_no_hardware_address_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            script.magic_packet('00:00:5E:00:53')

    def test_a_service_that_is_up_gets_no_packet(self) -> None:
        self.assertEqual(self.wait(up_at=0.0), (True, []))

    def test_the_packet_is_sent_again_until_the_service_answers(self) -> None:
        up, sent = self.wait(up_at=95.0)
        self.assertTrue(up)
        self.assertEqual(sent, [0.0, 20.0, 40.0, 60.0, 80.0])

    def test_it_gives_up_in_the_end(self) -> None:
        up, sent = self.wait(up_at=1000.0, wait_s=60.0)
        self.assertFalse(up)
        self.assertEqual(sent, [0.0, 20.0, 40.0])


if __name__ == '__main__':
    unittest.main()
