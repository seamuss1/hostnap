"""A Shelly plug (second generation or later) as a watt meter.

The plug could also cut the power, with the same password. This driver cannot: it knows two
methods, and both only read. A cut would take the BMC and the network card with it, and so every
way to wake the host.
"""
from __future__ import annotations

import hashlib
import math
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..model import BadConfig, Power, Refused, Unavailable
from ..ports import Answer, Clock, Reading, Transport
from .common import Driver, DriverError, fingerprint, parse_mac, transport_error

DEVICE_INFO = 'Shelly.GetDeviceInfo'
SWITCH_STATUS = 'Switch.GetStatus'
READ_METHODS = frozenset({DEVICE_INFO, SWITCH_STATUS})
USER = 'admin'   # fixed by the device


@dataclass(frozen=True)
class Challenge:
    """What the plug sends to be answered with a digest (RFC 7616)."""
    realm: str
    nonce: str


def parse_challenge(header: str) -> Challenge | None:
    """None unless it is digest login with SHA-256: nothing weaker is ever answered."""
    scheme, _, rest = header.strip().partition(' ')
    fields = {name.lower(): quoted or plain
              for name, quoted, plain in re.findall(r'(\w+)\s*=\s*(?:"([^"\r\n]*)"|([^\s,"]+))', rest)}
    usable = (scheme.lower() == 'digest' and fields.get('algorithm', '').upper() == 'SHA-256'
              and 'auth' in re.split(r'[\s,]+', fields.get('qop', '')))
    realm, nonce = fields.get('realm', ''), fields.get('nonce', '')
    # Both are sent back in a header, which holds printable ASCII only.
    if not usable or not all(re.fullmatch(r'[ -~]+', text) for text in (realm, nonce)):
        return None
    return Challenge(realm, nonce)


def digest_header(challenge: Challenge, password: str, method: str, uri: str, count: int,
                  client_nonce: str) -> str:
    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    counter = f'{count:08x}'
    answer = sha(':'.join((sha(f'{USER}:{challenge.realm}:{password}'), challenge.nonce, counter,
                           client_nonce, 'auth', sha(f'{method}:{uri}'))))
    return (f'Digest username="{USER}", realm="{challenge.realm}", nonce="{challenge.nonce}", '
            f'uri="{uri}", algorithm=SHA-256, qop=auth, nc={counter}, cnonce="{client_nonce}", '
            f'response="{answer}"')


class ShellyMeter(Driver):
    name = 'meter'
    label = 'the watt meter'
    can_read = True

    def __init__(self, *, transport: Transport, clock: Clock, mac: str, password: str = '',
                 channel: int = 0, off_below_watts: float = 15.0, on_above_watts: float = 30.0,
                 timeout_s: float = 5.0) -> None:
        """``mac`` proves on every reading that this is still the host's plug: its address may
        have moved to another appliance."""
        self._mac = parse_mac(mac)
        super().__init__(clock, fingerprint('shelly', self._mac.hex(), channel, float(off_below_watts),
                                            float(on_above_watts)))
        if not 0 < off_below_watts < on_above_watts < math.inf:
            raise BadConfig(
                f'The meter thresholds are {off_below_watts:g} W (off) and {on_above_watts:g} W (on).',
                'The first must be above 0 and below the second.')
        self._transport = transport
        self._password = password
        self._timeout_s = timeout_s
        self._channel = channel
        self._off_below_w = off_below_watts
        self._on_above_w = on_above_watts
        self._challenge: Challenge | None = None
        self._count = 0

    def read(self) -> Reading:
        try:
            if parse_device_mac(self.call(DEVICE_INFO)) != self._mac:
                raise DriverError('wrong_device')
            return self._judge(self.call(SWITCH_STATUS))
        except DriverError as error:
            return self.reading(Power.UNKNOWN, error.code)

    def call(self, method: str) -> Mapping[str, Any]:
        """One reading call. Anything that could change the plug is refused here."""
        if method not in READ_METHODS:
            raise Refused(f'hostnap only reads from the watt meter; it does not call "{method}".')
        if method == DEVICE_INFO:   # needs no login, and nobody knows yet who answers
            return _result(self._send(f'/rpc/{method}'))
        uri = f'/rpc/{method}?id={self._channel}'
        answer = self._get(uri)
        if answer.status == 401:
            self._challenge = self._new_challenge(answer)
            self._count = 0
            answer = self._get(uri)
        if answer.status == 401:
            self._challenge = None
            raise DriverError('login_refused')
        return _result(answer)

    def _get(self, uri: str) -> Answer:
        if self._challenge is None:
            return self._send(uri)
        self._count += 1
        return self._send(uri, {'Authorization': digest_header(
            self._challenge, self._password, 'GET', uri, self._count, secrets.token_hex(16))})

    def _send(self, uri: str, headers: Mapping[str, str] | None = None) -> Answer:
        try:
            return self._transport.request('GET', uri, headers=headers, timeout_s=self._timeout_s)
        except Unavailable as error:
            raise transport_error(error) from None

    def _new_challenge(self, answer: Answer) -> Challenge:
        if not self._password:
            raise DriverError('login_needed')
        header = next((value for name, value in answer.headers.items()
                       if name.lower() == 'www-authenticate'), '')
        challenge = parse_challenge(header)
        if challenge is None:
            raise DriverError('login_unsupported')
        return challenge

    def _judge(self, status: Mapping[str, Any]) -> Reading:
        watts = _number(status.get('apower'))
        drawn = None if watts is None else abs(watts)   # negative when the plug is wired in reverse
        if status.get('output') is False and (drawn is None or drawn < self._off_below_w):
            return self.reading(Power.OFF, 'plug_off', watts=watts)
        if drawn is None:
            raise DriverError('unexpected_answer')   # not metered is not "0 W"
        if drawn < self._off_below_w:
            return self.reading(Power.OFF, watts=watts)
        if drawn > self._on_above_w:
            return self.reading(Power.ON, watts=watts)
        return self.reading(Power.UNKNOWN, 'between_thresholds', watts=watts)


def parse_device_mac(info: Mapping[str, Any]) -> bytes:
    """The address a plug reports for itself, twelve digits without colons."""
    try:
        return parse_mac(str(info.get('mac')))
    except BadConfig:
        raise DriverError('unexpected_answer') from None


def _result(answer: Answer) -> Mapping[str, Any]:
    if answer.status == 429:
        raise DriverError('rate_limited')
    if answer.status == 404:
        raise DriverError('not_found')
    if answer.status != 200:
        raise DriverError('device_error')
    if not isinstance(answer.body, dict):
        raise DriverError('unexpected_answer')
    return answer.body


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:   # JSON allows a whole number of any length
        return None
    return number if math.isfinite(number) else None
