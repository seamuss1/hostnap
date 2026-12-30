"""``hostnap power check``: what each source says right now, and what it can do."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..model import Power
from ..ports import Reading
from .common import INCONCLUSIVE, Driver, capital, explain
from .panel import ApiAnswer, PowerPanel, PowerView


@dataclass(frozen=True)
class SourceReport:
    """One source. ``ok`` is False when something about it needs a person; ``text`` says what it
    answered and ``hint`` what to do. ``proven``: its "off" is believed."""
    name: str
    ok: bool
    power: Power
    reason: str
    text: str
    hint: str
    watts: float | None
    proven: bool
    can_read: bool
    can_turn_on: bool
    can_soft_off: bool


@dataclass(frozen=True)
class PowerCheck:
    view: PowerView
    sources: tuple[SourceReport, ...]


def check_power(panel: PowerPanel, ask_api: Callable[[], ApiAnswer | None] | None = None) -> PowerCheck:
    """Asks every source once, also one that is being left alone after a refused login. Takes as
    long as the devices do, one after the other, and switches nothing.

    ``ask_api`` asks the node's API and returns None if it did not answer. It is called last: only
    an answer that is newer than the readings can prove one of them wrong."""
    panel.refresh(insist=True)
    view = panel.read(ask_api() if ask_api else None)
    readings = {reading.source: reading for reading in view.readings}
    drivers = [driver for driver in (panel.driver, panel.meter, panel.probe) if driver is not None]
    return PowerCheck(view, tuple(
        _report(driver, readings.get(driver.name) or driver.read(), driver.name in panel.proven, view)
        for driver in drivers))


def _report(driver: Driver, reading: Reading, proven: bool, view: PowerView) -> SourceReport:
    wrong = next((str(finding.detail['reason']) for finding in view.findings
                  if finding.key == f'power-wrong:{driver.name}'), '')
    answered = reading.power is not Power.UNKNOWN or reading.reason in INCONCLUSIVE | {'cannot_read'}
    reason = wrong if wrong and answered else reading.reason
    if reason:
        text, hint = explain(driver.label, reason)
    else:
        text, hint = f'{capital(driver.label)} says the host is {reading.power.value}', ''
    return SourceReport(
        name=driver.name, ok=answered and not wrong and reading.reason != 'plug_off', power=reading.power,
        reason=reason, text=f'{text}.', hint=hint, watts=reading.watts, proven=proven,
        can_read=driver.can_read, can_turn_on=driver.can_turn_on, can_soft_off=driver.can_soft_off)
