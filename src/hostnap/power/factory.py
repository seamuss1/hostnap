"""Builds the configured power driver from plain settings.

A meter is built with ``ShellyMeter`` and everything is put together with ``PowerPanel``; both
take plain keyword parameters already.
"""
from __future__ import annotations

from collections.abc import Sequence

from ..model import BadConfig
from ..ports import Clock, Network, Runner, Transport
from .command import CommandDriver
from .common import Driver
from .ipmi import IpmiDriver
from .redfish import RedfishDriver
from .wol import WakeOnLan

KINDS = ('ipmi', 'redfish', 'wol', 'command')


def build_driver(kind: str, *, clock: Clock, runner: Runner, network: Network,
                 transport: Transport | None = None, address: str = '', user: str = '',
                 password: str = '', system: str = '', program: str = 'ipmitool',
                 cipher_suite: int = 17, privilege: str = 'OPERATOR', mac: str = '',
                 broadcast: str = '255.255.255.255', ports: Sequence[int] = (9,),
                 interface: str = '', turn_on: Sequence[str] = (), read: Sequence[str] = (),
                 timeout_s: float = 20.0) -> Driver:
    """``address``, ``user`` and ``password`` are the BMC's. ``transport`` leads to it, with its
    certificate pinned, and is needed for Redfish only. The rest belongs to the kind it names."""
    if kind == 'ipmi':
        return IpmiDriver(runner=runner, network=network, clock=clock, address=address, user=user,
                          password=password, program=program, cipher_suite=cipher_suite,
                          privilege=privilege, timeout_s=timeout_s)
    if kind == 'redfish':
        if transport is None:
            raise BadConfig('The Redfish driver needs a connection to the BMC with a pinned certificate.')
        return RedfishDriver(transport=transport, clock=clock, address=address, user=user,
                             password=password, system=system, timeout_s=timeout_s)
    if kind == 'wol':
        return WakeOnLan(network=network, clock=clock, mac=mac, broadcast=broadcast, ports=ports,
                         interface=interface)
    if kind == 'command':
        return CommandDriver(runner=runner, clock=clock, turn_on=turn_on, read=read,
                             timeout_s=timeout_s)
    raise BadConfig(f'"{kind}" is not a power driver.', f'Choose one of: {", ".join(KINDS)}.')
