"""The client address for rate limiting and logs (RFC 0012).

uvicorn runs with `--no-proxy-headers`, so `request.client` is always the TCP
peer. Only a peer in TRUSTED_PROXIES may name the client in X-Forwarded-For.
"""
import ipaddress
import logging

from .config import get_settings

logger = logging.getLogger(__name__)
_warned: set[str] = set()  # one-time warnings per process

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse(value: str) -> IPAddress | None:
    """The address, IPv4-mapped IPv6 unwrapped; None when `value` is not exactly an IP address."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _warn_once(key: str, message: str, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def client_ip(request) -> str:
    """Client address for rate limiting and logs (ASVS v5.0.0-4.1.3).

    The TCP peer, unless the peer is in TRUSTED_PROXIES and sends
    X-Forwarded-For: then the right-most entry that is not a trusted proxy,
    or the left-most entry when all are trusted. Any entry that is not an IP
    address makes the whole header count as absent (peer address).
    """
    if request.client is None:
        return "unknown"
    peer = _parse(request.client.host)
    if peer is None:
        return request.client.host  # e.g. Starlette's TestClient: "testclient"
    if not request.headers.get("x-forwarded-for"):
        return str(peer)
    trusted = get_settings().trusted_proxy_networks
    if not any(peer in net for net in trusted):
        _warn_once("untrusted", "Ignoring X-Forwarded-For from %s: not in TRUSTED_PROXIES", peer)
        return str(peer)
    # Every header line, in order (RFC 9110 5.3).
    entries = [e.strip() for v in request.headers.getlist("x-forwarded-for") for e in v.split(",")]
    addresses = [_parse(e) for e in entries]
    if None in addresses:
        _warn_once("malformed", "X-Forwarded-For from a trusted proxy holds an entry that is not an IP address; "
                                "using the proxy address")
        return str(peer)
    for address in reversed(addresses):
        if not any(address in net for net in trusted):
            return str(address)
    return str(addresses[0])
