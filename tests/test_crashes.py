"""hostnap is cut off before, in the middle of and after every side effect of a sleep, and of one that fails.
The kinds of outage, what must be true afterwards and how to run all of it are described in
test_crashes_support.py. The rest is in files of its own, so that they can run side by side: a sleep that
somebody cancels, a wake and the drill, a backup window, and a claim. That no side effect is missed is shown
in test_crashes_counting.py."""
from __future__ import annotations

import unittest
from typing import ClassVar

from hostnap.model import Phase
from tests.test_crashes_support import Scenario, Sweep
from tests.test_days import HOUR, MEDIA, MINUTE


class Sleep(Scenario):
    name = 'sleep'

    def act(self) -> None:
        self.boots = self.world.host.boots
        self.lab.until(lambda: self.lab.phase in (Phase.ASLEEP, Phase.UNKNOWN), HOUR + self.lost_s)
        self.lab.run(2 * MINUTE)

    def check(self) -> None:
        """However late hostnap finds it off, that is a sleep which has come to its end."""
        assert self.host_was_hit or self.world.host.boots == self.boots, self.lab.describe()


class SleepThatFails(Scenario):
    """A guest ignores its shutdown. The owner is told and repairs it, and nobody has to tell hostnap."""
    name = 'failed-sleep'
    evening = 10.5
    alerts: ClassVar[list[str]] = ['drain-failed']

    def before(self) -> None:
        super().before()
        self.world.guests[MEDIA].ignores_shutdown = True

    def act(self) -> None:
        lab = self.lab

        def is_over() -> bool:
            return lab.phase in (Phase.ASLEEP, Phase.UNKNOWN)
        lab.until(lambda: 'drain-failed' in lab.alerts() or is_over(), HOUR + self.lost_s)
        self.world.guests[MEDIA].ignores_shutdown = False
        lab.until(is_over, 1.5 * HOUR + self.lost_s)    # it waits an hour if this was the third in a row


class EveryCut(Sweep):
    def test_a_sleep(self) -> None:
        self.sweep(Sleep)

    def test_a_sleep_that_fails(self) -> None:
        self.sweep(SleepThatFails)


if __name__ == '__main__':
    unittest.main()
