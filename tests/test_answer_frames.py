"""The frames of the answerer: Ethernet, ARP as RFC 5227 reads it, and IPv4. The bytes that go over
the wire must be the bytes that come back, and a broken frame must be nothing, never a guess."""
from __future__ import annotations

import random
import struct
import unittest

from hostnap.answer import frames

CLAIM = '00:00:5e:00:53:fe'
OWNER = '00:00:5e:00:53:01'
ADDRESS = '192.0.2.41'
ASKER_IP = '192.0.2.99'


class TheFiveKinds(unittest.TestCase):
    """RFC 5227 tells a probe, an announce, a who-has, a reply and a gratuitous apart, and so does
    ``parse_arp``: from the sender, the target and the operation."""

    def arp(self, oper: int, sender_mac: str, sender_ip: str, target_ip: str) -> frames.Arp:
        message = frames.arp_frame(sender_mac, sender_ip, target_ip, oper)
        parsed = frames.parse_arp(message)
        assert parsed is not None
        return parsed

    def test_a_probe_sends_from_nowhere(self) -> None:
        arp = self.arp(frames.ARP_REQUEST, CLAIM, '0.0.0.0', ADDRESS)
        self.assertEqual((arp.kind, arp.oper, arp.sender_ip, arp.target_ip),
                         (frames.PROBE, frames.ARP_REQUEST, '0.0.0.0', ADDRESS))

    def test_an_announce_has_sender_and_target_equal(self) -> None:
        arp = self.arp(frames.ARP_REPLY, CLAIM, ADDRESS, ADDRESS)
        self.assertEqual((arp.kind, arp.oper), (frames.ANNOUNCE, frames.ARP_REPLY))

    def test_a_who_has_asks_for_another_address(self) -> None:
        arp = self.arp(frames.ARP_REQUEST, OWNER, ASKER_IP, ADDRESS)
        self.assertEqual((arp.kind, arp.oper, arp.sender_ip, arp.target_ip),
                         (frames.WHO_HAS, frames.ARP_REQUEST, ASKER_IP, ADDRESS))

    def test_a_reply_comes_from_another_machine(self) -> None:
        arp = self.arp(frames.ARP_REPLY, OWNER, ADDRESS, ASKER_IP)
        self.assertEqual((arp.kind, arp.oper, arp.sender_mac), (frames.REPLY, frames.ARP_REPLY, OWNER))

    def test_a_gratuitous_announce_is_a_request_with_sender_and_target_equal(self) -> None:
        arp = self.arp(frames.ARP_REQUEST, OWNER, ADDRESS, ADDRESS)
        self.assertEqual((arp.kind, arp.oper), (frames.GRATUITOUS, frames.ARP_REQUEST))


class BrokenBytes(unittest.TestCase):
    def test_no_bytes_from_the_wire_raise_anything(self) -> None:
        """One frame that raised would end the capture, and with it every claim."""
        chance = random.Random(207)
        header = struct.pack('!BBHHHBBH4s4s', 0x46, 0, 28, 1, 0, 64, 6, 0, bytes(4), bytes(4)) + b'\0' * 4
        whole = [frames.probe_frame(CLAIM, ADDRESS), frames.reply_frame(CLAIM, ADDRESS, OWNER, ASKER_IP),
                 header + b'tail', frames.ethernet(OWNER, CLAIM, frames.ETHERTYPE_IPV4, header)]
        for _ in range(3000):
            data = bytearray(chance.choice(whole))
            for _ in range(chance.randint(0, 8)):
                data[chance.randrange(len(data))] = chance.randrange(256)
            cut = bytes(data[:chance.randint(0, len(data))])
            for parse in (frames.parse_ethernet, frames.parse_arp, frames.parse_ipv4):
                for one in (bytes(data), cut):
                    try:
                        parse(one)
                    except Exception as error:
                        self.fail(f'{parse.__name__} raised {error!r} for {one.hex()}')

    def test_a_short_arp_is_no_arp(self) -> None:
        self.assertIsNone(frames.parse_arp(frames.arp_frame(CLAIM, '0.0.0.0', ADDRESS, 1)[:27]))

    def test_an_arp_of_another_kind_is_no_arp(self) -> None:
        message = struct.pack('!HHBBH', 6, frames.ETHERTYPE_IPV4, 6, 4, 1)   # htype 6 is not Ethernet
        self.assertIsNone(frames.parse_arp(message + b'\0' * 20))

    def test_a_short_ethernet_frame_is_no_frame(self) -> None:
        self.assertIsNone(frames.parse_ethernet(b'\xff' * 13))

    def test_a_short_datagram_is_no_datagram(self) -> None:
        self.assertIsNone(frames.parse_ipv4(b'\x45' + b'\0' * 19))

    def test_a_version_that_is_not_four_is_no_datagram(self) -> None:
        self.assertIsNone(frames.parse_ipv4(b'\x60' + b'\0' * 19))

    def test_a_header_that_is_shorter_than_its_own_length_is_no_datagram(self) -> None:
        self.assertIsNone(frames.parse_ipv4(b'\x44' + b'\0' * 19))   # 4 words is less than a header

    def test_a_datagram_that_is_cut_is_no_datagram(self) -> None:
        self.assertIsNone(frames.parse_ipv4(b'\x45\0' + b'\0' * 10))   # says 20 words, has 12 bytes

    def test_a_datagram_that_claims_more_than_it_carries_is_no_datagram(self) -> None:
        datagram = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 40, 1, 0, 64, 6, 0,
                               bytes([192, 0, 2, 99]), bytes([192, 0, 2, 41]))
        self.assertIsNone(frames.parse_ipv4(datagram))   # says 40 bytes, carries 20

    def test_a_padding_frame_still_parses(self) -> None:
        header = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 24, 1, 0, 64, 6, 0,
                             bytes([192, 0, 2, 99]), bytes([192, 0, 2, 41]))
        parsed = frames.parse_ipv4(header + b'tail' + b'\0' * 26)   # Ethernet pads to 60 bytes
        assert parsed is not None
        self.assertEqual(parsed.payload, b'tail' + b'\0' * 26)


class RoundTrips(unittest.TestCase):
    def test_an_ethernet_frame_keeps_its_words(self) -> None:
        frame = frames.ethernet(frames.BROADCAST, CLAIM, frames.ETHERTYPE_ARP, b'payload')
        parsed = frames.parse_ethernet(frame)
        assert parsed is not None
        self.assertEqual((parsed.dst, parsed.src, parsed.ethertype, parsed.payload),
                         (frames.BROADCAST, CLAIM, frames.ETHERTYPE_ARP, b'payload'))

    def test_a_probe_frame_reads_back_as_a_probe(self) -> None:
        arp = frames.parse_arp(frames.probe_frame(CLAIM, ADDRESS))
        assert arp is not None
        self.assertEqual((arp.kind, arp.sender_ip, arp.target_ip), (frames.PROBE, '0.0.0.0', ADDRESS))

    def test_an_announce_frame_reads_back_as_an_announce(self) -> None:
        arp = frames.parse_arp(frames.announce_frame(CLAIM, ADDRESS))
        assert arp is not None
        self.assertEqual(arp.kind, frames.ANNOUNCE)

    def test_a_reply_is_unicast_to_the_asker(self) -> None:
        message = frames.reply_frame(CLAIM, ADDRESS, OWNER, ASKER_IP)
        arp = frames.parse_arp(message)
        assert arp is not None
        self.assertEqual((arp.kind, arp.target_mac, arp.target_ip, arp.sender_mac),
                         (frames.REPLY, OWNER, ASKER_IP, CLAIM))

    def test_an_ipv4_datagram_keeps_its_words(self) -> None:
        header = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 24, 1, 0, 64, 6, 0,
                             bytes([192, 0, 2, 99]), bytes([192, 0, 2, 41]))
        parsed = frames.parse_ipv4(header + b'tail')
        assert parsed is not None
        self.assertEqual((parsed.src, parsed.dst, parsed.proto, parsed.payload),
                         ('192.0.2.99', '192.0.2.41', 6, b'tail'))

    def test_a_datagram_with_options_keeps_its_payload(self) -> None:
        payload = b'four words of option and payload'
        header = struct.pack('!BBHHHBBH4s4s', 0x46, 0, 24 + len(payload), 1, 0, 64, 17, 0,
                             bytes([192, 0, 2, 99]), bytes([192, 0, 2, 41])) + b'\0' * 4
        parsed = frames.parse_ipv4(header + payload)
        assert parsed is not None
        self.assertEqual(parsed.payload, payload)


class Words(unittest.TestCase):
    def test_a_mac_of_any_case_is_accepted(self) -> None:
        frame = frames.ethernet('00:00:5E:00:53:01', CLAIM, frames.ETHERTYPE_ARP, b'')
        parsed = frames.parse_ethernet(frame)
        assert parsed is not None
        self.assertEqual(parsed.dst, '00:00:5e:00:53:01')

    def test_a_mac_of_the_wrong_length_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            frames._mac_bytes('00:00:5e:00:53')

    def test_an_address_that_is_not_one_is_refused_by_the_builder(self) -> None:
        with self.assertRaises(ValueError):
            frames.probe_frame(CLAIM, 'not an address')


if __name__ == '__main__':
    unittest.main()
