"""The claim manager: when an address is taken, kept and handed back. The rules of the answerer
are the rules here: affirmative proof only, three probes, a finite lease, a minute of backoff
after a conflict, and the start gate that hands the address back before a guest boots."""
from __future__ import annotations

import inspect
import unittest

from hostnap import claims, engine
from hostnap.answer import frames
from hostnap.answer.manager import (
    ANNOUNCE_WAIT_S,
    CONFLICT_BACKOFF_S,
    GUEST_SCOPE,
    HEARD_S,
    HOST_SCOPE,
    PENDING_START_S,
    PROBE_INTERVAL_S,
    PROBE_NUM,
    AnswerTarget,
    ClaimManager,
    Verdict,
    lease_s,
    valid_lft,
)
from hostnap.config import WakeConfig
from hostnap.fronts import part
from hostnap.model import HostnapError
from tests.test_answer_support import (
    ADDRESS,
    ASKER,
    CLAIM,
    MANAGEMENT,
    OTHER,
    OWNER,
    THIRD,
    VMID,
    FakeClock,
    FakeNet,
    Listeners,
    guest_target,
    host_target,
    say,
    started,
    take_it,
)


def who_has(sender_mac: str = OWNER, sender_ip: str = ASKER, target_ip: str = ADDRESS) -> frames.Arp:
    arp = frames.parse_arp(frames.arp_frame(sender_mac, sender_ip, target_ip, frames.ARP_REQUEST))
    assert arp is not None
    return arp


def announce(sender_mac: str = OWNER, address: str = ADDRESS) -> frames.Arp:
    arp = frames.parse_arp(frames.arp_frame(sender_mac, address, address, frames.ARP_REPLY))
    assert arp is not None
    return arp


def probe(sender_mac: str = OWNER, address: str = ADDRESS) -> frames.Arp:
    arp = frames.parse_arp(frames.probe_frame(sender_mac, address))
    assert arp is not None
    return arp


def reply_from(sender_mac: str = OWNER, address: str = ADDRESS) -> frames.Arp:
    arp = frames.parse_arp(frames.arp_frame(sender_mac, address, ASKER, frames.ARP_REPLY))
    assert arp is not None
    return arp


def gratuitous(sender_mac: str = OWNER, address: str = ADDRESS) -> frames.Arp:
    arp = frames.parse_arp(frames.arp_frame(sender_mac, address, address, frames.ARP_REQUEST))
    assert arp is not None
    return arp


class AnnounceThatFails(FakeNet):
    """The claim interface that sends the probes but refuses the announce."""

    def send(self, frame: bytes) -> None:
        ethernet = frames.parse_ethernet(frame)
        arp = frames.parse_arp(ethernet.payload) if ethernet is not None else None
        if arp is not None and arp.kind == frames.ANNOUNCE:
            raise HostnapError('the interface will not send.')
        super().send(frame)


class AFirstLook(unittest.TestCase):
    """The manager reads the interface before it believes anything: its own fitness, and what a
    previous run left behind."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()

    def test_a_failed_selftest_disables_every_claim(self) -> None:
        self.net.problems = ['the claim interface is down']
        manager = ClaimManager([host_target()], self.net, self.clock)
        notes = manager.start()
        self.assertEqual([note.cause for note in notes], ['answer-failed'])
        self.assertIn('the claim interface is down', notes[0].text)
        manager.tick(say(host_target()))
        self.assertEqual(self.net.sent, [])
        self.assertEqual(self.net.on, {})

    def test_a_selftest_failure_shows_in_every_line(self) -> None:
        self.net.problems = ['no CAP_NET_RAW']
        manager = ClaimManager([host_target()], self.net, self.clock)
        manager.start()
        (line,) = manager.status()
        self.assertEqual(line.problem, 'no CAP_NET_RAW')

    def test_an_address_left_by_a_previous_run_is_removed(self) -> None:
        self.net.on[OTHER] = 30
        started(self.net, self.clock, host_target())
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.net.problems, [])

    def test_a_failed_reconciliation_is_retried_every_tick(self) -> None:
        self.net.on[OTHER] = 30
        self.net.fail_remove = True
        manager = started(self.net, self.clock, host_target())
        self.assertEqual([OTHER], list(self.net.on))          # still there: the kernel said no
        self.net.fail_remove = False
        manager.tick(say(host_target()))
        self.assertEqual(self.net.on, {})

    def test_an_interface_that_cannot_be_read_is_a_problem_not_a_crash(self) -> None:
        class BlindNet(FakeNet):
            def addresses(self) -> frozenset[str]:
                raise HostnapError('the interface will not answer.')

        manager = ClaimManager([host_target()], BlindNet(), self.clock)
        notes = manager.start()
        self.assertEqual([note.cause for note in notes], ['answer-failed'])
        self.assertIn('could not be read', notes[0].text)


class ThreeProbesAndATake(unittest.TestCase):
    """RFC 5227 to the letter: three probes a second apart, two seconds of listening, then the
    take and exactly one announce."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = host_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_nothing_happens_without_a_verdict(self) -> None:
        self.manager.tick({})
        self.assertEqual(self.net.sent, [])
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'idle')

    def test_a_negative_verdict_probes_nothing(self) -> None:
        self.manager.tick(say(self.target, ok=False, reason='the owner is on'))
        self.assertEqual(self.net.sent, [])
        (line,) = self.manager.status()
        self.assertEqual((line.state, line.problem), ('idle', 'the owner is on'))

    def test_the_three_probes_come_one_second_apart(self) -> None:
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'])
        self.manager.tick(say(self.target))                  # too early: no second probe
        self.assertEqual(self.net.kinds(), ['probe'])
        self.clock.advance(PROBE_INTERVAL_S)
        self.manager.tick(say(self.target))
        self.clock.advance(PROBE_INTERVAL_S)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM)
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'waiting')

    def test_the_wait_is_two_seconds_then_the_take(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM + ['announce'])
        self.assertEqual(self.net.on, {ADDRESS: 27})          # ceil(25) + 2 seconds of margin
        self.assertEqual(self.listeners.bound, [ADDRESS])
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'held')
        self.assertAlmostEqual(line.lease_left_s or 0.0, 25.0)

    def test_the_take_is_recorded_once(self) -> None:
        notes: list = []
        for step in range(4):
            if step:
                self.clock.advance(1.0 if step < 3 else 2.0)
            notes += self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['address-claimed'])
        self.assertEqual(notes[0].detail['valid_lft'], 27)

    def test_a_verdict_that_goes_away_resets_the_probing(self) -> None:
        self.manager.tick(say(self.target))
        self.manager.tick({})
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'idle')
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe', 'probe'])   # the sequence starts again

    def test_a_proof_that_ends_mid_probe_releases_nothing_because_nothing_was_taken(self) -> None:
        self.manager.tick(say(self.target))
        self.clock.advance(1.0)
        self.manager.tick(say(self.target, ok=False))
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'idle')
        self.assertEqual(self.net.on, {})

    def test_a_probe_that_cannot_be_sent_is_retried_after_the_backoff(self) -> None:
        self.net.fail_send = True
        notes = self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['answer-failed'])
        self.net.fail_send = False
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), [])                  # it backs off a minute first
        self.clock.advance(CONFLICT_BACKOFF_S + 1.0)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'])

    def test_an_address_the_kernel_refuses_is_reported_and_tried_again_later(self) -> None:
        self.net.fail_add = True
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {})
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'backoff')            # the RFC sequence starts again after a minute
        self.net.fail_add = False
        self.clock.advance(CONFLICT_BACKOFF_S + 1.0)
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_a_front_that_cannot_listen_releases_and_backs_off(self) -> None:
        listeners = Listeners(fails=True)
        manager = started(self.net, self.clock, self.target, listeners=listeners)
        take_it(manager, self.clock, self.target)
        self.assertEqual(self.net.on, {})                   # the address was removed again
        self.assertEqual(listeners.unbound, [ADDRESS])
        (line,) = manager.status()
        self.assertEqual(line.state, 'backoff')
        self.assertIn('backs off for 60 s', line.problem)

    def test_a_listener_failure_leaves_no_address_to_remove_again(self) -> None:
        """The address went with the failed listener: a later release has nothing to remove, and
        the state is the backoff."""
        listeners = Listeners(fails=True)
        manager = started(self.net, self.clock, self.target, listeners=listeners)
        take_it(manager, self.clock, self.target)
        self.assertEqual(self.net.on, {})
        (line,) = manager.status()
        self.assertEqual(line.state, 'backoff')
        self.assertEqual(manager.release(ADDRESS, 'a try'), [])
        self.assertEqual(listeners.unbound, [ADDRESS])      # closed once only
        self.assertEqual(self.net.on, {})

    def test_an_announce_that_cannot_be_sent_gives_the_address_back(self) -> None:
        """The address is on the interface and the fronts are open on it when the announce fails:
        both go back, and the claim backs off instead of adding the address a second time."""
        net = AnnounceThatFails()
        manager = started(net, self.clock, self.target, listeners=self.listeners)
        notes: list = []
        for step in range(4):
            if step:
                self.clock.advance(1.0 if step < 3 else 2.0)
            notes += manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['answer-failed'])
        self.assertIn('announce', notes[0].text)
        self.assertEqual(net.on, {})                        # the address was removed again
        self.assertEqual(self.listeners.unbound, [ADDRESS])  # the listeners were closed
        (line,) = manager.status()
        self.assertEqual(line.state, 'backoff')
        self.clock.advance(1.0)
        manager.tick(say(self.target))
        self.assertEqual(len(net.adds), 1)                  # no second add while it backs off

    def test_a_net_that_cannot_send_writes_at_most_one_failure_a_minute(self) -> None:
        """A failure repeats at every tick, twice a second; the backoff bounds it: one address
        writes at most one ``answer-failed`` event a minute."""
        self.net.fail_send = True
        failed = 0
        for _ in range(600):                                # five minutes of ticks
            failed += sum(1 for note in self.manager.tick(say(self.target))
                          if note.cause == 'answer-failed')
            self.clock.advance(0.5)
        self.assertLessEqual(failed, 6)

    def test_two_addresses_are_judged_in_the_same_pass(self) -> None:
        first, second = host_target(ADDRESS), host_target(OTHER)
        manager = started(self.net, self.clock, first, second)
        manager.tick({ADDRESS: say(first)[ADDRESS], OTHER: say(second)[OTHER]})
        self.assertEqual(self.net.kinds(), ['probe', 'probe'])
        lines = manager.status()
        self.assertEqual([line.address for line in lines], [ADDRESS, OTHER])

    def test_each_address_is_judged_at_its_own_time(self) -> None:
        """The work for one address takes time, and the lease of the next one may end meanwhile."""
        class SlowNet(FakeNet):
            def renew_address(net, address: str, valid_lft: int) -> None:
                self.clock.advance(2.0)
                super().renew_address(address, valid_lft)

        self.net = SlowNet()
        first, second = host_target(ADDRESS), host_target(OTHER)
        manager = started(self.net, self.clock, first, second)
        both = {**say(first), **say(second)}
        for wait_s in (0.0, 1.0, 1.0, 2.0):
            self.clock.advance(wait_s)
            manager.tick(both)
        self.assertEqual(set(self.net.on), {ADDRESS, OTHER})
        self.clock.advance(lease_s(HOST_SCOPE) - 1.0)
        notes = manager.tick(both)
        self.assertEqual([address for address, _ in self.net.renews], [ADDRESS])
        self.assertEqual([(note.cause, note.detail['address']) for note in notes],
                         [('address-released', OTHER)])
        self.assertEqual(set(self.net.on), {ADDRESS})


class TheLease(unittest.TestCase):
    """The address carries a finite life. It is renewed while the proof holds, and it goes when
    the proof ends or the lease runs out."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = guest_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_the_guest_address_is_shorter_and_renewed_sooner(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {ADDRESS: 8})          # ceil(6) + 2
        self.assertEqual(self.net.renews, [])
        self.clock.advance(2.0)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.renews, [(ADDRESS, 8)])
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_the_lease_is_renewed_again_and_again_while_the_proof_holds(self) -> None:
        take_it(self.manager, self.clock, self.target)
        for _ in range(5):
            self.clock.advance(2.0)
            self.manager.tick(say(self.target))
        self.assertEqual(len(self.net.renews), 5)
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'held')

    def test_the_end_of_the_proof_releases_the_address(self) -> None:
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.tick(say(self.target, ok=False, reason='the owner woke up'))
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertIn('the owner woke up', notes[0].text)
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])

    def test_a_lease_that_expired_is_given_up_not_renewed(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.clock.advance(7.0)                              # past the six seconds of the lease
        notes = self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertIn('expired', notes[0].text)
        self.assertEqual(self.net.on, {})

    def test_a_renewal_the_kernel_refuses_releases_the_address(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.net.fail_renew = True
        self.clock.advance(2.0)
        notes = self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertIn('could not be renewed', notes[0].text)
        self.assertEqual(self.net.on, {})

    def test_a_guest_address_claimed_in_host_scope_carries_the_host_lease(self) -> None:
        """The engine says yes in host scope when the host is proven off. The lease follows the
        scope the claim has now: the host's own, not the guest's."""
        says = {ADDRESS: Verdict(True, HOST_SCOPE)}
        manager = started(self.net, self.clock, self.target, listeners=self.listeners)
        manager.tick(says)                                  # the claim takes the host scope first
        self.clock.advance(1.0)
        manager.tick(says)
        self.clock.advance(1.0)
        manager.tick(says)
        self.clock.advance(1.0)
        manager.tick(says)                                  # the third probe: listening follows
        self.clock.advance(2.0)
        notes = manager.tick(says)
        self.assertEqual(self.net.on, {ADDRESS: 27})
        (claimed,) = [note for note in notes if note.cause == 'address-claimed']
        self.assertEqual(claimed.detail['scope'], 'host')
        self.assertEqual(claimed.detail['lease_s'], 25.0)
        self.assertEqual(claimed.detail['valid_lft'], 27)
        self.clock.advance(5.0)                             # the host renews every 5 s
        manager.tick(says)
        self.assertEqual(self.net.renews, [(ADDRESS, 27)])
        self.clock.advance(14.0)                            # 19 s since the take: past any guest lease
        manager.tick(says)
        (line,) = manager.status()
        self.assertEqual(line.state, 'held')


class GivingBack(unittest.TestCase):
    """The listeners close before the address is removed, and a removal the kernel refuses is
    tried again every tick until it works."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = host_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_the_listeners_close_before_the_address_goes(self) -> None:
        order: list[str] = []

        class RememberingNet(FakeNet):
            def remove_address(self, address: str) -> None:
                order.append('remove')
                super().remove_address(address)

        class RememberingListeners(Listeners):
            def unbind(self, address: str) -> None:
                order.append('close')
                super().unbind(address)

        net = RememberingNet()
        manager = started(net, self.clock, self.target, listeners=RememberingListeners())
        take_it(manager, self.clock, self.target)
        manager.release(ADDRESS, 'the guest woke up')
        self.assertEqual(order, ['close', 'remove'])

    def test_a_release_is_recorded(self) -> None:
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.release(ADDRESS, 'the guest woke up')
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertEqual(self.net.on, {})

    def test_releasing_nothing_is_nothing(self) -> None:
        self.assertEqual(self.manager.release(ADDRESS, 'why not'), [])
        self.assertEqual(self.manager.release('192.0.2.200', 'why not'), [])

    def test_a_removal_the_kernel_refuses_is_a_problem_and_a_stray(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.net.fail_remove = True
        notes = self.manager.release(ADDRESS, 'the guest woke up')
        self.assertEqual([note.cause for note in notes], ['answer-failed'])
        self.assertIn('still on the interface', notes[0].text)
        (line,) = self.manager.status()
        self.assertEqual(line.problem, 'the address is still on the interface')

    def test_a_stray_is_removed_at_the_next_chance(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.net.fail_remove = True
        self.manager.release(ADDRESS, 'the guest woke up')
        self.net.fail_remove = False
        notes = self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertEqual(self.net.on, {})
        (line,) = self.manager.status()
        self.assertEqual(line.problem, '')

    def test_listeners_that_will_not_close_are_reported_but_the_address_still_goes(self) -> None:
        listeners = Listeners(fails_unbind=True)
        manager = started(self.net, self.clock, self.target, listeners=listeners)
        take_it(manager, self.clock, self.target)
        notes = manager.release(ADDRESS, 'the guest woke up')
        self.assertEqual([note.cause for note in notes], ['answer-failed', 'address-released'])
        self.assertIn('did not close', notes[0].text)
        self.assertEqual(self.net.on, {})

    def test_release_all_gives_everything_back(self) -> None:
        first, second = host_target(ADDRESS), host_target(OTHER)
        manager = started(self.net, self.clock, first, second)
        both = {ADDRESS: Verdict(True, 'host', ''), OTHER: Verdict(True, 'host', '')}
        manager.tick(both)
        self.clock.advance(1.0)
        manager.tick(both)
        self.clock.advance(1.0)
        manager.tick(both)
        self.clock.advance(2.0)
        manager.tick(both)
        self.assertEqual(self.net.on, {ADDRESS: 27, OTHER: 27})
        notes = manager.release_all('hostnap is stopping')
        self.assertEqual(sorted(note.detail['address'] for note in notes), [ADDRESS, OTHER])
        self.assertEqual(self.net.on, {})


class AConflict(unittest.TestCase):
    """Someone else uses the address, or the owner shows itself: the claim is released and the
    answerer keeps away for a minute. A conflict while probing aborts without ever taking."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = host_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_a_probe_for_a_claimed_address_releases_at_once(self) -> None:
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.on_arp(probe())
        self.assertEqual([note.cause for note in notes], ['address-released', 'address-conflict'])
        conflict = notes[1]
        self.assertEqual(conflict.detail['probing'], False)
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])

    def test_a_probe_for_a_held_address_gets_no_answer_then_or_later(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(probe(THIRD))
        for _ in range(30):
            self.manager.tick(say(self.target))
            self.clock.advance(1.0)
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM + ['announce'])

    def test_a_conflict_backs_off_a_minute(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(announce())
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM + ['announce'])
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'backoff')
        self.clock.advance(CONFLICT_BACKOFF_S + 1.0)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM + ['announce', 'probe'])

    def test_an_announce_from_another_machine_is_a_conflict(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(announce())
        self.assertEqual(self.net.on, {})

    def test_a_reply_from_another_machine_is_a_conflict(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(reply_from())
        self.assertEqual(self.net.on, {})

    def test_a_gratuitous_announce_is_a_conflict(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(gratuitous())
        self.assertEqual(self.net.on, {})

    def test_a_datagram_from_the_claimed_address_is_a_conflict(self) -> None:
        take_it(self.manager, self.clock, self.target)
        datagram = frames.Ipv4(src=ADDRESS, dst=OTHER, proto=6, payload=b'')
        notes = self.manager.on_ipv4(OWNER, datagram)
        self.assertEqual([note.cause for note in notes], ['address-released', 'address-conflict'])
        self.assertEqual(self.net.on, {})

    def test_a_request_from_the_claimed_address_is_a_conflict(self) -> None:
        """A sender that speaks from a claimed address is another machine using the address,
        whatever the message asks for."""
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.on_arp(who_has(sender_mac=THIRD, sender_ip=ADDRESS, target_ip=OTHER))
        self.assertEqual([note.cause for note in notes], ['address-released', 'address-conflict'])
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])

    def test_the_owner_on_the_wire_ends_the_claim_whatever_the_frame_said(self) -> None:
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.on_mac(OWNER)
        self.assertEqual([note.cause for note in notes], ['address-released', 'address-conflict'])
        self.assertEqual(self.net.on, {})

    def test_an_owner_without_a_known_mac_is_not_watched(self) -> None:
        plain = AnswerTarget(ADDRESS)                     # no mac: the owner cannot be watched
        manager = started(self.net, self.clock, plain, listeners=self.listeners)
        take_it(manager, self.clock, plain)
        self.assertEqual(manager.on_mac(OWNER), [])
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_a_conflict_while_probing_takes_nothing_and_is_recorded(self) -> None:
        self.manager.tick(say(self.target))
        notes = self.manager.on_arp(announce())
        self.assertEqual([note.cause for note in notes], ['address-conflict'])
        self.assertEqual(notes[0].detail['probing'], True)
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.net.kinds(), ['probe'])

    def test_a_probe_while_probing_is_a_conflict_too(self) -> None:
        """Two machines want the address at the same moment. The other one may be its owner."""
        self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in self.manager.on_arp(probe(THIRD))], ['address-conflict'])
        for _ in range(10):
            self.clock.advance(1.0)
            self.manager.tick(say(self.target))
        self.assertEqual((self.net.adds, self.net.kinds()), ([], ['probe']))

    def test_our_own_announce_is_no_conflict(self) -> None:
        """The capture also hears what this machine sends."""
        take_it(self.manager, self.clock, self.target)
        for card in (CLAIM, MANAGEMENT):
            for own in (announce(card), probe(card), gratuitous(card)):
                self.assertEqual(self.manager.on_arp(own), [])
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_frames_from_our_own_cards_are_ignored(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.manager.on_arp(who_has(sender_mac=CLAIM)), [])
        self.assertEqual(self.manager.on_arp(who_has(sender_mac=MANAGEMENT)), [])
        self.assertEqual(self.manager.on_ipv4(MANAGEMENT, frames.Ipv4(ADDRESS, OTHER, 6, b'')), [])
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_a_message_for_another_address_is_ignored(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.manager.on_arp(who_has(target_ip=OTHER)), [])
        self.assertEqual(self.manager.on_mac(OTHER), [])
        self.assertEqual(self.net.on, {ADDRESS: 27})

    def test_a_who_has_for_an_address_not_held_is_not_answered(self) -> None:
        self.manager.tick(say(self.target, ok=False))
        self.manager.on_arp(who_has())
        self.manager.tick(say(self.target, ok=False))
        self.assertEqual(self.net.kinds(), [])


class AnsweringWhoHas(unittest.TestCase):
    """A who-has is answered unicast to the asker, and only while the claim is held and the
    lease runs. The answer is judged at the moment it is sent, not when the frame arrived."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = guest_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_a_who_has_gets_a_unicast_reply(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(who_has())
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM + ['announce', 'reply'])
        ethernet = frames.parse_ethernet(self.net.sent[-1])
        assert ethernet is not None
        self.assertEqual(ethernet.dst, OWNER)               # unicast: a broadcast would tell
        arp = frames.parse_arp(ethernet.payload)             # the whole LAN the address is taken
        assert arp is not None
        self.assertEqual((arp.sender_mac, arp.sender_ip, arp.target_ip), (CLAIM, ADDRESS, ASKER))

    def test_a_who_has_is_not_answered_before_the_address_is_held(self) -> None:
        for wait_s in (0.0, 1.0, 1.0, 1.9):                  # the three probes, and the wait after them
            self.clock.advance(wait_s)
            self.manager.tick(say(self.target))
            self.manager.on_arp(who_has())
            self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM)

    def test_a_reply_is_not_sent_twice_for_one_who_has(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(who_has())
        self.manager.tick(say(self.target))
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds().count('reply'), 1)

    def test_a_queued_answer_that_waits_past_the_lease_is_dropped(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(who_has())
        self.clock.advance(7.0)                              # the lease runs out first
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'] * PROBE_NUM + ['announce'])

    def test_a_reply_that_cannot_be_sent_is_a_problem_not_a_crash(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(who_has())
        self.net.fail_send = True
        notes = self.manager.tick(say(self.target))
        self.assertEqual([note.cause for note in notes], ['answer-failed'])
        self.assertIn('could not be sent', notes[0].text)

    def test_a_flood_of_questions_drops_the_oldest(self) -> None:
        """The queue of questions is bounded: under a flood the oldest are dropped, and the
        answerer still answers, and still ends."""
        take_it(self.manager, self.clock, self.target)
        for _ in range(300):
            self.manager.on_arp(who_has())
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds().count('reply'), 256)


class AChangeOfScope(unittest.TestCase):
    """The engine may judge an address as the host's own or as a guest's. A change of scope
    releases instead of carrying the claim over."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = host_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_a_verdict_of_another_scope_releases_and_relabels(self) -> None:
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.tick({ADDRESS: Verdict(True, 'guest', '')})
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertIn('scope changed', notes[0].text)
        self.assertEqual(self.manager.scope_of(ADDRESS), 'guest')
        self.assertEqual(self.net.on, {})


class TheStartGate(unittest.TestCase):
    """A guest start is asked for only after its address is handed back, and the address stays
    handed back until the start shows or gives up."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = guest_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_a_pending_start_blocks_the_claim(self) -> None:
        self.manager.hold_start(VMID)
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.sent, [])
        self.assertEqual(self.net.on, {})

    def test_a_hold_that_times_out_lifts(self) -> None:
        self.manager.hold_start(VMID)
        self.clock.advance(PENDING_START_S + 1.0)
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_start_that_has_shown_itself_ends_the_hold(self) -> None:
        self.manager.hold_start(VMID)
        self.manager.start_seen(VMID)
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_host_that_is_proven_off_has_no_start_under_way(self) -> None:
        self.manager.hold_start(VMID)
        off = {ADDRESS: Verdict(True, HOST_SCOPE, '')}
        self.manager.tick(off)                               # the scope changes first
        for wait_s in (0.0, 1.0, 1.0, 2.0):
            self.clock.advance(wait_s)
            self.manager.tick(off)
        self.assertEqual(self.net.on, {ADDRESS: 27})
        self.manager.tick({ADDRESS: Verdict(False, 'guest', 'The host runs again.')})
        self.assertEqual(self.net.on, {})
        take_it(self.manager, self.clock, self.target)      # and the old hold is gone for good
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_confirmed_failure_lifts_the_hold_for_newer_proof(self) -> None:
        self.manager.hold_start(VMID)
        self.manager.finish_start(VMID, confirmed_failed=True)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'])

    def test_an_unknown_outcome_keeps_the_hold(self) -> None:
        self.manager.hold_start(VMID)
        self.manager.finish_start(VMID, confirmed_failed=False)
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.sent, [])

    def test_proof_that_predates_the_failure_does_not_lift_the_hold(self) -> None:
        self.manager.tick(say(self.target))                  # affirmative evidence, ok_since set
        self.manager.hold_start(VMID)
        self.manager.finish_start(VMID, confirmed_failed=True)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe'])       # still the first probe only
        self.manager.tick({})                                # the evidence turns away and back
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.kinds(), ['probe', 'probe'])

    def test_proof_from_before_the_failure_never_lifts_the_hold_however_long_it_goes_on(self) -> None:
        self.manager.tick(say(self.target, ok=False))
        self.clock.advance(1.0)
        self.manager.hold_start(VMID)
        self.manager.tick(say(self.target))                  # the guest still looks stopped
        self.clock.advance(1.0)
        self.manager.finish_start(VMID, confirmed_failed=True)
        for _ in range(30):
            self.manager.tick(say(self.target))
            self.clock.advance(1.0)
        self.assertEqual(self.net.sent, [])
        self.manager.tick(say(self.target, ok=False))        # locked, say: new evidence, but not for it
        self.clock.advance(1.0)
        self.assertEqual(self.net.sent, [])
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_release_for_start_hands_the_address_back_first(self) -> None:
        take_it(self.manager, self.clock, self.target)
        allowed, notes = self.manager.release_for_start(VMID)
        self.assertTrue(allowed)
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])
        (line,) = self.manager.status()
        self.assertEqual(line.state, 'idle')

    def test_release_for_start_refuses_while_the_address_will_not_go(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.net.fail_remove = True
        self.manager.release(ADDRESS, 'a first try')
        allowed, _ = self.manager.release_for_start(VMID)
        self.assertFalse(allowed)
        self.assertIn(ADDRESS, self.net.on)

    def test_release_for_a_guest_without_an_address_always_proceeds(self) -> None:
        allowed, notes = self.manager.release_for_start(VMID + 1)
        self.assertTrue(allowed)
        self.assertEqual(notes, [])

    def test_a_start_pending_while_held_releases_at_the_next_pass(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.hold_start(VMID)
        self.manager.tick(say(self.target))
        self.assertEqual(self.net.on, {})

    def test_the_hold_is_in_place_before_the_address_is_free(self) -> None:
        """Between the two, somebody else's look at the address could claim it again."""
        held: list[bool] = []
        remove = self.net.remove_address

        def watched(address: str) -> None:
            hold = self.manager._holds.get(VMID)
            held.append(hold is not None and hold.until > self.clock.monotonic())
            remove(address)

        take_it(self.manager, self.clock, self.target)
        self.net.remove_address = watched       # type: ignore[method-assign]
        self.assertTrue(self.manager.release_for_start(VMID)[0])
        self.assertEqual(held, [True])

    def test_a_pending_start_outlasts_every_budget_of_the_controller(self) -> None:
        """Whoever starts the guest may still be at it for this long. The address must not be taken
        under a guest that boots at last."""
        wake = WakeConfig()
        budgets = {
            'a wake, and the guests after it': wake.ready_timeout_s + wake.autostart_grace_s
            + engine.START_ROUNDS * engine.START_LIMIT_S,
            'a claim': claims.START_TRIES * claims.REPEAT_S + claims.LATE_START_S,
            'a wake front': part.MAX_STARTS * part.START_AGAIN_S,
        }
        for who, budget_s in budgets.items():
            with self.subTest(who):
                manager = started(FakeNet(), self.clock, self.target)
                manager.hold_start(VMID)
                self.clock.advance(budget_s)
                take_it(manager, self.clock, self.target)
                self.assertEqual(manager.holds(), {})

    def test_a_failed_start_does_not_end_the_rest_after_a_conflict(self) -> None:
        take_it(self.manager, self.clock, self.target)
        self.manager.on_arp(probe(THIRD))                    # another machine wants the address
        self.manager.hold_start(VMID)
        self.manager.finish_start(VMID, confirmed_failed=True)
        sent = len(self.net.sent)
        for _ in range(int(CONFLICT_BACKOFF_S)):
            self.manager.tick({})                            # the proof turns away and back: it is newer
            self.manager.tick(say(self.target))
            self.assertEqual(len(self.net.sent), sent)
            self.clock.advance(1.0)
        self.manager.tick(say(self.target))
        self.assertEqual(len(self.net.sent), sent + 1)       # the rest is over, and so is the hold


class AGuestThatStillTalks(unittest.TestCase):
    """Proxmox calls the guest stopped, and its network card was on the wire a moment ago."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()

    def test_it_is_not_answered_for_until_its_card_is_silent(self) -> None:
        target = guest_target()
        manager = started(self.net, self.clock, target)
        manager.on_mac(OWNER)
        self.clock.advance(HEARD_S - 1.0)
        manager.tick(say(target))
        self.assertEqual(self.net.sent, [])
        self.assertIn('heard a moment ago', manager.status()[0].problem)
        self.clock.advance(1.0)
        take_it(manager, self.clock, target)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_host_that_is_proven_off_needs_no_silence(self) -> None:
        manager = started(self.net, self.clock, host_target())
        manager.on_mac(OWNER)
        manager.tick(say(host_target()))
        self.assertEqual(self.net.kinds(), ['probe'])


class WatchingOnly(unittest.TestCase):
    """OBSERVE mode: every claim is given back and nothing is claimed until the daemon is told
    to answer again."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.net = FakeNet()
        self.listeners = Listeners()
        self.target = guest_target()
        self.manager = started(self.net, self.clock, self.target, listeners=self.listeners)

    def test_suspend_gives_everything_back(self) -> None:
        take_it(self.manager, self.clock, self.target)
        notes = self.manager.suspend()
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertEqual(self.net.on, {})
        self.assertEqual(self.listeners.unbound, [ADDRESS])

    def test_nothing_is_claimed_while_suspended(self) -> None:
        self.manager.suspend()
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.sent, [])
        self.assertEqual(self.net.on, {})

    def test_resume_starts_claiming_again(self) -> None:
        self.manager.suspend()
        self.manager.resume()
        take_it(self.manager, self.clock, self.target)
        self.assertEqual(self.net.on, {ADDRESS: 8})

    def test_a_stray_is_retried_at_every_tick_suspended_or_not(self) -> None:
        """A removal the kernel refused is tried again at every tick: suspending stops the claims,
        not the work of taking back what is already gone."""
        take_it(self.manager, self.clock, self.target)
        self.net.fail_remove = True
        self.manager.release(ADDRESS, 'the guest woke up')       # the removal fails: a stray
        self.manager.suspend()                                    # suspending fails to drop it too
        self.assertEqual(self.net.on, {ADDRESS: 8})
        self.net.fail_remove = False
        notes = self.manager.tick({})
        self.assertEqual([note.cause for note in notes], ['address-released'])
        self.assertEqual(self.net.on, {})


class TheLines(unittest.TestCase):
    """What ``hostnap answer status`` and the web page read: one line per address, with its
    scope, its state, the lease left, and any problem."""

    def test_a_host_line_and_a_guest_line(self) -> None:
        clock = FakeClock()
        net = FakeNet()
        host, guest = host_target(ADDRESS), guest_target(OTHER, VMID)
        manager = started(net, clock, host, guest)
        lines = manager.status()
        self.assertEqual([(line.address, line.scope, line.state, line.guest) for line in lines],
                         [(ADDRESS, 'host', 'idle', None), (OTHER, 'guest', 'idle', VMID)])
        self.assertEqual([line.lease_left_s for line in lines], [None, None])

    def test_a_held_line_shows_the_lease_left(self) -> None:
        clock, net = FakeClock(), FakeNet()
        target = host_target()
        manager = started(net, clock, target)
        take_it(manager, clock, target)
        (line,) = manager.status()
        self.assertEqual((line.state, line.scope, line.lease_left_s, line.problem),
                         ('held', 'host', 25.0, ''))

    def test_holds_lists_only_what_is_on_the_interface(self) -> None:
        clock, net = FakeClock(), FakeNet()
        target = host_target()
        manager = started(net, clock, target)
        self.assertEqual(manager.holds(), {})
        take_it(manager, clock, target)
        self.assertEqual(manager.holds(), {ADDRESS: target})
        manager.release(ADDRESS, 'a try')
        self.assertEqual(manager.holds(), {})


class TheTimings(unittest.TestCase):
    """The timings are constants, as the design says: none of them is a setting, and each one
    bounds what the RFC or the kernel allows."""

    def test_the_rfc_timings_are_the_rfc_timings(self) -> None:
        self.assertEqual((PROBE_NUM, PROBE_INTERVAL_S, ANNOUNCE_WAIT_S, CONFLICT_BACKOFF_S),
                         (3, 1.0, 2.0, 60.0))

    def test_a_lease_is_always_shorter_than_the_life_of_the_address(self) -> None:
        for scope in (HOST_SCOPE, GUEST_SCOPE):
            self.assertGreater(valid_lft(scope), lease_s(scope))
            self.assertLess(lease_s(scope), 30.0)            # a dead daemon loses the address


class TheHoldKey(unittest.TestCase):
    """The hold of a guest is keyed by the guest's vmid alone."""

    def test_the_manager_deletes_a_hold_by_the_guest_key_alone(self) -> None:
        """The code names the guest's own key when it deletes the hold. It does not fall back
        on a zero that names no guest."""
        source = inspect.getsource(ClaimManager._hold_blocks)
        self.assertNotIn(' or 0', source)


if __name__ == '__main__':
    unittest.main()
