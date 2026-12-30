"""The simulated Proxmox cluster as machines in a real network. Runs in the container "cluster".

Each machine has its documentation address on the network card for as long as it is on: the kernel
answers a ping for it, and nobody does when it is off. The certificates are made anew each time: one
authority for the members of the cluster, as Proxmox makes it, and one of its own for the BMC.
"""
from __future__ import annotations

import argparse
import secrets
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

from hostnap.sim.controller import simulate
from hostnap.sim.labs import small_lab, standalone_lab
from hostnap.sim.pve import Token
from hostnap.sim.servers import SimulatedLab

NETWORK, OWN_ADDRESS = '192.0.2', '192.0.2.250/24'
CONTROL = ('127.0.0.1', 8099)       # reached with "docker exec", so from no machine of the lab
FOLDER = Path('/lab')


def run(*argv: str) -> None:
    subprocess.run(argv, check=True, capture_output=True, text=True)


def place(address: str, here: bool) -> None:
    run('ip', 'address', 'add' if here else 'del', f'{address}/32', 'dev', 'eth0')


def certificate(name: str, *options: str) -> Path:
    """Key and certificate in one file, as the server reads them."""
    made = FOLDER / f'{name}.pem'
    run('openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes',
        '-days', '30', '-subj', f'/CN={name}', '-keyout', str(FOLDER / f'{name}.key'),
        '-out', str(FOLDER / f'{name}.crt'), *options)
    made.write_text((FOLDER / f'{name}.key').read_text() + (FOLDER / f'{name}.crt').read_text())
    return made


def certificates() -> dict[str, Path]:
    certificate('authority', '-addext', 'basicConstraints=critical,CA:TRUE')
    signed = ('-CA', str(FOLDER / 'authority.crt'), '-CAkey', str(FOLDER / 'authority.key'),
              '-addext', 'basicConstraints=critical,CA:FALSE')
    certificate('stranger', '-addext', f'subjectAltName=IP:{NETWORK}.10,IP:{NETWORK}.20')
    return {'pve': certificate('atlas', *signed, '-addext', f'subjectAltName=IP:{NETWORK}.10'),
            'host': certificate('titan', *signed, '-addext', f'subjectAltName=IP:{NETWORK}.20'),
            'redfish': certificate('bmc')}


def main() -> None:
    parser = argparse.ArgumentParser(description='Run the simulated cluster on the network card eth0.')
    parser.add_argument('--standalone', action='store_true', help='one host with a watt meter, no BMC')
    parser.add_argument('--speed', type=float, default=10.0)
    chosen = parser.parse_args()

    build = standalone_lab if chosen.standalone else small_lab
    world = build(start=time.time(), speed=chosen.speed)
    if world.bmc is None or world.plug is None:
        raise SystemExit('the ready-made worlds have changed')
    world.bmc.password, world.plug.password = secrets.token_hex(12), secrets.token_hex(12)
    if chosen.standalone:       # each lab has only what its hostnap is going to use
        world.bmc = None
    else:
        world.plug = None
    simulation = simulate(world, tokens=[Token(secret=str(uuid.uuid4()))])

    made = certificates()
    if chosen.standalone:       # the host itself is the member that is asked
        made['pve'] = made.pop('host')
    run('ip', 'address', 'flush', 'dev', 'eth0')
    run('ip', 'address', 'add', OWN_ADDRESS, 'broadcast', '+', 'dev', 'eth0')
    lab = SimulatedLab(world, prefix=NETWORK, control=CONTROL, simulation=simulation, place=place,
                       certificates=made)
    lab.start()
    finished = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: finished.set())
    finished.wait()


if __name__ == '__main__':
    main()
