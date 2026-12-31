"""The answerer's own work on its threads, as the daemon runs it: capture reads frames and
dispatches them, the tick thread carries the manager on, a stop gives every address back before
the interface is closed, and a capture that dies releases every claim with it."""
from __future__ import annotations

import threading
import time
import unittest

from hostnap.answer import frames
from hostnap.model import HostnapError, Phase, Power
from tests.test_answer_part import AnswererCase, host_entry
from tests.test_answer_support import ADDRESS, OWNER, THIRD, FakeNet

PATIENCE_S = 5.0


class DyingNet(FakeNet):
    """A claim interface whose capture socket dies on command."""

    dying = False

    def recv(self, timeout_s: float = 1.0):
        if self.dying:
            raise HostnapError('the capture socket died')
        return super().recv(timeout_s)


class Waiting:
    """Polls a condition with real patience, as the threads need."""

    def wait_until(self, condition, what: str) -> None:
        deadline = time.monotonic() + PATIENCE_S
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(condition(), f'{what} did not happen.')


class TheThreads(Waiting, AnswererCase):

    def test_the_threads_have_their_names(self) -> None:
        self.answerer(host_entry(), threads=True)
        names = {thread.name for thread in threading.enumerate()}
        self.assertIn('answer-capture', names)
        self.assertIn('answer-tick', names)

    def test_the_capture_thread_dispatches_what_arrives(self) -> None:
        made = self.answerer(host_entry(), threads=True)
        self.claim_host(made)
        self.net.incoming.append(frames.ethernet(
            frames.BROADCAST, THIRD, frames.ETHERTYPE_ARP,
            frames.arp_frame(THIRD, '192.0.2.99', ADDRESS, frames.ARP_REQUEST)))
        self.wait_until(lambda: 'reply' in self.net.kinds(), 'the reply')
        ethernet = frames.parse_ethernet(self.net.sent[-1])
        assert ethernet is not None
        self.assertEqual(ethernet.dst, THIRD)               # unicast to the asker

    def test_a_frame_from_the_owner_releases_the_claim(self) -> None:
        made = self.answerer(host_entry(), threads=True)
        self.claim_host(made)
        self.net.incoming.append(frames.ethernet(
            frames.BROADCAST, OWNER, frames.ETHERTYPE_ARP, frames.probe_frame(OWNER, ADDRESS)))
        self.wait_until(lambda: not self.net.on, 'the release')

    def test_the_tick_thread_carries_the_manager_on(self) -> None:
        made = self.answerer(host_entry(), threads=True)
        made.blockers(self.look(phase=Phase.ASLEEP, power=Power.OFF))
        self.wait_until(lambda: self.net.sent, 'a probe')

    def test_the_addresses_go_before_the_interface_is_closed(self) -> None:
        order: list[str] = []

        class RememberingNet(FakeNet):
            def remove_address(self, address: str) -> None:
                order.append('remove')
                super().remove_address(address)

            def close(self) -> None:
                order.append('close')
                super().close()

        made = self.answerer(host_entry(), net=RememberingNet(), threads=True)
        self.claim_host(made)
        made.stop()
        self.assertEqual(order[:2], ['remove', 'close'])
        self.assertEqual(self.net.on, {})

    def test_a_stop_ends_the_threads(self) -> None:
        made = self.answerer(host_entry(), threads=True)
        capture, ticker = made._capture, made._ticker
        assert capture is not None and ticker is not None
        made.stop()
        made.stop()                                          # idempotent, and safe twice
        self.assertFalse(capture.is_alive())
        self.assertFalse(ticker.is_alive())

    def test_a_start_without_addresses_starts_no_threads(self) -> None:
        made = self.answerer(threads=True)
        self.assertFalse(made.configured)
        self.assertIsNone(made._capture)
        made.stop()


class TheEndOfCapture(Waiting, AnswererCase):
    def test_a_capture_that_dies_releases_every_claim(self) -> None:
        net = DyingNet()
        made = self.answerer(host_entry(), net=net)          # no threads: the loop is called here
        self.claim_host(made)
        net.dying = True
        with self.assertRaises(HostnapError):
            made._capture_loop()
        self.assertEqual(net.on, {})
        self.assertTrue(made._stop.is_set())

    def test_a_dying_capture_thread_ends_and_lets_nothing_be_claimed(self) -> None:
        net = DyingNet()
        made = self.answerer(host_entry(), net=net, threads=True)
        self.claim_host(made)
        previous = threading.excepthook
        threading.excepthook = lambda args: None            # the thread ends with its error
        try:
            net.dying = True
            self.wait_until(lambda: made._capture is not None and not made._capture.is_alive(),
                            'the end of the capture thread')
        finally:
            threading.excepthook = previous
        self.assertEqual(net.on, {})                        # the claims went with it


if __name__ == '__main__':
    unittest.main()
