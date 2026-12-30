"""The BMC's Redfish service, with the differences between vendors that broke other programs."""
from __future__ import annotations

import base64
import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..ports import Answer
from .faults import Reply, exchange
from .truth import Actor
from .world import HostState, World

ROOT = '/redfish/v1/'
_JSON = {'Content-Type': 'application/json'}


@dataclass
class Quirks:
    system_id: str = '1'
    more_systems: tuple[str, ...] = ()
    trailing_slash: bool = False        # of the links it gives out; other spellings are 404
    basic_login: bool = True            # an administrator can turn Basic authentication off
    session_limit: int = 4
    power_state: object = ''            # what it says instead of the truth, None and 'absent' included
    reset_types: tuple[str, ...] = ('On', 'GracefulShutdown', 'ForceOff', 'ForceRestart')
    reset_answer: int = 204             # 200, 202 or 204
    refuses_present_state: bool = False  # 409 for "On" while it is on, instead of accepting it


@dataclass
class RedfishApi:
    world: World
    quirks: Quirks = field(default_factory=Quirks)

    def __post_init__(self) -> None:
        self.sessions: dict[str, str] = {}      # token -> address of the session
        self.seen: list[tuple[str, str]] = []   # method and path of every request
        self._count = 0
        if self.world.bmc is not None:
            self.world.secrets.add(self.world.bmc.password)

    def handle(self, method: str, path: str, body: Mapping[str, Any] | None,
               headers: Mapping[str, str]) -> Reply:
        self.seen.append((method, path))
        bmc = self.world.bmc
        assert bmc is not None
        return Reply(self._answer(method, path, dict(body or {}),
                                  {name.lower(): value for name, value in headers.items()}), bmc.delay_s)

    def _answer(self, method: str, path: str, body: dict[str, Any], headers: dict[str, str]) -> Answer:
        slash = '/' if self.quirks.trailing_slash else ''
        systems = f'{ROOT}Systems{slash}'
        sessions = f'{ROOT}SessionService/Sessions{slash}'
        if method == 'GET' and path in (ROOT, ROOT.rstrip('/')):
            return Answer(200, 'OK', {'@odata.id': ROOT, 'Id': 'RootService', 'Name': 'Root Service',
                                      'RedfishVersion': '1.11.0', 'Systems': {'@odata.id': systems},
                                      'Links': {'Sessions': {'@odata.id': sessions}}}, _JSON)
        if method == 'POST' and not headers.get('content-type', '').startswith('application/json'):
            return _error(415, 'Unsupported Media Type', 'GeneralError', 'The body has to be JSON.')
        if method == 'POST' and path == sessions:
            return self._log_in(body, sessions)
        if not self._allowed(headers):
            return _error(401, 'Unauthorized', 'InsufficientPrivilege', 'Log in first.')
        if method == 'DELETE' and path in self.sessions.values():
            self.sessions = {token: place for token, place in self.sessions.items() if place != path}
            return Answer(204, 'No Content', None, {})
        ids = (self.quirks.system_id, *self.quirks.more_systems)
        if method == 'GET' and path == systems:
            members = [{'@odata.id': f'{ROOT}Systems/{name}{slash}'} for name in ids]
            return Answer(200, 'OK', {'@odata.id': systems, 'Name': 'Computer System Collection',
                                      'Members@odata.count': len(members), 'Members': members}, _JSON)
        for name in ids:
            system = f'{ROOT}Systems/{name}{slash}'
            target = f'{ROOT}Systems/{name}/Actions/ComputerSystem.Reset{slash}'
            if method == 'GET' and path == system:
                return Answer(200, 'OK', self._system(name, system, target), _JSON)
            if method == 'POST' and path == target:
                return self._reset(str(body.get('ResetType', '')))
        return _error(404, 'Not Found', 'ResourceMissingAtURI', f'There is nothing at {path}.')

    def _allowed(self, headers: dict[str, str]) -> bool:
        if headers.get('x-auth-token') in self.sessions:
            return True
        bmc = self.world.bmc
        assert bmc is not None
        wanted = 'Basic ' + base64.b64encode(f'{bmc.user}:{bmc.password}'.encode()).decode()
        return self.quirks.basic_login and hmac.compare_digest(headers.get('authorization', '').encode(),
                                                               wanted.encode())

    def _log_in(self, body: dict[str, Any], sessions: str) -> Answer:
        bmc = self.world.bmc
        assert bmc is not None
        if (body.get('UserName'), body.get('Password')) != (bmc.user, bmc.password):
            return _error(401, 'Unauthorized', 'ResourceAtUriUnauthorized', 'The login was refused.')
        if len(self.sessions) >= self.quirks.session_limit:
            return _error(503, 'Service Unavailable', 'SessionLimitExceeded', 'Too many sessions are open.')
        self._count += 1
        token, place = f'session-token-{self._count:04}', f'{sessions.rstrip("/")}/{self._count}'
        self.sessions[token] = place
        session = {'@odata.id': place, 'Id': str(self._count), 'Name': 'User Session', 'UserName': bmc.user}
        return Answer(201, 'Created', session, {**_JSON, 'X-Auth-Token': token, 'Location': place})

    def _system(self, name: str, place: str, target: str) -> dict[str, Any]:
        system: dict[str, Any] = {
            '@odata.id': place, '@odata.type': '#ComputerSystem.v1_22_0.ComputerSystem', 'Id': name,
            'Name': 'System', 'PowerState': self._power_state(),
            'Actions': {'#ComputerSystem.Reset': {
                'target': target, 'ResetType@Redfish.AllowableValues': list(self.quirks.reset_types)}}}
        if self.quirks.power_state == 'absent':
            del system['PowerState']
        return system

    def _power_state(self) -> object:
        bmc = self.world.bmc
        assert bmc is not None
        if self.quirks.power_state != '':
            return self.quirks.power_state
        if bmc.says:
            return bmc.says.capitalize()
        return 'On' if self.world.chassis_on else 'Off'

    def _reset(self, kind: str) -> Answer:
        bmc, world = self.world.bmc, self.world
        assert bmc is not None
        if kind not in self.quirks.reset_types:
            return _error(400, 'Bad Request', 'ActionParameterNotSupported', f'{kind!r} is not supported.')
        if kind == 'On':
            if world.host.state is not HostState.OFF and self.quirks.refuses_present_state:
                return _error(409, 'Conflict', 'ResourceInUse', 'The system is already on.')
            if 'on' not in bmc.ignores:
                world.power_on(Actor.CONTROLLER, 'redfish')
        elif kind == 'GracefulShutdown':
            if 'soft' not in bmc.ignores:
                world.request_shutdown(Actor.CONTROLLER, 'redfish')
        else:
            world.force_off(Actor.CONTROLLER, f'redfish {kind}', and_on=kind != 'ForceOff')
        if self.quirks.reset_answer == 200:
            return Answer(200, 'OK', _envelope('Success', 'The request completed successfully.'), _JSON)
        if self.quirks.reset_answer == 202:
            return Answer(202, 'Accepted', None, {'Location': f'{ROOT}TaskService/Tasks/1'})
        return Answer(204, 'No Content', None, {})


def _envelope(code: str, text: str) -> dict[str, Any]:
    return {'error': {'code': f'Base.1.19.{code}', 'message': text,
                      '@Message.ExtendedInfo': [{'MessageId': f'Base.1.19.{code}', 'Message': text}]}}


def _error(status: int, reason: str, code: str, text: str) -> Answer:
    return Answer(status, reason, _envelope(code, text), _JSON)


class RedfishTransport:
    """``ports.Transport`` to the BMC, in process."""

    def __init__(self, api: RedfishApi) -> None:
        self.api = api

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                headers: Mapping[str, str] | None = None, timeout_s: float = 10.0) -> Answer:
        world = self.api.world
        return exchange(world, world.faults, f'redfish {method} {path}', timeout_s, world.bmc_answers,
                        lambda: self.api.handle(method, path, params, headers or {}))
