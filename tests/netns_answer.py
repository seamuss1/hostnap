"""Runs inside a network namespace, for tests/test_answer_netns.py: the real claim manager and the
real Linux operations against the real kernel, with a verdict that always says the owner is off.

    run CLAIM MANAGEMENT LAN ADDRESS SCOPE    claims, and prints one line of JSON for each note
    release CLAIM MANAGEMENT LAN ADDRESS      takes everything off the claim interface
    probe INTERFACE ADDRESS                   sends the ARP probe of a booting owner
    connect ADDRESS PORT                      prints what a TCP client gets
"""
from __future__ import annotations

import ipaddress
import json
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from hostnap.answer import frames
from hostnap.answer.manager import AnswerTarget, ClaimManager, Note, Verdict
from hostnap.config import AnswerAddress, AnswerConfig
from hostnap.model import HostnapError
from hostnap.system import AFPacketSource, LinuxAnswerNet, ProcessRunner

PORT = 8080          # the one port with a listener behind the claimed address
GUEST = 4001


class Monotonic:
    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> float:
        return time.time()


class OneListener:
    """What the fronts are to the manager: a listener that opens on a claimed address and says
    one line to whoever connects."""

    def __init__(self) -> None:
        self._sockets: dict[str, socket.socket] = {}

    def bind(self, address: str) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((address, PORT))
        listener.listen(8)
        self._sockets[address] = listener
        threading.Thread(target=self._serve, args=(listener,), daemon=True).start()

    def unbind(self, address: str) -> None:
        listener = self._sockets.pop(address, None)
        if listener is not None:
            listener.close()

    @staticmethod
    def _serve(listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with client:
                client.sendall(b'asleep\n')


def say(notes: list[Note]) -> None:
    for note in notes:
        print(json.dumps({'cause': note.cause, 'text': note.text, 'detail': note.detail}), flush=True)


def net_of(claim: str, management: str, lan: str, address: str, guest: int | None) -> LinuxAnswerNet:
    config = AnswerConfig(interface=claim, management=management, lan_cidr=ipaddress.ip_network(lan),
                          table=2070, addresses=(AnswerAddress(address=address, guest=guest),))
    return LinuxAnswerNet(config, ProcessRunner())


def run(claim: str, management: str, lan: str, address: str, scope: str) -> int:
    guest = GUEST if scope == 'guest' else None
    net = net_of(claim, management, lan, address, guest)
    manager = ClaimManager([AnswerTarget(address, guest=guest)], net, Monotonic(), OneListener())  # type: ignore[arg-type]
    started = manager.start()
    say(started)
    if any('claims nothing' in note.text for note in started):
        return 3

    def capture() -> None:
        while True:
            frame = net.recv(0.5)
            ethernet = frames.parse_ethernet(frame) if frame is not None else None
            if ethernet is None:
                continue
            notes: list[Note] = []
            if ethernet.ethertype == frames.ETHERTYPE_ARP:
                arp = frames.parse_arp(ethernet.payload)
                notes += manager.on_arp(arp) if arp is not None else []
            elif ethernet.ethertype == frames.ETHERTYPE_IPV4:
                ip = frames.parse_ipv4(ethernet.payload)
                notes += manager.on_ipv4(ethernet.src, ip) if ip is not None else []
            say(notes)

    threading.Thread(target=capture, daemon=True).start()
    while True:
        say(manager.tick({address: Verdict(True, scope, '')}))
        time.sleep(0.1)


def release(claim: str, management: str, lan: str, address: str) -> int:
    net_of(claim, management, lan, address, None).remove_all()
    print(json.dumps({'cause': 'released-all'}), flush=True)
    return 0


def probe(interface: str, address: str) -> int:
    """What a machine sends before it uses its address: who has it, asked from no address."""
    mac = Path(f'/sys/class/net/{interface}/address').read_text(encoding='ascii').strip()
    source = AFPacketSource(interface)
    source.send(frames.ethernet(frames.BROADCAST, mac, frames.ETHERTYPE_ARP,
                                frames.probe_frame(mac, address)))
    source.close()
    return 0


def connect(address: str, port: str) -> int:
    try:
        with socket.create_connection((address, int(port)), timeout=4.0) as client:
            client.settimeout(4.0)
            print('said ' + client.recv(64).decode('ascii', 'replace').strip(), flush=True)
    except ConnectionRefusedError:
        print('refused', flush=True)
    except OSError as error:
        print(f'nothing ({error.strerror or error})', flush=True)
    return 0


if __name__ == '__main__':
    try:
        acts = {'run': run, 'release': release, 'probe': probe, 'connect': connect}
        sys.exit(acts[sys.argv[1]](*sys.argv[2:]))
    except HostnapError as error:
        print(json.dumps({'cause': 'error', 'text': str(error)}), flush=True)
        sys.exit(1)
