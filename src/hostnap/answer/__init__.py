"""The answerer: the engine's part for the claimed addresses, and the daemon's handle on them.

While a machine is proven off, the controller answers ARP for its address and the fronts behind
it answer in its place. The answerer never blocks sleep: a broken answerer is an event, not a
reason for the host to stay on. All its work runs on its own threads, like the fronts:
``answer-capture`` reads frames and ``answer-tick`` runs one pass of the manager.
"""
from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Sequence
from typing import Any

from ..config import AnswerConfig
from ..model import Blocker, HostnapError, HostView, Mode, Phase, Power
from ..parts import Look
from ..ports import AnswerNet, Clock
from ..store import Store
from .frames import ETHERTYPE_ARP, ETHERTYPE_IPV4, parse_arp, parse_ethernet, parse_ipv4
from .manager import (
    HOST_SCOPE,
    TICK_S,
    AnswerTarget,
    ClaimManager,
    ClaimStatus,
    Note,
    Verdict,
)

log = logging.getLogger('hostnap')

RECV_S = 1.0          # how long the capture waits for one frame
JOIN_S = 3.0          # how long a stop waits for a thread that will not end
FRESH_S = 10.0        # a tick older than this means the answerer hangs; the daemon then fails
NOT_PROVEN_OFF = 'The power of the host is not proven off.'
SWITCHING_ON = 'The host is being switched on.'


class Answerer:
    """The engine's part and the daemon's handle. ``blockers`` runs in every tick and every phase
    and only ever carries verdicts to the manager; it returns no blocker, ever."""
    name = 'answer'

    def __init__(self, config: AnswerConfig, store: Store, clock: Clock, net: AnswerNet | None,
                 listeners: Any | None = None, max_age_s: float = 120.0) -> None:
        self._config = config
        self._store = store
        self._clock = clock
        self._net = net
        self._max_age_s = max_age_s
        self._targets = tuple(AnswerTarget(entry.address, entry.mac, entry.guest)
                              for entry in config.addresses)
        self._manager = ClaimManager(self._targets, net, clock, listeners) if net is not None else None
        self._verdicts: dict[str, Verdict] = {}
        self._looked_at: float | None = None     # when the last look said what it said
        self._switching_on = False               # the host is being switched on: nothing is claimed
        self._prev_guest: dict[int, bool] = {}
        self._last_mode: Mode | None = None
        self._last_tick: float | None = None
        self._stop = threading.Event()
        self._started = False
        self._capture: threading.Thread | None = None
        self._ticker: threading.Thread | None = None

    @property
    def configured(self) -> bool:
        """Is there anything to answer for? Without addresses or a net there is no work at all."""
        return bool(self._targets) and self._manager is not None

    @property
    def fresh(self) -> bool:
        """True until a tick is overdue: the daemon fails the process when it is not, and systemd
        starts a fresh one that reconciles what the last one left."""
        if self._last_tick is None:
            return True
        return self._clock.monotonic() - self._last_tick < FRESH_S

    # --- the engine's part ---------------------------------------------------------------------

    def blockers(self, look: Look) -> list[Blocker]:
        """Record what the engine says about every address. Doubt is "no": a missing guest, a
        missing task list or an unreadable power state claims nothing."""
        if not self.configured:
            return []
        self._mode(look.mode)
        self._verdicts = self._judge(look)
        self._looked_at = look.mono
        return []

    def step(self, look: Look) -> bool:
        return False

    def _judge(self, look: Look) -> dict[str, Verdict]:
        """What the engine says about every address now. While the host is proven off, every
        address is answered in the host's own scope: the guests are off with it. A guest address
        is claimed on its own only while the host runs and its guest is stopped."""
        found: dict[str, Verdict] = {}
        self._see_running(look.view)
        proven_off = look.phase is Phase.ASLEEP and look.view.power is Power.OFF
        if proven_off or look.phase is not Phase.ASLEEP:
            # The gate before the power-on holds until the next look. That look is the engine's
            # own word again: a host on its way up, a running host, or a host proven off once more.
            self._switching_on = False
        for target in self._targets:
            if proven_off:
                self._forget_guest(target)
                found[target.address] = Verdict(True, HOST_SCOPE)
            elif self._switching_on:
                self._forget_guest(target)
                found[target.address] = Verdict(False, target.scope, SWITCHING_ON)
            elif look.phase is Phase.ASLEEP:
                self._forget_guest(target)
                found[target.address] = Verdict(False, target.scope, NOT_PROVEN_OFF)
            elif target.guest is None:
                found[target.address] = Verdict(False, HOST_SCOPE, f'The host is {look.phase}.')
            else:
                found[target.address] = self._guest_verdict(target, look)
        return found

    def _see_running(self, view: HostView) -> None:
        """A guest that runs has shown its start: the hold on its address ends, and its status
        decides from here on."""
        if view.guests is None or self._manager is None:
            return
        ours = {target.guest for target in self._targets}
        for guest in view.guests:
            if guest.vmid in ours and guest.status == 'running':
                self._manager.start_seen(guest.vmid)

    def _forget_guest(self, target: AnswerTarget) -> None:
        """A look that decides nothing about a guest ends its run of two looks in a row."""
        if target.guest is not None:
            self._prev_guest[target.guest] = False

    def _guest_verdict(self, target: AnswerTarget, look: Look) -> Verdict:
        """A guest address is claimed only while its guest is stopped, unlocked and task-free on
        a running host, and only when two looks in a row say so."""
        vmid = target.guest or 0
        raw = look.phase is Phase.AWAKE and look.view.power is Power.ON \
            and self._guest_stopped(vmid, look.view)
        stable = raw and self._prev_guest.get(vmid, False)
        self._prev_guest[vmid] = raw
        if not stable:
            return Verdict(False, 'guest', f'Guest {vmid} is not proven stopped on a running host.')
        return Verdict(True, 'guest', '')

    @staticmethod
    def _guest_stopped(vmid: int, view: HostView) -> bool:
        if view.guests is None or view.tasks is None:
            return False
        guest = next((one for one in view.guests if one.vmid == vmid), None)
        if guest is None or guest.status != 'stopped' or guest.lock:
            return False
        return not any(task.get('id') == str(vmid) for task in view.tasks)

    def _mode(self, mode: Mode) -> None:
        if mode is self._last_mode:
            return
        previous, self._last_mode = self._last_mode, mode
        manager = self._manager
        if manager is None:
            return
        if mode is Mode.OBSERVE:
            # The transition to OBSERVE suspends: every claim is released and none is taken.
            self._write(manager.suspend())
        elif previous is not None:
            manager.resume()

    # --- the answerer's own work -----------------------------------------------------------------

    def start(self, threads: bool = True) -> None:
        """Never raises for a front that cannot listen; ``status`` says so, and it tries again.
        ``threads``: the daemon runs the capture and the tick on their threads; the simulated
        world runs them in turn with ``turn`` instead."""
        if not self.configured or self._started or self._manager is None:
            return
        self._started = True
        self._write(self._manager.start())
        self._restore_holds()
        self._stop.clear()
        if not threads:
            return
        self._capture = threading.Thread(target=self._capture_loop, name='answer-capture', daemon=True)
        self._ticker = threading.Thread(target=self._tick_loop, name='answer-tick', daemon=True)
        self._capture.start()
        self._ticker.start()

    def stop(self) -> None:
        """End the threads and release every claim. Idempotent, and safe from any thread.

        A hostnap that never ran its own threads releases nothing and closes nothing: in a
        simulated world the process is as good as dead, and a dead process has no effects. The
        next start reconciles whatever the last one left on the claim interface."""
        self._stop.set()
        if not self._started or self._capture is None:
            self._started = False
            return
        self._started = False
        for thread in (self._capture, self._ticker):
            if thread is not None and thread.is_alive():
                thread.join(JOIN_S)
        if self._manager is not None:
            self._write(self._manager.release_all('hostnap is stopping.'))
        if self._net is not None:
            self._net.close()

    def turn(self) -> None:
        """One turn of the answerer's own work: deliver the frames that wait, then one pass.
        The daemon runs these on their threads; the Lab runs them in turn, as with the fronts."""
        if not self.configured:
            return
        self.pump()
        self.tick()

    def pump(self) -> None:
        """Deliver every frame that waits, without waiting for one."""
        if not self.configured or self._net is None:
            return
        while not self._stop.is_set():
            frame = self._net.recv(0.0)
            if frame is None:
                return
            self._dispatch(frame)

    def tick(self) -> None:
        if not self.configured or self._manager is None:
            return
        self._last_tick = self._clock.monotonic()
        self._write(self._manager.tick(self._verdicts_to_pass()))

    def _verdicts_to_pass(self) -> dict[str, Verdict]:
        """The verdicts of the last look, and only while they are young enough to act on. An
        engine that stopped looking lets its verdicts grow old, and an old verdict is "no": the
        manager releases what it holds. While the host is being switched on, nothing is passed."""
        if self._switching_on:
            return {}
        if self._looked_at is None:
            return {}
        if self._clock.monotonic() - self._looked_at >= self._max_age_s:
            return {}
        return dict(self._verdicts)

    def _restore_holds(self) -> None:
        """A restart restores the pending start holds from the journal, without resending any
        request: a guest whose start is under way may be booting with its address right now."""
        manager = self._manager
        if manager is None:
            return
        try:
            with self._store.read() as tx:
                operation = tx.operation()
        except Exception:
            return
        if operation.phase not in (Phase.WAKING, Phase.RESTORING):
            return
        claimed = {target.guest for target in self._targets if target.guest is not None}
        for vmid in operation.guests:
            if vmid in claimed:
                manager.hold_start(vmid)

    def _capture_loop(self) -> None:
        manager, net = self._manager, self._net
        assert manager is not None and net is not None
        try:
            while not self._stop.is_set():
                frame = net.recv(RECV_S)
                if frame is not None:
                    self._dispatch(frame)
        except BaseException:
            # No capture, no claims: release every claim and end the process so the unit restarts.
            # A recovered capture never silently resumes.
            self._stop.set()
            with contextlib.suppress(Exception):
                self._write(manager.release_all('The capture loop has ended.'))
            raise

    def _tick_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(TICK_S)
            if self._stop.is_set():
                return
            self.tick()

    def _dispatch(self, frame: bytes) -> None:
        manager = self._manager
        if manager is None:
            return
        ethernet = parse_ethernet(frame)
        if ethernet is None:
            return
        notes: list[Note] = []
        if ethernet.ethertype == ETHERTYPE_ARP:
            arp = parse_arp(ethernet.payload)
            if arp is not None:
                notes += manager.on_arp(arp)
        elif ethernet.ethertype == ETHERTYPE_IPV4:
            ip = parse_ipv4(ethernet.payload)
            if ip is not None:
                notes += manager.on_ipv4(ethernet.src, ip)
        notes += manager.on_mac(ethernet.src)
        self._write(notes)

    # --- the gates: before a guest starts, and before the host is switched on --------------------

    def before_start(self, vmid: int) -> bool:
        """Hand the guest's address back before its start is asked for. Only a confirmed release
        lets the request proceed; everything else retries on the next tick."""
        if not self.configured or self._manager is None:
            return True
        confirmed, notes = self._manager.release_for_start(vmid)
        self._write(notes)
        return confirmed

    def before_power_on(self) -> bool:
        """Hand every address back before the host is switched on. Nothing is claimed again
        until the next look that proves the host off. Only a confirmed release lets the power
        go; when an address will not come off the interface, the engine asks again on its next
        tick."""
        if not self.configured or self._manager is None:
            return True
        self._switching_on = True
        confirmed, notes = self._manager.release_for_power_on()
        self._write(notes)
        return confirmed

    def finish_start(self, vmid: int, confirmed_failed: bool) -> None:
        """Only a start known to have failed lifts the hold early, and then only for evidence
        newer than the failure. An unknown outcome leaves the hold to expire."""
        if self.configured and self._manager is not None:
            self._manager.finish_start(vmid, confirmed_failed)

    # --- reading ---------------------------------------------------------------------------------

    def status(self) -> tuple[ClaimStatus, ...]:
        if not self.configured or self._manager is None:
            return ()
        return self._manager.status()

    def holds(self) -> dict[str, AnswerTarget]:
        if not self.configured or self._manager is None:
            return {}
        return self._manager.holds()

    def scope_of(self, address: str) -> str:
        return self._manager.scope_of(address) if self._manager is not None else ''

    def _write(self, notes: Sequence[Note]) -> None:
        for note in notes:
            try:
                with self._store.tx() as tx:
                    tx.event(note.cause, note.text, note.detail)
            except (OSError, HostnapError) as error:
                log.warning('The answerer could not record %s: %s', note.cause, error)
