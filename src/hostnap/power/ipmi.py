"""IPMI 2.0 through ``ipmitool``.

``ipmitool`` exits with 1 for every failure and with 0 for its help text, so only the exact line
it prints on success counts. The password reaches it through the environment: any user of the
controller can read the arguments of a process.
"""
from __future__ import annotations

from ..model import BadConfig, Power, Unavailable
from ..ports import Clock, Finished, Network, Reading, Runner
from .common import DECLINED, Budget, Driver, DriverError, fingerprint, tool_error

MAX_PASSWORD_BYTES = 20
PING_S = 2.0

STATES = {'Chassis Power is on': Power.ON, 'Chassis Power is off': Power.OFF}

# The three things this driver can say, and the line that means the BMC accepted each.
STATUS = 'status'
ON = 'on'
SOFT = 'soft'
ACCEPTED = {ON: 'Chassis Power Control: Up/On', SOFT: 'Chassis Power Control: Soft'}

NO_SESSION = 'Unable to establish IPMI v2 / RMCP+ session'
# Looked for in this order; the first match names the cause more exactly than the later ones.
CAUSES = (
    ('no matching cipher suite', 'cipher_refused'),
    ('Set Session Privilege Level to', 'privilege_too_low'),
    ('Insufficient privilege level', 'privilege_too_low'),
    ('Node busy', 'bmc_busy'),
    (NO_SESSION, 'session_refused'),
    ('Chassis Power', 'device_error'),
)


class IpmiDriver(Driver):
    name = 'bmc'
    label = 'the BMC'
    can_read = True
    can_turn_on = True
    can_soft_off = True

    def __init__(self, *, runner: Runner, network: Network, clock: Clock, address: str, user: str,
                 password: str, program: str = 'ipmitool', cipher_suite: int = 17,
                 privilege: str = 'OPERATOR', timeout_s: float = 20.0) -> None:
        super().__init__(clock, fingerprint('ipmi', address, user))
        if not address or not user:
            raise BadConfig('The IPMI driver needs the address of the BMC and a user name.')
        _check_password(password)
        self._runner = runner
        self._network = network
        self._address = address
        self._password = password
        self._timeout_s = timeout_s
        self._command = (program, '-I', 'lanplus', '-H', address, '-U', user, '-L', privilege,
                         '-C', str(cipher_suite), '-N', '2', '-R', '1', '-E', 'chassis', 'power')

    def read(self) -> Reading:
        return self._look(Budget(self.clock, self._timeout_s))

    def turn_on(self) -> None:
        budget = Budget(self.clock, self._timeout_s, self._timeout_s)
        try:
            self._ask(ON, budget)
        except DriverError as error:
            if error.code not in DECLINED or self._look(budget).power is not Power.ON:
                raise self.unavailable('switch the host on', error) from None

    def soft_off(self) -> None:
        budget = Budget(self.clock, self._timeout_s, self._timeout_s)
        self.require_on(self._look(budget))
        try:
            self._ask(SOFT, budget)
        except DriverError as error:
            raise self.unavailable('ask the host to shut down', error) from None

    def _look(self, budget: Budget) -> Reading:
        try:
            state = STATES.get(self._run(STATUS, budget).out.strip())
        except DriverError as error:
            return self.reading(Power.UNKNOWN, error.code)
        if state is None:
            return self.reading(Power.UNKNOWN, 'unexpected_answer')
        return self.reading(state)

    def _ask(self, verb: str, budget: Budget) -> None:
        if self._run(verb, budget).out.strip() != ACCEPTED[verb]:
            raise DriverError('unexpected_answer', sent=True)

    def _run(self, verb: str, budget: Budget) -> Finished:
        acts = verb != STATUS
        try:
            finished = self._runner.run(
                (*self._command, verb), timeout_s=budget.next_s(),
                env={'IPMITOOL_PASSWORD': self._password, 'LC_ALL': 'C'})
        except Unavailable as error:
            raise tool_error(error, acts=acts) from None
        if finished.code is None:
            raise DriverError('timeout', sent=acts)
        if finished.code != 0:
            raise DriverError(self._cause(finished.err, budget), sent=acts)
        return finished

    def _cause(self, stderr: str, budget: Budget) -> str:
        code = next((code for text, code in CAUSES if text in stderr), 'tool_failed')
        if code == 'session_refused' and not self._answers_ping(budget):
            # A dead BMC and a wrong password give the same message. A reply to a ping shows that
            # it is alive; silence shows nothing, for many are set to ignore pings.
            return 'no_session'
        return code

    def _answers_ping(self, budget: Budget) -> bool:
        try:
            return self._network.ping(self._address, min(PING_S, budget.next_s())) is True
        except DriverError:
            return False


def _check_password(password: str) -> None:
    """ipmitool asks at the terminal when it has no password, and IPMI knows only 20 bytes."""
    if not password:
        raise BadConfig('The BMC password is empty.', 'Put it into the password file.')
    if len(password.encode()) > MAX_PASSWORD_BYTES:
        raise BadConfig('The BMC password is longer than the 20 bytes IPMI allows.',
                        'Set a shorter one on the BMC, or use the Redfish driver.')
    if any(ord(character) < 32 for character in password):
        raise BadConfig('The BMC password contains a control character.',
                        'Check the password file for a tab or a second line.')
