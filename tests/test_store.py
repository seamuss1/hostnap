"""The store: nothing half saved, nothing endless, and a way on from every broken disk."""
from __future__ import annotations

import ast
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from hostnap import store as store_module
from hostnap.model import HostnapError, Mode, Phase, Refused
from hostnap.store import (
    CAUSES,
    DAY_S,
    DISK_RETRY_S,
    EVENT_KEEP_S,
    FAULT_GAP_S,
    MAX_GAP_S,
    MIGRATIONS,
    PRUNE_EVERY,
    Operation,
    Severity,
    Store,
    StoreBusy,
    StoreError,
    decode,
    encode,
    severity,
)

NOON = 1_800_000_000.0
IN_MEMORY = '/dev/shm' if Path('/dev/shm').is_dir() else None   # every commit syncs the disk


class FakeClock:
    def __init__(self) -> None:
        self.wall = NOON
        self.mono = 1000.0
        self.boot = 'boot-1'
        self.synced = True

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def boot_id(self) -> str:
        return self.boot

    def synchronised(self) -> bool:
        return self.synced

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    def reboot(self, *, wall: float | None = None, synced: bool = True) -> None:
        self.boot += '+'
        self.mono = 10.0
        self.wall = self.wall if wall is None else wall
        self.synced = synced


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=IN_MEMORY)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / 'hostnap.sqlite3'
        self.clock = FakeClock()

    def open(self) -> Store:
        store = Store(self.path, self.clock)
        self.addCleanup(store.close)
        return store

    def causes(self, store: Store) -> list[str]:
        with store.read() as tx:
            return [event.cause for event in tx.events_after(0)]

    def add_lease(self, store: Store, length: float = 3600.0, name: str = 'l-1') -> None:
        with store.tx() as tx:
            tx.execute("INSERT INTO leases VALUES (?, 'alice', 'work', ?, ?, 'lease')",
                       name, tx.now, tx.now + length)

    def position_after(self, store: Store, events: int) -> int:
        with store.tx() as tx:
            for _ in range(events):
                tx.event('awake', 'something')
            return tx.last_seq()

    def lease_left(self, store: Store, name: str = 'l-1') -> float:
        with store.read() as tx:
            row = tx.query_one('SELECT expires FROM leases WHERE id = ?', name)
            assert row is not None
            return row['expires'] - tx.now

    def raw(self, sql: str, *params: object) -> None:
        """Change the file behind the store's back."""
        db = sqlite3.connect(self.path)
        db.execute('PRAGMA ignore_check_constraints = ON')
        with db:
            db.execute(sql, params)
        db.close()


class LongTexts(StoreCase):
    def test_a_text_is_capped_and_says_so(self) -> None:
        """A program of the owner may say anything, for any length."""
        store = self.open()
        with store.tx() as tx:
            for text in ('x' * 500, 'y' * 501, 'z' * 100_000):
                tx.event('awake', text)
                tx.fault_seen(text[0], text)
            texts = [event.text for event in reversed(tx.latest_events(3))]
            self.assertEqual(texts, ['x' * 500, 'y' * 497 + '...', 'z' * 497 + '...'])
            reasons = [row['reason'] for row in tx.query('SELECT reason FROM faults ORDER BY key')]
            self.assertEqual(reasons, texts)


class Transactions(StoreCase):
    def test_a_new_store_observes_and_knows_nothing(self) -> None:
        store = self.open()
        with store.read() as tx:
            self.assertEqual(tx.mode(), Mode.OBSERVE)
            self.assertEqual(tx.operation().phase, Phase.UNKNOWN)
        self.assertEqual(self.causes(store), ['store-created'])
        self.assertTrue(store.durable)

    def test_the_file_is_private_and_survives_a_power_cut(self) -> None:
        store = self.open()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(store._db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(store._db.execute('PRAGMA synchronous').fetchone()[0], 2)
        self.assertEqual(store._db.execute('PRAGMA foreign_keys').fetchone()[0], 1)

    def test_state_and_event_are_saved_together_or_not_at_all(self) -> None:
        class PowerCut(BaseException):
            pass

        store = self.open()
        with self.assertRaises(PowerCut), store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.DRAINING))
            tx.event('drain-started', 'Going to sleep.')
            raise PowerCut
        again = Store(self.path, self.clock)
        self.addCleanup(again.close)
        with again.tx() as tx:
            self.assertEqual(tx.operation().phase, Phase.UNKNOWN)
            self.assertEqual(tx.latest_events(1)[0].cause, 'store-created')
            tx.save_operation(Operation(phase=Phase.DRAINING))
            tx.event('drain-started', 'Going to sleep.')
        with store.read() as tx:
            self.assertEqual(tx.operation().phase, Phase.DRAINING)
            self.assertEqual(tx.latest_events(1)[0].cause, 'drain-started')

    def test_threads_never_lose_an_update(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.put('count', 0)

        def add() -> None:
            for _ in range(20):
                with store.tx() as tx:
                    tx.put('count', tx.get('count') + 1)

        threads = [threading.Thread(target=add) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with store.read() as tx:
            self.assertEqual(tx.get('count'), 120)

    def test_waiting_for_the_lock_ends(self) -> None:
        store = self.open()
        inside, leave = threading.Event(), threading.Event()

        def hold() -> None:
            with store.tx():
                inside.set()
                leave.wait(10)

        thread = threading.Thread(target=hold)
        thread.start()
        inside.wait(10)
        with mock.patch.object(store_module, 'LOCK_WAIT_S', 0.01), self.assertRaises(StoreBusy), \
                store.tx():
            pass
        leave.set()
        thread.join()

    def test_another_program_with_the_file_open_is_not_a_broken_disk(self) -> None:
        with mock.patch.object(store_module, 'BUSY_WAIT_S', 0.01):
            store = self.open()
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute('BEGIN IMMEDIATE')
        with self.assertRaises(StoreBusy), store.tx():
            pass
        other.execute('ROLLBACK')
        self.assertTrue(store.durable)
        with store.tx() as tx:
            tx.put('x', 1)

    def test_nesting_is_refused_instead_of_blocking_for_ever(self) -> None:
        store = self.open()
        with self.assertRaisesRegex(RuntimeError, 'inside another'), store.tx(), store.tx():
            pass
        with store.tx() as tx:
            tx.put('x', 1)

    def test_a_transaction_is_dead_after_its_block_and_a_reader_cannot_write(self) -> None:
        store = self.open()
        with store.tx() as tx:
            pass
        with self.assertRaises(RuntimeError):
            tx.get('x')
        with self.assertRaises(RuntimeError), store.read() as tx:
            tx.put('x', 1)
        self.assertTrue(store.durable)

    def test_mistakes_in_sql_do_not_look_like_a_broken_disk(self) -> None:
        store = self.open()
        self.add_lease(store)
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_lease(store)
        self.assertTrue(store.durable)
        self.assertEqual(self.causes(store), ['store-created'])


class Numbers(StoreCase):
    def test_no_endless_number_gets_in(self) -> None:
        store = self.open()
        for value in (float('nan'), float('inf'), -float('inf')):
            with self.subTest(value=value):
                with self.assertRaises(ValueError), store.tx() as tx:
                    tx.put('x', {'until': [value]})
                with self.assertRaises(ValueError), store.tx() as tx:
                    tx.execute("INSERT INTO leases VALUES ('l', 'a', 'r', 1, ?, 'pause')", value)

    def test_no_endless_number_gets_out(self) -> None:
        for text in ('NaN', '{"a": [Infinity]}', '[1e999]', '{"a": {"b": -1e999}}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                decode(text)
        self.assertEqual(decode(encode({'a': (1, 2.5, None)})), {'a': [1, 2.5, None]})

    def test_a_lease_without_an_end_cannot_be_saved(self) -> None:
        store = self.open()
        with self.assertRaises(sqlite3.IntegrityError), store.tx() as tx:
            tx.execute("INSERT INTO leases VALUES ('l', 'a', 'r', 1, NULL, 'lease')")


class Journal(StoreCase):
    def test_the_journal_comes_back_as_it_was_saved(self) -> None:
        operation = Operation('op-1', Phase.POWERING_OFF, 'request', 'idle', NOON, NOON + 600,
                              (4001, 4002), NOON - 9000.5, 'abc', {'power-off': NOON + 1},
                              {'power-off': NOON + 2}, 2, 'timeout', True)
        with self.open().tx() as tx:
            tx.save_operation(operation)
        with self.open().read() as tx:
            self.assertEqual(tx.operation(), operation)

    def test_an_unreadable_journal_costs_the_journal_and_the_mode_only(self) -> None:
        for value in ('{"phase": "napping"}', '[1]', 'not json', '{"phase":"awake","started":1e999}',
                      '{"phase":"awake","started":true}', '{"phase":"awake","intents":7}'):
            with self.subTest(value=value):
                store = self.open()
                with store.tx() as tx:
                    tx.set_mode(Mode.ARMED)
                    tx.put('drill', 'passed')
                self.raw("INSERT OR REPLACE INTO meta VALUES ('operation', ?)", value)
                store = self.open()
                with store.read() as tx:
                    self.assertEqual(tx.operation().phase, Phase.UNKNOWN)
                    self.assertEqual(tx.mode(), Mode.OBSERVE)
                    self.assertEqual(tx.get('drill'), 'passed')
                    event = tx.latest_events(1)[0]
                self.assertEqual(event.severity, Severity.ALERT)
                self.assertEqual(event.detail['keys'], ['operation'])


class Events(StoreCase):
    def test_reading_by_position_and_newest_first(self) -> None:
        store = self.open()
        with store.tx() as tx:
            seqs = [tx.event('awake', f'number {n}', {'n': n}) for n in range(5)]
            self.assertEqual(tx.last_seq(), seqs[-1])
        with store.read() as tx:
            self.assertEqual([e.detail['n'] for e in tx.events_after(seqs[1], limit=2)], [2, 3])
            self.assertEqual([e.detail['n'] for e in tx.latest_events(2)], [4, 3])
            self.assertEqual(len(tx.latest_events(9, 'store-created')), 1)
            self.assertEqual(tx.events_after(0, 100)[-1].at, NOON)

    def test_an_unknown_cause_is_recorded_not_fatal(self) -> None:
        with self.open().tx() as tx:
            tx.event('from-the-future', 'Something new.')
            self.assertEqual(tx.latest_events(1)[0].severity, Severity.NOTICE)

    def test_every_cause_used_in_the_code_is_registered(self) -> None:
        used = {}
        for path in Path(store_module.__file__).parent.rglob('*.py'):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == 'event' and node.args
                        and isinstance(node.args[0], ast.Constant)):
                    used[node.args[0].value] = path.name
        self.assertIn('lease-acquired', used)
        self.assertEqual({c: f for c, f in used.items() if c not in CAUSES}, {})

    def test_old_and_too_many_events_go_and_positions_stay(self) -> None:
        store = self.open()
        with store.tx() as tx:
            for _ in range(5):
                last = tx.event('awake', 'old')
            tx.sample('awake', 'lease')
        self.clock.advance(91 * DAY_S)
        with store.tx() as tx:
            tx.prune()
            self.assertEqual(tx.events_after(0), [])
            self.assertEqual(len(tx.samples(self.clock.now())), 1)   # the state in force stays
            self.assertEqual(tx.event('awake', 'new'), last + 1)
        with mock.patch.object(store_module, 'EVENT_KEEP_ROWS', 100), store.tx() as tx:
            while tx.event('awake', 'more') % PRUNE_EVERY:
                pass
            self.assertEqual(len(tx.events_after(0, 1000)), 100)

    def test_an_event_is_kept_for_ninety_days_and_no_longer(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.prune()
            first = tx.event('awake', 'first')
        for days, kept in ((89, True), (2, False)):
            self.clock.advance(days * DAY_S)
            with store.tx() as tx:
                later = tx.event('awake', 'later')
                tx.prune()
                seqs = [event.seq for event in tx.events_after(0)]
            self.assertEqual((first in seqs, later in seqs), (kept, True))

    def test_samples_are_kept_for_ninety_days(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.sample('awake', 'old')
        self.clock.advance(DAY_S)
        with store.tx() as tx:
            tx.sample('awake', 'boundary')
        self.clock.advance(90 * DAY_S)
        with store.tx() as tx:
            tx.sample('asleep', '')
            tx.prune()
            self.assertEqual([(one.state, one.reason_key) for one in tx.samples(0)],
                             [('awake', 'boundary'), ('asleep', '')])

    def test_a_wrong_date_does_not_erase_the_history(self) -> None:
        store = self.open()
        self.clock.synced = False
        self.clock.advance(4000 * DAY_S)
        with store.tx() as tx:
            tx.prune()
            self.assertEqual(tx.events_after(0)[0].cause, 'store-created')

    def test_a_watched_attempt_is_never_pruned(self) -> None:
        store = self.open()
        with store.tx() as tx:
            for window, ended in (('w1', None), ('w2', tx.now)):
                tx.execute("INSERT INTO windows VALUES (?, ?, 'd', ?, ?, ?, 'closed', 'ok')",
                           window, window, tx.now, tx.now, tx.now)
                tx.execute('INSERT INTO attempts (id, window_id, job, ended_at) VALUES (?, ?, ?, ?)',
                           f'a-{window}', window, 'job', ended)
        self.clock.advance(400 * DAY_S)
        with store.tx() as tx:
            tx.prune()
            self.assertEqual([row['id'] for row in tx.query('SELECT id FROM windows')], ['w1'])
            self.assertEqual([row['id'] for row in tx.query('SELECT id FROM attempts')], ['a-w1'])

    def test_finished_backup_results_are_kept_for_a_year(self) -> None:
        store = self.open()
        for window, age in (('old', 366), ('boundary', 365), ('recent', 0)):
            with store.tx() as tx:
                opened = tx.now - age * DAY_S
                tx.execute("INSERT INTO windows VALUES (?, 'nightly', ?, ?, ?, ?, 'closed', 'ok')",
                           window, window, opened, opened, opened)
                tx.execute('INSERT INTO attempts (id, window_id, job, ended_at) VALUES (?, ?, ?, ?)',
                           f'a-{window}', window, 'job', opened)
        with store.tx() as tx:
            tx.prune()
            self.assertEqual([row['id'] for row in tx.query('SELECT id FROM windows ORDER BY opened')],
                             ['boundary', 'recent'])
            self.assertEqual([row['id'] for row in tx.query('SELECT id FROM attempts ORDER BY ended_at')],
                             ['a-boundary', 'a-recent'])

    def test_what_is_still_going_on_is_never_pruned(self) -> None:
        store = self.open()
        with store.tx() as tx:
            for name, window, claim in (('live', 'working', 'granted'), ('over', 'closed', 'released')):
                tx.execute("INSERT INTO windows VALUES (?, ?, 'd', ?, ?, ?, ?, '')",
                           name, name, tx.now, tx.now, tx.now, window)
                tx.execute('INSERT INTO claims (id, gpus, owner, reason, created, expires, ttl, state)'
                           " VALUES (?, '[]', 'a', 'r', ?, ?, 60, ?)", name, tx.now, tx.now, claim)
        self.clock.advance(400 * DAY_S)
        with store.tx() as tx:
            tx.prune()
            for table in ('windows', 'claims'):
                self.assertEqual([row['id'] for row in tx.query(f'SELECT id FROM {table}')],
                                 ['live'], table)

    def reader_misses_nothing(self, store: Store, position: int, *causes: str) -> int:
        """What somebody who keeps his position outside the store sees next."""
        with store.read() as tx:
            events = tx.events_after(position)
            self.assertEqual([event.cause for event in events], list(causes))
            self.assertEqual(tx.last_seq(), events[-1].seq)
            return tx.last_seq()

    def test_a_reader_sees_that_a_file_damaged_while_running_was_replaced(self) -> None:
        store = self.open()
        position = self.position_after(store, 50)
        damaged = sqlite3.DatabaseError('database disk image is malformed')
        damaged.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        for _ in range(2):          # the second time the clock is wrong as well
            with self.assertRaises(StoreError), store.tx():
                raise damaged
            position = self.reader_misses_nothing(store, position, 'store-replaced')
            self.clock.wall -= 7 * DAY_S
            position = self.reader_misses_nothing(store, position, 'clock-jump')

    def test_a_reader_sees_that_a_file_damaged_at_the_start_was_replaced(self) -> None:
        store = self.open()
        position = self.position_after(store, 50)
        store.close()
        self.path.write_bytes(b'not a database at all' * 100)
        self.clock.advance(60)
        self.reader_misses_nothing(self.open(), position, 'store-replaced')

    def test_a_reader_sees_a_replacement_soon_after_a_reboot_with_an_early_clock(self) -> None:
        store = self.open()
        position = self.position_after(store, 50)
        store.close()
        self.clock.reboot(wall=NOON - 7 * DAY_S, synced=False)
        store = self.open()
        damaged = sqlite3.DatabaseError('database disk image is malformed')
        damaged.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        with self.assertRaises(StoreError), store.tx():
            raise damaged
        self.reader_misses_nothing(store, position, 'store-replaced')

    def test_the_newest_position_outlives_its_event(self) -> None:
        store = self.open()
        position = self.position_after(store, 3)
        self.clock.advance(91 * DAY_S)
        with store.tx() as tx:
            tx.prune()
            self.assertEqual((tx.events_after(0), tx.last_seq()), ([], position))


class Faults(StoreCase):
    def seen(self, store: Store, key: str = 'probe:4001') -> float:
        with store.tx() as tx:
            return tx.now - tx.fault_seen(key, 'It does not answer.', {'n': 1}).first_seen

    def test_the_clock_runs_from_the_first_sighting_and_restarts_after_a_gap(self) -> None:
        store = self.open()
        self.assertEqual(self.seen(store), 0)
        self.clock.advance(FAULT_GAP_S)
        self.assertEqual(self.seen(store), FAULT_GAP_S)
        self.clock.advance(FAULT_GAP_S + 1)
        self.assertEqual(self.seen(store), 0)

    def test_an_outage_with_a_wrong_clock_does_not_make_a_fault_older(self) -> None:
        """A small controller starts with the time at which it went off, and is corrected a little later."""
        for away_s in (10 * 3600.0, 300.0):
            with self.subTest(away_s=away_s):
                self.setUp()
                store = self.open()
                self.seen(store)
                store.close()
                self.clock.advance(60)
                self.clock.reboot(synced=False)
                store = self.open()
                self.assertEqual(self.seen(store), 60)
                self.clock.wall += away_s
                self.clock.synced = True
                self.clock.advance(60)
                self.assertEqual(self.seen(store), 120, 'as long as somebody looked')

    def test_a_fault_from_before_an_outage_with_a_wrong_clock_begins_anew(self) -> None:
        store = self.open()
        self.seen(store)
        store.close()
        self.clock.advance(60)
        self.clock.reboot(synced=False)
        store = self.open()
        self.clock.wall += 10 * 3600.0      # corrected before the check has found it again
        self.clock.synced = True
        self.assertEqual(self.seen(store), 0)

    def test_damaged_details_are_read_as_empty_and_told_once(self) -> None:
        for damage in ('{', '[1]', '7', '{"a": 1e999}', '[' * 100_000):
            with self.subTest(damage[:20]):
                self.setUp()
                store = self.open()
                self.seen(store)
                with store.tx() as tx:
                    tx.event('drain-failed', 'It could not.', {'guest': 4001})
                    tx.execute('UPDATE faults SET detail = ?', damage)
                    tx.execute("UPDATE events SET detail = ? WHERE cause = 'drain-failed'", damage)
                for _ in range(3):
                    with store.read() as tx:
                        self.assertEqual([(one.key, one.detail) for one in tx.faults()], [('probe:4001', {})])
                        event = tx.latest_events(1, 'drain-failed')[0]
                        self.assertEqual((event.text, event.detail), ('It could not.', {}))
                    with store.tx() as tx:
                        told = tx.latest_events(9, 'record-corrected')
                    self.assertEqual([one.detail for one in told], [{'tables': ['events', 'faults']}])
                store.close()
                with self.open().read() as tx:
                    self.assertEqual(tx.query('SELECT 1 FROM faults WHERE NOT json_valid(detail)'), [])

    def test_a_tolerated_fault_stays_tolerated_over_a_sleep_until_it_is_repaired(self) -> None:
        store = self.open()
        self.seen(store)
        with store.tx() as tx:
            tx.fault_tolerated('probe:4001')
        self.clock.advance(8 * 3600)
        self.assertEqual(self.seen(store), 8 * 3600)
        with store.tx() as tx:
            self.assertEqual(tx.settle_faults({'probe:4001'}), [])
        self.clock.advance(FAULT_GAP_S + 1)
        with store.tx() as tx:
            self.assertEqual([fault.key for fault in tx.settle_faults(set())], ['probe:4001'])
            self.assertEqual(tx.faults(), [])

    def test_a_tolerated_fault_that_flickers_keeps_the_host_awake_only_once(self) -> None:
        store = self.open()
        blocked = 0
        for minute in range(180):
            with store.tx() as tx:
                found = set()
                if minute % 10 != 9:
                    fault = tx.fault_seen('probe:4001', 'It does not answer.')
                    found = {fault.key}
                    if fault.tolerated_at is None and tx.now - fault.first_seen >= 3600:
                        tx.fault_tolerated(fault.key)
                    elif fault.tolerated_at is None:
                        blocked += 1
                self.assertEqual(tx.settle_faults(found), [])
            self.clock.advance(60)
        self.assertEqual(blocked, 54)               # the first hour, less its six good minutes

    def test_a_fault_seen_again_and_again_is_one_row_with_its_first_and_last_time(self) -> None:
        store = self.open()
        causes = self.causes(store)
        began = self.clock.wall
        for _ in range(30):
            with store.tx() as tx:      # two of them in turn, as every look finds them
                for key in ('probe:4001', 'probe:4101'):
                    tx.fault_seen(key, 'It does not answer.')
                    tx.sample('awake', key)
                tx.settle_faults({'probe:4001', 'probe:4101'})
            self.clock.advance(60)
        with store.read() as tx:
            self.assertEqual([(one.key, one.first_seen, one.last_seen) for one in tx.faults()],
                             [('probe:4001', began, began + 29 * 60), ('probe:4101', began, began + 29 * 60)])
        self.assertEqual(self.causes(store), causes, 'the history does not grow with every look')

    def test_a_flickering_fault_is_not_forgotten_at_once(self) -> None:
        store = self.open()
        self.seen(store)
        self.clock.advance(60)
        with store.tx() as tx:
            self.assertEqual(tx.settle_faults(set()), [])
            self.assertEqual(len(tx.faults()), 1)
        self.clock.advance(FAULT_GAP_S)
        with store.tx() as tx:
            self.assertEqual(tx.settle_faults(set()), [])     # nobody was told, nobody is told
            self.assertEqual(tx.faults(), [])


class Samples(StoreCase):
    def test_only_changes_make_a_row_and_a_report_knows_how_it_began(self) -> None:
        store = self.open()
        for state in ('awake', 'awake', 'asleep', 'awake'):
            with store.tx() as tx:
                tx.sample(state, 'x')
            self.clock.advance(100)
        with store.read() as tx:
            self.assertEqual([(s.at - NOON, s.state) for s in tx.samples(0)],
                             [(0, 'awake'), (200, 'asleep'), (300, 'awake')])
            self.assertEqual([s.state for s in tx.samples(NOON + 250)], ['asleep', 'awake'])


class Runs(StoreCase):
    def test_runs_survive_a_restart_without_duplicates(self) -> None:
        """The table migrates from a file that has none; a stretch that a restart interrupts is
        neither lost nor doubled, and a silence longer than the gap begins a new one."""
        with mock.patch.object(store_module, 'MIGRATIONS', MIGRATIONS[:1]):
            old = self.open()
            with old.tx() as tx:
                tx.event('awake', 'something')
                tx.sample('asleep', 'x')
            old.close()
        store = self.open()
        with store.read() as tx:
            self.assertEqual((tx.runs(0), [one.state for one in tx.samples(0)]), ([], ['asleep']))
        with store.tx() as tx:
            tx.run()
        self.clock.advance(100)
        store.close()                          # the process dies in the middle of a stretch
        store = self.open()
        with store.tx() as tx:
            tx.run()                           # the stretch goes on after the restart
        self.clock.advance(MAX_GAP_S + 1)
        with store.tx() as tx:
            tx.run()                           # the silence was longer than the gap
        with store.read() as tx:
            self.assertEqual([(one.began - NOON, one.last - NOON) for one in tx.runs(0)],
                             [(0, 100), (MAX_GAP_S + 101, MAX_GAP_S + 101)])

    def test_a_run_is_written_once_a_minute_and_not_at_every_tick(self) -> None:
        store = self.open()
        for _ in range(4):                     # ticks at 0, 25, 50 and 75 seconds
            with store.tx() as tx:
                tx.run()
            self.clock.advance(25)
        with store.read() as tx:
            self.assertEqual([(one.began - NOON, one.last - NOON) for one in tx.runs(0)], [(0, 75)])
            written = tx.query('SELECT total_changes()')[0][0]
        with store.tx() as tx:
            tx.run()                           # 100 seconds: 25 after the last note
        with store.read() as tx:
            self.assertEqual(tx.query('SELECT total_changes()')[0][0], written)

    def test_a_run_in_the_future_does_not_stop_the_notes(self) -> None:
        """A clock that was a day ahead once leaves such a row. The ticks after it are noted in a
        row of their own, and not only when the clock has caught up."""
        store = self.open()
        with store.tx() as tx:
            tx.execute('INSERT INTO runs (began, last) VALUES (?, ?)', NOON + DAY_S, NOON + DAY_S)
            tx.run()
        self.clock.advance(90)
        with store.tx() as tx:
            tx.run()
        with store.read() as tx:
            self.assertEqual([(one.began - NOON, one.last - NOON) for one in tx.runs(0)],
                             [(0, 90), (DAY_S, DAY_S)])

    def test_runs_are_pruned_by_age_only(self) -> None:
        """A 90-day window keeps its runs, whatever their number; only their age lets them go."""
        store = self.open()
        for _ in range(100):                  # one stretch a day for a hundred days
            self.clock.advance(DAY_S)
            with store.tx() as tx:
                tx.run()
        for _ in range(600):                  # many more, all recent
            self.clock.advance(MAX_GAP_S + 1)
            with store.tx() as tx:
                tx.run()
        with store.tx() as tx:
            tx.prune()
        with store.read() as tx:
            kept = tx.runs(0)
            cutoff = tx.now - EVENT_KEEP_S
        self.assertGreaterEqual(len(kept), 600, 'recent runs stay, whatever their number')
        self.assertTrue(all(one.last >= cutoff for one in kept), 'nothing older than the window is kept')
        self.assertLess(len(kept), 700, 'the old ones went')


class Clocks(StoreCase):
    def test_deadlines_move_with_a_clock_that_is_set(self) -> None:
        for jump in (3600.0, -86_400.0, 5.5):
            with self.subTest(jump=jump):
                store = self.open()
                name = f'l{jump}'
                self.add_lease(store, 600, name)
                with store.tx() as tx:
                    tx.save_operation(Operation(phase=Phase.POWERING_OFF, started=tx.now,
                                                deadline=tx.now + 300, boot_time=tx.now - 50,
                                                intents={'power-off': tx.now}))
                self.clock.wall += jump
                self.assertAlmostEqual(self.lease_left(store, name), 600, places=3)
                with store.read() as tx:
                    operation = tx.operation()
                    self.assertAlmostEqual(operation.deadline or 0, tx.now + 300, places=3)
                    self.assertAlmostEqual(operation.boot_time or 0, tx.now - 50, places=3)
                    self.assertAlmostEqual(operation.intents['power-off'], tx.now, places=3)
                self.assertEqual(self.causes(store)[-1], 'clock-jump')

    def test_every_live_time_moves_and_finished_records_do_not(self) -> None:
        store = self.open()
        with store.tx() as tx:
            now = tx.now
            tx.fault_seen('f', 'broken')
            for name, state in (('w1', 'working'), ('w2', 'closed')):
                tx.execute("INSERT INTO windows VALUES (?, ?, 'd', ?, ?, ?, ?, '')",
                           name, name, now, now, now, state)
                tx.execute('INSERT INTO attempts (id, window_id, job, intent_at, ended_at) '
                           "VALUES (?, ?, 'j', ?, ?)", name, name, now, now if name == 'w2' else None)
                tx.execute('INSERT INTO claims (id, gpus, owner, reason, created, expires, ttl, state)'
                           " VALUES (?, '[]', 'a', 'r', ?, ?, 60, ?)", name, now, now,
                           'granted' if name == 'w1' else 'released')
        self.clock.wall += 1000
        with store.read() as tx:
            self.assertEqual(tx.faults()[0].first_seen, now + 1000)
            for sql in ('SELECT hard_stop FROM windows ORDER BY id',
                        'SELECT intent_at FROM attempts ORDER BY id',
                        'SELECT expires FROM claims ORDER BY id'):
                self.assertEqual([row[0] - now for row in tx.query(sql)], [1000, 0], sql)

    def test_every_kind_of_live_time_moves(self) -> None:
        store = self.open()
        with store.tx() as tx:
            now = tx.now
            tx.save_operation(Operation(phase=Phase.WAKING, started=now, sent={'power-on': now + 1}))
            tx.execute("INSERT INTO demands VALUES ('d', 'cli', 'r', ?, ?, 'waiting', '', 0, 1, ?, ?)",
                       now, now + 1, now + 2, now + 3)
            tx.execute("INSERT INTO leases VALUES ('l', 'a', 'r', ?, ?, 'lease')", now, now + 1)
            tx.execute('INSERT INTO claims (id, gpus, owner, reason, created, expires, ttl)'
                       " VALUES ('c', '[]', 'a', 'r', ?, ?, 60)", now, now + 1)
            tx.execute("INSERT INTO faults VALUES ('f', 'r', ?, ?, ?, '{}')", now, now + 1, now + 2)
            tx.execute("INSERT INTO windows VALUES ('w', 'w', 'd', ?, ?, ?, 'open', '')",
                       now, now + 1, now + 2)
            tx.execute('INSERT INTO attempts (id, window_id, job, intent_at, started_at, seen_at) '
                       "VALUES ('a', 'w', 'j', ?, ?, ?)", now, now + 1, now + 2)
        self.clock.wall += 1000
        with store.read() as tx:
            self.assertEqual((tx.operation().started, tx.operation().sent),
                             (now + 1000, {'power-on': now + 1001}))
            for table, columns in (('demands', 'created, expires, asked_at, failed_at'),
                                   ('leases', 'created, expires'), ('claims', 'created, expires'),
                                   ('faults', 'first_seen, last_seen, tolerated_at'),
                                   ('windows', 'opened, lease_until, hard_stop'),
                                   ('attempts', 'intent_at, started_at, seen_at')):
                times = list(tx.query(f'SELECT {columns} FROM {table}')[0])
                self.assertEqual(times, [now + 1000 + n for n in range(len(times))], table)

    def test_a_move_that_could_not_be_saved_is_made_later(self) -> None:
        store = self.open()
        self.add_lease(store, 600)
        self.clock.wall += 1000
        busy = sqlite3.OperationalError('database is locked')
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with mock.patch.object(store, '_commit', side_effect=busy), self.assertRaises(StoreBusy), \
                store.read():
            pass
        self.assertEqual(self.lease_left(store), 600)

    def test_slow_drift_moves_nothing(self) -> None:
        store = self.open()
        self.add_lease(store, 600)
        self.clock.wall += 4
        self.assertEqual(self.lease_left(store), 596)

    def test_a_jump_while_the_daemon_was_restarting_counts_too(self) -> None:
        store = self.open()
        self.add_lease(store, 600)
        store.close()
        self.clock.wall -= 7200
        self.assertAlmostEqual(self.lease_left(self.open()), 600, places=3)

    def test_after_a_reboot_with_an_early_clock_no_end_lies_too_far_away(self) -> None:
        store = self.open()
        self.add_lease(store, 3600)
        with store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.WAKING, started=tx.now, deadline=tx.now + 900))
        store.close()
        self.clock.reboot(wall=NOON - 30 * DAY_S)
        store = self.open()
        self.assertAlmostEqual(self.lease_left(store), 3600, places=3)
        with store.read() as tx:
            self.assertAlmostEqual((tx.operation().deadline or 0) - tx.now, 900, places=3)
        self.assertEqual(self.causes(store)[-1], 'record-corrected')

    def test_times_from_before_a_reboot_stay_right_when_the_clock_is_corrected(self) -> None:
        """Mains fail, the controller has no battery for its clock, and NTP corrects it later."""
        store = self.open()
        with store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.POWERING_OFF, started=NOON, boot_time=NOON - 5000,
                                        intents={'power-off': NOON}, sent={'power-off': NOON + 1}))
        store.close()
        self.clock.reboot(wall=NOON - 7 * DAY_S, synced=False)
        store = self.open()
        self.add_lease(store, 600, 'new')         # a wish from this boot, on the wrong clock
        self.clock.advance(60)
        store.close()
        store = self.open()                        # a restart of the daemon changes nothing
        self.clock.wall = NOON + 120               # now the time is right
        self.clock.synced = True
        self.assertAlmostEqual(self.lease_left(store, 'new'), 540, places=3)
        with store.read() as tx:
            self.assertEqual(tx.operation().boot_time, NOON - 5000)
            self.assertEqual(tx.operation().intents, {'power-off': NOON})
            self.assertEqual(tx.operation().sent, {'power-off': NOON + 1})
        self.clock.wall += 1000                    # from here on everything moves together
        with store.read() as tx:
            self.assertEqual(tx.operation().boot_time, NOON - 4000)

    def reboot_with_a_lease(self, ahead: float, *, claims: bool = False) -> Store:
        """A lease of two hours, half an hour old when hostnap last wrote something. Then the controller
        is off for five minutes and starts with a clock that nobody has checked, ``ahead`` of the truth."""
        store = self.open()
        self.add_lease(store, 7200)
        if claims:
            with store.tx() as tx:
                for name, state in (('granted', 'granted'), ('queued', 'queued')):
                    tx.execute('INSERT INTO claims (id, gpus, owner, reason, created, expires, ttl, state)'
                               " VALUES (?, 'card0', 'bob', 'render', ?, ?, 7200, ?)",
                               name, tx.now, tx.now + 7200, state)
        self.clock.advance(1800)
        with store.tx() as tx:
            tx.event('awake', 'something')
        store.close()
        self.clock.reboot(wall=self.clock.wall + 300 + ahead, synced=False)
        return self.open()

    def test_after_a_reboot_with_a_late_clock_a_lease_keeps_the_time_it_had_left(self) -> None:
        """A clock that runs ahead must not end what somebody asked for. Before the fix every lease, pause
        and claim ended in that moment, and the host went to sleep under them."""
        store = self.reboot_with_a_lease(14 * 3600)
        self.assertAlmostEqual(self.lease_left(store), 5400, places=3)
        self.assertEqual(self.causes(store)[-1], 'record-corrected')
        self.clock.advance(600)
        store.close()
        store = self.open()                        # a restart of the daemon changes nothing
        self.assertAlmostEqual(self.lease_left(store), 4800, places=3)
        self.clock.wall -= 14 * 3600               # now the time is right
        self.clock.synced = True
        self.assertAlmostEqual(self.lease_left(store), 7200 - 1800 - 300 - 600, places=3)
        self.assertEqual(self.causes(store)[-1], 'clock-jump')
        self.clock.advance(60)
        self.clock.wall += 1000                    # from here on it moves like everything else
        self.assertAlmostEqual(self.lease_left(store), 7200 - 1800 - 300 - 660, places=3)

    def test_a_lease_that_only_seemed_alive_ends_when_the_clock_is_checked(self) -> None:
        """The controller was off for three hours, its clock was right, and nobody had said so yet."""
        store = self.reboot_with_a_lease(3 * 3600 - 300)
        self.assertAlmostEqual(self.lease_left(store), 5400, places=3)
        self.clock.advance(20)
        self.clock.synced = True
        self.assertAlmostEqual(self.lease_left(store), 7200 - 1800 - 3 * 3600 - 20, places=3)

    def test_a_clock_that_is_never_checked_ends_a_lease_after_the_time_it_had_left(self) -> None:
        store = self.reboot_with_a_lease(14 * 3600)
        self.clock.advance(5400)
        self.assertAlmostEqual(self.lease_left(store), 0, places=3)

    def test_a_granted_card_is_kept_like_a_lease_and_a_claim_that_waits_is_not(self) -> None:
        """Whoever waits for a card asks again. Going on to prepare for him could shut a guest down."""
        store = self.reboot_with_a_lease(14 * 3600, claims=True)
        with store.read() as tx:
            left = {row['id']: row['expires'] - tx.now for row in tx.query('SELECT id, expires FROM claims')}
        self.assertAlmostEqual(left['granted'], 5400, places=3)
        self.assertLess(left['queued'], 0)

    def test_a_lease_that_was_renewed_meanwhile_keeps_its_new_end(self) -> None:
        store = self.reboot_with_a_lease(14 * 3600)
        with store.tx() as tx:
            tx.execute("UPDATE leases SET expires = ? WHERE id = 'l-1'", tx.now + 9000)
        self.clock.wall -= 14 * 3600
        self.clock.synced = True
        self.assertAlmostEqual(self.lease_left(store), 9000, places=3)

    def test_a_clock_that_was_checked_at_the_start_ends_what_has_ended(self) -> None:
        store = self.open()
        self.add_lease(store, 600)
        with store.tx() as tx:
            tx.event('awake', 'something')
        store.close()
        self.clock.reboot(wall=self.clock.wall + 3600)
        self.assertAlmostEqual(self.lease_left(self.open()), -3000, places=3)

    def test_after_a_reboot_with_a_right_clock_everything_moves_together(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.POWERING_OFF, started=NOON))
        store.close()
        self.clock.reboot(wall=NOON + 60)
        store = self.open()
        self.clock.wall += 1000
        with store.read() as tx:
            self.assertEqual(tx.operation().started, NOON + 1000)

    def test_a_clock_that_stays_wrong_does_not_stop_the_clock_of_a_fault(self) -> None:
        store = self.open()
        with store.tx() as tx:
            for key in ('still there', 'repaired', 'tolerated'):
                tx.fault_seen(key, 'broken')
            tx.fault_tolerated('tolerated')
        store.close()
        self.clock.reboot(wall=NOON - 7 * DAY_S, synced=False)
        store = self.open()
        for _ in range(12):
            with store.tx() as tx:
                fault = tx.fault_seen('still there', 'broken')
                tolerated = tx.fault_seen('tolerated', 'broken')
                tx.settle_faults({'still there', 'tolerated'})
            self.clock.advance(300)
        with store.read() as tx:
            self.assertEqual(tx.now - fault.first_seen, 3600)
            assert tolerated.tolerated_at is not None
            self.assertEqual(tx.now - tolerated.tolerated_at, 3600)
            self.assertEqual({fault.key for fault in tx.faults()}, {'still there', 'tolerated'})

    def test_the_age_of_an_earlier_time_grows_even_if_the_clock_stays_wrong(self) -> None:
        """Otherwise nobody could ever say "ten minutes later the same boot still runs"."""
        for early in (7 * DAY_S, 300.0):
            with self.subTest(early=early):
                store = self.open()
                asked = self.clock.now()
                with store.tx() as tx:
                    self.assertEqual(tx.age(asked - 5), 5)
                    tx.save_operation(Operation(phase=Phase.POWERING_OFF, boot_time=asked - 9000,
                                                intents={'power-off': asked}))
                store.close()
                self.clock.reboot(wall=asked - early, synced=False)
                store = self.open()
                for minutes in range(11):
                    with store.read() as tx:
                        self.assertEqual(tx.operation().intents, {'power-off': asked})
                        self.assertEqual(tx.age(asked), max(60 * minutes, 60 * minutes - early))
                        self.assertEqual(tx.age(tx.now - 5), 5)
                    self.clock.advance(60)
                    if minutes == 7:               # somebody sets the clock, still wrongly
                        self.clock.wall -= 100
                    if minutes == 5:               # a restart of the daemon does not begin anew
                        store.close()
                        store = self.open()
                with store.read() as tx:           # what was certain anyway stays certain
                    self.assertEqual(tx.age(asked - 9000), max(660, 660 - 100 - early + 9000))
                self.clock.wall = asked + 700      # now the time is right
                self.clock.synced = True
                with store.read() as tx:
                    self.assertAlmostEqual(tx.age(asked), 700)
                store.close()

    def test_no_end_is_further_away_than_its_longest_length(self) -> None:
        far = NOON + 300 * DAY_S
        store = self.open()
        with store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.WAKING, started=NOON, deadline=far))
            tx.execute("INSERT INTO demands (id, source, reason, created, expires) "
                       "VALUES ('d', 'cli', 'r', ?, ?)", NOON, far)
            tx.execute('INSERT INTO claims (id, gpus, owner, reason, created, expires, ttl)'
                       " VALUES ('c', '[]', 'a', 'r', ?, ?, 60)", NOON, far)
            tx.execute("INSERT INTO windows VALUES ('w', 'w', 'd', ?, ?, ?, 'open', '')", NOON, far, far)
        store.close()
        with self.open().read() as tx:
            self.assertEqual(tx.operation().deadline, NOON + DAY_S)
            for sql, days in (('SELECT expires FROM demands', 1), ('SELECT expires FROM claims', 1),
                              ('SELECT lease_until FROM windows', 7),
                              ('SELECT hard_stop FROM windows', 7)):
                self.assertEqual(tx.query(sql)[0][0], NOON + days * DAY_S, sql)

    def test_endless_and_far_ends_written_by_somebody_else_are_shortened(self) -> None:
        self.open().close()
        self.raw("INSERT INTO leases VALUES ('inf', 'a', 'r', ?, 9e999, 'lease')", NOON)
        self.raw("INSERT INTO leases VALUES ('far', 'a', 'r', ?, ?, 'lease')", NOON, NOON * 2)
        self.raw("INSERT INTO leases VALUES ('null', 'a', 'r', ?, NULL, 'pause')", NOON)
        store = self.open()
        self.assertEqual(self.lease_left(store, 'inf'), DAY_S)
        self.assertEqual(self.lease_left(store, 'far'), DAY_S)
        with store.read() as tx:
            records = tx.latest_events(1, 'record-corrected')[0].detail['records']
        self.assertEqual(records, ['leases'], 'and not whose: their ids entitle to release them')


class Damage(StoreCase):
    def assert_fresh_but_alerted(self, store: Store) -> None:
        with store.tx() as tx:
            self.assertEqual(tx.mode(), Mode.OBSERVE)
            self.assertEqual(tx.operation().phase, Phase.UNKNOWN)
            alerts = [e for e in tx.events_after(0) if e.severity is Severity.ALERT]
            self.assertEqual([e.cause for e in alerts], ['store-replaced'])
            tx.set_mode(Mode.ARMED)       # it can be used and written
        self.assertTrue(store.durable)

    def test_a_damaged_file_is_kept_and_replaced(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.set_mode(Mode.ARMED)
        store.close()
        for content in (b'not a database at all' * 100, None):
            with self.subTest(content=content and content[:10]):
                if content is None:
                    data = bytearray(self.path.read_bytes())
                    data[4096:12288] = b'\xff' * 8192
                    content = bytes(data)
                self.path.write_bytes(content)
                store = self.open()
                self.assert_fresh_but_alerted(store)
                store.close()
                kept = [p for p in self.folder.glob('*.damaged-*') if p.read_bytes() == content]
                self.assertEqual(len(kept), 1)

    def test_a_power_cut_right_after_setting_aside_still_alerts(self) -> None:
        (self.folder / 'hostnap.sqlite3.damaged-20270115T000000Z').write_bytes(b'garbage')
        self.assert_fresh_but_alerted(self.open())

    def test_setting_aside_takes_the_journal_along_and_never_overwrites(self) -> None:
        store = self.open()
        store.close()
        for number in range(2):
            self.path.write_bytes(b'%d' % number)
            Path(f'{self.path}-wal').write_bytes(b'journal %d' % number)
            store._set_aside()
        kept = {p.name.partition('.damaged-')[2]: p.read_bytes() for p in self.folder.iterdir()}
        self.assertEqual(kept, {'20270115T080000Z': b'0', '20270115T080000Z-wal': b'journal 0',
                                '20270115T080000Z-2': b'1', '20270115T080000Z-2-wal': b'journal 1'})

    def test_damage_found_while_running_replaces_the_file(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.set_mode(Mode.ARMED)
        damaged = sqlite3.DatabaseError('database disk image is malformed')
        damaged.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        with self.assertRaises(StoreError), store.tx():
            raise damaged
        self.assert_fresh_but_alerted(store)

    def test_a_newer_file_is_refused_and_left_alone(self) -> None:
        self.open().close()
        self.raw(f'PRAGMA user_version = {len(MIGRATIONS) + 1}')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(HostnapError, 'newer version'):
            Store(self.path, self.clock)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.folder.glob('*.damaged-*')), [])

    def test_a_migration_happens_completely_or_not_at_all(self) -> None:
        store = self.open()
        self.add_lease(store)
        store.close()
        good = (*MIGRATIONS, ('ALTER TABLE leases ADD COLUMN colour TEXT',))
        bad = (*MIGRATIONS, (*good[-1], 'CREATE TABLE leases (id TEXT)'))
        with mock.patch.object(store_module, 'MIGRATIONS', bad):
            db = store_module._open(str(self.path))
            with self.assertRaises(sqlite3.OperationalError):
                store._migrate(db)
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], len(MIGRATIONS))
            self.assertNotIn('colour', str(db.execute('SELECT sql FROM sqlite_master').fetchall()))
            db.close()
        with mock.patch.object(store_module, 'MIGRATIONS', good), self.open().read() as tx:
            self.assertIsNone(tx.query('SELECT colour FROM leases')[0]['colour'])


class UnwritableDisk(StoreCase):
    def fill_disk(self, store: Store) -> None:
        """From now on the file cannot grow, so SQLite reports a full disk."""
        store._db.execute('PRAGMA max_page_count = 1')

    def write_much(self, store: Store) -> None:
        with store.tx() as tx:
            tx.put('big', 'x' * 100_000)

    def degraded(self) -> Store:
        store = self.open()
        with store.tx() as tx:
            tx.set_mode(Mode.ARMED)
            tx.save_operation(Operation('op', Phase.ASLEEP))
        self.add_lease(store)
        self.fill_disk(store)
        with self.assertRaises(StoreError):
            self.write_much(store)
        return store

    def test_a_full_disk_leaves_waking_possible_and_sleeping_impossible(self) -> None:
        store = self.degraded()
        self.assertFalse(store.durable)
        self.write_much(store)                     # the next call works, in memory
        with store.tx() as tx:
            self.assertEqual(tx.mode(), Mode.OBSERVE)
            self.assertEqual(tx.operation().phase, Phase.ASLEEP)
            self.assertEqual(tx.latest_events(1)[0].cause, 'store-unwritable')
        self.assertEqual(self.lease_left(store), 3600)
        with self.assertRaises(Refused), store.tx() as tx:
            tx.set_mode(Mode.ARMED)

    def test_when_the_disk_is_back_nothing_is_lost_and_the_mode_returns(self) -> None:
        store = self.degraded()
        with store.tx() as tx:
            tx.save_operation(replace(tx.operation(), phase=Phase.WAKING))
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.operation().phase, Phase.WAKING)
        self.assertTrue(store.durable)
        store.close()
        store = self.open()
        with store.read() as tx:
            self.assertEqual(tx.mode(), Mode.ARMED)
            self.assertEqual(tx.operation().phase, Phase.WAKING)
        self.assertEqual(self.causes(store)[-2:], ['store-unwritable', 'store-recovered'])
        self.assertEqual(self.lease_left(store), 3600 - DISK_RETRY_S)

    def test_a_power_cut_on_the_way_back_to_the_disk_does_not_hide_its_end(self) -> None:
        class PowerCut(BaseException):
            pass

        for commits, changes_mode in ((0, False), (1, False), (1, True), (2, False), (3, False)):
            with self.subTest(commits=commits, changes_mode=changes_mode):
                self.path.unlink(missing_ok=True)
                store = self.degraded()
                if changes_mode:
                    with store.tx() as tx:
                        tx.set_mode(Mode.OBSERVE)
                self.clock.advance(DISK_RETRY_S)
                left, real = iter(range(commits)), Store._commit

                def commit(self: Store, db: sqlite3.Connection, left=left, real=real) -> None:  # type: ignore
                    if next(left, None) is None:
                        raise PowerCut
                    real(self, db)
                with mock.patch.object(Store, '_commit', commit), self.assertRaises(PowerCut), store.tx():
                    pass
                store.close()
                again = self.open()
                with again.tx():
                    pass
                self.assertEqual(self.causes(again)[-2:], ['store-unwritable', 'store-recovered'])
                with again.read() as tx:
                    self.assertEqual(tx.mode(), Mode.OBSERVE if changes_mode else Mode.ARMED)
                again.close()

    def test_a_disarm_meanwhile_is_kept(self) -> None:
        store = self.degraded()
        with store.tx() as tx:
            tx.set_mode(Mode.OBSERVE)
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.mode(), Mode.OBSERVE)
        self.assertTrue(store.durable)

    def test_while_the_disk_stays_broken_the_memory_carries_on(self) -> None:
        store = self.degraded()
        full = sqlite3.OperationalError('database or disk is full')
        for _ in range(3):
            self.clock.advance(DISK_RETRY_S)
            with mock.patch.object(store, '_open_disk', side_effect=full), store.tx() as tx:
                tx.put('x', 1)
            self.assertFalse(store.durable)
        self.assertEqual(self.causes(store).count('store-unwritable'), 1)

    def test_a_disk_that_fails_again_on_the_way_back_loses_nothing(self) -> None:
        store = self.degraded()
        self.clock.advance(DISK_RETRY_S)
        with mock.patch.object(store, '_take_over', side_effect=sqlite3.OperationalError('full')), \
                store.tx() as tx:
            tx.put('x', 1)
        self.assertFalse(store.durable)
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.get('x'), 1)
        self.assertTrue(store.durable)

    def test_a_folder_that_does_not_exist_yet(self) -> None:
        self.path = self.folder / 'later' / 'hostnap.sqlite3'
        store = self.open()
        self.assertIn('later', store.problem)
        self.add_lease(store)
        self.path.parent.mkdir()
        self.clock.advance(DISK_RETRY_S)
        self.assertEqual(self.lease_left(store), 3600 - DISK_RETRY_S)
        self.add_lease(store, name='l-2')
        self.assertTrue(store.durable)
        store.close()
        self.assertGreater(self.lease_left(self.open()), 0)

    def test_starting_on_a_disk_that_can_only_be_read_keeps_what_was_known(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.set_mode(Mode.ARMED)
        self.add_lease(store)
        store.close()
        with mock.patch.object(store_module.os, 'open', side_effect=OSError(30, 'Read-only')):
            store = self.open()
        self.assertFalse(store.durable)
        self.assertEqual(self.lease_left(store), 3600)
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.mode(), Mode.ARMED)
        self.assertTrue(store.durable)

    def blind(self) -> Store:
        """A store whose armed file exists but could not even be read at the start."""
        store = self.open()
        with store.tx() as tx:
            tx.set_mode(Mode.ARMED)
        self.add_lease(store, name='old')
        self.position_after(store, 50)
        store.close()
        self.clock.advance(1)
        broken = OSError(5, 'Input/output error')
        with mock.patch.object(store_module.os, 'open', side_effect=broken), \
                mock.patch.object(store_module.sqlite3, 'connect', side_effect=[
                    store_module._open(':memory:'), sqlite3.OperationalError('disk I/O error'),
                    store_module._open(':memory:')]):
            return self.open()

    def test_a_disarm_without_a_view_of_the_disk_is_kept(self) -> None:
        store = self.blind()
        with store.tx() as tx:
            tx.set_mode(Mode.OBSERVE)
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.mode(), Mode.OBSERVE)
        self.assertTrue(store.durable)

    def test_promises_made_without_a_view_of_the_disk_are_added_to_it(self) -> None:
        store = self.blind()
        self.add_lease(store, name='new')
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.mode(), Mode.ARMED)
        self.assertGreater(self.lease_left(store, 'old'), 0)
        self.assertGreater(self.lease_left(store, 'new'), 0)

    def test_demands_and_claims_made_without_a_view_of_the_disk_are_added_too(self) -> None:
        store = self.blind()
        with store.tx() as tx:
            tx.execute("INSERT INTO demands (id, source, reason, created, expires) "
                       "VALUES ('d', 'cli', 'r', ?, ?)", tx.now, tx.now + 3600)
            tx.execute('INSERT INTO claims (id, gpus, owner, reason, created, expires, ttl)'
                       " VALUES ('c', '[]', 'a', 'r', ?, ?, 60)", tx.now, tx.now + 3600)
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(len(tx.query('SELECT 1 FROM demands')), 1)
            self.assertEqual(len(tx.query('SELECT 1 FROM claims')), 1)
        self.assertTrue(store.durable)

    def test_a_reader_misses_nothing_on_the_way_to_the_memory_and_back(self) -> None:
        for start in (self.degraded, self.blind):
            with self.subTest(start=start.__name__):
                self.path = self.folder / f'{start.__name__}.sqlite3'
                store = start()
                with store.read() as tx:
                    unwritable = tx.latest_events(1)[0]
                self.assertEqual(unwritable.cause, 'store-unwritable')
                disk = sqlite3.connect(self.path)
                self.assertGreater(unwritable.seq, disk.execute('SELECT max(seq) FROM events').fetchone()[0])
                disk.close()
                self.clock.advance(DISK_RETRY_S)
                with store.tx():
                    pass
                with store.read() as tx:
                    self.assertEqual([event.cause for event in tx.events_after(unwritable.seq)],
                                     ['store-recovered'])
                    self.assertIn(unwritable, tx.events_after(0))

    def test_damage_found_on_the_way_back_to_the_disk_is_told(self) -> None:
        store = self.blind()
        self.path.write_bytes(b'not a database at all' * 100)
        self.clock.advance(DISK_RETRY_S)
        with store.tx():
            pass
        self.assertTrue(store.durable)
        self.assertEqual(self.causes(store), ['store-unwritable', 'store-replaced', 'store-recovered'])

    def test_a_second_attempt_to_return_to_a_new_file_loses_nothing(self) -> None:
        store = self.blind()
        self.path.write_bytes(b'not a database at all' * 100)
        self.clock.advance(DISK_RETRY_S)
        with mock.patch.object(store, '_take_over', side_effect=sqlite3.OperationalError('full')), \
                store.tx() as tx:
            tx.save_operation(Operation(phase=Phase.WAKING))
        self.assertFalse(store.durable)
        self.clock.advance(DISK_RETRY_S)
        with store.tx() as tx:
            self.assertEqual(tx.operation().phase, Phase.WAKING)
        self.assertTrue(store.durable)
        self.assertEqual(self.causes(store), ['store-unwritable', 'store-replaced', 'store-recovered'])

    def test_a_journal_on_a_disk_that_can_only_be_read_is_not_overlooked(self) -> None:
        store = self.open()
        self.add_lease(store)                      # so far only in the journal beside the file
        self.path = self.folder / 'copy.sqlite3'
        for suffix in ('', '-wal'):
            shutil.copy(f'{store._path}{suffix}', f'{self.path}{suffix}')
        with mock.patch.object(store_module.os, 'open', side_effect=OSError(30, 'Read-only')):
            store = self.open()
        self.assertFalse(store.durable)
        self.assertEqual(self.lease_left(store), 3600)

    def test_a_disk_that_fails_only_at_the_first_write_after_the_start(self) -> None:
        store = self.open()
        with store.tx() as tx:
            tx.set_mode(Mode.ARMED)
        store.close()
        full = sqlite3.OperationalError('database or disk is full')
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        real, calls = Store._commit, []

        def commit(self: Store, db: sqlite3.Connection) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise full
            real(self, db)

        with mock.patch.object(Store, '_commit', commit):
            store = self.open()
        self.assertFalse(store.durable)
        with store.read() as tx:
            self.assertEqual(tx.mode(), Mode.OBSERVE)


class HistoryBytes(StoreCase):
    def test_missing_pragma_row_returns_zero_history_bytes(self) -> None:
        store = self.open()
        with store.read() as tx:
            self.assertGreater(tx.history_bytes(), 0)
            real = tx.query_one
            for missing in ('PRAGMA page_count', 'PRAGMA freelist_count', 'PRAGMA page_size'):
                def fake(sql: str, *params: object, skip: str = missing) -> sqlite3.Row | None:
                    return None if sql == skip else real(sql, *params)

                with self.subTest(missing=missing), mock.patch.object(tx, 'query_one', side_effect=fake):
                    self.assertEqual(tx.history_bytes(), 0)


class Proofs(StoreCase):
    def test_what_a_drill_proved_survives_a_restart(self) -> None:
        store = self.open()
        self.assertEqual(store.load_proofs(), {})
        store.save_proofs({'ipmi': {'on': NOON, 'off': NOON + 1}})
        self.assertEqual(self.open().load_proofs(), {'ipmi': {'on': NOON, 'off': NOON + 1}})


class Severities(unittest.TestCase):
    def test_what_needs_a_person_is_an_alert(self) -> None:
        for cause in ('store-replaced', 'store-unwritable', 'drain-failed', 'wake-failed',
                      'fault-tolerated', 'sleep-limit', 'not-joined', 'awake-long', 'job-lost'):
            self.assertIs(severity(cause), Severity.ALERT, cause)


if __name__ == '__main__':
    unittest.main()
