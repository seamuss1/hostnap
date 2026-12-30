"""The user's own commands, for hardware hostnap does not know.

The command that reads prints one word, ``on`` or ``off``, and exits with 0. The command that
switches on exits with 0 when the device accepted it. There is no command for switching off:
hostnap could not know whether it is a gentle one.
"""
from __future__ import annotations

from collections.abc import Sequence

from ..model import BadConfig, Power, Unavailable
from ..ports import Clock, Finished, Reading, Runner
from .common import Driver, DriverError, fingerprint, tool_error

WORDS = {'on': Power.ON, 'off': Power.OFF}


class CommandDriver(Driver):
    name = 'command'
    label = 'your power command'

    def __init__(self, *, runner: Runner, clock: Clock, turn_on: Sequence[str], read: Sequence[str] = (),
                 timeout_s: float = 20.0) -> None:
        super().__init__(clock, fingerprint('command', *read, '\n', *turn_on))
        if not turn_on:
            raise BadConfig('The command driver needs a command that switches the host on.')
        self._runner = runner
        self._on = tuple(turn_on)
        self._timeout_s = timeout_s
        self._read = tuple(read)
        self.can_turn_on = True
        self.can_read = bool(read)

    def read(self) -> Reading:
        if not self._read:
            return super().read()
        try:
            state = WORDS.get(self._run(self._read, acts=False).out.strip().lower())
        except DriverError as error:
            return self.reading(Power.UNKNOWN, error.code)
        if state is None:
            return self.reading(Power.UNKNOWN, 'unexpected_answer')
        return self.reading(state)

    def turn_on(self) -> None:
        try:
            self._run(self._on, acts=True)
        except DriverError as error:
            raise self.unavailable('switch the host on', error) from None

    def _run(self, argv: tuple[str, ...], *, acts: bool) -> Finished:
        try:
            finished = self._runner.run(argv, timeout_s=self._timeout_s)
        except Unavailable as error:
            raise tool_error(error, acts=acts) from None
        if finished.code is None:
            raise DriverError('timeout', sent=acts)
        if finished.code != 0:
            raise DriverError('tool_failed', sent=acts)
        return finished
