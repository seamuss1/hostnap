"""Power cuts at every side effect of a backup night, and random nights with random trouble.

The simulator says after every tick whether a run was started twice, cut off, or recorded as good
without being so. What is added here: every night comes to an end by itself and inside a bound,
its results are among those that such a cut can explain, and the next night is ordinary.

By default every side effect is cut once, before, in the middle of or after it and with the kinds of
outage in turn. HOSTNAP_ALL_CUTS=1 makes every cut with every kind of outage, lets the next night
follow each of them, and tries more random nights; that takes some minutes.
"""
import os
import random
import re
import unittest
from pathlib import Path
from typing import ClassVar

from hostnap import backup
from hostnap.backup import State
from hostnap.sim.crash import Cut, Outage, When, every_cut
from hostnap.sim.systemd import Program
from hostnap.sim.world import HostState
from tests.test_backup import (
    DATABASE,
    DAY,
    GUEST,
    HOUR,
    MINUTE,
    NAS,
    ONE,
    OPENS,
    PHOTOS,
    SAVE_PHOTOS,
    VAULT,
    VERIFY,
    WINDOW,
    Night,
    photos,
    stops_asked,
)

ALL_CUTS = bool(os.environ.get('HOSTNAP_ALL_CUTS'))
# A cut between saving the intent and the start costs the job for that day, and it is reported.
OF_THE_CONTROLLER = {('ok', 'ok'), ('failed', 'never_started')}
OF_THE_HOST_TOO = OF_THE_CONTROLLER | {('failed', 'target_rebooted'), ('failed', 'cut_off'),
                                       ('failed', 'not_verified')}
OUTAGES = (
    # Shorter than a request is on its way, so the new process meets it.
    ({'down_s': 1.0, 'reboots': False}, 'last', OF_THE_CONTROLLER),
    ({'down_s': 30.0}, 'last', OF_THE_CONTROLLER),
    ({'down_s': 90 * MINUTE}, 'last', OF_THE_CONTROLLER),
    ({'host_too': True}, 'last', OF_THE_HOST_TOO),
    ({'host_too': True}, 'off', OF_THE_HOST_TOO),
)
WINDOWS = {**ONE, 'verified': ONE['photos'] + VERIFY}
# however the night was cut, the host is back off and nothing is watched within this long of it
SLEPT_WITHIN = 5 * HOUR


def quick(world):
    """Short jobs, so that a night has few ticks between its side effects."""
    world.guests[4001].backup_s = 40.0
    nas = world.machines[NAS]
    nas.programs[SAVE_PHOTOS] = Program(duration_s=40.0)
    nas.programs['/usr/local/bin/verify-photos'] = Program(duration_s=15.0)
    nas.services['save-database.service'].program = Program(duration_s=40.0)


class EveryCut(unittest.TestCase):
    def night(self, window, after_mains='last', outages=()):
        def prepare(world):
            quick(world)
            world.host.after_mains = after_mains
        return Night(self, window, idle_s=MINUTE, prepare=prepare, outages=outages)

    def effects_until_the_window_closes(self, window):
        night = self.night(window)
        night.run_until(lambda: night.process.part.history() and night.window().result == 'ok'
                        and all(one.seen == 'tidied' for one in night.window().attempts))
        night.close()
        return night.controller.life.effects

    def sweep(self, job):
        effects = self.effects_until_the_window_closes(WINDOWS[job])
        self.assertGreater(len(effects), 10)
        # Up to the first look at the target all nights are the same; one of them is enough.
        same = 0 if ALL_CUTS or job == 'guests' else effects.index('run ssh')
        cuts = [cut for cut in every_cut(len(effects)) if cut.effect > same]
        if not ALL_CUTS:
            cuts = [cut for index, cut in enumerate(cuts) if index % 3 == index // 3 % 3]
        for number, cut in enumerate(cuts):
            for outage, after_mains, allowed in (OUTAGES if ALL_CUTS else [OUTAGES[number % len(OUTAGES)]]):
                with self.subTest(cut=cut, effect=effects[cut.effect - 1], after_mains=after_mains, **outage):
                    night = self.night(WINDOWS[job], after_mains, [Outage(cut, **outage)])
                    window = night.finish(within=SLEPT_WITHIN)
                    # the cut ends the night: the host goes to sleep again within the bound above
                    self.assertIs(night.world.host.state, HostState.OFF, night.describe())
                    self.assertEqual(night.controller.deaths, 1)
                    if window is None:
                        # Cut before hostnap had saved that it knows the window. That is its second save;
                        # with the first one the stand-in for the engine records the phase of the host.
                        self.assertTrue(cut.effect == 1 or (cut.effect == 2 and cut.when is not When.AFTER))
                        self.assertEqual(len(night.events('window-missed')), 1)
                    else:
                        self.assertLessEqual(set(night.outcomes().values()), allowed, night.describe())
                    if ALL_CUTS:
                        self.next_night_is_ordinary(night)
                    night.close()

    def next_night_is_ordinary(self, night):
        night.run_to(OPENS + DAY + MINUTE)
        self.assertEqual(night.finish(2 * HOUR).result, 'ok', night.describe())

    def test_the_backup_of_a_guest(self):
        self.sweep('guests')

    @unittest.skipUnless(ALL_CUTS, 'a command that is verified as well has all these moments, too')
    def test_a_command(self):
        self.sweep('photos')

    def test_a_service(self):
        self.sweep('database')

    def test_a_command_that_is_verified(self):
        self.sweep('verified')

    def test_a_second_cut_while_the_first_is_being_settled(self):
        for job, window in ONE.items():
            effects = self.effects_until_the_window_closes(window)
            start = max(index for index, name in enumerate(effects, 1) if 'vzdump' in name or 'ssh' in name) \
                if job == 'guests' else [index for index, name in enumerate(effects, 1) if 'ssh' in name][1]
            for second in (1, 2, 3):
                with self.subTest(job, second=second):
                    night = self.night(window, outages=[Outage(Cut(start, When.AFTER)),
                                                        Outage(Cut(second, When.MIDDLE))])
                    night.finish()
                    self.assertEqual(night.controller.deaths, 2)
                    self.assertLessEqual(set(night.outcomes().values()), OF_THE_CONTROLLER)
                    night.close()


class FaultNights(unittest.TestCase):
    """One named trouble, replayed at the moment it matters in a backup night. The simulator already
    watches after every tick that nothing ran twice and that nothing was recorded as good without
    being so; what is checked here is the reason the trouble leaves behind, that the night still
    comes to an end on its own, and that the next night is ordinary."""

    def next_night_is_ordinary(self, night):
        night.world.faults.clear()
        for machine in night.world.machines.values():
            machine.reachable = True
            machine.refuses_login = False
        quick(night.world)
        night.run_to(OPENS + DAY + MINUTE)
        self.assertEqual(night.finish(2 * HOUR).result, 'ok', night.describe())

    def test_the_target_rebooted_while_a_job_was_running(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=40 * MINUTE))
        night.run_until_is('photos', State.RUNNING)
        night.world.machines[NAS].reboot()
        window = night.finish(within=SLEPT_WITHIN)
        self.assertEqual(night.outcomes()['photos'], ('failed', 'target_rebooted'), night.describe())
        self.assertEqual(window.result, 'failed')
        self.next_night_is_ordinary(night)
        night.close()

    def test_the_target_went_silent_and_the_job_that_never_started_was_released(self):
        # the vault is a target of its own, not a guest of the host, so a silent one does not go down
        # with the host and the next night can still reach it
        night = Night(self, WINDOW + VAULT,
                      prepare=lambda world: setattr(world.machines['vault'], 'reachable', False))
        window = night.finish(within=SLEPT_WITHIN)
        self.assertEqual(night.outcomes()['vault'], ('failed', 'not_started'), night.describe())
        self.assertEqual(window.result, 'failed')
        self.next_night_is_ordinary(night)
        night.close()

    def test_the_target_ignored_the_request_to_stop(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.LOST)
        unit = f'hostnap-{night.attempt("photos").id}.service'
        before = stops_asked(night, unit)
        night.run(5 * MINUTE)
        self.assertGreaterEqual(stops_asked(night, unit) - before, 4)   # asked again while it runs on
        night.finish(within=SLEPT_WITHIN)
        self.next_night_is_ordinary(night)
        night.close()

    def test_the_controller_died_in_the_middle_of_the_window(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=20 * MINUTE))
        night.run_until_is('photos', State.RUNNING)
        night.down(30 * MINUTE)                     # the controller is gone for half an hour
        window = night.finish(within=SLEPT_WITHIN)
        self.assertEqual(night.outcomes()['photos'], ('ok', 'ok'), night.describe())
        self.assertEqual(window.result, 'ok')
        self.next_night_is_ordinary(night)
        night.close()

    def test_the_request_to_stop_a_run_was_lost(self):
        night = Night(self, ONE['photos'], prepare=photos(duration_s=3 * HOUR, ignores_term=True))
        night.run_until_is('photos', State.LOST)
        # every ask to stop is lost on its way; hostnap asks again rather than take silence for an end
        night.world.faults.add('ssh nas *systemctl stop*', 'drop', times=None)
        unit = f'hostnap-{night.attempt("photos").id}.service'
        before = stops_asked(night, unit)
        night.run(6 * MINUTE)
        self.assertGreaterEqual(stops_asked(night, unit) - before, 3)
        self.assertIs(night.attempt('photos').state, State.LOST)
        night.finish(within=SLEPT_WITHIN)
        self.next_night_is_ordinary(night)
        night.close()


class OutcomeCoverage(unittest.TestCase):
    """Every outcome a backup run can end with is produced by some test in the suite. The words are
    the ones ``backup`` can record, read from its source; a new one fails this test until a test
    produces it, or it is explained in ``NOT_REPLAYED``."""

    # Outcomes no test produces, and the reason. Empty: every outcome is replayed somewhere.
    NOT_REPLAYED: ClassVar[dict[str, str]] = {}

    def test_every_outcome_is_replayed_or_explained(self):
        here = Path(__file__).parent
        sources = '\n'.join((here / name).read_text() for name in ('test_backup.py', 'test_backup_crash.py'))
        for word in _outcome_words():
            if word in self.NOT_REPLAYED:
                continue
            self.assertIn(f"'{word}'", sources,
                          f'the outcome {word!r} is never replayed; produce it, or explain it above')


def _outcome_words():
    """The outcome words ``backup`` can record, read from its source: the ones it refuses an attempt
    with, the ones a finished run is judged by, and the ones a look reports."""
    source = Path(backup.__file__).read_text()
    found = set(re.findall(r"Sight\(Seen\.\w+, [^,]+, '([a-z_]+)'", source))
    found.update(re.findall(r"_refuse\(tx, one, State\.\w+, '([a-z_]+)'", source))
    found.update(re.findall(r"return '([a-z_]+)',", source))
    found.add(backup.OK)
    return found


class RandomNights(unittest.TestCase):
    """One to three things go wrong at random moments. The seed is in the name of the subtest."""

    FAULTS = ('pve *', 'pve GET */tasks*', 'pve POST */vzdump', 'pve GET */storage/*', 'ssh nas *',
              'ssh nas *systemd-run*', 'ssh nas *show*')

    def trouble(self, night, dice):
        """Returns what happens and what makes it good again."""
        world, nas = night.world, night.world.machines[NAS]
        kind = dice.choice(('fault', 'fault', 'silent', 'reboot', 'mains', 'clock', 'down'))
        if kind == 'fault':
            fault = (dice.choice(self.FAULTS), dice.choice(('lose_reply', 'drop', 'refuse', 'garbage')))
            times = dice.choice((1, 2, 5, None))
            return f'{fault} {times}', lambda: world.faults.add(*fault, times=times)
        if kind == 'silent':
            return kind, lambda: setattr(nas, 'reachable', False)
        if kind == 'reboot':
            return kind, nas.reboot
        if kind == 'mains':
            def cut():
                world.host.after_mains = dice.choice(('last', 'off'))
                world.cut_mains()
                world.restore_mains()
            return kind, cut
        seconds = dice.uniform(1, 3 * HOUR)
        if kind == 'clock':
            return f'{kind} {seconds:.0f}', lambda: night.simulation.clock.jump(seconds)
        return f'{kind} {seconds:.0f}', lambda: night.down(seconds, reboots=dice.random() < 0.5)

    def test_every_night_ends_and_the_next_one_is_ordinary(self):
        for seed in range(300 if ALL_CUTS else 5):
            dice = random.Random(seed)

            def prepare(world, dice=dice):
                quick(world)
                world.guests[4001].backup_s = dice.uniform(20, 1500)
                nas = world.machines[NAS]
                nas.programs[SAVE_PHOTOS] = Program(
                    dice.uniform(1, 2400), exit_code=dice.choice((0, 0, 0, 1)),
                    child_s=dice.choice((0, 0, 300)), ignores_term=dice.random() < 0.2)
                nas.services['save-database.service'].program = Program(
                    dice.uniform(1, 1500), exit_code=dice.choice((0, 0, 0, 1)))
            jobs = [GUEST, PHOTOS, DATABASE]
            dice.shuffle(jobs)
            night = Night(self, WINDOW + ''.join(jobs), idle_s=5 * MINUTE, prepare=prepare)
            night.run_to(OPENS)
            planned = []
            for at in sorted(dice.uniform(0, HOUR) for _ in range(dice.randint(1, 3))):
                text, happen = self.trouble(night, dice)
                planned.append(f'{at:.0f} {text}')
                with self.subTest(seed=seed, trouble=planned):
                    night.run_to(OPENS + at)
                    happen()
            with self.subTest(seed=seed, trouble=planned):
                night.run(2 * HOUR)
                night.world.faults.clear()
                night.world.machines[NAS].reachable = True
                quick(night.world)
                night.finish()
                clock_error = night.world.clock_error
                night.run_to(OPENS + DAY - clock_error + MINUTE)
                self.assertEqual(night.finish().result, 'ok', night.describe())
                night.close()


if __name__ == '__main__':
    unittest.main()
