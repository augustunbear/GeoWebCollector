"""Target validation used before delegation and before accepting evidence."""
import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Sequence
from urllib.parse import urlsplit

from ..models import Status

Resolver = Callable[[str], Awaitable[Sequence[str]]]
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PRIVATE_SUFFIXES = {"localhost", "local", "internal", "lan", "home", "corp", "onion", "test",
                     "example", "invalid", "alt", "arpa"}


def target_origin(url: str) -> tuple[str, str]:
    """Return canonical origin and DNS name for an eligible public URL."""
    if len(url) > 2048 or any(
        c.isspace() or not 33 <= ord(c) <= 126 or c in "\\?#" for c in url
    ):
        raise ValueError("invalid target URL characters")
    parts = urlsplit(url)
    host = parts.hostname or ""
    labels = host.split(".")
    ports = {"http": 80, "https": 443}
    if (
        parts.scheme not in ports or parts.port not in (None, ports[parts.scheme])
        or parts.username is not None or len(host) > 253 or len(labels) < 2
        or labels[-1] in _PRIVATE_SUFFIXES or not labels[-1][0:1].isalpha()
        or not all(_LABEL.fullmatch(label) for label in labels)
    ):
        raise ValueError("invalid target origin")
    return f"{parts.scheme}://{host}", host


async def system_resolver(host: str) -> list[str]:
    """Resolve public target DNS asynchronously through the system resolver."""
    records = await asyncio.get_running_loop().getaddrinfo(
        host, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM,
    )
    return [record[4][0] for record in records]


def _globally_routable(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and (
        ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local
        or ip in ipaddress.ip_network("64:ff9b::/96")
        or ip in ipaddress.ip_network("64:ff9b:1::/48")
    ):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def target_status(url: str, origins: set[str], resolver: Resolver) -> Status:
    """Check syntax, grant scope, and every observed A/AAAA address."""
    try:
        origin, host = target_origin(url)
        if origin not in origins:
            return Status.unauthorized
        addresses = await resolver(host)
        if not addresses:
            return Status.unavailable
        return Status.ok if all(map(_globally_routable, addresses)) else Status.invalid_input
    except (ValueError, UnicodeError):
        return Status.invalid_input
    except OSError:
        return Status.unavailable
