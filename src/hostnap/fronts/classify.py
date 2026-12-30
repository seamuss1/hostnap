"""What shows that somebody wants the service, and what is only noise.

Whatever is not known to be a person's wish is passive: it never wakes the host. A wrong
"passive" costs a click on the starting page; a wrong "wake" switches a server on at night, again
and again.

While the host is awake, what would have woken it counts as use, however short it was. Of the rest
only a connection that stays open longer than any poll does, such as an upload or a film, and only
if it is not noise by its nature (``is_work``).
"""
from __future__ import annotations

import re
from collections.abc import Collection
from enum import StrEnum
from urllib.parse import urlsplit

from .message import Request


class Verdict(StrEnum):
    WAKE = 'wake'
    PASSIVE = 'passive'
    FOREIGN = 'foreign'      # the page of another site asks, through its visitor's browser


# Addresses that monitors, load balancers and pages in the background ask for, whatever they
# claim to accept.
_BACKGROUND = re.compile(
    r"""/(?: (?:[^/]+/)* (?: health(?:z|check|-check)? | healthy | livez | liveness | readyz? | readiness
                           | ping | status | metrics | heartbeat | version )
         | (?:api|assets|static|socket\.io|\.well-known) (?:/.*)?
         | .*\.(?: js|mjs|css|map|json|xml|txt|ico|png|jpe?g|gif|svg|webp|avif|woff2?|ttf|webmanifest|wasm )
         )/?""", re.VERBOSE | re.IGNORECASE)


def judge(request: Request, wake_paths: Collection[tuple[str, str]] = ()) -> Verdict:
    """``wake_paths`` are the owner's own additions, as method and path."""
    if _is_foreign(request):
        return Verdict.FOREIGN
    if _is_ahead_of_time(request):
        return Verdict.PASSIVE
    if (request.method, request.path) in wake_paths:
        return Verdict.WAKE
    if request.method != 'GET' or request.websocket or _BACKGROUND.fullmatch(request.path):
        return Verdict.PASSIVE
    return Verdict.WAKE if _opens_a_page(request) else Verdict.PASSIVE


def is_work(request: Request) -> bool:
    """Is this use if it takes long? Not what monitors, loading pages and other sites send, however
    long it takes. Most of the rest is over in a moment and shows nothing; the caller measures."""
    if _is_foreign(request) or _is_ahead_of_time(request):
        return False
    if request.method == 'GET':
        return not _BACKGROUND.fullmatch(request.path)
    return request.method not in ('HEAD', 'OPTIONS')


def wants_page(request: Request) -> bool:
    """Will a person see the answer in a browser?"""
    return (request.method == 'GET' and 'text/html' in request.get('accept').lower()
            and request.get('sec-fetch-mode').lower() in ('', 'navigate'))


def is_own_site(request: Request) -> bool:
    """Not sent by the page of another site. Browsers say so in Sec-Fetch-Site, which no page can
    forge, but leave it out on plain http in a local network. There, Origin tells."""
    site = request.get('sec-fetch-site').lower()
    if site:
        return site in ('same-origin', 'same-site', 'none')
    origin = request.get('origin')
    try:
        return not origin or urlsplit(origin.lower()).netloc == request.get('host').lower() != ''
    except ValueError:       # no browser sends such a thing
        return False


def _is_foreign(request: Request) -> bool:
    if is_own_site(request):
        return False
    # Somebody who clicks on a link, for example on a dashboard, wants the service. The browser
    # vouches for the click; a page that sends its visitor here by itself does not get this mark.
    clicked = (request.method == 'GET' and request.get('sec-fetch-user') == '?1'
               and request.get('sec-fetch-mode').lower() == 'navigate'
               and request.get('sec-fetch-dest').lower() == 'document')
    return not clicked


def _is_ahead_of_time(request: Request) -> bool:
    """A browser loads the page in case somebody opens it later."""
    purpose = ' '.join(request.get(name).lower() for name in ('sec-purpose', 'purpose', 'x-moz'))
    return 'prefetch' in purpose or 'prerender' in purpose or 'preview' in purpose


def _opens_a_page(request: Request) -> bool:
    if not wants_page(request):
        return False
    if request.get('sec-fetch-mode'):
        return request.get('sec-fetch-dest').lower() in ('', 'document')
    # Monitors accept HTML too, but say who they are.
    agent = request.get('user-agent').lower()
    return agent.startswith('mozilla/') and 'compatible;' not in agent


# -- the first message on a TCP connection --

MAX_FIRST_MESSAGE = 5 + 16 * 1024 + 256     # the longest TLS record


def first_message(rule: str, data: bytes) -> bool | None:
    """Has the client shown what it wants? None if more must be read to tell."""
    if rule == 'connect':
        return True
    if not data:
        return None
    if rule == 'rdp':
        return _is_rdp_request(data)
    if rule == 'tls':
        return _is_client_hello(data)
    return True


def _is_rdp_request(data: bytes) -> bool | None:
    """A complete X.224 connection request that carries a negotiation request, as every client of
    the last twenty years sends it and no scanner that only looks for a listener does."""
    if not b'\x03\x00'.startswith(data[:2]):
        return False
    if len(data) < 4:
        return None
    length = int.from_bytes(data[2:4], 'big')
    if not 19 <= length <= 1024:
        return False
    if len(data) < length:
        return None
    rest = data[11:length]
    if rest[0] != 1:                              # a cookie or routing token comes first
        rest = rest.partition(b'\r\n')[2]
    return (data[4] == length - 5 and data[5] == 0xE0
            and len(rest) >= 8 and rest[0] == 1 and rest[2:4] == b'\x08\x00')


def _is_client_hello(data: bytes) -> bool | None:
    if data[0] != 0x16 or data[1:2] not in (b'', b'\x03'):
        return False
    if len(data) < 5:
        return None
    length = int.from_bytes(data[3:5], 'big')
    if not 4 <= length <= 16 * 1024:
        return False
    if len(data) > 5 and data[5] != 1:
        return False
    return True if len(data) >= 5 + length else None


# -- magic packets --

def magic_mac(packet: bytes) -> str | None:
    """The address a magic packet is for, or None if it is not a whole one. Behind the sixteen
    repetitions there may be a password of 4 or 6 bytes, which means nothing here."""
    mac = packet[6:12]
    if len(packet) not in (102, 106, 108) or packet[:102] != b'\xff' * 6 + mac * 16:
        return None
    return mac.hex(':')
