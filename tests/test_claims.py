"""GPU claims: one holder for each card, nothing forced, every claim ends, and a power cut at any
moment leaves nothing behind."""
from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

from hostnap import claims, holds
from hostnap.claims import ClaimRequest, Claims, ClaimStatus
from hostnap.config import HookConfig, HostConfig, parse
from hostnap.hooks import HookRunner
from hostnap.model import HookMoment, Kind, Mode, Phase, Refused, Role
from hostnap.parts import Look
from hostnap.ports import Finished
from hostnap.pve import Endpoint, PveClient, PveView
from hostnap.sim import invariants
from hostnap.sim.controller import SimPorts, simulate
from hostnap.sim.crash import Controller, Lifeline, Outage, When, every_cut, guard_store
from hostnap.sim.labs import small_lab
from hostnap.sim.truth import Actor
from hostnap.sim.world import PERSON, Guest, World
from hostnap.store import Operation, Store, StoreError, Tx
from tests import test_engine_support as support

IN_MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None   # every commit syncs the disk
MEDIA, DESKTOP, NAS, INFERENCE, TRAINING = 4001, 4002, 4101, 4201, 4202
ALWAYS = {MEDIA, NAS, INFERENCE}        # the guests that run when nobody claims anything
CONFIG = parse(f'''
[controller]
time_zone = "UTC"
[host]
name = "titan"
address = "192.0.2.20"
[host.proxmox]
endpoints = ["https://192.0.2.10:8006"]
token_file = "/etc/hostnap/token"
fingerprints = ["{'00112233445566778899aabbccddeeff' * 2}"]
[host.power]
driver = "ipmi"
address = "192.0.2.21"
user = "hostnap"
password_file = "/etc/hostnap/ipmi"
[[host.guest]]
vmid = {MEDIA}
[[host.guest]]
vmid = {DESKTOP}
role = "on_demand"
[[host.guest]]
vmid = {NAS}
[[host.guest]]
vmid = {INFERENCE}
reclaimable = true
stop_timeout = "2m"
[[host.guest]]
vmid = {TRAINING}
role = "on_demand"
[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
[[host.gpu]]
name = "card1"
mapping = "render-card"
guests = [{TRAINING}]
[[backup.target]]
name = "inference"
guest = {INFERENCE}
address = "192.0.2.61"
user = "jobs"
key_file = "/etc/hostnap/key"
known_hosts_file = "/etc/hostnap/known_hosts"
[[backup.window]]
name = "nightly"
at = "02:30"
[[backup.window.job]]
name = "save-models"
kind = "command"
target = "inference"
command = ["save-models"]
max_runtime = "1h"
''')
CARDS = {'card0': '0000:03:00.0', 'card1': 'mapping=render-card'}

# The same host, but guest 4202 uses both cards.
BOTH = replace(CONFIG.host, gpus=(replace(CONFIG.host.gpus[0], guests=(TRAINING,)), CONFIG.host.gpus[1]))

# The same host with the owner's programs before the start and the stop of a guest.
HOOKED = replace(CONFIG.host, hooks=(
    HookConfig(moment=HookMoment.BEFORE_START, name='start-gate', command=('/usr/local/bin/hook',)),
    HookConfig(moment=HookMoment.BEFORE_STOP, name='stop-gate', command=('/usr/local/bin/hook',)),
))


def lab(*, awake: bool = True) -> World:
    world = small_lab(awake=awake)
    world.mappings = {'render-card': '0000:04:00.0'}
    world.bmc = world.plug = None       # the stand-in below does not read them
    world.add_guest(Guest(INFERENCE, 'inference', order=3, gpus=('host=03:00.0;03:00.1,pcie=1',)),
                    running=awake)
    world.guests[INFERENCE].started_at = world.guests[MEDIA].started_at
    world.add_guest(Guest(TRAINING, 'training', onboot=False, gpus=('mapping=render-card,pcie=1',)))
    return world


def ask(*gpus: str, owner: str = 'alice', ttl_s: float = 7200, **more: Any) -> ClaimRequest:
    return ClaimRequest(gpus or ('card0',), owner, 'render', ttl_s, **more)


class Process:
    """As much of the daemon as claims need: it wakes the host for a demand, knows when it is on, and
    then lets the claims do their step."""

    def __init__(self, ports: SimPorts, path: Path, world: World, token: Any, mode: Mode,
                 host: HostConfig = CONFIG.host, *, with_hooks: bool = False) -> None:
        self.world, self.clock, self.mode = world, ports.clock, mode
        self.store = Store(path, ports.clock)
        self.pve = PveClient('titan', [Endpoint('atlas', ports.pve)],
                             f'{token.user}!{token.tokenid}={token.secret}', ports.clock)
        self.hooks = HookRunner(host, ports.runner, self.store) if with_hooks else None
        self.part = Claims(self.store, self.pve, host, CONFIG.backup, hooks=self.hooks)
        self.soon = False

    def look(self) -> Look:
        with self.store.read() as tx:
            phase = tx.operation().phase
        return Look(self.pve.view(), phase, self.clock.now(), self.clock.monotonic(), self.mode)

    def tick(self) -> float:
        if self.hooks is not None:
            self.hooks.begin_tick()        # as the engine does at the start of every tick
        look = self.look()
        self.part.blockers(look)        # the engine asks for them in every tick, whatever the phase
        ready = look.view.api and bool(look.view.quorate)
        with self.store.read() as tx:
            waiting = holds.waiting(tx)
        phase = look.phase
        if not self.world.chassis_on:
            phase = Phase.WAKING if waiting else Phase.ASLEEP
        elif ready:
            phase = Phase.AWAKE
        if phase is not look.phase or (ready and waiting):
            with self.store.tx() as tx:
                tx.save_operation(Operation(phase=phase, started=tx.now, deadline=tx.now + 600))
                if ready:
                    holds.met(tx)
        if phase is Phase.WAKING and not self.world.chassis_on:
            self.world.power_on(Actor.CONTROLLER, 'test')
        self.soon = ready and self.part.step(replace(look, phase=phase))
        return 10.0 if self.soon or not ready else 60.0


class ClaimsCase(unittest.TestCase):
    mode = Mode.ARMED
    awake = True
    host = CONFIG.host

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'hostnap.sqlite3'
        self.world = lab(awake=self.awake)
        self.seen = 0       # requests to shut a guest down that were checked
        self.start()
        self.addCleanup(lambda: self.process.store.close())
        self.set_phase(Phase.AWAKE if self.awake else Phase.ASLEEP)

    def start(self) -> None:
        self.simulation = simulate(self.world)
        self.process = Process(self.simulation.ports(), self.path, self.world,
                               self.simulation.pve.tokens[0], self.mode, self.host)

    def restart(self) -> None:
        """hostnap ends and begins again. Only the disk remembers."""
        self.process.store.close()
        self.start()

    def set_phase(self, phase: Phase) -> None:
        with self.process.store.tx() as tx:
            tx.save_operation(Operation(phase=phase))

    def do(self, function: Callable[..., Any], *args: Any, **options: Any) -> Any:
        with self.process.store.tx() as tx:
            return function(tx, *args, **options)

    def acquire(self, *gpus: str, **more: Any) -> ClaimStatus:
        return self.do(claims.acquire, ask(*gpus, **more), self.host)

    def find(self, claim: ClaimStatus | str) -> ClaimStatus:
        with self.process.store.read() as tx:
            return claims.find(tx, claim if isinstance(claim, str) else claim.claim.id)

    def state(self, claim: ClaimStatus) -> str:
        return self.find(claim).claim.state

    def release(self, claim: ClaimStatus) -> ClaimStatus:
        return self.do(claims.release, claim.claim.id)

    def run_for(self, seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
        end = self.world.now + seconds
        while self.world.now < end:
            delay_s = self.process.tick()
            invariants.check(self.world, report(self.process))
            self.check_what_hostnap_did()
            if until():
                return True
            self.world.advance(min(delay_s, end - self.world.now))
        return until()

    def check_what_hostnap_did(self) -> None:
        """It starts no guest onto a claimed card and shuts down no guest of a granted claim."""
        requests = self.world.entries('guest.shutdown', actor=Actor.CONTROLLER)
        new, self.seen = requests[self.seen:], len(requests)
        with self.process.store.read() as tx:
            granted = [one for one in claims.live(tx) if one.claim.state == 'granted']
        for one in granted:
            self.assertNotIn(f'guest:{one.claim.guest}', [entry.subject for entry in new])
            cards = self.world.cards(CARDS[name] for name in one.claim.gpus)
            for guest in self.world.guests.values():
                if (guest.running and guest.vmid != one.claim.guest
                        and cards & self.world.cards(guest.held_gpus)):
                    last = self.world.entries('guest.start', subject=guest.place)[-1]
                    self.assertIsNot(last.actor, Actor.CONTROLLER, f'guest {guest.vmid} got a claimed card')

    def run_until(self, claim: ClaimStatus, state: str, seconds: float = 1200) -> ClaimStatus:
        self.run_for(seconds, lambda: self.state(claim) == state)
        self.assertEqual(self.state(claim), state, self.find(claim).note)
        return self.find(claim)

    def running(self) -> set[int]:
        return {vmid for vmid, guest in self.world.guests.items() if guest.running}

    def asked(self, what: str) -> list[int]:
        """The guests of which hostnap asked this."""
        return [int(entry.subject.partition(':')[2])
                for entry in self.world.entries(f'guest.{what}', actor=Actor.CONTROLLER)]

    def events(self, cause: str) -> list[str]:
        with self.process.store.read() as tx:
            return [event.text for event in reversed(tx.latest_events(500, cause))]

    def details(self, cause: str, name: str) -> list[Any]:
        with self.process.store.read() as tx:
            return [event.detail.get(name) for event in reversed(tx.latest_events(500, cause))]

    def keys(self, cause: str) -> list[Any]:
        return self.details(cause, 'key')

    def finals(self, cause: str) -> list[Any]:
        return self.details(cause, 'final')

    def leftovers(self) -> int:
        with self.process.store.read() as tx:
            return len(tx.query("SELECT 1 FROM meta WHERE key LIKE 'claim:%'"))

    def refused(self, words: str = '') -> AbstractContextManager[Any]:
        return self.assertRaisesRegex(Refused, words)


def report(process: Process) -> invariants.Report:
    with process.store.read() as tx:
        operation = tx.operation()
        found = claims.live(tx)
        demands = holds.live_demands(tx)
    granted = tuple(invariants.Granted(one.claim.id, tuple(CARDS[name] for name in one.claim.gpus),
                                       one.granted_at or 0.0, one.claim.expires, one.claim.guest)
                    for one in found if one.claim.state == 'granted')
    waiting = (one.claim for one in found if one.claim.state != 'granted')
    return invariants.Report(operation.phase, operation.deadline, claims=granted, holds=tuple(
        invariants.Hold(one.id, one.created, one.expires) for one in (*waiting, *demands)))


class Requests(ClaimsCase):
    """What can be decided without looking at the host."""

    def test_a_wish_that_makes_no_sense_is_refused_and_leaves_nothing(self) -> None:
        for words, request in (
                ('no card named card7', ask('card7')),
                ('needs a card', replace(ask(), gpus=())),
                ('Guest 4999 is not in the configuration', ask(guest=4999)),
                ('Guest 4202 does not use card0', ask('card0', guest=TRAINING)),
                ('duration', ask(ttl_s=59)),
                ('duration', ask(ttl_s=86401)),
                ('duration', ask(ttl_s=float('nan'))),
                ('duration', ask(ttl_s=float('inf'))),
                ('duration', ask(wait_s=float('inf'))),
                ('priority', ask(priority=101)),
                ('priority', ask(priority=True)),
                ('owner', ask(owner='-x')),
                ('reason', replace(ask(), reason=' ')),
                ('request', ask(op_id='x y'))):
            with self.subTest(request), self.refused(words):
                self.do(claims.acquire, request, CONFIG.host)
        with self.refused('No graphics card is configured'):
            self.do(claims.acquire, ask(), replace(CONFIG.host, gpus=()))
        with self.process.store.read() as tx:
            self.assertEqual((claims.live(tx), holds.live_demands(tx)), ((), ()))

    def test_a_retry_with_the_same_request_id_never_makes_a_second_claim(self) -> None:
        first = self.acquire(op_id='job-1')
        self.assertEqual(self.acquire(op_id='job-1').claim.id, first.claim.id)
        for card, more in (('card1', {}), ('card0', {'owner': 'bob'}), ('card0', {'guest': DESKTOP})):
            with self.subTest(card, **more), self.refused('different claim'):
                self.acquire(card, op_id='job-1', **more)
        self.release(first)
        again = self.acquire(op_id='job-1')
        self.assertEqual((again.claim.id, again.claim.state), (first.claim.id, 'released'))
        with self.process.store.read() as tx:
            self.assertEqual(claims.live(tx), ())

    def test_every_live_claim_keeps_the_host_on_and_says_why(self) -> None:
        self.acquire()
        self.acquire(owner='bob')
        found = self.process.part.blockers(self.process.look())
        self.assertEqual({(blocker.kind, blocker.key[:6]) for blocker in found}, {(Kind.IN_USE, 'claim:')})
        self.assertEqual([blocker.reason for blocker in found],
                         ['alice waits for card0: render', 'bob waits for card0: render'])
        self.assertEqual({blocker.until for blocker in found}, {self.world.now + claims.WAIT_S})

    def test_claims_that_cannot_be_read_are_a_fault(self) -> None:
        look = self.process.look()
        with unittest.mock.patch.object(self.process.store, 'read', side_effect=StoreError('no')):
            found = self.process.part.blockers(look)
        self.assertEqual([(one.kind, one.key) for one in found], [(Kind.FAULT, 'claims-unread')])

    def test_a_claim_ends_by_itself_even_if_nobody_looks_after_it(self) -> None:
        claim = self.acquire(wait_s=600)
        self.world.advance(599)
        self.assertEqual(self.state(claim), 'preparing')
        self.world.advance(1)
        self.assertEqual((self.state(claim), self.find(claim).left_s), ('failed', 0))
        self.assertEqual(self.process.part.blockers(self.process.look()), [])

    def test_the_queue_follows_priority_then_age(self) -> None:
        holder = self.acquire()
        late, urgent = self.acquire(owner='bob'), self.acquire(owner='carol', priority=5)
        self.assertEqual(self.find(late).note, 'alice has card0: render')
        self.release(holder)
        self.assertEqual((self.state(urgent), self.state(late)), ('preparing', 'queued'))
        first = self.acquire(owner='dave', priority=100)
        self.assertEqual((self.state(urgent), self.state(first)), ('preparing', 'queued'),
                         'priority never evicts a holder')

    def test_a_claim_for_two_cards_is_not_overtaken_by_one_for_the_other_card(self) -> None:
        self.acquire('card0')
        both = self.acquire('card0', 'card1', owner='bob')
        behind = self.acquire('card1', owner='carol')
        self.assertEqual((self.state(both), self.state(behind)), ('queued', 'queued'))
        self.assertIn('bob is ahead in the queue for card1', self.find(behind).note)
        free = self.release(both)
        self.assertEqual((free.claim.state, self.state(behind)), ('released', 'preparing'))

    def test_a_claim_that_waited_in_vain_still_says_for_whom(self) -> None:
        self.acquire()
        claim = self.acquire(owner='bob', wait_s=60)
        self.acquire(owner='carol')
        self.world.advance(60)
        note = 'It was not granted in time. alice has card0: render'
        self.assertEqual((self.state(claim), self.find(claim).note), ('failed', note))
        self.process.tick()
        self.assertEqual(self.find(claim).note, note)

    def test_nobody_who_was_behind_is_blamed(self) -> None:
        for owner, wait_s in (('alice', 60), ('bob', 60), ('carol', 3600)):
            self.acquire(owner=owner, wait_s=wait_s)
        self.world.advance(60)
        self.process.tick()
        self.assertEqual(self.events('claim-failed')[1], 'bob did not get card0. It was not granted in time.')

    def test_nothing_is_done_that_could_not_be_recorded(self) -> None:
        self.acquire()
        self.world.advance(200)
        with unittest.mock.patch.object(Store, 'durable', new=False):
            self.run_for(300)
        self.assertEqual(self.asked('shutdown'), [])

    def test_a_queued_claim_moves_up_when_the_holder_expires(self) -> None:
        self.acquire(wait_s=60)
        second = self.acquire(owner='bob')
        self.world.advance(61)
        self.process.part.step(self.process.look())
        self.assertEqual(self.state(second), 'preparing')

    def test_a_release_can_be_repeated_and_needs_the_id(self) -> None:
        claim = self.acquire()
        for _ in range(2):
            self.assertEqual(self.release(claim).claim.state, 'released')
        self.assertEqual(len(self.events('claim-released')), 1)
        with self.refused('no claim'):
            self.do(claims.release, 'c-0')
        with self.process.store.read() as tx:
            self.assertEqual(holds.live_demands(tx), ())

    def test_a_claim_that_waits_cannot_be_renewed(self) -> None:
        with self.refused('still waits'):
            self.do(claims.renew, self.acquire().claim.id, 3600)

    def test_a_claim_refused_for_another_owner_wakes_nothing(self) -> None:
        """The host is off and another owner's claim holds the cards past this claim's wait: the
        refusal comes before the demand, so no power is spent on a wake that serves nothing."""
        alice = self.acquire('card1')
        self.run_until(alice, 'granted')
        self.set_phase(Phase.ASLEEP)
        with self.refused('alice has card1 for another 120 minutes. This claim may wait for 10 minutes.'):
            self.acquire('card1', owner='bob', wait_s=600)
        with self.process.store.read() as tx:
            self.assertEqual(holds.waiting(tx), ())
            self.assertEqual([one.claim.id for one in claims.live(tx)], [alice.claim.id])

    def test_another_owners_lease_that_ends_first_is_no_cover(self) -> None:
        """A claim of another owner that ends inside this claim's wait is no reason to refuse: the
        queue serves this claim in time, and the demand is made. One that outlasts the wait is."""
        alice = self.acquire('card1', ttl_s=600)
        self.run_until(alice, 'granted')
        self.set_phase(Phase.ASLEEP)
        bob = self.acquire('card1', owner='bob', wait_s=3600)
        self.assertEqual(self.state(bob), 'queued')
        with self.process.store.read() as tx:
            self.assertTrue(holds.waiting(tx))
        self.release(bob)
        self.do(claims.renew, alice.claim.id, 7200)
        with self.refused('alice has card1'):
            self.acquire('card1', owner='bob', wait_s=300)
        with self.process.store.read() as tx:
            self.assertEqual(holds.waiting(tx), ())

    def test_a_release_reports_each_piece_given_back(self) -> None:
        claim = self.acquire(guest=DESKTOP)
        with self.process.store.read() as tx:
            work = claims._load_work(tx, claim.claim.id)
        self.do(claims._save_work, claim.claim.id, replace(work, stopped=(MEDIA,)))
        before = self.do(claims.pieces, claim.claim.id)
        self.release(claim)
        with self.process.store.read() as tx:
            given = claims.given_back(tx, before, CONFIG.host)
        self.assertEqual(given, (claims.Effect('demand', 'withdrawn'),
                                 claims.Effect(f'guest:{MEDIA}', 'starts again'),
                                 claims.Effect(f'guest:{DESKTOP}', 'untouched')))
        again = self.release(claim)
        self.assertEqual(again.claim.state, 'released')
        with self.process.store.read() as tx:
            again_given = claims.given_back(tx, claims.pieces(tx, claim.claim.id), CONFIG.host)
        self.assertEqual(again_given, given)

    def test_a_plain_claim_released_before_its_grant_reports_its_demand(self) -> None:
        """A claim that ends before its grant gives back the demand that asked for the host. Its
        record goes with the end, so the pieces are read before the release."""
        claim = self.acquire('card0')
        before = self.do(claims.pieces, claim.claim.id)
        self.assertTrue(before.demand)
        self.release(claim)
        with self.process.store.read() as tx:
            self.assertFalse(claims.pieces(tx, claim.claim.id).demand)
            self.assertEqual(claims.given_back(tx, before, CONFIG.host),
                             (claims.Effect('demand', 'withdrawn'),))

    def test_a_granted_claim_release_says_what_it_will_ask_of_its_guest(self) -> None:
        """The demand of a granted claim ended when the host woke; the release does not speak of it
        again. It says what hostnap will ask of the guest the claim started."""
        claim = self.acquire('card0', guest=DESKTOP, ttl_s=600)
        self.run_until(claim, 'granted')
        before = self.do(claims.pieces, claim.claim.id)
        self.assertEqual(before.demand, '')
        self.release(claim)
        with self.process.store.read() as tx:
            given = claims.given_back(tx, before, CONFIG.host)
        self.assertNotIn(claims.Effect('demand', 'withdrawn'), given)
        self.assertIn(claims.Effect(f'guest:{DESKTOP}', 'stops when idle'), given)

    def test_a_release_mid_preparation_undoes_a_saved_start_intent(self) -> None:
        """The engine saves what it is about to do and reads the claim again before it does it: a
        claim given back meanwhile is not prepared any further, and its guest is never started."""
        claim = self.acquire(guest=DESKTOP)
        self.assertEqual(self.state(claim), 'preparing')
        job = claims._Job(claim.claim, claim.note, claims._Work())
        self.assertTrue(self.process.part._save_intent(job, claims._Work(started=True)))
        self.release(claim)
        self.assertFalse(self.process.part._save_intent(job, claims._Work(started=True)))
        self.assertEqual(self.asked('start'), [])


class WhileTheHostIsOff(ClaimsCase):
    awake = False

    def test_a_claim_wakes_the_host_and_its_time_begins_when_it_is_granted(self) -> None:
        claim = self.acquire('card1', ttl_s=900)
        self.world.host.post_s = 660.0
        granted = self.run_until(claim, 'granted')
        self.assertGreater(self.world.now - claim.claim.created, 660)
        self.assertEqual((granted.left_s, granted.granted_at), (900, self.world.now))
        with self.process.store.read() as tx:
            self.assertEqual(holds.live_demands(tx), (), 'the claim itself keeps the host on now')

    def test_one_claim_wakes_the_host_and_holds_host_and_card_to_the_same_end(self) -> None:
        def held() -> list[tuple[str, float | None]]:
            return [(one.key, one.until) for one in self.process.part.blockers(self.process.look())]

        claim = self.acquire('card1', ttl_s=900)
        self.assertEqual(self.world.entries('host.on'), [])
        granted = self.run_until(claim, 'granted')
        [on] = self.world.entries('host.on', actor=Actor.CONTROLLER)
        assert granted.granted_at is not None
        self.assertLess(on.at, granted.granted_at)
        expires = granted.claim.expires
        self.assertEqual(expires, granted.granted_at + 900)
        self.assertEqual(held(), [(f'claim:{claim.claim.id}', expires)])
        other = self.acquire('card1', owner='bob', wait_s=3600)
        self.run_for(expires - self.world.now - 30)
        self.assertEqual((self.state(claim), self.state(other)), ('granted', 'queued'))
        self.run_until(other, 'granted', 120)
        self.assertGreaterEqual(self.world.now, expires)
        self.assertNotIn(f'claim:{claim.claim.id}', [key for key, _ in held()])

    def test_a_card_is_not_free_while_proxmox_still_starts_its_guests(self) -> None:
        self.world.guests[MEDIA].up_s = 120.0       # the guest with the card comes after this one
        self.run_until(self.acquire(), 'granted')
        self.run_for(300)
        self.assertEqual((self.asked('shutdown'), self.running()), ([INFERENCE], {MEDIA, NAS}))

    def test_no_card_is_free_before_proxmox_has_begun_to_start_its_guests(self) -> None:
        self.world.guests[MEDIA].up_s = 40.0
        autostart = self.world._autostart
        for late_s in (0, 60):          # what was seen in the first boot says nothing about the second
            with self.subTest(late_s):
                self.world._autostart = (               # type: ignore[method-assign]
                    lambda late_s=late_s: self.world._host_later(late_s, autostart))
                claim = self.acquire(ttl_s=900)
                self.run_until(claim, 'granted')
                self.run_for(300)
                self.assertEqual(self.running(), {MEDIA, NAS})
                self.release(claim)
                self.world.cut_mains()
                self.world.restore_mains()

    def test_the_end_of_proxmox_s_own_starts_need_not_be_waited_for_twice(self) -> None:
        self.world.guests[MEDIA].up_s = 40.0
        self.run_until(self.acquire('card1'), 'granted')
        assert self.world.host.booted_at is not None
        self.assertLess(self.world.now - self.world.host.booted_at, CONFIG.host.wake.autostart_grace_s)

    def test_a_claim_that_shall_not_wake_the_host_is_refused(self) -> None:
        for phase in (Phase.ASLEEP, Phase.POWERING_OFF, Phase.UNKNOWN):
            self.set_phase(phase)
            with self.subTest(phase), self.refused('not on'):
                self.acquire(wake=False)
        self.do(holds.demand, 'cli', 'work', explicit=True)
        self.assertEqual(self.acquire(wake=False).claim.state, 'preparing')

    def test_the_caller_hears_why_the_host_does_not_wake(self) -> None:
        claim = self.acquire()
        self.do(holds.wake_failed, 'the BMC refused the login')
        self.assertIn('refused the login', self.find(claim).note)

    def test_the_reason_outlives_the_wait_and_is_recorded_while_the_host_is_off(self) -> None:
        self.world.host.hangs_in_post = True
        claim = self.acquire(wait_s=600)
        self.run_for(60)
        self.do(holds.wake_failed, 'the BMC refused the login')
        self.world.advance(541)
        note = 'It was not granted in time. the BMC refused the login'
        self.assertEqual((self.state(claim), self.find(claim).note), ('failed', note))
        self.run_for(30)
        self.assertEqual(self.find(claim).note, note)
        self.assertEqual(self.events('claim-failed'), [f'alice did not get card0. {note}'])


class WhenTheHostGoesOff(ClaimsCase):
    """hostnap goes on, the host does not. A claim that waits for its cards needs no person then."""

    def lose_power(self) -> None:
        self.world.cut_mains()
        self.world.advance(60)
        self.world.restore_mains()

    def test_a_claim_that_waits_wakes_it_again(self) -> None:
        self.world.guests[INFERENCE].shutdown_s = 50
        # Before and while 4201 gives up its card, and when it has.
        for after_mains, seconds in (('off', 20), ('off', 100), ('last', 100), ('off', 120)):
            with self.subTest(after_mains, seconds=seconds):
                self.world.host.after_mains = after_mains
                claim = self.acquire(guest=DESKTOP, ttl_s=300)
                self.run_for(seconds)
                self.assertEqual(self.state(claim), 'preparing')
                self.lose_power()
                self.run_until(claim, 'granted', 1800)
                self.run_for(1800, lambda: not self.leftovers())
                self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))

    def test_the_caller_hears_what_happens_and_nothing_is_wanted_after_the_release(self) -> None:
        self.world.host.after_mains = 'off'
        claim = self.acquire(guest=DESKTOP)
        self.run_for(300, lambda: bool(self.asked('shutdown')))
        self.lose_power()
        for _ in range(2):
            self.process.tick()
        self.assertEqual(self.find(claim).note, 'The host went off and is woken again.')
        self.release(claim)
        with self.process.store.read() as tx:
            self.assertEqual(holds.live_demands(tx), ())

    def test_after_a_boot_proxmox_starts_the_guest_and_hostnap_does_not_get_in_its_way(self) -> None:
        claim = self.run_until(self.acquire(), 'granted')
        autostart = self.world._autostart
        self.world._autostart = (                       # type: ignore[method-assign]
            lambda: self.world._host_later(60, autostart))
        self.release(claim)
        self.lose_power()
        self.run_for(1200, lambda: not self.leftovers())
        self.assertEqual((self.asked('start'), self.running()), ([], ALWAYS))

    def test_a_host_that_goes_off_again_and_again_is_not_switched_on_without_a_pause(self) -> None:
        wake = replace(CONFIG.host.wake, automatic_per_day=3)
        self.process.part = Claims(self.process.store, self.process.pve, replace(CONFIG.host, wake=wake),
                                   CONFIG.backup)
        self.world.host.after_mains = 'off'
        claim = self.acquire(wait_s=6 * 3600)
        for _ in range(60):
            self.run_for(60, lambda: self.world.host_ready)
            if self.world.host_ready:
                self.lose_power()
        times = [entry.at for entry in self.world.entries('host.on') if entry.detail['effective']]
        self.assertEqual(len(times), wake.automatic_per_day)
        self.assertGreaterEqual(min(later - time for time, later in pairwise(times)), wake.cooldown_s)
        self.assertIn('which is the limit', self.find(claim).note)

    def test_a_claim_that_shall_not_wake_the_host_does_not(self) -> None:
        self.world.host.after_mains = 'off'
        claim = self.acquire(wake=False, wait_s=900)
        self.run_for(20)
        self.lose_power()
        self.run_for(600)
        self.assertFalse(self.world.chassis_on)
        self.assertEqual(self.find(claim).note, 'The host is off, and this claim was not to wake it.')

    def test_a_claim_whose_wait_is_almost_over_does_no_harm(self) -> None:
        self.world.host.after_mains = 'off'
        claim = self.acquire(wait_s=100)
        self.run_for(20)
        self.lose_power()
        for _ in range(2):
            self.process.tick()
        self.assertEqual(self.find(claim).note, 'The host went off and is woken again.')
        self.run_for(200)
        self.assertEqual(self.state(claim), 'failed')


class DuringADrain(ClaimsCase):
    def test_a_claim_without_a_wake_is_seen_when_the_power_off_is_decided(self) -> None:
        self.set_phase(Phase.DRAINING)
        self.acquire(wake=False)
        self.assertTrue(self.do(holds.blockers))


class Preparing(ClaimsCase):
    def test_a_stopped_guest_does_not_hold_its_card(self) -> None:
        self.assertFalse(self.world.guests[TRAINING].running)
        claim = self.acquire('card1')
        self.run_until(claim, 'granted')
        self.assertEqual((self.asked('shutdown'), self.asked('start')), ([], []))

    def test_a_free_card_is_granted_and_nothing_is_touched(self) -> None:
        claim = self.acquire('card1')
        self.run_until(claim, 'granted', 5)
        self.assertEqual((self.asked('shutdown'), self.asked('start')), ([], []))
        self.assertEqual(self.process.part.blockers(self.process.look())[0].reason, 'alice has card1: render')

    def test_a_failed_claim_withdraws_the_wake_demand_it_requested(self) -> None:
        self.set_phase(Phase.ASLEEP)
        self.world.guests[INFERENCE].paused = True
        claim = self.acquire()
        with self.process.store.read() as tx:
            demand = claims._load_work(tx, claim.claim.id).demand
            self.assertEqual(holds.find_demand(tx, demand).state, 'waiting')
        self.run_until(claim, 'failed')
        with self.process.store.read() as tx:
            self.assertEqual(holds.find_demand(tx, demand).state, 'withdrawn')

    def test_a_guest_with_the_card_is_found_however_it_is_written(self) -> None:
        for card, device in (('card0', '0000:03:00,pcie=1'), ('card0', '03:00.1'),
                             ('card0', 'host=0000:04:00.0;0000:03:00.0,x-vga=1'),
                             ('card1', 'mapping=render-card,pcie=1')):
            with self.subTest(device):
                self.world.guests[INFERENCE].held_gpus = ()
                self.world.guests[MEDIA].held_gpus = (device,)
                failed = self.run_until(self.acquire(card), 'failed')
                self.assertIn(f'Guest {MEDIA} (media) is running and uses {card}', failed.note)
        self.assertEqual(self.asked('shutdown'), [])

    def test_a_reclaimable_guest_gives_up_its_card_and_gets_it_back(self) -> None:
        claim = self.acquire(ttl_s=600, guest=DESKTOP)
        self.run_until(claim, 'granted')
        self.assertEqual(self.running(), {MEDIA, NAS, DESKTOP})
        self.release(claim)
        self.run_for(1200, lambda: not self.leftovers())
        self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))
        self.assertEqual((self.asked('shutdown'), self.asked('start')),
                         ([INFERENCE, DESKTOP], [DESKTOP, INFERENCE]))

    def test_a_card_is_not_free_before_the_guest_itself_says_it_has_stopped(self) -> None:
        self.world.guests[INFERENCE].shutdown_s = 100
        claim = self.acquire()
        self.run_for(100)
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.world.faults.add(f'pve GET /nodes/titan/qemu/{INFERENCE}/status/current', 'status', times=None)
        self.run_for(300)
        self.assertFalse(self.world.guests[INFERENCE].running)
        self.assertEqual(self.state(claim), 'preparing')
        self.world.faults.clear()
        self.run_until(claim, 'granted')

    def test_a_restart_does_not_ask_a_guest_twice(self) -> None:
        self.world.guests[INFERENCE].shutdown_s = 110
        claim = self.acquire()
        self.run_for(300, lambda: bool(self.asked('shutdown')))
        self.restart()
        self.run_until(claim, 'granted')
        self.assertEqual(self.asked('shutdown'), [INFERENCE])

    def test_if_one_holder_may_not_be_asked_none_is(self) -> None:
        self.world.start_guest(self.world.guests[TRAINING], PERSON)
        failed = self.run_until(self.acquire('card0', 'card1'), 'failed')
        self.assertIn(f'Guest {TRAINING}', failed.note)
        self.assertEqual(self.asked('shutdown'), [])

    def test_a_paused_holder_is_refused_before_a_shutdown_is_asked_for(self) -> None:
        """A paused VM does not answer ACPI, so asking it to shut down is for nothing, and its cards
        stay pinned until somebody resumes it."""
        self.world.guests[INFERENCE].paused = True
        failed = self.run_until(self.acquire('card0', guest=DESKTOP), 'failed')
        self.assertIn('ACPI shutdown will not reach it', failed.note)
        self.assertIn('Resume it in Proxmox', failed.note)
        self.assertEqual(self.asked('shutdown'), [])

    def configure(self, vmid: int, **changes: Any) -> None:
        """hostnap with other settings for one guest."""
        guests = tuple(replace(guest, **changes) if guest.vmid == vmid else guest
                       for guest in CONFIG.host.guests)
        self.process.part = Claims(self.process.store, self.process.pve, replace(CONFIG.host, guests=guests),
                                   CONFIG.backup)

    def two_holders(self, stop_order: int = 100) -> None:
        """4202 may be reclaimed as well, and runs with the other card."""
        self.configure(TRAINING, reclaimable=True, stop_order=stop_order)
        self.world.start_guest(self.world.guests[TRAINING], PERSON)
        self.world.advance(300)

    def test_if_one_of_several_holders_is_in_use_none_is_asked(self) -> None:
        for vmid in (TRAINING, INFERENCE):
            with self.subTest(vmid):
                self.two_holders()
                self.world.person_arrives(vmid)
                claim = self.acquire('card0', 'card1')
                self.run_for(400)
                self.assertIn(f'Guest {vmid}', self.find(claim).note)
                self.assertEqual(self.asked('shutdown'), [])
                self.world.person_leaves(vmid)
                self.release(claim)

    def test_several_holders_are_shut_down_in_their_order(self) -> None:
        for stop_order, asked in ((50, [TRAINING, INFERENCE]), (150, [INFERENCE, TRAINING])):
            with self.subTest(stop_order):
                self.two_holders(stop_order)
                claim = self.run_until(self.acquire('card0', 'card1'), 'granted')
                self.assertEqual(self.asked('shutdown')[-2:], asked)
                self.release(claim)
                self.run_for(300, lambda: not self.leftovers())

    def test_the_traffic_of_a_guest_to_be_ignored_is_ignored(self) -> None:
        self.configure(INFERENCE, role=Role.IGNORE)
        self.world.set_traffic(INFERENCE, 10_000_000)
        self.run_until(self.acquire(), 'granted')

    def test_a_guest_that_is_just_starting_may_be_about_to_take_the_card(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        claim = self.acquire()
        task = self.world.begin_task('qmstart', str(MEDIA), PERSON)
        self.run_for(30)
        self.assertEqual((self.state(claim), self.find(claim).note),
                         ('preparing', 'Other guests are still starting.'))
        self.world.finish_task(task, 'OK')
        self.run_until(claim, 'granted', 20)

    def test_quiet_means_measured_without_a_break(self) -> None:
        def nothing() -> None: ...

        def look_away() -> None:
            self.world.advance(3600)

        def restart() -> None:
            self.world.guests[INFERENCE].bytes_before = -10_000.0       # the counter begins again
        for disturb, asked in ((nothing, True), (look_away, False), (restart, False)):
            with self.subTest(disturb.__name__):
                self.world.guests[INFERENCE].held_gpus = self.world.guests[INFERENCE].gpus
                before = len(self.asked('shutdown'))
                claim = self.acquire(wait_s=86400)
                self.run_for(50)
                disturb()
                self.run_for(30)
                self.assertEqual(len(self.asked('shutdown')) > before, asked)
                self.release(claim)
                self.run_for(1500, lambda: not self.leftovers())

    def test_the_tag_keep_awake_and_an_open_connection_count_as_use(self) -> None:
        visitors = {INFERENCE}
        self.process.part = Claims(self.process.store, self.process.pve, CONFIG.host, CONFIG.backup,
                                   visitors.__contains__)
        claim = self.acquire()
        self.run_for(300)
        self.assertIn('through a wake front', self.find(claim).note)
        visitors.clear()
        self.world.guests[INFERENCE].tags = ('gpu', 'Keep-Awake')
        self.run_for(300)
        self.assertIn('the tag "keep-awake"', self.find(claim).note)
        self.assertEqual(self.asked('shutdown'), [])
        self.world.guests[INFERENCE].tags = ()
        self.run_until(claim, 'granted')

    def test_a_guest_with_the_tag_keep_awake_is_not_shut_down(self) -> None:
        self.world.guests[INFERENCE].tags = ('keep-awake',)
        self.acquire()
        self.run_for(300)
        self.assertEqual(self.asked('shutdown'), [])

    def test_a_guest_in_use_is_waited_for_and_not_cut_off(self) -> None:
        self.world.person_arrives(INFERENCE)
        self.world.advance(300)
        claim = self.acquire()
        self.run_for(600)
        self.assertIn('traffic says that it may be in use', self.find(claim).note)
        self.world.person_leaves(INFERENCE)
        self.run_until(claim, 'granted', 300)

    def test_nobody_is_said_to_use_a_guest_that_is_only_measured(self) -> None:
        claim, notes = self.acquire(), set[str]()

        def granted() -> bool:
            notes.add(self.find(claim).note)
            return self.state(claim) == 'granted'
        self.assertTrue(self.run_for(300, granted))
        self.assertFalse([note for note in notes if 'traffic says' in note])
        self.assertIn('Guest 4201 (inference) uses the card. hostnap measures its network traffic first, to '
                      'see whether it is in use.', notes)

    def test_an_open_console_counts_as_use(self) -> None:
        self.world.person_works('vncproxy', str(INFERENCE), 600)
        self.world.advance(200)
        claim = self.acquire()
        self.run_for(300)
        self.assertIn('console', self.find(claim).note)
        self.assertEqual(self.asked('shutdown'), [])
        self.run_until(claim, 'granted')

    def test_a_guest_without_figures_counts_as_used(self) -> None:
        self.world.guests[INFERENCE].counters = False
        claim = self.acquire(wait_s=600)
        failed = self.run_until(claim, 'failed')
        self.assertIn('Proxmox does not say how much network traffic it has', failed.note)
        self.assertEqual(self.asked('shutdown'), [])

    def test_a_guest_is_not_shut_down_under_a_backup(self) -> None:
        def attempt(tx: Tx, job: str) -> None:
            tx.execute("INSERT INTO windows VALUES (?, ?, 'd', ?, ?, ?, 'open', '')",
                       job, job, tx.now, tx.now + 3600, tx.now + 7200)
            tx.execute('INSERT INTO attempts (id, window_id, job, state, intent_at) '
                       "VALUES (?, ?, ?, 'running', ?)", job, job, job, tx.now)
        self.world.guests[INFERENCE].lock = 'backup'
        claim = self.acquire()
        self.run_for(300)
        self.assertIn('locked', self.find(claim).note)
        self.world.guests[INFERENCE].lock = ''
        for job in ('save-models', 'a-job-that-was-renamed'):
            with self.subTest(job):
                self.do(attempt, job)
                self.run_for(300)
                self.assertIn('backup job', self.find(claim).note)
                self.assertEqual(self.asked('shutdown'), [])
                self.do(lambda tx: tx.execute('UPDATE attempts SET ended_at = ?', tx.now))
        self.run_until(claim, 'granted')

    def test_a_guest_that_ignores_the_request_is_never_forced(self) -> None:
        self.world.guests[INFERENCE].ignores_shutdown = True
        failed = self.run_until(self.acquire(), 'failed')
        self.assertIn('Guest 4201 (inference) was asked to give up the card, but did not', failed.note)
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.run_for(1200)
        self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))

    def test_a_guest_that_stops_after_all_is_started_again(self) -> None:
        self.world.guests[INFERENCE].shutdown_s = 400
        self.run_until(self.acquire(), 'failed')
        self.run_for(1200, lambda: not self.leftovers())
        self.assertEqual((self.asked('start'), self.running()), ([INFERENCE], ALWAYS))

    def test_the_guest_of_a_claim_uses_one_of_its_cards(self) -> None:
        failed = self.run_until(self.acquire('card1', guest=DESKTOP), 'failed')
        self.assertIn('Guest 4002 (desktop) does not use card1. It uses card0.', failed.note)
        self.assertEqual((self.asked('shutdown'), self.asked('start')), ([], []))

    def test_a_guest_that_is_gone_or_does_not_start_fails_the_claim(self) -> None:
        guest = self.world.guests.pop(DESKTOP)
        self.assertIn('There is no guest', self.run_until(self.acquire(guest=DESKTOP), 'failed').note)
        self.world.guests[DESKTOP] = guest
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/start', 'status', times=None)
        failed = self.run_until(self.acquire(guest=DESKTOP), 'failed')
        self.assertIn(f'start guest {DESKTOP}', failed.note)
        self.world.faults.clear()
        self.run_for(1200, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_a_guest_whose_start_shows_no_effect_is_asked_three_times_a_minute_apart(self) -> None:
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/start', 'drop', times=None)
        self.world.guests[INFERENCE].held_gpus = ()
        times = []
        with unittest.mock.patch.object(self.process.pve, 'start_guest', wraps=self.process.pve.start_guest,
                                        side_effect=lambda *_: times.append(self.world.now)
                                        or unittest.mock.DEFAULT):
            failed = self.run_until(self.acquire(guest=DESKTOP), 'failed')
        self.assertIn('was started 3 times and does not run', failed.note)
        self.assertEqual(len(times), 3)
        self.assertGreaterEqual(min(later - time for time, later in pairwise(times)), 60)

    def test_a_locked_guest_is_not_started(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        self.world.guests[DESKTOP].lock = 'migrate'
        claim = self.acquire(guest=DESKTOP)
        self.run_for(300)
        self.assertEqual((self.state(claim), self.asked('start')), ('preparing', []))
        self.assertIn('locked by Proxmox (migrate)', self.find(claim).note)
        self.world.guests[DESKTOP].lock = ''
        self.run_until(claim, 'granted')

    def test_without_a_quorum_nothing_is_started(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        claim = self.acquire(guest=DESKTOP)
        look = self.process.look()
        self.process.part.step(replace(look, view=replace(look.view, quorate=False)))
        self.assertEqual((self.state(claim), self.asked('start')), ('preparing', []))
        self.assertIn('not part of its cluster', self.find(claim).note)

    def test_a_start_that_would_not_fit_in_memory_is_refused(self) -> None:
        """A guest with a passed-through device needs room for it and for the node. Without that
        room the start is refused, and the claim fails rather than trying and failing."""
        self.world.guests[TRAINING].memory_mib = 120_000      # more than the node can give
        failed = self.run_until(self.acquire('card1', guest=TRAINING), 'failed')
        self.assertIn('would not fit in the memory', failed.note)
        self.assertEqual(self.asked('start'), [])

    def test_a_shortage_that_passes_refuses_nothing(self) -> None:
        """The node's figure is read before its guests are, so it may still count a guest that has
        just stopped. The next looks know better, and only a shortage that stays refuses."""
        real = self.process.pve.view
        began = self.world.now

        def short_at_first() -> PveView:
            view = real()
            return replace(view, memory_available=0) if self.world.now - began < 15 else view

        with unittest.mock.patch.object(self.process.pve, 'view', short_at_first):
            claim = self.acquire('card1', guest=TRAINING)
            self.run_for(10)
            self.assertIn('would not fit in the memory', self.find(claim).note)
            self.run_until(claim, 'granted')
        self.assertIn(TRAINING, self.running())

    def test_the_memory_a_starting_guest_takes_is_not_held_against_it(self) -> None:
        """A guest with a passed-through device takes its memory before Proxmox calls it running.
        Once the start is asked for, the memory that is missing is its own."""
        real = self.process.pve.view
        asked_at: list[float] = []
        seen: list[str] = []

        def taken_by_the_start() -> PveView:
            view = real()
            if not self.asked('start'):
                return view
            asked_at.append(self.world.now)
            between = self.world.now - asked_at[0] < 8      # its process is there, Proxmox says stopped
            guests = tuple(replace(guest, status='stopped') if between and guest.vmid == TRAINING else guest
                           for guest in view.guests or ())
            seen.extend(guest.status for guest in guests if guest.vmid == TRAINING)
            return replace(view, memory_available=0, guests=guests)

        with unittest.mock.patch.object(self.process.pve, 'view', taken_by_the_start):
            self.run_until(self.acquire('card1', guest=TRAINING), 'granted')
        self.assertIn('stopped', seen)      # the claim did look while the guest was between the two
        self.assertIn(TRAINING, self.running())

    def test_a_memory_figure_that_cannot_be_read_never_refuses_a_start(self) -> None:
        """The node does not have to say how much memory it can give. When it does not, a start is
        still tried, also for a guest with a passed-through device and a large memory."""
        self.world.guests[TRAINING].memory_mib = 120_000
        real = self.process.pve.view

        def blind() -> PveView:
            return replace(real(), memory_available=None)

        with unittest.mock.patch.object(self.process.pve, 'view', blind):
            self.run_until(self.acquire('card1', guest=TRAINING), 'granted')
        self.assertIn(TRAINING, self.running())

    def test_a_guest_that_is_going_down_is_not_what_the_claim_wanted(self) -> None:
        self.world.guests[INFERENCE].shutdown_s = 60
        for restart in (False, True):
            with self.subTest(restart=restart):
                asked = len(self.asked('shutdown'))
                first = self.acquire()
                self.run_for(300, lambda asked=asked: len(self.asked('shutdown')) > asked)
                self.release(first)
                if restart:
                    self.restart()          # now only Proxmox knows of the request
                claim = self.acquire(guest=INFERENCE, owner='bob')
                self.run_for(20)
                self.assertIn('still shutting down', self.find(claim).note)
                self.run_until(claim, 'granted', 70)
                self.run_for(900)
                self.assertEqual((self.state(claim), self.running()), ('granted', ALWAYS))
                self.release(claim)

    def with_a_capture_card(self) -> None:
        """4201 uses card1, and another device of which Proxmox does not say that it is not card0."""
        self.world.known_cards = (*self.world.known_cards, '0000:05:00')
        self.world.mappings['capture'] = '0000:05:00.0'
        inference = self.world.guests[INFERENCE]
        inference.gpus = inference.held_gpus = ('mapping=render-card', 'mapping=capture')

    def test_a_paused_holder_that_runs_for_another_claim_is_waited_for(self) -> None:
        """The pause counts where the holder would be asked to shut down. One that runs for
        somebody else's claim is not asked at all."""
        self.with_a_capture_card()
        first = self.run_until(self.acquire('card1', guest=INFERENCE), 'granted')
        self.world.guests[INFERENCE].paused = True
        second = self.acquire('card0', owner='bob')
        self.run_for(300)
        self.assertEqual((self.state(first), self.state(second)), ('granted', 'preparing'))
        self.assertIn('it runs for the claim of alice', self.find(second).note)

    def test_the_guest_of_a_claim_is_never_shut_down_for_another(self) -> None:
        self.with_a_capture_card()
        first = self.run_until(self.acquire('card1', guest=INFERENCE), 'granted')
        second = self.acquire('card0', owner='bob')
        self.run_for(300)
        self.assertEqual((self.state(first), self.asked('shutdown')), ('granted', []))
        self.assertIn('it runs for the claim of alice', self.find(second).note)
        self.release(first)
        self.run_until(second, 'granted')

    def test_a_guest_is_not_started_if_it_may_use_a_card_of_somebody_else(self) -> None:
        self.with_a_capture_card()
        first = self.run_until(self.acquire('card0'), 'granted')
        second = self.acquire('card1', guest=INFERENCE, owner='bob')
        self.run_for(300)
        self.assertEqual((self.state(second), self.asked('start')), ('preparing', []))
        self.assertIn('may also use card0, which alice has claimed', self.find(second).note)
        self.release(first)
        self.run_until(second, 'granted')

    def test_of_two_claims_that_stand_in_each_other_s_way_the_first_goes_ahead(self) -> None:
        self.with_a_capture_card()
        first = self.acquire('card0')
        second = self.acquire('card1', guest=INFERENCE, owner='bob')
        self.run_until(first, 'granted')
        self.assertEqual(self.state(second), 'preparing')

    def test_what_cannot_be_read_is_not_free(self) -> None:
        for question in ('/nodes/titan/tasks', '/nodes/titan/qemu', f'/nodes/titan/qemu/{MEDIA}/config'):
            with self.subTest(question):
                fault = self.world.faults.add(f'pve GET {question}', 'status', times=None)
                claim = self.acquire('card1')
                self.run_for(120)
                self.assertEqual(self.state(claim), 'preparing')
                self.assertTrue(self.find(claim).note)
                self.world.faults.remove(fault)
                self.run_until(claim, 'granted', 30)
                self.release(claim)

    def test_lost_answers_do_no_harm(self) -> None:
        for effect in ('lose_reply', 'drop', 'refuse'):
            with self.subTest(effect):
                self.world.faults.add(f'pve POST /nodes/titan/qemu/{INFERENCE}/status/*', effect)
                self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/*', effect)
                claim = self.acquire(guest=DESKTOP)
                self.run_for(900, lambda claim=claim: self.state(claim) != 'preparing')
                # A request that never arrived looks like a guest that does not listen.
                self.assertEqual(self.state(claim), 'failed' if effect == 'drop' else 'granted')
                self.world.faults.clear()
                self.release(claim)
                self.run_for(1500, lambda: not self.leftovers())
                self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))

    def test_a_release_during_the_preparation_wins(self) -> None:
        claim = self.acquire(guest=DESKTOP)
        self.run_for(300, lambda: bool(self.asked('shutdown')))
        self.release(claim)
        self.run_for(1500, lambda: not self.leftovers())
        self.assertEqual((self.state(claim), self.running()), ('released', ALWAYS))
        self.assertEqual(self.asked('start'), [INFERENCE])


    def test_a_release_in_the_middle_of_a_step_wins_too(self) -> None:
        for card, after_s in (('card1', 0), ('card0', 60)):
            with self.subTest(card):
                claim = self.acquire(card)
                due, read = self.world.now + after_s, self.process.pve.guest_config

                def config(*args: Any, claim: ClaimStatus = claim, due: float = due, read: Any = read) -> Any:
                    if self.world.now >= due:       # the API answers other callers meanwhile
                        self.release(claim)
                    return read(*args)
                with unittest.mock.patch.object(self.process.pve, 'guest_config', config):
                    self.run_for(120)
                self.assertEqual(self.state(claim), 'released')
        self.assertEqual((self.asked('shutdown'), self.events('claim-granted')), ([], []))

    def test_a_start_that_takes_effect_after_the_release_is_undone(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/start', 'drop')
        claim = self.acquire(guest=DESKTOP)
        self.process.tick()
        self.release(claim)
        self.run_for(30)
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)      # the request arrives at last
        self.run_for(900, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)


class Observing(ClaimsCase):
    mode = Mode.OBSERVE

    def test_nothing_is_shut_down_before_hostnap_is_armed(self) -> None:
        self.assertIn('armed', self.run_until(self.acquire(), 'failed').note)
        self.world.guests[DESKTOP].gpus = ('mapping=render-card',)
        claim = self.acquire('card1', guest=DESKTOP)
        self.run_until(claim, 'granted')
        self.release(claim)
        self.run_for(1200)
        self.assertEqual((self.asked('shutdown'), self.leftovers()), ([], 1))
        self.process.mode = Mode.ARMED
        self.run_for(600, lambda: not self.leftovers())
        self.assertEqual((self.asked('shutdown'), self.running()), ([DESKTOP], ALWAYS))


class Granted(ClaimsCase):
    def grant(self, *gpus: str, **more: Any) -> ClaimStatus:
        return self.run_until(self.acquire(*gpus, **more), 'granted')

    def test_renewing_only_extends_and_keeps_the_start(self) -> None:
        claim = self.grant('card1', ttl_s=3600)
        self.assertEqual(self.do(claims.renew, claim.claim.id, 60).left_s, 3600)
        self.world.advance(1800)
        renewed = self.do(claims.renew, claim.claim.id, 3600)
        self.assertEqual((renewed.left_s, renewed.granted_at), (3600, claim.granted_at))

    def test_a_claim_that_has_ended_is_not_brought_back(self) -> None:
        claim = self.grant('card1', ttl_s=600)
        self.world.advance(600)
        self.assertEqual(self.state(claim), 'expired')
        with self.refused('has ended'):
            self.do(claims.renew, claim.claim.id, 600)
        self.process.tick()
        self.assertEqual(len(self.events('claim-expired')), 1)

    def test_the_end_moves_with_a_clock_that_is_corrected(self) -> None:
        claim = self.grant('card1', ttl_s=3600)
        self.simulation.clock.jump(-86400)
        found = self.find(claim)
        self.assertEqual(found.left_s, 3600)
        self.assertEqual(found.granted_at, self.simulation.clock.now())

    def test_a_power_cut_of_the_host_does_not_make_a_claim_longer(self) -> None:
        claim = self.grant('card1', ttl_s=1800)
        self.world.cut_mains()
        self.world.advance(60)
        self.world.restore_mains()
        self.run_until(claim, 'expired', 1800)
        self.assertLess(self.world.now - (claim.granted_at or 0), 1800 + 61)

    def test_somebody_who_still_uses_the_guest_of_an_ended_claim_is_not_cut_off(self) -> None:
        self.grant(guest=DESKTOP, ttl_s=300)
        self.world.person_arrives(DESKTOP)
        self.run_for(3000)
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.world.person_leaves(DESKTOP)
        self.run_for(900, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_the_next_claim_waits_for_the_guest_of_the_last_one(self) -> None:
        self.grant(guest=DESKTOP, ttl_s=300)
        following = self.acquire(owner='bob')
        self.run_for(420)
        self.assertIn('still uses the card after its claim', self.find(following).note)
        self.run_until(following, 'granted')
        self.run_for(600)
        self.assertEqual(self.running(), {MEDIA, NAS}, 'bob has the card, so 4201 stays down')
        self.assertEqual(self.asked('start'), [DESKTOP])
        self.release(following)
        self.run_for(1200, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_a_following_claim_for_the_same_guest_takes_it_over(self) -> None:
        self.grant(guest=DESKTOP, ttl_s=300)
        following = self.acquire(guest=DESKTOP, owner='bob', ttl_s=1800)
        self.run_until(following, 'granted', 400)
        self.run_for(1500)
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.run_for(1800, lambda: not self.leftovers())
        self.assertEqual((self.asked('shutdown'), self.running()), ([INFERENCE, DESKTOP], ALWAYS))

    def test_a_service_that_a_claim_started_is_not_shut_down(self) -> None:
        first = self.grant()
        second = self.acquire(guest=INFERENCE, owner='bob')
        self.release(first)
        self.run_until(second, 'granted')
        self.release(second)
        self.world.person_arrives(INFERENCE)
        self.run_for(1500)
        self.world.person_leaves(INFERENCE)
        self.run_for(1200)
        self.assertEqual((self.asked('shutdown'), self.running(), self.leftovers()), ([INFERENCE], ALWAYS, 0))

    def test_an_on_demand_guest_that_gave_up_its_card_keeps_running_after_a_claim_for_it(self) -> None:
        guests = tuple(replace(guest, reclaimable=True) if guest.vmid == DESKTOP else guest
                       for guest in CONFIG.host.guests)
        self.process.part = Claims(self.process.store, self.process.pve, replace(CONFIG.host, guests=guests),
                                   CONFIG.backup)
        self.world.guests[INFERENCE].held_gpus = ()
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.world.advance(200)
        first = self.grant()
        second = self.acquire(guest=DESKTOP, owner='bob')
        self.release(first)
        self.run_until(second, 'granted')
        self.release(second)
        self.run_for(1500)
        self.assertEqual((self.asked('shutdown'), self.running()), ([DESKTOP], ALWAYS | {DESKTOP}))

    def test_a_guest_that_ran_before_the_claim_keeps_running(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.world.advance(60)
        self.release(self.grant(guest=DESKTOP))
        self.run_for(900)
        self.assertEqual((self.asked('shutdown'), self.leftovers()), ([], 0))

    def test_a_guest_that_somebody_started_anew_is_theirs(self) -> None:
        claim = self.grant(guest=DESKTOP)
        self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
        self.world.advance(120)
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.world.advance(10)
        self.release(claim)
        self.run_for(900)
        self.assertNotIn(DESKTOP, self.asked('shutdown'))

    def test_a_guest_that_will_not_go_is_asked_again_later_and_reported_once(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        self.release(self.grant(guest=DESKTOP))
        self.run_for(7200)
        self.assertTrue(self.world.guests[DESKTOP].running)
        self.assertIn(self.asked('shutdown').count(DESKTOP), range(3, 7))
        self.assertEqual(self.events('guest-stop-failed'), [
            'Guest 4002 (desktop) was asked to, but did not shut down. It was started for a claim that has '
            'ended. hostnap tries again later.'])
        self.assertEqual(self.events('fault-cleared'), [])
        self.world.guests[DESKTOP].ignores_shutdown = False
        self.run_for(7200, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)
        self.assertEqual(len(self.events('fault-cleared')), 1)
        self.assertEqual(self.keys('fault-cleared'), self.keys('guest-stop-failed'), 'or it stays open')

    def test_a_guest_that_never_goes_is_left_to_the_owner_in_the_end(self) -> None:
        self.world.guests[DESKTOP].ignores_shutdown = True
        self.release(self.grant(guest=DESKTOP))
        with unittest.mock.patch.object(claims, 'RETRY_S', (60.0, 300.0)):
            self.run_for(7200, lambda: len(self.events('guest-stop-failed')) == 2)
        self.assertIn('leaves it to you', self.events('guest-stop-failed')[-1])
        self.assertEqual(self.finals('guest-stop-failed'), [False, True])
        self.assertEqual(self.events('fault-cleared'), [], 'it is not over')
        self.assertTrue(self.world.guests[DESKTOP].running)

    def test_a_short_failure_does_not_leave_the_guest_of_an_ended_claim_running(self) -> None:
        for effect in ('status', 'drop', 'refuse', 'lose_reply'):
            with self.subTest(effect):
                claim = self.grant(guest=DESKTOP)
                self.world.faults.add(f'pve POST /nodes/titan/qemu/{DESKTOP}/status/shutdown', effect)
                self.release(claim)
                self.run_for(3600, lambda: not self.leftovers())
                self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))

    def test_a_short_failure_does_not_keep_a_guest_from_coming_back(self) -> None:
        for effect in ('status', 'drop', 'refuse', 'lose_reply'):
            with self.subTest(effect):
                claim = self.grant()
                self.world.faults.add(f'pve POST /nodes/titan/qemu/{INFERENCE}/status/start', effect)
                self.release(claim)
                self.run_for(600, lambda: not self.leftovers())
                self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))
        self.assertEqual(len(self.events('guest-start-failed')), 1, 'only a refusal is a failure')

    def test_a_guest_waits_until_the_guest_of_another_ended_claim_has_left_its_card(self) -> None:
        first = self.grant()
        second = self.acquire(guest=DESKTOP, owner='bob')
        self.release(first)
        self.release(self.run_until(second, 'granted'))
        self.run_for(1500, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)
        self.assertEqual(self.events('guest-start-failed'), [], 'nobody is alarmed by the ordinary order')

    def test_a_slow_host_does_not_make_a_guest_look_as_if_somebody_had_started_it(self) -> None:
        for slow_from_start in (False, True):
            with self.subTest(slow_from_start=slow_from_start):
                slow = f'pve GET /nodes/titan/qemu/{MEDIA}/status/current', 'pve GET /access/permissions'
                claim = self.acquire(guest=DESKTOP)
                if slow_from_start:
                    for question in slow:
                        self.world.faults.add(question, 'slow', times=None, seconds=8)
                self.run_until(claim, 'granted')
                self.world.faults.clear()
                if not slow_from_start:
                    for question in slow:
                        self.world.faults.add(question, 'slow', times=None, seconds=8)
                self.release(claim)
                self.run_for(1800, lambda: not self.leftovers())
                self.assertEqual(self.running(), ALWAYS)
                self.world.faults.clear()

    def test_to_disarm_for_a_moment_does_not_leave_the_guest_running(self) -> None:
        self.release(self.grant(guest=DESKTOP))
        self.process.mode = Mode.OBSERVE
        self.run_for(900)
        self.assertNotIn(DESKTOP, self.asked('shutdown'))
        self.process.mode = Mode.ARMED
        self.run_for(900, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_a_claim_that_comes_with_the_goodbye_keeps_its_guest(self) -> None:
        guest = self.world.guests[DESKTOP]
        guest.shutdown_s = 60
        self.release(self.grant(guest=DESKTOP))
        self.run_for(900, lambda: DESKTOP in self.asked('shutdown'))
        claim = self.acquire(guest=DESKTOP, owner='bob')
        self.run_until(claim, 'granted')
        self.run_for(1800)
        self.assertTrue(guest.running)

    def test_a_claim_is_seen_even_if_it_comes_in_the_middle_of_the_goodbye(self) -> None:
        self.release(self.grant(guest=DESKTOP))
        made: list[ClaimStatus] = []
        quiet_at = self.world.now + 600

        def visited(vmid: int) -> bool:     # asked just before the request to the guest
            if vmid != DESKTOP or self.world.now < quiet_at:
                return vmid == DESKTOP
            made.append(self.acquire(guest=DESKTOP, owner='bob'))
            return False
        self.process.part = Claims(self.process.store, self.process.pve, CONFIG.host, CONFIG.backup, visited)
        self.run_for(900, lambda: bool(made))
        self.run_until(made[0], 'granted', 60)
        self.assertEqual(self.asked('shutdown'), [INFERENCE])

    def test_a_claim_behind_does_not_hold_up_the_one_in_front(self) -> None:
        self.grant(guest=DESKTOP, ttl_s=300)
        second = self.acquire(owner='bob')
        third = self.acquire(owner='carol', guest=DESKTOP)
        self.run_until(second, 'granted')
        self.assertEqual(self.state(third), 'queued')
        self.release(second)
        self.run_until(third, 'granted')
        self.assertTrue(self.world.guests[DESKTOP].running)

    def test_a_guest_does_not_come_back_onto_a_card_that_somebody_else_has_by_now(self) -> None:
        inference = self.world.guests[INFERENCE]
        inference.gpus = inference.held_gpus = ('host=03:00.0;03:00.1,pcie=1', 'mapping=render-card')
        first, second = self.grant('card0'), self.grant('card1', owner='bob')
        self.release(first)
        self.run_for(300)
        self.assertEqual(self.running(), {MEDIA, NAS})
        self.release(second)
        self.run_for(300, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_what_cannot_be_read_is_no_reason_to_bring_a_guest_back(self) -> None:
        claim = self.grant()
        self.world.faults.add(f'pve GET /nodes/titan/qemu/{INFERENCE}/config', 'status', times=None)
        self.release(claim)
        self.run_for(300)
        self.assertEqual((self.asked('start'), self.leftovers()), ([], 1))
        self.world.faults.clear()
        self.run_for(300, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_a_guest_that_does_not_come_back_is_one_alert_and_is_tried_again(self) -> None:
        claim = self.grant()
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)      # took the card meanwhile
        self.release(claim)
        self.run_for(1800)
        self.restart()
        self.run_for(1800)
        self.assertEqual(len(self.events('guest-start-failed')), 1)
        self.assertIn('already in use', self.events('guest-start-failed')[0])
        self.assertIn(len(self.asked('start')), range(6, 11))
        self.assertFalse(self.process.soon, 'a pause needs no short ticks')
        self.world.shutdown_guest(self.world.guests[DESKTOP], PERSON, 60)
        self.world.advance(60)
        self.world.start_guest(self.world.guests[INFERENCE], PERSON)
        self.run_for(60)
        self.assertEqual((self.running(), self.leftovers()), (ALWAYS, 0))
        self.assertEqual(len(self.events('guest-started')), 1, 'this ends the alert')

    def test_a_guest_that_never_comes_back_is_left_to_the_owner_in_the_end(self) -> None:
        claim = self.grant()
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.release(claim)
        with unittest.mock.patch.object(claims, 'RETRY_S', (60.0, 300.0)):
            self.run_for(1200)
        self.assertEqual((len(self.asked('start')), self.leftovers()), (3, 0))
        self.assertIn('leaves it to you', self.events('guest-start-failed')[-1])
        self.assertEqual(self.finals('guest-start-failed'), [False, True], 'or nobody hears the last one')

    def test_a_start_that_cannot_be_asked_for_does_not_hold_up_other_claims(self) -> None:
        claim = self.grant()
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{INFERENCE}/status/start', 'refuse', times=None)
        self.release(claim)
        self.run_until(self.acquire('card1', owner='bob'), 'granted', 120)
        self.assertEqual(self.events('guest-start-failed'), [], 'the guest has not failed')
        self.world.faults.clear()
        self.run_for(300, lambda: not self.leftovers())
        self.assertEqual(self.running(), ALWAYS)

    def test_restarts_of_hostnap_forget_nothing(self) -> None:
        claim = self.acquire(guest=DESKTOP, ttl_s=300)
        for _ in range(60):
            self.restart()
            self.run_for(120)
            if self.state(claim) == 'granted':
                break
        self.assertEqual(self.state(claim), 'granted')
        self.restart()
        self.run_for(2400, lambda: not self.leftovers())
        self.assertEqual((self.state(claim), self.running()), ('expired', ALWAYS))


class SomeOfTheCards(ClaimsCase):
    """Guest 4202 uses both cards. Claims for it may name one of them and live side by side."""
    host = BOTH

    def setUp(self) -> None:
        super().setUp()
        self.world.guests[TRAINING].gpus = ('0000:03:00,pcie=1', 'mapping=render-card,pcie=1')

    def part(self, card: str, owner: str, **more: Any) -> ClaimStatus:
        return self.acquire(card, owner=owner, guest=TRAINING, **more)

    def both(self, **more: Any) -> tuple[ClaimStatus, ClaimStatus]:
        """Two granted claims for the guest. The first one has started it."""
        first = self.run_until(self.part('card0', 'alice', **more), 'granted')
        return first, self.run_until(self.part('card1', 'bob'), 'granted', 60)

    def given(self, claim: ClaimStatus) -> claims.Effect:
        """What the release says of the guest."""
        before = self.do(claims.pieces, claim.claim.id)
        self.release(claim)
        return self.do(claims.given_back, before, self.host)[-1]

    def assert_over(self) -> None:
        """The guest was started once and asked to stop once, and its card went back to 4201."""
        self.run_for(1200, lambda: not self.leftovers())
        self.assertEqual((self.asked('start'), self.asked('shutdown'), self.running()),
                         ([TRAINING, INFERENCE], [INFERENCE, TRAINING], ALWAYS))

    def test_two_claims_for_one_guest_are_granted_together(self) -> None:
        first, second = self.part('card0', 'alice'), self.part('card1', 'bob')
        self.process.tick()
        self.run_for(20)
        self.assertEqual(self.find(second).note,
                         'Guest 4202 (training) is started for the claim of alice: render')
        self.run_until(first, 'granted')
        self.run_until(second, 'granted', 60)
        self.assertEqual(self.state(first), 'granted')
        self.assertEqual((self.asked('start'), self.asked('shutdown')), ([TRAINING], [INFERENCE]))
        self.release(first)
        self.release(second)
        self.assert_over()

    def test_a_claim_joins_a_guest_that_runs_for_another_claim(self) -> None:
        self.both()
        self.assertEqual(self.asked('start'), [TRAINING])

    def test_the_owners_program_runs_once_for_a_start_and_once_for_a_stop(self) -> None:
        ran: list[str] = []

        def program(argv, stdin, env):
            ran.append(f'{env["HOSTNAP_MOMENT"]} {env["HOSTNAP_GUEST"]}')
            return Finished(0, '', '')
        self.simulation.runner.programs['hook'] = program
        self.process.store.close()
        self.process = Process(self.simulation.ports(), self.path, self.world, self.simulation.pve.tokens[0],
                               self.mode, replace(BOTH, hooks=HOOKED.hooks), with_hooks=True)
        self.world.guests[INFERENCE].held_gpus = ()
        first, second = self.part('card0', 'alice'), self.part('card1', 'bob')
        self.run_until(first, 'granted')
        self.run_until(second, 'granted', 60)
        self.assertEqual(ran, ['before-start 4202'])
        self.release(first)
        self.run_for(900)
        self.assertEqual(ran, ['before-start 4202'])
        self.release(second)
        self.run_for(900, lambda: not self.leftovers())
        self.assertEqual(ran, ['before-start 4202', 'before-stop 4202'])

    def test_the_guest_stops_after_the_last_claim(self) -> None:
        first, second = self.both()
        self.assertEqual(self.given(first), claims.Effect('guest:4202', 'keeps running'))
        self.run_for(1800)
        self.assertEqual((self.state(second), self.asked('shutdown')), ('granted', [INFERENCE]))
        self.assertTrue(self.world.guests[TRAINING].running)
        self.assertEqual(self.given(second), claims.Effect('guest:4202', 'stops when idle'))
        self.assert_over()

    def test_the_claim_that_started_the_guest_may_also_be_the_last(self) -> None:
        first, second = self.both()
        self.assertEqual(self.given(second), claims.Effect('guest:4202', 'untouched'))
        self.run_for(1800)
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.release(first)
        self.assert_over()

    def test_one_of_two_claims_expires(self) -> None:
        first, second = self.both(ttl_s=600)
        self.run_until(first, 'expired', 700)
        self.run_for(1200)
        self.assertEqual((self.state(second), self.asked('shutdown')), ('granted', [INFERENCE]))
        self.run_until(second, 'expired', 7200)
        self.assert_over()

    def test_another_claim_gets_a_held_card_after_the_last_claim_for_the_guest(self) -> None:
        for guest in (DESKTOP, None):
            with self.subTest(guest=guest):
                first, second = self.both()
                other = self.acquire('card0', owner='carol', guest=guest)
                asked = len(self.asked('shutdown'))
                self.run_for(120)
                self.assertEqual(self.find(other).note, 'alice has card0: render')
                self.release(first)
                self.run_for(1200)
                self.assertEqual((self.state(other), len(self.asked('shutdown'))), ('preparing', asked))
                self.assertIn('it runs for the claim of bob: render', self.find(other).note)
                self.release(second)
                self.run_until(other, 'granted')
                self.assertEqual(self.asked('shutdown')[asked:], [TRAINING])
                self.release(other)
                self.run_for(1800, lambda: not self.leftovers())
                self.assertEqual(self.running(), ALWAYS)

    def test_a_claim_waits_while_another_card_of_its_guest_is_claimed_for_somebody_else(self) -> None:
        for guest in (DESKTOP, None):
            with self.subTest(guest=guest):
                other = self.run_until(self.acquire('card0', owner='carol', guest=guest), 'granted')
                starts = len(self.asked('start'))
                claim = self.part('card1', 'bob')
                self.run_for(600)
                self.assertEqual((self.state(claim), len(self.asked('start'))), ('preparing', starts))
                self.assertEqual(self.find(claim).note, 'Guest 4202 (training) also uses card0, and carol '
                                                        'has claimed that: render')
                self.release(other)
                self.run_until(claim, 'granted')
                self.release(claim)
                self.run_for(1800, lambda: not self.leftovers())
                self.assertEqual(self.running(), ALWAYS)

    def test_a_restart_of_hostnap_with_two_live_claims(self) -> None:
        first, second = self.both()
        self.restart()
        self.run_for(900)
        self.assertEqual((self.state(first), self.state(second)), ('granted', 'granted'))
        self.release(first)
        self.restart()
        self.run_for(900)
        self.assertEqual((self.state(second), self.asked('shutdown')), ('granted', [INFERENCE]))
        self.release(second)
        self.restart()
        self.assert_over()

    def test_a_restart_in_every_tick_starts_the_guest_once(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        first, second = self.part('card0', 'alice'), self.part('card1', 'bob')
        for _ in range(60):
            self.restart()
            self.run_for(10)
        self.assertEqual((self.state(first), self.state(second)), ('granted', 'granted'))
        self.assertEqual(self.asked('start'), [TRAINING])

    def test_a_guest_also_gets_the_card_that_no_claim_names(self) -> None:
        """Guest 4202 cannot start without card0, which 4201 holds."""
        claim = self.run_until(self.part('card1', 'bob'), 'granted')
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.release(claim)
        self.assert_over()

    def test_a_holder_of_the_card_that_no_claim_names_may_refuse(self) -> None:
        self.world.guests[INFERENCE].held_gpus = ()
        self.world.start_guest(self.world.guests[DESKTOP], PERSON)
        self.world.advance(200)
        failed = self.run_until(self.part('card1', 'bob'), 'failed')
        self.assertEqual(failed.note, 'Guest 4002 (desktop) is running and uses card0.')

    def test_a_card_is_not_free_while_a_claim_starts_the_guest_that_uses_it(self) -> None:
        """Also not for a claim with a higher priority that comes after the start was asked for."""
        self.world.guests[INFERENCE].held_gpus = ()
        self.world.faults.add(f'pve POST /nodes/titan/qemu/{TRAINING}/status/start', 'drop')
        first = self.part('card0', 'alice')
        self.run_for(300, lambda: '4202 (training) is starting' in self.find(first).note)
        other = self.acquire('card1', owner='carol', priority=5)
        self.run_for(20)
        self.assertEqual(self.find(other).note, 'Guest 4202 (training) also uses card1 and is started for '
                                                'the claim of alice: render')
        self.run_until(first, 'granted')
        self.run_for(300)
        self.assertEqual(self.state(other), 'preparing')
        self.release(first)
        self.run_until(other, 'granted')

    def test_two_claims_that_wait_for_each_other_s_card_do_not_wait_for_ever(self) -> None:
        """carol waits until the guest of the ended claim stops. bob wants that guest, but came later."""
        self.release(self.run_until(self.part('card0', 'alice'), 'granted'))
        carol = self.acquire('card0', owner='carol')
        bob = self.part('card1', 'bob')
        self.run_until(carol, 'granted')
        self.assertEqual(self.state(bob), 'preparing')
        self.release(carol)
        self.run_until(bob, 'granted')

    def test_a_guest_does_not_come_back_onto_a_card_that_the_guest_of_a_claim_takes(self) -> None:
        """4201 gave card0 to alice. bob's claim names only card1, but its guest takes card0 as well."""
        alice = self.run_until(self.acquire('card0'), 'granted')
        bob = self.part('card1', 'bob')
        self.release(alice)
        self.run_until(bob, 'granted')
        self.run_for(900)
        self.assertEqual(self.asked('start'), [TRAINING])
        self.release(bob)
        self.assert_over()

    def test_a_card_that_the_guest_needs_counts_before_a_wake(self) -> None:
        self.run_until(self.acquire('card0'), 'granted')
        self.set_phase(Phase.ASLEEP)
        with self.refused('alice has card0 for another 120 minutes'):
            self.part('card1', 'bob', wait_s=600)
        self.acquire('card1', owner='bob', wait_s=600)


class TheOwnersPrograms(ClaimsCase):
    """The claim's guest and the holders it asks to stop, with the owner's programs before the
    start and the stop."""

    verdict = 0       # the exit code of the program: 0 is "done", anything else the failure

    def start(self) -> None:
        self.simulation = simulate(self.world)

        def program(argv, stdin, env):
            self.world.note(Actor.CONTROLLER, 'hook.ran', env.get('HOSTNAP_GUEST', ''))
            return Finished(self.verdict, '', '')

        self.simulation.runner.programs['hook'] = program
        self.process = Process(self.simulation.ports(), self.path, self.world,
                               self.simulation.pve.tokens[0], self.mode, HOOKED, with_hooks=True)

    def hook_rows(self) -> list[str]:
        with self.process.store.read() as tx:
            return sorted(row['key'] for row in tx.query("SELECT key FROM meta WHERE key LIKE 'hook:%'"))

    def test_the_before_start_hook_runs_before_the_guest_is_started(self) -> None:
        """The program runs first; the start request goes in the next tick, which looks at the host
        again before it acts."""
        self.run_until(self.acquire('card1', guest=TRAINING), 'granted')
        self.assertEqual(self.asked('start'), [TRAINING])
        self.assertEqual(len(self.world.entries('hook.ran')), 1, 'the program ran more than once')
        self.assertLess(self.world.entries('hook.ran')[0].at,
                        self.world.entries('guest.start', 'guest:4202')[0].at)

    def test_a_failing_before_start_hook_refuses_the_start_as_a_request_would_be(self) -> None:
        """The claim ends as it ends when Proxmox refuses the start: with the reason of the
        refusal, and no request was ever sent."""
        self.verdict = 1
        failed = self.run_until(self.acquire('card1', guest=TRAINING), 'failed')
        self.assertIn('Your hook "start-gate"', failed.note)
        self.assertEqual(self.asked('start'), [])
        self.assertFalse(self.world.guests[TRAINING].running)
        self.assertEqual(len(self.world.entries('hook.ran')), 1, 'the program ran more than once')

    def test_the_before_stop_hook_runs_before_the_holder_is_asked_to_give_up_the_card(self) -> None:
        """The program runs once; the request goes in a later tick, and the claim is granted."""
        self.run_until(self.acquire(), 'granted')
        self.assertEqual(self.asked('shutdown'), [INFERENCE])
        self.assertEqual(len(self.world.entries('hook.ran')), 1, 'the program ran more than once')
        order = [one.what for one in self.world.ledger]
        self.assertLess(order.index('hook.ran'), order.index('guest.shutdown'))

    def test_a_failing_before_stop_hook_leaves_the_holder_alone(self) -> None:
        """The holder of the card is not asked to stop, as it would not be when Proxmox refuses the
        request."""
        self.verdict = 1
        failed = self.run_until(self.acquire(), 'failed')
        self.assertIn('Your hook "stop-gate"', failed.note)
        self.assertEqual(self.asked('shutdown'), [])
        self.assertTrue(self.world.guests[INFERENCE].running)
        self.assertEqual(len(self.world.entries('hook.ran')), 1, 'the program ran more than once')

    def test_the_records_of_a_claim_go_with_it_when_it_ends(self) -> None:
        claim = self.run_until(self.acquire('card1', guest=TRAINING), 'granted')
        self.assertTrue(self.hook_rows(), 'the record of the start is not there while the claim lives')
        self.release(claim)
        self.run_for(1800, lambda: not self.leftovers())
        self.assertEqual(self.hook_rows(), [])


class Devices(unittest.TestCase):
    """Which cards a device of a guest is, or may be."""

    def held(self, device: str) -> tuple[set[str], set[str]]:
        found = claims._cards_of(device, CONFIG.host.gpus)
        return set(found.certain), set(found.possible)

    def test_what_is_known_and_what_is_only_possible(self) -> None:
        for device, certain, possible in (
                ('0000:03:00.0,pcie=1', {'card0'}, set()),
                ('host=0000:03:00.1', {'card0'}, set()),
                ('0001:03:00.0', set(), {'card1'}),             # another bus with the same numbers
                ('mapping=render-card,pcie=1', {'card1'}, set()),
                ('0000:05:00.0', set(), {'card1'}),             # what the mapping points to is not known
                ('mapping=something-else', set(), {'card0'}),
                ('path=/dev/dri/by-path/pci-0000:03:00.0-render,mode=0660', {'card0'}, set()),
                ('/dev/dri/renderD128,gid=104', set(), {'card0', 'card1'}),
                ('path=/dev/nvidia0', set(), {'card0', 'card1'}),
                ('/dev/ttyUSB0', set(), set()),
                # Damaged settings name no device, so no claim fails over them.
                ('', set(), set()), ('mapping=', set(), set()), ('host=,pcie=1', set(), set()),
                ('0000:03:00.0;', {'card0'}, set())):
            with self.subTest(device):
                self.assertEqual(self.held(device), (certain, possible))

    def test_the_configuration_settles_what_a_device_cannot_tell(self) -> None:
        class Pve:
            def guest_config(self, vmid: int, type: str) -> Any:
                return type_of_config

        type_of_config = unittest.mock.Mock(devices=('/dev/dri/renderD128',))
        part = Claims(unittest.mock.Mock(), Pve(), CONFIG.host, CONFIG.backup)  # type: ignore[arg-type]
        guest = unittest.mock.Mock(vmid=NAS, type='lxc')
        guest.name = 'nas'
        held = part._held(guest)
        self.assertEqual(held.possible, {'card0', 'card1'})
        self.assertIn('may be card0', claims._why_not_free(held, ('card0',)))
        guest.vmid = TRAINING
        self.assertEqual((part._held(guest).certain, part._held(guest).possible), ({'card1'}, frozenset()))


class PowerCuts(unittest.TestCase):
    """The controller dies before, during and after every one of its effects, alone or together with
    the host. One claim wakes the host or takes the card from a running guest, starts its own guest,
    ends, and everything is as before."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        # Long waits are only more ticks in which nothing happens.
        waits = unittest.mock.patch.object(claims, 'GOODBYE_QUIET_S', claims.RECLAIM_QUIET_S)
        waits.start()
        self.addCleanup(waits.stop)
        self.number = 0
        self.host = CONFIG.host
        self.wishes = (ask(guest=DESKTOP, ttl_s=300, op_id='job-1'),)
        self.outcomes: list[str] = []

    def live_through(self, *outages: Outage, awake: bool = True) -> Controller[Process]:
        self.number += 1
        path = self.folder / f'{self.number}.sqlite3'
        world = lab(awake=awake)
        if self.host is BOTH:
            world.guests[TRAINING].gpus = ('0000:03:00,pcie=1', 'mapping=render-card,pcie=1')
        simulation = simulate(world)
        with (store := Store(path, simulation.clock)).tx() as tx:
            tx.save_operation(Operation(phase=Phase.AWAKE if awake else Phase.ASLEEP))
        store.close()
        done: list[str] = []
        opened: list[Store] = []

        def start(ports: SimPorts, life: Lifeline) -> Process:
            while opened:
                opened.pop().close()    # the kernel does this for a dead process
            process = Process(ports, path, world, simulation.pve.tokens[0], Mode.ARMED, self.host)
            opened.append(process.store)
            guard_store(process.store, life)
            return process

        def tick(process: Process) -> float:
            if not done:        # the caller repeats the request until it hears an answer
                with process.store.tx() as tx:
                    found = [claims.acquire(tx, wish, self.host) for wish in self.wishes]
                done.extend(claim.claim.id for claim in found)
            return process.tick()

        def over() -> bool:
            assert controller.process is not None
            with controller.process.store.read() as tx:
                rows = tx.query('SELECT state FROM claims')
                left = tx.query("SELECT 1 FROM meta WHERE key LIKE 'claim:%'")
            self.assertLessEqual(len(rows), len(self.wishes))
            self.outcomes = [row['state'] for row in rows]
            return (bool(rows) and set(self.outcomes) <= {'expired', 'failed'} and not left
                    and world.host_ready)

        self.addCleanup(lambda: [store.close() for store in opened])
        controller = Controller(simulation, start, tick, outages=outages,
                                watch=lambda process: invariants.check(world, report(process)))
        ended = controller.run(4 * 3600, until=over)
        self.assertTrue(ended, 'the claim or something it left behind is still there')
        world.advance(300)
        assert controller.process is not None
        controller.process.tick()
        invariants.check_settled(world, ALWAYS, report(controller.process))
        self.assertFalse(world.guests[DESKTOP].running or world.guests[TRAINING].running)
        return controller

    def sweep(self, *moments: When, awake: bool, **how: Any) -> None:
        """To die before an effect is the same as to die after the one before it, so that is left out."""
        effects = len(self.live_through(awake=awake).life.effects)
        self.assertEqual(self.outcomes, ['expired'] * len(self.wishes),
                         'without an outage every claim is granted')
        for cut in every_cut(effects):
            if cut.when not in moments:
                continue
            with self.subTest(cut=cut, **how):
                self.assertEqual(self.live_through(Outage(cut, **how), awake=awake).deaths, 1)

    def test_the_controller_dies_while_it_takes_the_card_from_a_guest(self) -> None:
        self.sweep(When.MIDDLE, When.AFTER, awake=True)

    def test_the_controller_dies_while_two_claims_share_a_guest(self) -> None:
        self.host = BOTH
        self.wishes = (ask('card0', guest=TRAINING, ttl_s=300, op_id='job-1'),
                       ask('card1', guest=TRAINING, ttl_s=900, op_id='job-2', owner='bob'))
        self.sweep(When.MIDDLE, When.AFTER, awake=True)

    def test_the_controller_dies_while_it_wakes_the_host(self) -> None:
        self.sweep(When.MIDDLE, When.AFTER, awake=False, down_s=300.0)

    def test_the_mains_fail_for_both(self) -> None:
        # A request on its way is lost with the host, so the other two moments would be the same.
        self.sweep(When.AFTER, awake=True, host_too=True)


class EngineLab(support.Lab):
    """The real engine, with the claims as one of its parts."""

    def __init__(self, **options: Any) -> None:
        super().__init__(support.config(more=ENGINE_GUESTS), **options)
        self.watching = False       # its report does not know claims
        self.world.add_guest(Guest(INFERENCE, 'inference', order=3, gpus=('0000:03:00,pcie=1',)),
                             running=True)
        self.world.guests[INFERENCE].started_at = self.world.guests[MEDIA].started_at

    def start(self, ports: SimPorts, life: Lifeline) -> support.Process:
        process = super().start(ports, life)
        engine = process.engine
        engine._parts = (*engine._parts, Claims(process.store, engine._pve, self.config.host,
                                                self.config.backup))
        return process

    def find(self, claim: ClaimStatus) -> ClaimStatus:
        with self.store.read() as tx:
            return claims.find(tx, claim.claim.id)

    def run_until(self, claim: ClaimStatus, state: str) -> bool:
        return self.run(3600, lambda: self.find(claim).claim.state == state)


ENGINE_GUESTS = f'''
[[host.guest]]
vmid = {INFERENCE}
name = "inference"
reclaimable = true
[[host.gpu]]
name = "card0"
pci = "0000:03:00.0"
'''


class WithTheRealEngine(unittest.TestCase):
    """The host loses its power. Nobody helps."""

    def setUp(self) -> None:
        self.lab = EngineLab()
        self.addCleanup(self.lab.close)
        self.lab.run(130)

    def acquire(self, guest: int | None = None, ttl_s: float = 600) -> ClaimStatus:
        request = ask(guest=guest, ttl_s=ttl_s)
        claim: ClaimStatus = self.lab.tx(lambda tx: claims.acquire(tx, request, self.lab.config.host))
        return claim

    def lose_power(self) -> None:
        self.lab.world.cut_mains()
        self.lab.world.advance(60)
        self.lab.world.restore_mains()

    def is_served(self, claim: ClaimStatus) -> None:
        self.assertTrue(self.lab.run_until(claim, 'granted'), self.lab.story())
        self.lab.run(120)
        running = {vmid for vmid, guest in self.lab.world.guests.items() if guest.running}
        self.assertEqual(running, {MEDIA, NAS} | ({claim.claim.guest} - {None}))
        self.lab.until(Phase.ASLEEP, 7200)

    def test_a_host_that_stays_off_is_woken_again(self) -> None:
        self.lab.world.host.after_mains = 'off'
        self.lab.world.guests[INFERENCE].shutdown_s = 100
        claim = self.acquire(DESKTOP)
        self.assertTrue(self.lab.run(300, lambda: bool(self.lab.world.entries('guest.shutdown'))))
        self.lose_power()
        self.is_served(claim)

    def test_a_claim_that_keeps_the_host_on_alone_is_told_also_with_a_guest_of_its_own(self) -> None:
        for guest in (None, DESKTOP):
            with self.subTest(guest):
                self.setUp()
                claim = self.acquire(guest, ttl_s=15 * 3600)
                self.assertTrue(self.lab.run_until(claim, 'granted'), self.lab.story())
                self.lab.run(11.9 * 3600)
                self.assertEqual(self.lab.events('hold-long'), [])
                self.lab.run(3600)
                told, = self.lab.events('hold-long')
                self.assertIn('alice has card0', told.text)

    def test_a_host_that_starts_its_guests_late_is_waited_for(self) -> None:
        world = self.lab.world
        autostart = world._autostart
        world._autostart = lambda: world._host_later(15, autostart)     # type: ignore[method-assign]
        self.lose_power()
        self.is_served(self.acquire())


if __name__ == '__main__':
    unittest.main()
