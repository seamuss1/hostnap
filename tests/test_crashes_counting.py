"""The sweeps of the other files test_crashes*.py cut hostnap off at every side effect that
``crash.Lifeline`` counts. This shows that it counts all of them.

A witness stands behind the counter, in the simulated world itself: whatever hostnap changes there while
no counted side effect is under way is one that escaped. A second one reads along what SQLite does. That
hostnap reaches the world through its ports alone, and its disk through the store alone, is shown by the
objects of a running hostnap here, and by its source in test_architecture.py.

Three writes of the store are no commits and have no number: it creates its file, it sets a damaged one
aside, and it copies its memory back to a disk that works again. Each is followed by a commit that has one,
and a cut before that finds the same files. Those moments are cut in test_store.py.
"""
from __future__ import annotations

import inspect
import typing
import unittest
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import BuiltinFunctionType, FunctionType, MethodType, ModuleType
from typing import Any
from unittest import mock

from hostnap import store as store_module
from hostnap.model import Phase
from hostnap.sim import crash
from hostnap.sim.controller import SimClock, SimNotifier, SimPorts, simulate
from hostnap.sim.crash import Lifeline
from hostnap.sim.ipmi import SimRunner
from hostnap.sim.lab import Lab
from hostnap.sim.labs import small_lab
from hostnap.sim.plug import PlugTransport
from hostnap.sim.pve import PveTransport
from hostnap.sim.redfish import RedfishTransport
from hostnap.sim.truth import Actor
from hostnap.sim.wol import SimNetwork
from hostnap.sim.world import World
from tests.test_crashes import SleepThatFails
from tests.test_crashes_backup import Backups
from tests.test_crashes_cancelled import TooLateToCancel
from tests.test_crashes_claim import Claim
from tests.test_crashes_support import Scenario
from tests.test_crashes_wake import Drill, Wake
from tests.test_days import HOUR, IPMI, MINUTE, PLUG, brisk

# Everything that hostnap can ask without changing anything. All other methods of its ports are counted.
QUESTIONS = {'clock.now', 'clock.monotonic', 'clock.boot_id', 'clock.synchronised', 'network.ping',
             'network.port_open'}


class Witness:
    """Sees all that the controller does to the world, and whether it was counted."""

    def __init__(self) -> None:
        self.counted: Counter[str] = Counter()
        self.seen: set[str] = set()
        self.escaped: list[str] = []
        self.commits = 0
        self._under_way = 0
        self._writes = False

    def sees(self, what: str) -> None:
        self.seen.add(what)
        if not self._under_way:
            self.escaped.append(what)

    @contextmanager
    def watching(self) -> Iterator[Witness]:
        """From now on, in every world."""
        effect, count, note, begin_task = Lifeline.effect, Lifeline.count, World.note, World.begin_task
        send, udp, opened = SimNotifier.send, SimNetwork.send_udp, store_module._open

        def counted_effect(life: Lifeline, name: str, do: Callable[[], Any]) -> Any:
            self._under_way += 1
            try:
                return effect(life, name, do)
            finally:
                self._under_way -= 1

        def counting(life: Lifeline, name: str) -> Any:
            self.counted[name] += 1
            return count(life, name)

        def noted(world: World, actor: Actor, what: str, subject: str = '', **detail: Any) -> None:
            if actor is Actor.CONTROLLER and not world.inside_event:    # events are what follows later
                self.sees(what)
            note(world, actor, what, subject, **detail)

        def task_begun(world: World, kind: str, target: str, caller: Any, node: str | None = None) -> Any:
            if caller.actor is Actor.CONTROLLER and not world.inside_event:
                self.sees(f'task {kind}')
            return begin_task(world, kind, target, caller, node)

        def sent(notifier: SimNotifier, *message: Any) -> None:
            self.sees('notify')
            send(notifier, *message)

        def packet(network: SimNetwork, *packet: Any, **options: Any) -> None:
            self.sees('packet')
            udp(network, *packet, **options)

        def open_and_listen(path: str) -> Any:
            db = opened(path)
            db.set_trace_callback(self._statement)
            return db
        with mock.patch.multiple(Lifeline, effect=counted_effect, count=counting), \
                mock.patch.multiple(World, note=noted, begin_task=task_begun), \
                mock.patch.object(SimNotifier, 'send', sent), \
                mock.patch.object(SimNetwork, 'send_udp', packet), \
                mock.patch.object(store_module, '_open', open_and_listen):
            yield self

    def _statement(self, sql: str) -> None:
        if sql.startswith('BEGIN'):
            self._writes = sql == 'BEGIN IMMEDIATE'
        elif sql == 'COMMIT' and self._writes:
            self.commits += 1


class NothingEscapes(unittest.TestCase):
    def test_all_that_hostnap_does_to_the_world_and_to_its_disk_is_counted(self) -> None:
        seen = set()
        scenarios: tuple[tuple[type[Scenario], str], ...] = (
            (SleepThatFails, 'ipmi'), (TooLateToCancel, 'ipmi'), (Wake, 'blind'), (Drill, 'ipmi'),
            (Backups, 'ipmi'), (Claim, 'blind'))
        for scenario, power in scenarios:
            with self.subTest(scenario.name), (witness := Witness()).watching():
                day = scenario(power)
                clock = day.lab.simulation.clock
                # Clocks are corrected now and then, and the store moves its times whoever asks next.
                day.lab.world.after(12 * MINUTE, lambda clock=clock: clock.jump(30))
                try:
                    day.live()
                finally:
                    day.lab.close()
                self.assertEqual(witness.escaped, [])
                self.assertEqual(witness.counted['store'], witness.commits)
                self.assertGreater(witness.commits, 50)
                seen |= witness.seen
        self.assertLessEqual(
            {'host.shutdown', 'host.on', 'guest.shutdown', 'guest.start', 'run.start', 'task vzdump',
             'notify', 'packet'}, seen, 'the witness has seen everything that hostnap can do')

    def test_the_witness_is_awake(self) -> None:
        """What an incomplete counter lets through is noticed."""
        def careless(transport: Any, method: str, path: str, params: Any = None, **options: Any) -> Any:
            return transport.life.read(lambda: transport.inner.request(method, path, params, **options))
        with (witness := Witness()).watching(), mock.patch.object(crash._Transport, 'request', careless), \
                Lab(brisk(), small_lab()) as lab:
            lab.arm()
        self.assertLessEqual({'guest.shutdown', 'host.shutdown', 'task qmshutdown'}, {*witness.escaped})

        with (witness := Witness()).watching(), Lab(brisk(), small_lab()) as lab:
            lab.run(MINUTE)
            with mock.patch.object(lab.app.store, '_commit', lambda db: db.execute('COMMIT')), \
                    lab.app.store.tx() as tx:
                tx.put('a', 1)
        self.assertEqual(witness.commits, witness.counted['store'] + 1)

    def test_a_correction_of_the_clock_is_saved_even_by_somebody_who_only_reads(self) -> None:
        with (witness := Witness()).watching(), Lab(brisk(), small_lab()) as lab:
            lab.run(MINUTE)
            before = witness.counted['store']
            lab.simulation.clock.jump(30)
            with lab.app.store.read():
                pass
            self.assertEqual(witness.counted['store'], before + 1)
            self.assertEqual(witness.commits, witness.counted['store'])

    def test_hostnap_leaves_no_other_files(self) -> None:
        with Lab(brisk(), small_lab()) as lab:
            lab.arm()
            lab.until(Phase.ASLEEP, HOUR)
            files = {path.name for path in Path(lab._folder.name).iterdir()}
        self.assertEqual(files, {'hostnap.sqlite3', 'hostnap.sqlite3-wal', 'hostnap.sqlite3-shm'})


class NoWayAround(unittest.TestCase):
    def test_every_method_of_every_port_is_counted_or_a_question(self) -> None:
        """A new one has to be entered here, or it would not be cut off."""
        life = Lifeline(small_lab())
        guarded = life.guard(SimPorts(*(mock.MagicMock() for _ in range(7))))
        arguments = {'request': ('POST', '/'), 'run': (['ssh', 'nas'],), 'send_udp': (b'', '192.0.2.255', 9),
                     'send': ('', '', {}), 'ping': ('192.0.2.10',), 'port_open': ('192.0.2.10', 22)}
        methods, questions = set(), set()
        for port, protocol in typing.get_type_hints(SimPorts).items():
            for name, _ in inspect.getmembers(protocol, inspect.isfunction):
                if name.startswith('_'):
                    continue
                before = len(life.effects)
                getattr(getattr(guarded, port), name)(*arguments.get(name, ()))
                methods.add(f'{port}.{name}')
                if len(life.effects) == before:
                    questions.add(f'{port}.{name}')
        self.assertEqual(questions, QUESTIONS)
        self.assertEqual(len(methods), len(QUESTIONS) + 6)

    def test_a_running_hostnap_holds_no_port_that_is_not_guarded(self) -> None:
        raw = (World, SimClock, SimRunner, SimNetwork, SimNotifier, PveTransport, PlugTransport,
               RedfishTransport)
        with Lab(brisk(power=IPMI + PLUG), small_lab()) as lab:
            lab.run(MINUTE)
            found = {type(one).__name__ for one in reachable(lab.app)}
            leaks = found & {kind.__name__ for kind in raw}
        self.assertEqual(leaks, set())
        self.assertLessEqual({'_Clock', '_Runner', '_Transport', '_Network', '_Notifier',
                              '_AnswerNet'}, found)
        # And the search would find one.
        ports = simulate(small_lab()).ports()
        self.assertIn('SimClock', {type(one).__name__ for one in reachable(lambda: ports)})


def reachable(start: object) -> list[object]:
    """Everything that an object can get at through its own attributes, closures and containers. What
    is behind a guard is out of reach."""
    guards = (crash._Clock, crash._Transport, crash._Runner, crash._Network, crash._Notifier,
              crash._AnswerNet, Lifeline)
    found: dict[int, object] = {}
    waiting = [start]
    while waiting:
        one = waiting.pop()
        if id(one) in found or isinstance(one, type | ModuleType | str | bytes | int | float):
            continue
        found[id(one)] = one
        if isinstance(one, guards):
            continue
        if isinstance(one, FunctionType):
            waiting += [cell.cell_contents for cell in one.__closure__ or ()]
            waiting += [*(one.__defaults__ or ()), *(one.__kwdefaults__ or {}).values()]
        elif isinstance(one, MethodType | BuiltinFunctionType):
            waiting.append(one.__self__)
        elif isinstance(one, dict):
            waiting += [*one.keys(), *one.values()]
        elif isinstance(one, list | tuple | set | frozenset):
            waiting += one
        waiting += vars(one).values() if hasattr(one, '__dict__') else ()
        waiting += [getattr(one, name) for kind in type(one).__mro__
                    for name in getattr(kind, '__slots__', ()) if hasattr(one, name)]
    return [*found.values()]


if __name__ == '__main__':
    unittest.main()
