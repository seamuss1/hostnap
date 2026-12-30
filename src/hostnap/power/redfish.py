"""Redfish: the HTTPS and JSON interface of newer BMCs.

Everything is discovered from the service root, and every link is used exactly as the BMC wrote
it. The transport checks the pinned certificate before any request, so also before the login.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from ..model import BadConfig, Power, Refused, Unavailable
from ..ports import Answer, Clock, Reading, Transport
from .common import DECLINED, Budget, Driver, DriverError, fingerprint, transport_error

ROOT = '/redfish/v1/'
ACTION = '#ComputerSystem.Reset'
STATES = {'On': Power.ON, 'Off': Power.OFF}
CHANGING = ('PoweringOn', 'PoweringOff')


class Request(StrEnum):
    """All that can be sent. Redfish knows 13 more values, most of which cut the power."""
    ON = 'On'
    SHUTDOWN = 'GracefulShutdown'


class RedfishDriver(Driver):
    name = 'bmc'
    label = 'the BMC'
    can_read = True
    can_turn_on = True
    can_soft_off = True

    def __init__(self, *, transport: Transport, clock: Clock, address: str, user: str,
                 password: str, system: str = '', timeout_s: float = 10.0) -> None:
        """``address`` is where ``transport`` leads. ``system`` is the last part of the machine's
        path and is needed only when the BMC manages several."""
        super().__init__(clock, fingerprint('redfish', address, user, system))
        if not address or not user or not password:
            raise BadConfig('The Redfish driver needs the address of the BMC, a user name and a password.')
        if ':' in user:
            raise BadConfig('The user name for the BMC must not contain a colon.')
        self._transport = transport
        self._system = system
        self._timeout_s = timeout_s
        self._path = ''
        login = base64.b64encode(f'{user}:{password}'.encode()).decode()
        self._headers = {'Authorization': f'Basic {login}', 'Accept': 'application/json'}

    def read(self) -> Reading:
        return self._look(Budget(self.clock, self._timeout_s))

    def turn_on(self) -> None:
        budget = Budget(self.clock, self._timeout_s, self._timeout_s)
        try:
            self._ask(self._machine(budget), Request.ON, budget)
        except DriverError as error:
            if error.code not in DECLINED or self._look(budget).power is not Power.ON:
                raise self.unavailable('switch the host on', error) from None

    def soft_off(self) -> None:
        budget = Budget(self.clock, self._timeout_s, self._timeout_s)
        try:
            machine = self._machine(budget)
            self.require_on(self._judge(machine))
            offered = _part(_part(machine, 'Actions'), ACTION).get('ResetType@Redfish.AllowableValues')
            if isinstance(offered, list) and Request.SHUTDOWN not in offered:
                raise Refused('The BMC cannot ask the host for an orderly shutdown.',
                              'Use the shutdown through the Proxmox API, which is the default.')
            self._ask(machine, Request.SHUTDOWN, budget)
        except DriverError as error:
            raise self.unavailable('ask the host to shut down', error) from None

    def _look(self, budget: Budget) -> Reading:
        try:
            return self._judge(self._machine(budget))
        except DriverError as error:
            return self.reading(Power.UNKNOWN, error.code)

    def _judge(self, machine: Mapping[str, Any]) -> Reading:
        state = machine.get('PowerState')
        if state in CHANGING:
            return self.reading(Power.UNKNOWN, 'changing', changing=True)
        if not isinstance(state, str) or state not in STATES:
            return self.reading(Power.UNKNOWN, 'state_unclear')
        return self.reading(STATES[state])

    def _ask(self, machine: Mapping[str, Any], request: Request, budget: Budget) -> None:
        target = _link(_part(_part(machine, 'Actions'), ACTION).get('target'))
        headers = {**self._headers, 'Content-Type': 'application/json'}
        try:
            answer = self._transport.request('POST', target, {'ResetType': request.value},
                                             headers=headers, timeout_s=budget.next_s())
        except Unavailable as error:
            raise transport_error(error, acts=True) from None
        code = _failure(answer)   # what a success carries does not matter: often nothing
        if code:
            raise DriverError(code, sent=True)

    def _machine(self, budget: Budget) -> Mapping[str, Any]:
        if not self._path:
            self._path = self._discover(budget)
        try:
            return self._get(self._path, budget)
        except DriverError as error:
            if error.code == 'not_found':
                self._path = ''   # a firmware update can rename it: discover again next time
            raise

    def _discover(self, budget: Budget) -> str:
        root = self._get(ROOT, budget)
        members = self._get(_link(_part(root, 'Systems').get('@odata.id')), budget).get('Members')
        if not isinstance(members, list):
            raise DriverError('unexpected_answer')
        paths = [_link(member.get('@odata.id')) for member in members if isinstance(member, dict)]
        if self._system:
            paths = [path for path in paths if path.rstrip('/').rsplit('/', 1)[-1] == self._system]
        if not paths:
            raise DriverError('system_not_found')
        if len(paths) > 1:
            raise DriverError('several_systems')
        return paths[0]

    def _get(self, path: str, budget: Budget) -> Mapping[str, Any]:
        try:
            answer = self._transport.request('GET', path, headers=self._headers, timeout_s=budget.next_s())
        except Unavailable as error:
            raise transport_error(error) from None
        code = _failure(answer)
        if code or not isinstance(answer.body, dict):
            raise DriverError(code or 'unexpected_answer')
        return answer.body


def _failure(answer: Answer) -> str:
    """The reason code for an HTTP status, or nothing for a success."""
    if 200 <= answer.status < 300:
        return ''
    codes = {401: 'login_refused', 403: 'privilege_too_low', 404: 'not_found', 503: 'bmc_busy'}
    return codes.get(answer.status, 'device_error' if answer.status >= 400 else 'unexpected_answer')


def _part(container: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = container.get(key)
    return value if isinstance(value, dict) else {}


def _link(value: object) -> str:
    """A path on this BMC. A link to another server would carry the login there."""
    if not isinstance(value, str) or not re.fullmatch(r'/[!-~]*', value) or value.startswith('//'):
        raise DriverError('unexpected_answer')
    return value
