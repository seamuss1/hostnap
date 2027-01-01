"""What the engine hears from the fronts, the guests started for them, and listeners that cannot
listen."""
from __future__ import annotations

import socket
import threading
import unittest
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any
from unittest import mock

from hostnap import claims, holds
from hostnap.answer import Answerer
from hostnap.config import HookConfig, HostPort
from hostnap.fronts import Fronts, State
from hostnap.fronts.listener import Listener
from hostnap.fronts.service import Desk, _SharedProbe, guest_key
from hostnap.hooks import HookRunner
from hostnap.model import (
    Blocker,
    GuestState,
    HookMoment,
    HostnapError,
    HostView,
    Kind,
    Phase,
    Power,
    Refused,
    Unavailable,
)
from hostnap.ports import Finished
from hostnap.store import decode, encode
from tests.test_answer_part import answer_config, guest_entry
from tests.test_answer_support import ADDRESS, FakeNet, Listeners
from tests.test_fronts_support import LOOPBACK, QUICK, FrontCase, read_all, until

DESKTOP, RENDER = 4002, 4003


def guest(vmid: int, status: str = 'stopped', lock: str | None = None) -> GuestState:
    return GuestState(vmid, 'qemu', f'guest-{vmid}', status, lock=lock)


class Guests(FrontCase):
    """A front that names a guest gets it started, in the engine's thread and nowhere else."""

    def setUp(self) -> None:
        super().setUp()
        self.front(self.tcp(self.service(), guest=DESKTOP, wake_on='connect'))

    def ask(self) -> None:
        self.connect()
        until(lambda: self.fronts.status()[0].waiting)

    def seen(self, *guests: GuestState) -> State | None:
        self.tick(guests)
        return self.fronts.status()[0].state

    def test_the_guest_is_started_once_the_host_is_awake(self) -> None:
        self.ask()
        self.tick([guest(DESKTOP)])
        self.assertEqual(self.starter.started, [])          # the host is still off
        self.wake()
        for _ in range(3):
            self.assertIs(self.seen(guest(DESKTOP)), State.WAKING)
        self.assertEqual(self.starter.started, [DESKTOP])
        self.seen(guest(DESKTOP, 'running'))
        self.assertEqual([event.detail for event in self.events('guest-started')], [{'guest': DESKTOP}])
        self.clock.jump(300)
        self.seen(guest(DESKTOP))                           # its user has switched it off again
        self.assertEqual(self.starter.started, [DESKTOP])

    def test_a_guest_that_somebody_is_connected_to_is_visited(self) -> None:
        self.assertFalse(self.fronts.is_visited(DESKTOP))
        self.ask()                                          # the connection is silent
        self.assertTrue(self.fronts.is_visited(DESKTOP))
        self.assertFalse(self.fronts.is_visited(RENDER))

    def test_use_through_a_front_is_remembered_after_the_connection_is_gone(self) -> None:
        self.assertFalse(self.fronts.used_since(DESKTOP, 0.0))
        moment = self.clock.monotonic()
        sock = self.connect()
        until(lambda: self.fronts.status()[0].waiting)      # the request is on its way
        self.assertTrue(self.fronts.used_since(DESKTOP, moment))
        self.assertTrue(self.fronts.is_visited(DESKTOP))
        sock.close()
        self.assert_nobody_left()
        self.assertFalse(self.fronts.is_visited(DESKTOP))
        self.assertTrue(self.fronts.used_since(DESKTOP, moment))    # the use stays, the page was small
        self.assertFalse(self.fronts.used_since(DESKTOP, self.clock.monotonic()))

    def test_nothing_is_started_unasked(self) -> None:
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP)), State.ASLEEP)
        self.assertEqual(self.starter.started, [])

    def test_the_wish_survives_a_crash_and_ends_with_the_demand(self) -> None:
        self.ask()
        self.wake()
        self.fronts.stop()                                  # its clients are gone as well
        after = Fronts([self.relay().front], self.host, self.store, self.clock, self.starter, lambda: None,
                       limits=QUICK)
        self.addCleanup(after.stop)
        after.step(self.look([guest(DESKTOP)]))
        self.assertEqual(self.starter.started, [DESKTOP])
        self.clock.jump(2000)
        after.step(self.look([guest(DESKTOP)]))
        self.assertEqual(self.starter.started, [DESKTOP])
        with self.store.read() as tx:
            self.assertIsNone(tx.get(guest_key(DESKTOP)))

    def test_the_intent_is_saved_before_the_request(self) -> None:
        self.ask()
        self.wake()

        def crash(vmid: int, type: str) -> str | None:
            with self.store.read() as tx:
                self.assertEqual(tx.get(guest_key(vmid))['starts'], 1)
            raise KeyboardInterrupt

        self.starter.start_guest = crash       # type: ignore[method-assign]
        with self.assertRaises(KeyboardInterrupt):
            self.tick([guest(DESKTOP)])

    def test_a_guest_that_does_not_start_is_given_up_and_reported_once(self) -> None:
        self.ask()
        self.wake()
        for _ in range(6):
            state = self.seen(guest(DESKTOP))
            self.clock.jump(61)
        self.assertEqual((self.starter.started, state), ([DESKTOP] * 3, State.FAILED))
        self.assert_nobody_left()                           # waiting is no use any more
        self.clock.jump(300)
        self.connect()
        until(lambda: self.fronts.status()[0].state is State.WAKING)
        self.starter.fail = HostnapError('no such disk')
        self.assertIs(self.seen(guest(DESKTOP)), State.FAILED)
        self.assertIn('no such disk', self.fronts.status()[0].text)
        self.assertEqual(len(self.events('guest-start-failed')), 1)

    def test_the_trouble_is_over_when_nobody_asks_any_more(self) -> None:
        """An on-demand guest may stay off for weeks. Until then the alert would stand as open."""
        self.starter.fail = HostnapError('no such disk')
        self.ask()
        self.wake()
        self.tick([guest(DESKTOP)])
        self.assertEqual(len(self.events('guest-start-failed')), 1)
        self.clock.jump(5000)
        self.tick([guest(DESKTOP)])
        self.tick([guest(DESKTOP)])
        cleared = [event.detail['key'] for event in self.events('fault-cleared')]
        self.assertEqual(cleared, [f'guest:{DESKTOP}'])

    def test_a_program_that_keeps_asking_does_not_restart_a_broken_guest(self) -> None:
        self.starter.fail = HostnapError('no such disk')
        self.ask()
        self.wake()
        self.tick([guest(DESKTOP)])
        for _ in range(5):
            self.clock.jump(20)
            with suppress(ConnectionResetError):     # it may be turned away before it is through
                self.connect()
            self.assert_nobody_left()
            self.tick([guest(DESKTOP)])
        self.assertEqual(len(self.starter.started), 1)

    def test_further_clients_do_not_start_the_count_again(self) -> None:
        self.wake()
        for clients in (1, 2, 3):
            self.connect()
            until(lambda clients=clients: self.fronts.status()[0].waiting == clients)
            self.tick([guest(DESKTOP)])
            self.clock.jump(61)
        self.assertIs(self.seen(guest(DESKTOP)), State.FAILED)
        self.assertEqual(self.starter.started, [DESKTOP] * 3)

    def test_a_lost_answer_is_looked_up_before_it_is_repeated(self) -> None:
        self.starter.fail = Unavailable('no answer')
        self.ask()
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP)), State.WAKING)
        self.assertIs(self.seen(guest(DESKTOP)), State.WAKING)
        self.assertEqual(len(self.starter.started), 1)
        self.clock.jump(61)
        self.seen(guest(DESKTOP, 'running'))
        self.assertEqual(len(self.starter.started), 1)

    def test_a_guest_waits_for_what_it_needs(self) -> None:
        self.ask()
        self.wake()
        for others, word in (([guest(DESKTOP, lock='backup')], 'backup'),
                             ([guest(DESKTOP), guest(RENDER, 'running')], 'Guest 4003 (render) is using'),
                             ([guest(DESKTOP, 'suspended')], 'suspended')):
            self.assertIs(self.seen(*others), State.BUSY)
            self.assertIn(word, self.fronts.status()[0].text)
        self.claim('granted', RENDER)
        self.assertIs(self.seen(guest(DESKTOP)), State.BUSY)
        self.assertIn('ada has claimed the graphics card card0', self.fronts.status()[0].text)
        self.assertEqual(self.starter.started, [])
        self.claim('released', RENDER)
        self.assertIs(self.seen(guest(DESKTOP)), State.WAKING)
        self.assertEqual(self.starter.started, [DESKTOP])

    def test_a_busy_card_shows_before_anybody_asks(self) -> None:
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.BUSY)
        self.assertIn('Guest 4003 (render) is using the graphics card card0', self.fronts.status()[0].text)
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER)), State.ASLEEP)
        self.assertEqual((self.starter.started, self.demands()), ([], []))

    def test_a_start_that_proxmox_refuses_is_not_tried_again(self) -> None:
        self.starter.fail = HostnapError('no space left on device')
        self.ask()
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP)), State.FAILED)
        self.starter.fail = None
        for _ in range(4):
            self.clock.jump(61)
            self.assertIs(self.seen(guest(DESKTOP)), State.FAILED)
        self.assertEqual(self.starter.started, [DESKTOP])
        self.assertIn('no space left on device', self.fronts.status()[0].text)

    def test_a_claim_for_this_guest_is_no_obstacle(self) -> None:
        self.ask()
        self.wake()
        self.claim('granted', DESKTOP)
        self.seen(guest(DESKTOP))
        self.assertEqual(self.starter.started, [DESKTOP])

    def test_a_claim_that_is_being_prepared_has_the_card(self) -> None:
        self.ask()
        self.wake()
        self.claim('preparing', RENDER)
        self.assertIs(self.seen(guest(DESKTOP)), State.BUSY)
        self.assertEqual(self.starter.started, [])

    def test_a_claim_that_has_ended_is_no_obstacle(self) -> None:
        self.ask()
        self.wake()
        self.claim('granted', RENDER)
        self.clock.jump(601)                                # nobody has tidied it up yet
        self.seen(guest(DESKTOP))
        self.assertEqual(self.starter.started, [DESKTOP])

    def test_a_guest_gets_a_minute_before_it_is_started_again(self) -> None:
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP))
        self.clock.jump(55)
        self.seen(guest(DESKTOP))
        self.assertEqual(self.starter.started, [DESKTOP])
        self.clock.jump(6)
        self.seen(guest(DESKTOP))
        self.assertEqual(self.starter.started, [DESKTOP] * 2)

    def test_a_claim_also_has_the_cards_of_its_guest_that_it_does_not_name(self) -> None:
        self.ask()
        self.wake()
        self.claim('preparing', RENDER, 'card1')
        self.assertIs(self.seen(guest(DESKTOP)), State.BUSY)
        self.assertIn('Guest 4003 (render) gets the graphics card card0 with the claim of ada',
                      self.fronts.status()[0].text)
        self.assertEqual(self.starter.started, [])

    def claim(self, state: str, vmid: int, card: str = 'card0') -> None:
        with self.store.tx() as tx:
            tx.execute("INSERT OR REPLACE INTO claims (id, gpus, owner, reason, guest, created, expires, "
                       "ttl, state) VALUES ('c', ?, 'ada', 'x', ?, ?, ?, 600, ?)", encode([card]), vmid,
                       tx.now, tx.now + 600, state)

    def test_a_guest_that_does_not_exist(self) -> None:
        self.ask()
        self.wake()
        self.assertIs(self.seen(guest(4001)), State.FAILED)
        self.assertIn('does not exist', self.fronts.status()[0].text)

    def test_an_unread_list_of_guests_proves_nothing(self) -> None:
        self.ask()
        self.wake()
        look = self.look()
        blind = replace(look, view=HostView(look.now, Power.ON, False))
        self.fronts.blockers(blind)
        self.assertTrue(self.fronts.step(blind))
        self.assertEqual((self.starter.started, self.fronts.status()[0].state), ([], State.WAKING))


class ARunningGuest(FrontCase):
    """A guest that runs is not yet a service that answers."""

    def setUp(self) -> None:
        super().setUp()
        self.target = self.service()
        self.front(self.tcp(self.target, guest=DESKTOP, wake_on='connect', wait_s=60.0))

    def ask(self) -> None:
        self.connect()
        until(lambda: self.fronts.status()[0].waiting)

    def seen(self, status: str) -> State | None:
        self.tick([guest(DESKTOP, status)])
        return self.fronts.status()[0].state

    def assert_it_fails_in_the_end(self) -> None:
        for _ in range(2):
            self.assertIs(self.seen('running'), State.WAKING)
            self.clock.jump(29)
        self.clock.jump(3)
        self.assertIs(self.seen('running'), State.FAILED)
        self.assertEqual(self.fronts.status()[0].text,
                         'Its guest is running, but the service does not answer.')
        self.assert_nobody_left()
        self.assertEqual(self.target.accepted, 0)

    def test_a_guest_that_was_started_and_whose_service_stays_silent_has_failed(self) -> None:
        self.ask()
        self.wake()
        self.seen('stopped')
        self.assertEqual(self.starter.started, [DESKTOP])
        self.assert_it_fails_in_the_end()

    def test_a_guest_that_ran_already_and_whose_service_stays_silent_has_failed(self) -> None:
        self.wake()
        self.seen('running')
        self.ask()
        self.assert_it_fails_in_the_end()
        self.assertEqual(self.starter.started, [])

    def test_a_guest_that_ran_already_is_ready_only_when_its_service_answers(self) -> None:
        self.wake()
        self.assertIsNot(self.seen('running'), State.READY)
        self.ask()
        self.assertIs(self.seen('running'), State.WAKING)
        self.target.up()
        until(lambda: self.fronts.status()[0].state is State.READY)
        self.assertEqual(self.starter.started, [])


class TheAddressOfAGuest(FrontCase):
    """A start that may be under way keeps hostnap from answering for the address of the guest."""

    def setUp(self) -> None:
        super().setUp()
        self.begin()
        self.connect()
        until(lambda: self.fronts.status()[0].waiting)
        self.wake()

    def begin(self) -> None:
        """A new process with the same records."""
        self.net = FakeNet()
        self.answerer = Answerer(answer_config(guest_entry(DESKTOP)), self.store, self.clock, self.net,
                                 Listeners())
        self.answerer.start(threads=False)
        self.fronts = Fronts([self.tcp(self.service(), guest=DESKTOP, wake_on='connect')], self.host,
                             self.store, self.clock, self.starter, self._nudge, limits=self.limits,
                             answer=self.answerer)
        self.fronts.start()
        self.addCleanup(self.fronts.stop)

    def minutes(self, count: int) -> None:
        """Proxmox calls the guest stopped all the time."""
        for _ in range(count * 60):
            look = self.look([guest(DESKTOP)])
            self.answerer.blockers(replace(look, view=replace(look.view, tasks=())))
            self.fronts.blockers(look)
            self.fronts.step(look)
            self.answerer.tick()
            self.clock.jump(1.0)

    def test_it_is_free_after_a_restart(self) -> None:
        self.starter.fail = Unavailable('no answer')        # the request may have arrived
        self.minutes(1)
        self.fronts.stop()
        self.begin()
        self.minutes(5)
        self.assertEqual((self.net.adds, self.net.sent), ([], []))

    def test_it_is_free_after_a_mistake_of_hostnap_and_the_start_is_tried_again(self) -> None:
        self.starter.fail = RuntimeError('a mistake behind the request')
        with self.assertRaises(RuntimeError):
            self.minutes(1)
        self.starter.fail = None
        self.minutes(2)
        self.assertGreaterEqual(len(self.starter.started), 2)
        self.assertEqual((self.net.adds, self.net.sent), ([], []))

    def test_without_a_start_it_is_answered_for(self) -> None:
        self.fronts.stop()
        with self.store.tx() as tx:
            tx.delete(guest_key(DESKTOP))
        self.minutes(1)
        self.assertEqual(self.net.adds, [(ADDRESS, 8)])


class Switch(FrontCase):
    """A front whose guest needs a graphics card that another guest holds. The front claims the
    card, so the guest does not wait for ever; the claim is the one that stops the holder and
    starts the guest."""

    def want(self, claim_s: float | None = 600.0) -> None:
        settings: dict[str, Any] = {'guest': DESKTOP, 'wake_on': 'connect'}
        if claim_s is not None:
            settings['claim_s'] = claim_s
        self.front(self.tcp(self.service(), **settings))

    def ask(self) -> None:
        self.connect()
        until(lambda: self.fronts.status()[0].waiting)

    def seen(self, *guests: GuestState) -> State | None:
        self.tick(guests)
        return self.fronts.status()[0].state

    def claims(self) -> list[dict[str, Any]]:
        with self.store.read() as tx:
            return [dict(row) for row in tx.query('SELECT * FROM claims ORDER BY rowid')]

    def wish(self) -> dict[str, Any] | None:
        with self.store.read() as tx:
            return tx.get(guest_key(DESKTOP))

    def set_claim(self, state: str, note: str = '') -> None:
        with self.store.tx() as tx:
            tx.execute('UPDATE claims SET state = ?, note = ?', state, note)

    def test_a_front_claims_a_card_that_another_guest_holds(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        (claim,) = self.claims()
        self.assertEqual(decode(claim['gpus']), ['card0'])
        self.assertEqual((claim['guest'], claim['owner']), (DESKTOP, 'front:desktop'))
        self.assertEqual(claim['state'], 'preparing')
        self.assertTrue(claim['op_id'].startswith('front-4002-'))
        self.assertEqual(self.wish()['claim'], claim['id'])
        self.assertEqual(self.starter.started, [])       # the claim starts the guest, not the front

    def test_a_front_that_claims_offers_the_wake_although_the_card_is_busy(self) -> None:
        self.want()
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.ASLEEP)

    def test_the_claim_is_made_once_for_one_wish(self) -> None:
        self.want()
        self.ask()
        self.wake()
        busy = [guest(DESKTOP), guest(RENDER, 'running')]
        for _ in range(3):
            self.seen(*busy)
            self.clock.jump(61)
        self.assertEqual(len(self.claims()), 1)

    def test_the_front_waits_while_its_claim_is_preparing(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.BUSY)
        (claim,) = self.claims()
        self.assertEqual(claim['state'], 'preparing')
        self.assertIn('using the graphics card', self.fronts.status()[0].text)
        self.assertEqual(self.starter.started, [])

    def test_a_claim_that_fails_is_given_up_by_the_front(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.set_claim('failed', 'Guest 4003 (render) is running and uses card0.')
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.FAILED)
        self.assertIn('Guest 4003 (render) is running and uses card0.',
                      self.events('guest-start-failed')[0].text)
        self.assertEqual(self.starter.started, [])

    def test_a_released_claim_leaves_the_wish_gone(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.set_claim('released')
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.assertIsNone(self.wish())
        self.assertEqual(self.events('guest-start-failed'), [])
        self.assertEqual(self.starter.started, [])

    def test_a_granted_claim_and_a_running_guest_end_the_wish(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.assertEqual(self.wish()['claim'], self.claims()[0]['id'])
        self.set_claim('granted')
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.assertIsNotNone(self.wish())               # the claim has the cards; the guest is next
        self.assertEqual(self.starter.started, [])      # the claim starts the guest, not the front
        self.seen(guest(DESKTOP, 'running'), guest(RENDER, 'stopped'))
        self.assertIsNone(self.wish())

    def test_a_front_without_a_claim_time_waits_as_before(self) -> None:
        self.want(claim_s=None)
        self.ask()
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.BUSY)
        self.assertEqual(self.claims(), [])
        self.assertIn('using the graphics card', self.fronts.status()[0].text)

    def test_a_guest_that_proxmox_works_on_makes_no_claim(self) -> None:
        """A claim takes a card from the guest that holds it. Against a lock it is of no use."""
        self.want()
        self.ask()
        self.wake()
        self.assertIs(self.seen(guest(DESKTOP, lock='backup'), guest(RENDER)), State.BUSY)
        self.assertEqual(self.claims(), [])
        self.assertIs(self.seen(guest(DESKTOP, 'paused'), guest(RENDER)), State.BUSY)
        self.assertEqual(self.claims(), [])

    def test_a_claim_that_cannot_be_made_fails_the_wish_and_says_why(self) -> None:
        self.want()
        self.ask()
        self.wake()
        taken = f'front-{DESKTOP}-{self.wish()["demand"]}'
        with self.store.tx() as tx:
            claims.acquire(tx, claims.ClaimRequest(('card0',), 'alice', 'a render job', 600.0,
                                                   guest=DESKTOP, op_id=taken), self.host)
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.FAILED)
        self.assertIn('got no card: This request id was already used',
                      self.events('guest-start-failed')[0].text)
        self.assertEqual([claim['owner'] for claim in self.claims()], ['alice'])
        self.assertEqual(self.starter.started, [])

    def nobody_asks(self, client: socket.socket) -> None:
        client.close()
        until(lambda: not self.fronts.status()[0].waiting)
        with self.store.tx() as tx:
            for demand in holds.live_demands(tx):
                if demand.source.startswith('front:'):
                    holds.withdraw(tx, demand.id)

    def test_a_claim_without_its_cards_is_given_back_when_nobody_asks_any_more(self) -> None:
        """Or the holder would be stopped, an hour later perhaps, for a guest nobody waits for."""
        self.want()
        client = self.connect()
        until(lambda: self.fronts.status()[0].waiting)
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.assertEqual(self.claims()[0]['state'], 'preparing')
        self.nobody_asks(client)
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.assertIsNone(self.wish())
        self.assertEqual(self.claims()[0]['state'], 'released')

    def test_a_claim_that_has_its_cards_stays_when_nobody_asks_any_more(self) -> None:
        """The guest is starting by then, and how long the card is its own is the owner's setting."""
        self.want()
        client = self.connect()
        until(lambda: self.fronts.status()[0].waiting)
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.set_claim('granted')
        self.nobody_asks(client)
        self.seen(guest(DESKTOP), guest(RENDER))
        self.assertIsNone(self.wish())
        self.assertEqual(self.claims()[0]['state'], 'granted')

    def test_a_claim_whose_wait_is_over_fails_the_wish_before_anybody_recorded_it(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        with self.store.tx() as tx:
            tx.execute('UPDATE claims SET expires = ?', tx.now - 1)
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.FAILED)
        self.assertIn('It was not granted in time.', self.events('guest-start-failed')[0].text)

    def test_a_claim_that_is_long_forgotten_ends_the_wish(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        with self.store.tx() as tx:
            tx.execute('DELETE FROM claims')
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.assertIsNone(self.wish())
        self.assertEqual(self.starter.started, [])

    def test_the_front_says_what_its_claim_waits_for(self) -> None:
        self.want()
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        self.set_claim('preparing', 'Guest 4003 (render) is shutting down to give up the card.')
        self.assertIs(self.seen(guest(DESKTOP), guest(RENDER, 'running')), State.BUSY)
        self.assertEqual(self.fronts.status()[0].text,
                         'Guest 4003 (render) is shutting down to give up the card.')

    def test_the_claim_lasts_the_time_the_front_set(self) -> None:
        self.want(claim_s=600.0)
        self.ask()
        self.wake()
        self.seen(guest(DESKTOP), guest(RENDER, 'running'))
        (claim,) = self.claims()
        self.assertEqual(claim['ttl'], 600)


class Program:
    """The owner's hook program. ``codes``: the exit codes in order, the last of them for every call
    after them; change it between calls. Every call is counted."""
    def __init__(self, *codes: int) -> None:
        self.codes = codes or (0,)
        self.calls = 0

    def run(self, argv, *, stdin: str = '', env=None, timeout_s: float = 20.0) -> Finished:
        code = self.codes[min(self.calls, len(self.codes) - 1)]
        self.calls += 1
        return Finished(code, '', '')


class TheOwnersProgram(FrontCase):
    """A front that names a guest, and the owner's program before its start."""

    def setUp(self) -> None:
        super().setUp()
        self.program = Program()
        self.hooks = HookRunner(replace(self.host, hooks=(
            HookConfig(moment=HookMoment.BEFORE_START, name='start-gate',
                       command=('/usr/local/bin/hook',)),)), self.program, self.store)
        self.front(self.tcp(self.service(), guest=DESKTOP, wake_on='connect'), hooks=self.hooks)

    def ask(self) -> None:
        self.connect()
        until(lambda: self.fronts.status()[0].waiting)

    def seen(self, *guests: GuestState) -> State | None:
        self.tick(guests)
        return self.fronts.status()[0].state

    def tick(self, guests: Sequence[GuestState] | None = None) -> list[Blocker]:
        self.hooks.begin_tick()        # as the engine does at the start of every tick
        return super().tick(guests)

    def hook_rows(self) -> list[str]:
        with self.store.read() as tx:
            return sorted(row['key'] for row in tx.query("SELECT key FROM meta WHERE key LIKE 'hook:%'"))

    def test_the_hook_runs_before_the_start_request(self) -> None:
        """The program runs first; the start goes in the next tick, which looks at the host again
        before it acts."""
        self.ask()
        self.wake()
        self.tick([guest(DESKTOP)])
        self.assertEqual((self.program.calls, self.starter.started), (1, []))
        self.assertIs(self.seen(guest(DESKTOP)), State.WAKING)
        self.assertEqual(self.starter.started, [DESKTOP])

    def test_a_failing_hook_is_tried_three_times_and_then_given_up_with_its_sentence(self) -> None:
        """A failure counts as a start that did not work: the next one comes after a minute, and
        after three of them the wish is given up with the sentence of the hook."""
        self.program.codes = (1,)
        self.ask()
        self.wake()
        for _ in range(3):
            self.tick([guest(DESKTOP)])
            self.clock.jump(61)
        self.assertEqual((self.starter.started, self.program.calls), ([], 3))
        self.assertIs(self.seen(guest(DESKTOP)), State.FAILED)
        self.assertIn('Your hook "start-gate"', self.events('guest-start-failed')[0].text)
        self.assert_nobody_left()                           # waiting is no use any more

    def test_a_hook_that_fails_once_then_passes_starts_the_guest(self) -> None:
        self.program.codes = (1, 0)
        self.ask()
        self.wake()
        self.tick([guest(DESKTOP)])                         # the program fails: a start is missed
        self.clock.jump(61)
        self.tick([guest(DESKTOP)])                         # it runs again, and this time it passes
        self.assertEqual((self.starter.started, self.program.calls), ([], 2))
        self.tick([guest(DESKTOP)])                         # the start goes in the next tick
        self.assertEqual((self.starter.started, self.program.calls), ([DESKTOP], 2))
        self.seen(guest(DESKTOP, 'running'))
        self.assertEqual([event.detail for event in self.events('guest-started')], [{'guest': DESKTOP}])

    def test_the_records_go_with_the_wish(self) -> None:
        """The wish ends when the guest runs for it; its hook records go with it, so the ``meta``
        table does not grow."""
        self.ask()
        self.wake()
        self.tick([guest(DESKTOP)])                         # the program runs
        self.tick([guest(DESKTOP)])                         # the guest is started for the wish
        self.assertEqual((self.starter.started, len(self.hook_rows())), ([DESKTOP], 1))
        self.seen(guest(DESKTOP, 'running'))                # the wish ends: the guest runs
        self.assertEqual(self.hook_rows(), [])


class LongWaits(FrontCase):
    """``wait_s`` may be longer than the time for which a wake keeps the host on."""

    def expires(self) -> float:
        with self.store.read() as tx:
            (demand,) = holds.live_demands(tx)
            return demand.expires

    def test_a_wish_lasts_as_long_as_somebody_waits_for_it(self) -> None:
        self.front(self.tcp(self.service(), guest=DESKTOP, wake_on='connect', wait_s=3600.0))
        sock = self.connect()
        until(lambda: self.fronts.status()[0].waiting)
        self.wake()
        busy = [guest(DESKTOP), guest(RENDER, 'running')]
        for _ in range(4):
            self.tick(busy)
            self.assertIs(self.fronts.status()[0].state, State.BUSY)
            self.clock.jump(800)
            until(lambda: self.expires() > self.clock.now() + 800)
        self.tick([guest(DESKTOP)])
        self.assertEqual((self.starter.started, len(self.demands())), ([DESKTOP], 1))
        self.assertEqual(self.fronts.status()[0].waiting, 1)
        self.clock.jump(500)                                # now its own time is over
        with self.assertRaises(ConnectionResetError):
            sock.recv(1)

    def desk(self, name: str = 'desktop') -> Desk:
        return Desk(name, DESKTOP, self.store, self.clock, QUICK, holds.WakeLimits(), self._nudge)

    def wish(self) -> dict[str, object] | None:
        with self.store.read() as tx:
            return tx.get(guest_key(DESKTOP))

    def test_waiting_never_wakes_the_host_again(self) -> None:
        desk = self.desk()
        desk.ask('x')
        self.wake()
        self.set_phase(Phase.ASLEEP)
        desk.keep()
        self.assertEqual((len(self.demands()), self.waiting()), (1, 0))

    def test_a_stalled_controller_does_not_lose_who_waits(self) -> None:
        desk = self.desk()
        desk.ask('x')
        self.wake()
        self.clock.jump(5000)
        with self.store.tx() as tx:
            tx.delete(guest_key(DESKTOP))                   # it ended with its demand
        desk.keep()
        self.expires()                                      # there is one again
        self.assertIsNotNone(self.wish())

    def test_a_guest_that_was_started_and_stopped_again_stays_off(self) -> None:
        desk = self.desk()
        desk.ask('x')
        self.wake()
        with self.store.tx() as tx:
            tx.delete(guest_key(DESKTOP))                   # it has been started
        desk.keep()
        self.assertIsNone(self.wish())

    def test_the_wish_belongs_to_whoever_still_waits(self) -> None:
        stays, leaves = self.desk('stays'), self.desk('leaves')
        self.set_phase(Phase.AWAKE)
        stays.ask('x')
        self.clock.jump(1)
        leaves.ask('x')
        stays.keep()
        with self.store.read() as tx:
            mine = next(one.id for one in holds.live_demands(tx) if one.source == 'front:stays')
        self.assertEqual(self.wish(), {'demand': mine})


class Broken(Listener):
    tries = 0

    def _bind(self) -> list[socket.socket]:
        self.tries += 1
        raise OSError(99, 'Cannot assign requested address')

    def _wanted_addresses(self) -> tuple[str, ...]:
        return ('192.0.2.5:80',)


class SharedProbe(FrontCase):
    def test_a_result_from_before_the_host_went_off_is_not_believed(self) -> None:
        going, answer = threading.Event(), threading.Event()

        def probe() -> bool:
            going.set()
            return answer.wait(5)

        shared = _SharedProbe(probe, self.clock, every_s=60.0)
        self.assertIsNone(shared.ask(0.0))               # which is not a no
        going.wait(5)
        shared.forget()
        answer.set()
        until(lambda: not shared.is_recent(60.0))        # it has finished, and does not count
        self.assertTrue(shared.ask(5.0))                 # a new one does

    def test_whoever_waits_for_a_result_that_no_longer_counts_learns_nothing(self) -> None:
        answer, found = threading.Event(), []
        shared = _SharedProbe(lambda: answer.wait(5), self.clock, every_s=60.0)
        waiter = threading.Thread(target=lambda: found.append(shared.ask(5.0)))
        waiter.start()
        until(lambda: shared.is_recent(60.0))
        shared.forget()
        answer.set()
        waiter.join()
        self.assertEqual(found, [None])


class Listening(FrontCase):
    def test_a_front_without_its_address_disables_only_itself_and_returns(self) -> None:
        taken = socket.socket()
        self.addCleanup(taken.close)
        taken.bind(('127.0.0.1', 0))
        taken.listen()
        port = taken.getsockname()[1]
        service = self.service()
        with self.assertLogs('hostnap.fronts', 'WARNING'):
            self.front(self.http(service, listen=HostPort('127.0.0.1', port)),
                       self.tcp(service, wake_on='connect'))
        broken, fine = self.fronts.status()
        self.assertEqual((broken.ok, fine.ok), (False, True))
        self.assertIn(f'127.0.0.1:{port}: Address already in use', broken.problem)
        (blocker,) = self.tick()
        self.assertEqual((blocker.kind, blocker.key), (Kind.FAULT, 'front-down:media'))
        address = self.listener(1).addresses[0]
        with socket.create_connection((address.host, address.port), 5):
            until(self.waiting)
        self.assertEqual(len(self.events('front-disabled')), 1)
        taken.close()
        until(lambda: self.fronts.status()[0].ok)
        self.assertNotIn('front-down:media', [blocker.key for blocker in self.tick()])
        self.assertEqual(len(self.events('front-disabled')), 1)      # tried many times, told once

    def test_a_flood_becomes_one_event(self) -> None:
        self.limits = replace(QUICK, report_s=0.2)
        self.front(self.tcp(self.service(), max_connections=1, wake_on='connect'))
        self.connect()
        until(self.waiting)
        for _ in range(30):
            self.connect()

        def counted() -> int:
            return sum(event.detail['counts']['full'] for event in self.events('front-ignored'))

        until(lambda: counted() == 30)
        self.assertLessEqual(len(self.events('front-ignored')), 3)
        self.connect()
        until(lambda: counted() > 30)
        self.assertEqual(counted(), 31)                  # nothing is reported twice

    def test_a_lasting_problem_is_told_once(self) -> None:
        self.front(self.tcp(self.service()))
        listener = Broken(self.relay().front, self.store, self.clock, QUICK)
        with self.assertLogs('hostnap.fronts', 'WARNING'):
            listener.start()
        self.addCleanup(listener.stop)
        until(lambda: listener.tries > 3)
        self.assertEqual(len(self.events('front-disabled')), 1)

    def test_a_burst_that_is_refused_asks_once(self) -> None:
        desk = Desk('desktop', None, self.store, self.clock, QUICK, holds.WakeLimits(), self._nudge)
        with mock.patch.object(holds, 'demand', side_effect=Refused('no', 'later')) as demand:
            for _ in range(3):
                with self.assertRaises(Refused) as caught:
                    desk.ask('x')
                self.assertEqual((str(caught.exception), caught.exception.hint), ('no', 'later'))
        self.assertEqual(demand.call_count, 1)

    def test_the_wake_limits_of_the_configuration_apply(self) -> None:
        self.host = replace(self.host, wake=replace(self.host.wake, automatic_per_day=1, cooldown_s=0.0))
        self.front(self.tcp(self.service(), wake_on='connect'))
        self.connect()
        until(self.waiting)
        self.clock.jump(5000)
        self.connect()
        until(lambda: self.fronts.status()[0].ignored.get('refused'))
        self.assertEqual(len(self.demands()), 1)

    def test_every_front_uses_its_own_name_as_the_source(self) -> None:
        self.front(self.tcp(self.service(), wake_on='connect', allow=LOOPBACK))
        self.connect()
        until(self.waiting)
        with self.store.read() as tx:
            self.assertEqual([one.source for one in holds.waiting(tx)], ['front:desktop'])

    def test_the_same_look_is_answered_in_the_same_way(self) -> None:
        self.set_phase(Phase.AWAKE)
        self.front(self.tcp(self.service(lambda sock, service: read_all(sock), up=True), wake_on='connect'))
        self.tick()
        self.connect().close()
        until(lambda: self.relay().used_since(0.0))
        self.assert_nobody_left()
        look = self.look()
        self.assertEqual([len(self.fronts.blockers(look)) for _ in range(2)], [1, 1])

    def test_phase_waking_is_shown(self) -> None:
        self.set_phase(Phase.WAKING)
        self.front(self.tcp(self.service()))
        self.assertIs(self.fronts.status()[0].state, State.WAKING)


if __name__ == '__main__':
    unittest.main()
