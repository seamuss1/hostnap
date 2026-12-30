"""hostnap is cut off before, in the middle of and after every side effect of a backup window with all
kinds of jobs. The kinds of outage, what must be true afterwards and how to run all of it are described in
test_crashes_support.py."""
from __future__ import annotations

import unittest
from typing import ClassVar

from hostnap.backup import WindowState
from hostnap.model import Phase
from hostnap.sim.world import START
from tests.test_crashes_support import ALL, ORDINARY_S, Scenario, Sweep
from tests.test_days import DAY, HOUR, MINUTE

FIRST = START + HOUR


class Backups(Scenario):
    """A dump by Proxmox, a command with a check of its result, and a service."""
    name = 'backups'
    may_be_told: ClassVar[list[str]] = ['window-partial', 'window-failed']
    evening = 10.5
    more = """
[[backup.window]]
name = "first"
at = "08:00"
[[backup.window.job]]
name = "media"
kind = "vzdump"
guests = [4001]
storage = "backup1"
max_runtime = "20m"
[[backup.window.job]]
name = "photos"
kind = "command"
target = "nas"
command = ["/usr/local/bin/save-photos"]
verify = ["/usr/local/bin/verify-photos"]
max_runtime = "20m"
[[backup.window.job]]
name = "database"
kind = "unit"
target = "nas"
unit = "save-database.service"
max_runtime = "20m"
"""
    # A cut between saving the intent and the start costs a job its night, and the owner is told.
    of_the_controller = frozenset({'ok', 'never_started'})
    of_the_host = of_the_controller | {'cut_off', 'target_rebooted', 'target_stopped', 'not_verified'}

    def before(self) -> None:
        self.lab.arm()
        self.lab.run_to(FIRST - MINUTE)
        self.expect_asleep('before the window')

    def act(self) -> None:
        lab = self.lab

        def is_over() -> bool:
            found = lab.app.backup.history(1)
            return bool(found) and found[0].state is WindowState.CLOSED \
                and all(one.ended_at is not None and one.seen == 'tidied' for one in found[0].attempts)
        # Where hostnap cannot know whether the host is on, a run may stay open until the host is back.
        lab.run(2 * HOUR, is_over)

    def check(self) -> None:
        lab = self.lab
        window = lab.app.backup.history(1)[0]
        assert (window.name, window.state) == ('first', WindowState.CLOSED), lab.describe()
        assert len(window.attempts) == 3
        outcomes = {one.outcome for one in window.attempts}
        assert (window.result == 'ok') == (outcomes == {'ok'})
        if lab.phase is Phase.UNKNOWN:
            outcomes.discard('')        # what it was, only the host can tell when it is back
        assert outcomes <= (self.of_the_host if self.host_was_hit else self.of_the_controller), \
            f'{outcomes}\n{lab.describe()}'
        assert window.result == 'ok' or f'window-{window.result}' in lab.alerts(), lab.describe()

    def ordinary_evening(self) -> None:
        super().ordinary_evening()
        if ALL:                         # and the same jobs in the next night
            lab = self.lab
            lab.run_to(FIRST + DAY + ORDINARY_S)
            window = lab.app.backup.history(1)[0]
            assert (window.name, window.result) == ('first', 'ok'), lab.describe()
            self.expect_asleep('after the next night')


class EveryCut(Sweep):
    def test_a_backup_window(self) -> None:
        self.sweep(Backups)


if __name__ == '__main__':
    unittest.main()
