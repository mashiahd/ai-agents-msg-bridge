"""Who is really calling. A reverse proxy in front of the app may say so, nobody else is believed."""

import logging
from collections.abc import Collection
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from functions.funcs_tls import TLS_NAME

logger = logging.getLogger(__name__)

CLIENT_HEADER = "X-Forwarded-For"
PROXY_SIGNS = ("X-Forwarded-For", "X-Real-IP", "Forwarded", "Via")
HEALTH_PATHS = frozenset({"/healthz", "/health"})


class BadAddresses(ValueError):
    """Not a list of IP addresses."""


def parse_addresses(text: str) -> tuple[str, ...]:
    """Read IP addresses separated by commas or spaces, in their normal form."""
    found = tuple(dict.fromkeys(_plain(part) for part in text.replace(",", " ").split()))
    if not found or None in found:
        raise BadAddresses(text)
    return found


def trusted_proxies(stored: str, own_address: str) -> tuple[str, ...]:
    """Return the proxies that are believed. Listening on this machine only: whoever connects is our own proxy."""
    listed = parse_addresses(stored) if stored else ()
    try:
        is_loopback = ip_address(own_address).is_loopback
    except ValueError:
        is_loopback = False
    return (*listed, "127.0.0.1", "::1") if is_loopback else listed


def _plain(address: str) -> str | None:
    """Return an address in its normal form, or None when it is not one."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return None
    if "%" in address:  # an IPv6 zone can hold any text, which would end up in the log
        return None
    return str(getattr(parsed, "ipv4_mapped", None) or parsed)


def caller_group(address: str) -> str:
    """Return who counts as one caller: an IPv4 address, or a whole IPv6 /64, which is what one home gets."""
    plain = _plain(address)
    if plain is None:
        return "unknown"
    return str(ip_network((plain, 64), strict=False)) if ":" in plain else plain


def _real_caller(headers: Headers, proxies: Collection[str]) -> str | None:
    """Read the forwarded addresses from the right: each proxy adds one, and a caller can only write the left ones."""
    listed = ",".join(headers.getlist(CLIENT_HEADER)).split(",")
    for part in reversed(listed):
        address = _plain(part.strip())
        if address is None:
            return None
        if address not in proxies:
            return address
    return None


class ProxyMiddleware:
    """Puts the real caller in the scope, and marks health checks that come from this machine.

    `proxies` is read on every request from app.state: the admin can change it.
    """

    def __init__(self, app: ASGIApp, own_address: str) -> None:
        self.app = app
        self._own_address = own_address
        self._own_names = frozenset({own_address, "localhost", "127.0.0.1", "::1", TLS_NAME})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Find the caller, then hand on the request."""
        if scope["type"] in ("http", "websocket"):
            state, headers = scope["app"].state, Headers(scope=scope)
            try:
                host = urlsplit(f"//{headers.get('Host', '')}").hostname
            except ValueError:
                if scope["type"] == "http":
                    await PlainTextResponse("Bad Host", 400)(scope, receive, send)
                else:
                    await send({"type": "websocket.close"})
                return
            peer = _plain(scope["client"][0]) if scope.get("client") else None
            through_proxy = any(name in headers for name in PROXY_SIGNS)
            caller = peer
            if peer in state.proxies:
                caller = _real_caller(headers, state.proxies) or peer
            elif through_proxy:
                scope["state"] = {**scope.get("state", {}), "unknown_proxy": peer}  # noted once a login proves it
            scope["client"] = (caller or "unknown", 0)  # in place: the log reads the route from this same scope
            asks_for_us = host in self._own_names
            if self._is_local(peer) and not through_proxy and asks_for_us and scope["path"] in HEALTH_PATHS:
                scope["state"] = {**scope.get("state", {}), "is_local": True}
        await self.app(scope, receive, send)

    def _is_local(self, peer: str | None) -> bool:
        """Say whether the caller runs on this machine."""
        return peer is not None and (peer == self._own_address or ip_address(peer).is_loopback)
