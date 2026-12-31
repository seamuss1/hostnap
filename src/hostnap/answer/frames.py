"""The frames the answerer reads and sends: Ethernet, ARP as RFC 5227 reads it, and IPv4.

Pure ``struct`` code. Nothing here touches a socket; the ``AnswerNet`` port moves the bytes.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from ipaddress import IPv4Address

ETHERTYPE_ARP = 0x0806
ETHERTYPE_IPV4 = 0x0800

ARP_REQUEST = 1
ARP_REPLY = 2

BROADCAST = 'ff:ff:ff:ff:ff:ff'
ZERO = '00:00:00:00:00:00'

# The kinds of an ARP message, as the rules of the answerer tell them apart.
PROBE, ANNOUNCE, WHO_HAS, REPLY, GRATUITOUS = (
    'probe', 'announce', 'who-has', 'reply', 'gratuitous')


@dataclass(frozen=True)
class Arp:
    """One ARP message. ``kind`` is one of the five names above."""
    kind: str
    oper: int
    sender_mac: str
    sender_ip: str
    target_mac: str
    target_ip: str


@dataclass(frozen=True)
class Ethernet:
    dst: str
    src: str
    ethertype: int
    payload: bytes


@dataclass(frozen=True)
class Ipv4:
    src: str
    dst: str
    proto: int
    payload: bytes


def _mac(raw: bytes) -> str:
    return ':'.join(f'{byte:02x}' for byte in raw)


def _mac_bytes(text: str) -> bytes:
    parts = text.split(':')
    if len(parts) != 6:
        raise ValueError(f'{text!r} is not a MAC address')
    return bytes(int(part, 16) for part in parts)


def _ip(raw: bytes) -> str:
    return str(IPv4Address(raw))


def _ip_bytes(text: str) -> bytes:
    return IPv4Address(text).packed


def parse_arp(message: bytes) -> Arp | None:
    """The ARP message, or None when the bytes are too short or not ARP. The kind follows the
    message: a probe sends from 0.0.0.0, an announce has sender and target equal, a who-has asks
    for another address, and a gratuitous one announces the sender's own."""
    if len(message) < 28:
        return None
    htype, ptype, hlen, plen, oper = struct.unpack('!HHBBH', message[:8])
    if htype != 1 or ptype != ETHERTYPE_IPV4 or hlen != 6 or plen != 4:
        return None
    sender_mac, sender_ip, target_mac, target_ip = struct.unpack('!6s4s6s4s', message[8:28])
    arp = Arp(_kind(oper, _ip(sender_ip), _ip(target_ip)), oper, _mac(sender_mac), _ip(sender_ip),
              _mac(target_mac), _ip(target_ip))
    return arp


def _kind(oper: int, sender_ip: str, target_ip: str) -> str:
    if sender_ip == '0.0.0.0':
        return PROBE
    if oper == ARP_REPLY:
        return ANNOUNCE if sender_ip == target_ip else REPLY
    return GRATUITOUS if sender_ip == target_ip else WHO_HAS


def parse_ethernet(frame: bytes) -> Ethernet | None:
    """The Ethernet frame, or None when it is too short. The payload keeps its own bytes."""
    if len(frame) < 14:
        return None
    dst, src, ethertype = struct.unpack('!6s6sH', frame[:14])
    return Ethernet(_mac(dst), _mac(src), ethertype, frame[14:])


def parse_ipv4(datagram: bytes) -> Ipv4 | None:
    """The IPv4 header and its payload, or None when the datagram is broken or not IPv4."""
    if len(datagram) < 20:
        return None
    first = datagram[0]
    if first >> 4 != 4:
        return None
    length = first & 0x0F
    if length < 5 or len(datagram) < length * 4:
        return None
    total, = struct.unpack('!H', datagram[2:4])
    if total < length * 4 or len(datagram) < total:
        return None
    proto = datagram[9]
    src, dst = struct.unpack('!4s4s', datagram[12:20])
    return Ipv4(_ip(src), _ip(dst), proto, datagram[length * 4:])


# --- Building frames. The claim interface's MAC is the source of all of them. ---

def arp_frame(sender_mac: str, sender_ip: str, target_ip: str, oper: int, *,
              target_mac: str = BROADCAST) -> bytes:
    """One ARP message as bytes, without the Ethernet header."""
    return struct.pack('!HHBBH6s4s6s4s', 1, ETHERTYPE_IPV4, 6, 4, oper,
                       _mac_bytes(sender_mac), _ip_bytes(sender_ip),
                       _mac_bytes(target_mac), _ip_bytes(target_ip))


def probe_frame(claim_mac: str, address: str) -> bytes:
    """The RFC 5227 probe: sent from 0.0.0.0 for the address under test."""
    return arp_frame(claim_mac, '0.0.0.0', address, ARP_REQUEST)


def announce_frame(claim_mac: str, address: str) -> bytes:
    """The RFC 5227 announce: sender and target both are the claimed address."""
    return arp_frame(claim_mac, address, address, ARP_REPLY)


def reply_frame(claim_mac: str, address: str, asker_mac: str, asker_ip: str) -> bytes:
    """The answer to a who-has, unicast to the asker."""
    return arp_frame(claim_mac, address, asker_ip, ARP_REPLY, target_mac=asker_mac)


def ethernet(dst: str, src: str, ethertype: int, payload: bytes) -> bytes:
    return struct.pack('!6s6sH', _mac_bytes(dst), _mac_bytes(src), ethertype) + payload
