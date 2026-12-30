"""A smart plug of the Shelly Gen2 family, used as a watt meter.

It can also switch, because the real one can: a program that does so cuts the power of the host,
and the world records that.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from ..ports import Answer
from .faults import Reply, exchange
from .truth import Actor
from .world import Plug, World

NONCE_S = 3600.0            # how long a nonce is good for
NONCES_KEPT = 16
_JSON = {'Content-Type': 'application/json', 'Connection': 'close'}


def digest_response(user: str, realm: str, password: str, method: str, uri: str,
                    fields: Mapping[str, str]) -> str:
    """RFC 7616 with SHA-256 and qop=auth."""
    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()
    secret, request = sha(f'{user}:{realm}:{password}'), sha(f'{method}:{uri}')
    return sha(':'.join((secret, fields.get('nonce', ''), fields.get('nc', ''), fields.get('cnonce', ''),
                         'auth', request)))


class PlugApi:
    def __init__(self, world: World) -> None:
        self.world = world
        self.failed_logins = 0
        self._nonces: dict[str, tuple[float, int]] = {}     # issued at, highest counter seen
        self._issued = 0
        if world.plug is not None and world.plug.password:
            world.secrets.add(world.plug.password)

    @property
    def plug(self) -> Plug:
        assert self.world.plug is not None
        return self.world.plug

    def handle(self, method: str, path: str, params: Mapping[str, Any] | None,
               headers: Mapping[str, str]) -> Reply:
        lowered = {name.lower(): value for name, value in headers.items()}
        address = urlsplit(path)
        if method == 'POST' and address.path == '/rpc':
            if not lowered.get('content-type', '').startswith('application/json'):
                return Reply(Answer(400, 'Bad Request', None, {}))
            frame = dict(params or {})
            name, wanted = str(frame.get('method', '')), frame.get('params') or {}
        elif method == 'GET' and address.path.startswith('/rpc/'):
            frame = {}
            name = address.path.removeprefix('/rpc/')
            wanted = {**dict(parse_qsl(address.query)), **dict(params or {})}
        else:
            return Reply(Answer(404, 'Not Found', None, {}))
        if name != 'Shelly.GetDeviceInfo' and self.plug.password:
            refusal = self._refusal(method, path, lowered.get('authorization', ''))
            if refusal is not None:
                return Reply(refusal, 0.1)
        result, error = self._call(name, wanted)
        if not frame:
            return Reply(Answer(500 if error else 200, 'OK', error or result, _JSON), 0.1)
        content = {'error': error} if error else {'result': result}
        envelope = {'id': frame.get('id'), 'src': self.plug.device_id, **content}
        return Reply(Answer(200, 'OK', envelope, _JSON), 0.1)

    def _call(self, name: str, wanted: Mapping[str, Any]) -> tuple[Any, dict[str, Any] | None]:
        plug = self.plug
        if name == 'Shelly.GetDeviceInfo':
            return {'name': None, 'id': plug.device_id, 'mac': plug.mac, 'slot': 0, 'model': 'SNPL-00116US',
                    'gen': 2, 'fw_id': '20250101-000000/1.5.0-g0000000', 'ver': '1.5.0', 'app': 'PlugUS',
                    'auth_en': bool(plug.password),
                    'auth_domain': plug.device_id if plug.password else None}, None
        if name not in ('Switch.GetStatus', 'Switch.Set'):
            return None, {'code': 404, 'message': f'No handler for {name}'}
        if str(wanted.get('id')) != '0':
            return None, {'code': -105, 'message': f"Argument 'id', value {wanted.get('id')} not found!"}
        if name == 'Switch.Set':
            was_on = plug.output
            self.world.switch_plug(str(wanted.get('on')).lower() == 'true', Actor.CONTROLLER)
            return {'was_on': was_on}, None
        watts = self.world.watts if plug.says_watts is None else plug.says_watts
        status: dict[str, Any] = {'id': 0, 'source': 'init', 'output': plug.output,
                                  'temperature': {'tC': 31.4, 'tF': 88.5}}
        if plug.metering:
            status |= {'apower': watts, 'voltage': 120.1, 'current': round(watts / 120.1, 3),
                       'aenergy': {'total': 1234.5}}
        return status, None

    def _refusal(self, method: str, path: str, header: str) -> Answer | None:
        """None when the login is right."""
        plug = self.plug
        fields = {name: quoted or plain for name, quoted, plain
                  in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', header)}
        nonce = fields.get('nonce', '')
        issued, last_count = self._nonces.get(nonce, (0.0, 0))
        stale = nonce in self._nonces and self.world.now - issued > NONCE_S
        count = int(fields.get('nc', '0'), 16) if re.fullmatch(r'[0-9a-fA-F]{8}', fields.get('nc', '')) else 0
        right = (fields.get('username') == 'admin' and fields.get('realm') == plug.device_id
                 and nonce in self._nonces and not stale and fields.get('uri', path) == path
                 and fields.get('response') == digest_response('admin', plug.device_id, plug.password, method,
                                                               path, fields))
        if right and count > last_count:
            self._nonces[nonce] = (issued, count)
            return None
        if fields and not stale:
            self.failed_logins += 1
        challenge = (f'Digest qop="auth", realm="{plug.device_id}", nonce="{self._new_nonce()}", '
                     'algorithm=SHA-256' + (', stale=true' if stale else ''))
        return Answer(401, 'Unauthorized', None, {'WWW-Authenticate': challenge, 'Connection': 'close'})

    def _new_nonce(self) -> str:
        self._issued += 1
        nonce = hashlib.sha256(f'nonce {self._issued}'.encode()).hexdigest()[:16]
        self._nonces[nonce] = (self.world.now, 0)
        while len(self._nonces) > NONCES_KEPT:
            del self._nonces[next(iter(self._nonces))]
        return nonce


class PlugTransport:
    """``ports.Transport`` to the plug, in process."""

    def __init__(self, api: PlugApi) -> None:
        self.api = api

    def request(self, method: str, path: str, params: Mapping[str, Any] | None = None, *,
                headers: Mapping[str, str] | None = None, timeout_s: float = 10.0) -> Answer:
        world = self.api.world
        called = f' {params["method"]}' if params and 'method' in params else ''
        reachable = world.mains and self.api.plug.reachable
        return exchange(world, world.faults, f'plug {method} {path}{called}', timeout_s, reachable,
                        lambda: self.api.handle(method, path, json.loads(json.dumps(params)), headers or {}))
