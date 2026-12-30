"""Fails if a file names an address that might belong to somebody.

    python3 packaging/ci/check_addresses.py [FOLDER]

Examples, tests and documents may use only what is set aside for documentation: 192.0.2.0/24,
198.51.100.0/24, 203.0.113.0/24, 2001:db8::/32, 00:00:5E:00:53:xx, example.org and the like. Someone
who copies an example must not end up at a stranger's machine, and nobody's own network belongs here.
"""
from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from ipaddress import AddressValueError, IPv4Address, IPv4Network, IPv6Address, IPv6Network
from pathlib import Path

FOLDERS = ('.github', 'docs', 'examples', 'packaging', 'src', 'tests')
SKIPPED = {'.png', '.pem', '.pyc'}

NETWORKS = tuple(IPv4Network(one) for one in (
    '192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', '127.0.0.0/8'))
# They stand for "every address", or name a whole kind of network, and are no machine.
NO_MACHINES = {IPv4Address(one) for one in (
    '0.0.0.0', '255.255.255.255', '10.0.0.0', '172.16.0.0', '192.168.0.0', '169.254.0.0', '192.0.0.0',
    '224.0.0.0', '240.0.0.0')}
# fe80::/10 is only valid within one cable, so it names nobody either.
NETWORKS_6 = tuple(IPv6Network(one) for one in (
    '2001:db8::/32', '::1/128', '::/128', '::ffff:0:0/96', 'fe80::/10'))
NO_MACHINES_6 = {IPv6Address(one) for one in ('fc00::', 'ff00::')}
CARDS = re.compile(r'0[01]:00:5e:00:53:|(00:){5}00|(ff:){5}ff')
# GitHub makes an address at users.noreply.github.com for an account: the maintainer of the package has
# one. Mail to it reaches nobody.
MAIL_DOMAINS = re.compile(
    r'(^|\.)(example|example\.(org|com|net)|invalid|test|localhost|users\.noreply\.github\.com)$')

ADDRESS = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\w)')
ADDRESS_6 = re.compile(r'(?<![\w:.])[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])', re.IGNORECASE)
CARD = re.compile(r'(?<![\w:])(?:[0-9a-f]{2}:){5}[0-9a-f]{2}(?![\w:])', re.IGNORECASE)
# "Members@odata.count" is not mail but a word of Redfish.
MAIL = re.compile(r'(?<![\w.+-])[\w.+-]+@(?!odata\.|Redfish\.)([\w-]+(?:\.[\w-]+)*\.[a-z]{2,})\b',
                  re.IGNORECASE)


def problems(text: str) -> Iterator[str]:
    """Every address in the text that is not one for documentation."""
    for found in ADDRESS.finditer(text):
        try:
            address = IPv4Address(found[0])
        except AddressValueError:
            continue
        if address not in NO_MACHINES and not any(address in network for network in NETWORKS):
            yield found[0]
    for found in ADDRESS_6.finditer(text):
        try:
            address_6 = IPv6Address(found[0])
        except AddressValueError:
            continue
        if address_6 not in NO_MACHINES_6 and not any(address_6 in network for network in NETWORKS_6):
            yield found[0]
    for found in CARD.finditer(text):
        if not CARDS.match(found[0].lower()):
            yield found[0]
    for found in MAIL.finditer(text):
        if not MAIL_DOMAINS.search(found[1].lower()):
            yield found[0]


def files(root: Path) -> Iterator[Path]:
    yield from (path for path in sorted(root.iterdir()) if path.is_file())
    for folder in FOLDERS:
        yield from (path for path in sorted((root / folder).rglob('*'))
                    if path.is_file() and '__pycache__' not in path.parts)


def main(root: Path) -> int:
    count = 0
    for path in files(root):
        if path.suffix in SKIPPED:
            continue
        for number, line in enumerate(path.read_text(encoding='utf-8', errors='replace').splitlines(), 1):
            for found in problems(line):
                count += 1
                print(f'{path.relative_to(root)}:{number}: {found} is not an address for documentation')
    return 1 if count else 0


if __name__ == '__main__':
    raise SystemExit(main(Path(sys.argv[1] if len(sys.argv) > 1 else '.').resolve()))
