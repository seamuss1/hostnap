"""The owner's own programs at four fixed moments: before a drain begins, before a guest is asked to
stop, before a guest is started, and after the host is awake again.

One hook runs in one tick, so a slow hook delays the next tick and no more. The verdict of a hook is
its exit status only: 0 is "done", and any other exit, a timeout or a start failure is the failure of
the moment. What the program printed is never recorded or repeated: nobody knows what is in it. A
verdict stands for one attempt only, and the engine names the attempt: a record of another attempt
is no verdict, and the hook runs again.

The records live in the ``meta`` table, keyed ``hook:<op>:<moment>:<guest>:<name>``. They are deleted
when the operation is over, so the table does not grow: the records of an operation when its guests
are back and its after-wake hooks are done, or when a new drain makes them of no use any more. A
before-drain record stays until its hook passes in a later attempt, so that a failure that was
tolerated stays on the fault ledger and does not keep the host awake a second time.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any

from .config import HookConfig, HostConfig, format_duration
from .model import HookMoment, HostnapError
from .ports import Runner
from .store import Store, Tx

STATES = ('running', 'done', 'failed', 'lost')
FAILED = 'hook-failed'


@dataclass(frozen=True)
class HookRun:
    """One hook's record for one attempt of its moment. ``detail`` is a short reason when it failed,
    never what the program printed. ``lost`` counts how often a crash lost its result. ``attempt``
    tells for which attempt the verdict was given: a verdict of another attempt is of no use."""
    moment: str
    guest: int | None
    name: str
    op: str
    state: str
    at: float
    detail: str = ''
    lost: int = 0
    attempt: int = 0

    @staticmethod
    def parse(saved: Any) -> HookRun | None:
        """None for anything this version cannot read: such a record is no verdict."""
        if not isinstance(saved, dict):
            return None
        known = {name: saved[name] for name in HookRun.__dataclass_fields__ if name in saved}
        try:
            found = HookRun(**known)
        except (TypeError, ValueError):
            return None
        return found if found.state in STATES else None


@dataclass(frozen=True)
class HookPassed:
    """Every hook of the moment is done, or none is configured. ``ran`` tells whether a program ran
    in this call; then the moment is not acted on until the next tick has looked again."""
    ran: bool = False


@dataclass(frozen=True)
class HookAgain:
    """One hook ran now and passed, but not all are done. Call again in the next tick."""


@dataclass(frozen=True)
class HookFailed:
    """A hook failed. ``hook`` names it, ``reason`` is one short sentence for a person. ``ran`` tells
    whether the program ran in this call, or the failure stands from an earlier one."""
    hook: HookConfig
    reason: str
    ran: bool = False


def key(moment: str, guest: int | None, op: str, name: str) -> str:
    """The row of one hook in the ``meta`` table. ``op`` is '' for ``before-drain``."""
    return f'hook:{op}:{moment}:{guest if guest is not None else ""}:{name}'


def event_key(name: str, guest: int | None = None) -> str:
    """The key a hook failure is told under, and its end with. It does not depend on the operation,
    so the end is found after the records of the operation were deleted. A hook of one guest has its
    own key: the failure of one guest does not end the telling of another."""
    return f'{FAILED}:{name}' + (f':{guest}' if guest is not None else '')


def _sentence(hook: HookConfig, detail: str) -> str:
    """One short sentence for a person, naming the hook."""
    return f'Your hook "{hook.name}" {detail}'


class HookRunner:
    """Runs the hook programs of one host, one in a tick, and keeps their records.

    The engine calls ``begin_tick`` at the start of every tick, and the parts that start or stop
    guests ask the same runner. One program runs in one tick, whoever asks.

    ``step`` is the one question the engine asks; it answers with one of ``HookPassed``,
    ``HookAgain`` and ``HookFailed``. A hook whose record says ``done`` or ``failed`` is not run
    again for the same attempt: a verdict stands until the attempt is over. A record of another
    attempt is of no use: the hook runs again and its record is replaced. A ``running`` record
    without a result is a crash that lost it: it is marked ``lost`` and run again, twice at most,
    whatever the attempt, and then counts as failed.

    A failure is told once, as a ``hook-failed`` event under the key of the hook and its guest, and
    its end as a ``fault-cleared`` of the same key when a run with that key passes. A before-drain
    failure is told of by the engine's ledger instead, when the fault goes. A passing hook is told
    of nothing.
    """

    def __init__(self, host: HostConfig, runner: Runner, store: Store) -> None:
        self._host = host
        self._runner = runner
        self._store = store
        self._spent = False        # a program ran in this tick already

    def begin_tick(self) -> None:
        """One hook program runs in one tick, in the whole of hostnap. The engine calls this at the
        start of a tick. After a program has run in this tick, ``step`` runs no other program: it
        answers ``HookAgain``, and the caller comes again in the next tick."""
        self._spent = False

    def hooks_of(self, moment: HookMoment, guest: int | None) -> tuple[HookConfig, ...]:
        """The hooks of one moment, in configuration order. A hook without ``guest`` runs for every
        guest that is stopped or started; one with it, only for that guest."""
        return tuple(one for one in self._host.hooks
                     if one.moment is moment and (guest is None or one.guest is None or one.guest == guest))

    def begun(self, moment: HookMoment, op: str) -> bool:
        """Whether the sequence of this moment was begun for this operation: one of its host-wide
        hooks has a record. The after-wake moment is begun by the wake that ends it; the ticks that
        follow run the next hook. A host that is merely awake, and did not just wake, has no record
        and runs none."""
        for hook in self.hooks_of(moment, None):
            with self._store.read() as tx:
                if tx.get(key(str(moment), None, op, hook.name)) is not None:
                    return True
        return False

    def step(self, moment: HookMoment, guest: int | None, op: str,
             attempt: int = 0) -> HookPassed | HookAgain | HookFailed:
        """One hook of the moment, or the verdict that stands. Runs at most one program. A verdict
        of another attempt is of no use: the hook runs again for this one."""
        hooks = self.hooks_of(moment, guest)
        for number, hook in enumerate(hooks):
            with self._store.read() as tx:
                saved = HookRun.parse(tx.get(key(str(moment), guest, op, hook.name)))
            if saved is not None and saved.state in ('done', 'failed'):
                if saved.attempt != attempt:
                    saved = None    # it ended in another attempt: it begins anew, and nothing was lost
                elif saved.state == 'failed':
                    return HookFailed(hook, _sentence(hook, saved.detail))
                else:
                    continue
            if self._spent:
                return HookAgain()    # one program ran in this tick: come again in the next one
            ran = self._run(moment, guest, op, hook, saved, attempt)
            if saved is None or saved.lost < 2:
                self._spent = True    # a program ran; nothing else runs in this tick
            if ran.state == 'failed':
                return HookFailed(hook, _sentence(hook, ran.detail), ran=True)
            return HookAgain() if number + 1 < len(hooks) else HookPassed(ran=True)
        return HookPassed()

    def failures(self, tx: Tx, moment: HookMoment, guest: int | None, op: str) -> tuple[HookRun, ...]:
        """The hooks of the moment whose last verdict is a failure, for the fault blockers. Reads
        only, and runs nothing. The attempt does not matter here: a hook that failed is at fault
        until it passes, also while a new attempt has not reached it yet."""
        found = (HookRun.parse(tx.get(key(str(moment), guest, op, hook.name)))
                 for hook in self.hooks_of(moment, guest))
        return tuple(one for one in found if one is not None and one.state == 'failed')

    def forget(self, tx: Tx, moment: HookMoment | None, op: str) -> None:
        """Delete the records of one operation, of one moment if given. Without this the ``meta``
        table would grow with every sleep."""
        prefix = f'hook:{op}:' + (f'{moment}:' if moment is not None else '')
        for row in tx.query("SELECT key FROM meta WHERE key LIKE 'hook:%'"):
            if row['key'].startswith(prefix):
                tx.delete(row['key'])

    # --- one program -------------------------------------------------------------------------

    def _run(self, moment: HookMoment, guest: int | None, op: str, hook: HookConfig,
             saved: HookRun | None, attempt: int) -> HookRun:
        """Run one hook program and record what it ended with, for this attempt. A record that says
        ``running`` or ``lost`` is a crash that lost its result: its count of lost results stands
        whatever the attempt, and the program is run again."""
        if saved is not None and saved.lost >= 2:
            failed = replace(saved, state='failed', at=self._now(), lost=saved.lost + 1, attempt=attempt,
                             detail=f'lost its result {saved.lost + 1} times, and was not run again')
            self._write(failed)
            self._told(moment, guest, hook, failed)
            return failed
        lost = 0 if saved is None else saved.lost + 1
        begun = (replace(saved, state='lost', at=self._now(), lost=lost, attempt=attempt)
                 if saved is not None else
                 HookRun(str(moment), guest, hook.name, op, 'running', self._now(), attempt=attempt))
        self._write(begun)
        try:
            finished = self._runner.run(hook.command, env=self._env(moment, guest, hook),
                                        timeout_s=hook.timeout_s)
        except HostnapError:
            ended = replace(begun, state='failed', at=self._now(), detail='could not be started')
        else:
            ended = replace(begun, state='done' if finished.code == 0 else 'failed', at=self._now(),
                            detail='' if finished.code == 0 else self._verdict(finished, hook))
        self._write(ended)
        if ended.state == 'failed':
            self._told(moment, guest, hook, ended)
        elif ended.state == 'done':
            self._cleared(moment, guest, hook)
        return ended

    def _verdict(self, finished: Any, hook: HookConfig) -> str:
        """What the program did, without what it printed."""
        if finished.code is None:
            return f'did not finish within {format_duration(hook.timeout_s)}'
        return f'ended with exit code {finished.code}'

    def _env(self, moment: HookMoment, guest: int | None, hook: HookConfig) -> dict[str, str]:
        """What a hook program is told of itself. It gets nothing on its input."""
        env = {'HOSTNAP_HOOK': hook.name, 'HOSTNAP_MOMENT': str(moment), 'HOSTNAP_HOST': self._host.name}
        if guest is not None:
            env['HOSTNAP_GUEST'] = str(guest)
        return env

    def _write(self, record: HookRun) -> None:
        with self._store.tx() as tx:
            tx.put(key(record.moment, record.guest, record.op, record.name), asdict(record))

    def _told(self, moment: HookMoment, guest: int | None, hook: HookConfig, failed: HookRun) -> None:
        """One sentence about a failure, once per key: while the marker of it stands, a further
        failure writes no new event. The marker does not depend on the operation, so its end is found
        when a run with the same key passes again, however many sleeps came between."""
        marker = event_key(hook.name, guest)
        with self._store.tx() as tx:
            if tx.get(marker) is not None:
                return
            tx.event(FAILED, f'Your hook "{hook.name}" failed at "{moment}": {failed.detail}.',
                     {'key': marker, 'moment': str(moment), 'guest': guest})
            tx.put(marker, {'moment': str(moment), 'name': hook.name, 'at': failed.at})

    def _cleared(self, moment: HookMoment, guest: int | None, hook: HookConfig) -> None:
        """The end of a failure, once. A before-drain failure is told of by the engine's ledger when
        its fault goes, so here only the marker goes with it."""
        marker = event_key(hook.name, guest)
        with self._store.tx() as tx:
            if tx.get(marker) is None:
                return
            tx.delete(marker)
            if moment is HookMoment.BEFORE_DRAIN:
                return
            tx.event('fault-cleared', f'This is over: your hook "{hook.name}" ran well again.',
                     {'key': marker})

    def _now(self) -> float:
        with self._store.read() as tx:
            return tx.now
