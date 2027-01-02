#!/usr/bin/env python3
"""Send a magic packet until a port answers, then end. For a client in front of a wake front.

    wake-and-wait.py MAC ADDRESS PORT [--to WHERE]... [--wait SECONDS]

MAC is the hardware address that the wake front of kind "wol" listens for. ADDRESS and PORT are
where the service will answer, for example the Sunshine port 47989 of a game guest. Each --to is a
place the packet is sent to: the broadcast address of the network, or the address of the controller.

Exit status: 0 the port answers, 1 it did not in time.
"""
from __future__ import annotations

import argparse
import socket
import sys
import time
from collections.abc import Callable, Sequence

WOL_PORT = 9
RESEND_S = 20.0
POLL_S = 2.0


def magic_packet(mac: str) -> bytes:
    digits = mac.replace(':', '').replace('-', '')
    if len(digits) != 12:
        raise ValueError(f'{mac} is not a hardware address')
    return b'\xff' * 6 + bytes.fromhex(digits) * 16


def answers(address: str, port: int) -> bool:
    try:
        with socket.create_connection((address, port), timeout=2):
            return True
    except OSError:
        return False


def send(packet: bytes, targets: Sequence[str]) -> None:
    for target in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(packet, (target, WOL_PORT))
        except OSError as problem:       # one way can be missing, for example away from home
            print(f'no packet to {target}: {problem}', file=sys.stderr)


def wait_until_up(probe: Callable[[], bool], wake: Callable[[], None], wait_s: float, *,
                  clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> bool:
    """Asks first, so that a service that is up gets no packet at all."""
    began = clock()
    sent: float | None = None
    while clock() - began < wait_s:
        if probe():
            return True
        if sent is None or clock() - sent >= RESEND_S:
            wake()
            sent = clock()
        sleep(POLL_S)
    return probe()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('mac')
    parser.add_argument('address')
    parser.add_argument('port', type=int)
    parser.add_argument('--to', action='append', default=[], metavar='WHERE',
                        help='where the packet goes; may be given more than once (default: 255.255.255.255)')
    parser.add_argument('--wait', type=float, default=420.0, metavar='SECONDS')
    args = parser.parse_args(argv)
    packet = magic_packet(args.mac)
    targets = args.to or ['255.255.255.255']
    up = wait_until_up(lambda: answers(args.address, args.port), lambda: send(packet, targets), args.wait)
    if not up:
        print(f'{args.address} port {args.port} did not answer within {args.wait:.0f} seconds',
              file=sys.stderr)
    return 0 if up else 1


if __name__ == '__main__':
    raise SystemExit(main())
