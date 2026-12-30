"""What all power drivers share: reason codes with their explanations, and the refusing base class.

A driver tells programs why it failed with a short code and people with the sentence behind that
code. Text that came back from a device or a tool is never passed on: it can repeat a secret.
"""
from __future__ import annotations

import hashlib
import math
import re

from ..model import BadConfig, Power, Refused, Unavailable
from ..ports import Clock, Reading

# code -> (sentence, what to do about it). {who} is the driver's label.
REASONS: dict[str, tuple[str, str]] = {
    'timeout': ('{who} did not answer in time', 'Check its network connection and address.'),
    'unreachable': ('{who} cannot be reached', 'Check its network connection and address.'),
    'pin_mismatch': (
        '{who} showed another certificate than the pinned one, so no password was sent',
        'If you replaced its certificate, compare the new fingerprint and pin it again.'),
    'certificate_refused': ('{who} has a certificate that is not trusted, so no password was sent',
                            'Pin its fingerprint, or name the CA file that signed it.'),
    'tls_failed': ('{who} could not agree on an encrypted connection',
                   'Check the address and the port, and update its firmware.'),
    'login_refused': ('{who} refused the user name or password',
                      'Check both, and that the account is not locked.'),
    'login_needed': ('{who} asks for a password and none is configured',
                     'Put the password into a file and name that file in the configuration.'),
    'login_unsupported': ('{who} asks for a kind of login hostnap does not know',
                          'hostnap needs digest login with SHA-256; update the device.'),
    'rate_limited': ('{who} has locked out further logins',
                     'Correct the password; hostnap waits before it tries again.'),
    'session_refused': (
        '{who} is on the network but did not open an IPMI session',
        'Check the user, the password, and that IPMI over LAN is enabled for this account. For an old BMC, '
        'which refuses the encryption without saying so, try cipher_suite = 3.'),
    # One message for a dead BMC and for a refused login on one that ignores pings.
    'no_session': (
        '{who} did not open an IPMI session, and no ping came back from it',
        'Check its network connection and address. If it never answers pings, check the user and the '
        'password too.'),
    'privilege_too_low': ('{who} says the account may not do this',
                          'Give the account the operator role.'),
    'cipher_refused': (
        '{who} does not accept the configured cipher suite',
        'Update its firmware. For an old BMC you can choose suite 3, which is weaker.'),
    'bmc_busy': ('{who} is busy', 'hostnap asks again.'),
    'device_error': ('{who} answered with an error', 'Look at its own event log.'),
    'unexpected_answer': ('{who} gave an answer hostnap does not understand',
                          'Check that the address belongs to the right device.'),
    'not_found': ('{who} does not have what hostnap asked for',
                  'Check that the address belongs to the right device and that it is recent enough.'),
    'several_systems': ('{who} manages more than one machine',
                        'Name the right one in the configuration.'),
    'system_not_found': ('{who} does not manage a machine with the configured name',
                         'Leave the name out if there is only one machine.'),
    'wrong_device': ('{who} is not the configured device: its MAC address differs',
                     'Its address may have changed. Reserve a fixed address for it in your router.'),
    'tool_missing': ('the program for {who} cannot be started',
                     'Install it, or correct its path in the configuration.'),
    'tool_failed': ('the program for {who} failed', 'Try the same command by hand.'),
    'probe_broken': ('{who} cannot run', 'hostnap may lack the right to send a ping.'),
    'state_unclear': ('{who} names a state that is neither on nor off',
                      'If this stays, restart it or update its firmware.'),
    'changing': ('{who} says the host is just switching on or off',
                 'If this stays, restart it or update its firmware.'),
    'between_thresholds': ('{who} measures more than a switched-off host and less than a running one',
                           'If this stays, adjust the two thresholds.'),
    'plug_off': ('{who} is switched off itself, so the host has no power and cannot be woken',
                 'Switch the plug on, and set it to stay on after a power failure.'),
    'silent': ('{who} got no answer from the host', ''),
    'ping_answered': ('{who} got a reply to a ping', ''),
    'port_open': ('{who} found an open port', ''),
    'cannot_read': ('{who} can switch the host on but cannot tell whether it is on', ''),
    'contradicted': ('{who} says the host is off although the host is running',
                     'Look again in a minute. If this stays, hostnap cannot rely on it to see a sleep.'),
    'distrusted': (
        '{who} said the host was off while it was running, so hostnap does not believe it any more',
        'Update its firmware if you can, then run "hostnap drill" again.'),
    'not_read': ('{who} has not been read lately', 'If this stays, restart hostnapd.'),
}

# An answer that is neither on nor off, as opposed to no answer at all.
INCONCLUSIVE = frozenset({'state_unclear', 'changing', 'between_thresholds', 'silent'})


def capital(text: str) -> str:
    return text[0].upper() + text[1:]


def explain(who: str, code: str) -> tuple[str, str]:
    """The sentence (without a full stop) and the hint for a reason code."""
    text, hint = REASONS[code]
    return capital(text.format(who=who)), hint


class DriverError(Exception):
    """Inside a driver only: a failure as its reason code, before it becomes a Reading or a
    HostnapError. ``sent``: a request that changes something may have reached the device. The
    reads that come before such a request do not count."""

    def __init__(self, code: str, *, sent: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.sent = sent


# The transport's own codes, where its failure is more than "not reached".
TRANSPORT_CODES = {
    'timeout': 'timeout', 'pin_mismatch': 'pin_mismatch', 'certificate': 'certificate_refused',
    'ca_file': 'certificate_refused', 'tls': 'tls_failed', 'bad_answer': 'unexpected_answer',
    'too_large': 'unexpected_answer',
}


def transport_error(error: Unavailable, *, acts: bool = False) -> DriverError:
    """``acts``: the request was one that changes something."""
    return DriverError(TRANSPORT_CODES.get(error.code, 'unreachable'), sent=acts and error.sent)


def tool_error(error: Unavailable, *, acts: bool = False) -> DriverError:
    """For a program that did not start, or was stopped because of what it printed."""
    return DriverError('tool_failed' if error.sent else 'tool_missing', sent=acts and error.sent)


class Budget:
    """The time for several requests in a row. Whoever switches something waits for all of them,
    so they share one limit; a poller only needs a limit for each."""

    def __init__(self, clock: Clock, each_s: float, total_s: float = math.inf) -> None:
        self._clock = clock
        self._each_s = each_s
        self._end = clock.monotonic() + total_s

    def next_s(self) -> float:
        """How long the next request may take."""
        left = self._end - self._clock.monotonic()
        if left <= 0:
            raise DriverError('timeout')
        return min(self._each_s, left)


# The device understood a request and turned it down, as some do for a host that is on already.
DECLINED = frozenset({'device_error', 'unexpected_answer'})


def parse_mac(text: str) -> bytes:
    """Six bytes from any usual spelling: with colons, dashes, dots or nothing between."""
    digits = re.sub(r'[:.\-]', '', text.strip())
    if not re.fullmatch(r'[0-9A-Fa-f]{12}', digits):
        raise BadConfig(f'"{text}" is not a MAC address.', 'It looks like 00:00:5E:00:53:01.')
    mac = bytes.fromhex(digits)
    if mac[0] & 1 or not any(mac):
        raise BadConfig(f'"{text}" is not the MAC address of a network card.',
                        'Use the address of the physical card, as "ip link" shows it.')
    return mac


def fingerprint(*parts: object) -> str:
    """A short name for a configuration, to notice that a drill was made with another one."""
    return hashlib.sha256('\x1f'.join(str(part) for part in parts).encode()).hexdigest()[:16]


class Driver:
    """A device that can do nothing yet. Each driver overrides what its device can do, so what
    it cannot do is refused and never attempted some other way."""

    name = ''
    label = ''
    can_read = False
    can_turn_on = False
    can_soft_off = False

    def __init__(self, clock: Clock, identity: str) -> None:
        self.clock = clock
        self.identity = identity   # changes when the driver is pointed at something else

    def read(self) -> Reading:
        return self.reading(Power.UNKNOWN, 'cannot_read')

    def turn_on(self) -> None:
        raise Refused(f'{capital(self.label)} cannot switch the host on.')

    def soft_off(self) -> None:
        raise Refused(f'{capital(self.label)} cannot ask the host to shut down.',
                      'Use the shutdown through the Proxmox API, which is the default.')

    def reading(self, power: Power, reason: str = '', *, watts: float | None = None,
                changing: bool = False) -> Reading:
        return Reading(self.name, power, self.clock.now(), reason, watts, changing)

    def unavailable(self, task: str, error: DriverError) -> Unavailable:
        text, hint = explain(self.label, error.code)
        return Unavailable(f'Could not {task}: {text[0].lower()}{text[1:]}.', hint,
                           sent=error.sent, code=error.code)

    def require_on(self, reading: Reading) -> None:
        """For a soft off. A machine that is off could take the request for a press of the power
        button and start, and one in an unknown state must be left alone."""
        if reading.power is Power.OFF:
            raise Refused('The host is off already, so it was not asked to shut down.')
        if reading.power is Power.UNKNOWN:
            raise self.unavailable('ask the host to shut down', DriverError(reading.reason))
