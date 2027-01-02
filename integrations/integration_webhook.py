"""The admin's own webhook: outbound alerts."""

import asyncio
import ipaddress
import logging
import socket
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx2

from integrations.integration_http import post_with_retries
from models.alerts import Alert, SendResult

logger = logging.getLogger(__name__)

TIME_ZONE = ZoneInfo("Asia/Jerusalem")
SECRET_HEADER = "X-Alert-Secret"
APP_NAME = "ai-agents-msg-bridge"
MAX_URL = 2000


def is_webhook_url(url: str) -> bool:
    """Say whether this is an https URL that alerts could go to. Where it leads is checked when sending."""
    if not 0 < len(url) <= MAX_URL or not all("!" <= char <= "~" for char in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
        host = httpx2.URL(url).host  # the host that would really be called
    except (ValueError, httpx2.InvalidURL):
        return False
    if parts.scheme != "https" or "@" in parts.netloc or port == 0 or not parts.hostname or not host:
        return False
    return not _is_forbidden_address(host)


def _is_forbidden_address(host: str) -> bool:
    """Say whether a host is written as a link-local, unspecified or multicast IP. Names are not looked up."""
    host = host.rstrip(".")
    try:
        address = ipaddress.ip_address(socket.inet_aton(host))  # every IPv4 spelling the OS accepts
    except OSError:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
    return _is_never_allowed(address)


def _is_never_allowed(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Say whether no alert may go there, whatever the admin allows. Cloud servers keep secrets on link-local ones."""
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_link_local or address.is_unspecified or address.is_multicast


async def _check_target(url: str, allow_private: bool) -> SendResult | None:
    """Look up where the URL leads. None: fine."""
    parts = httpx2.URL(url)
    try:
        found = await asyncio.get_running_loop().getaddrinfo(parts.host, parts.port or 443, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(entry[4][0].partition("%")[0]) for entry in found]
    except (OSError, UnicodeError, ValueError):
        return SendResult.UNREACHABLE
    if any(_is_never_allowed(address) for address in addresses):
        return SendResult.REFUSED
    is_public = all((getattr(address, "ipv4_mapped", None) or address).is_global for address in addresses)
    return None if is_public or allow_private else SendResult.PRIVATE_ADDRESS


async def send_webhook(
    client: httpx2.AsyncClient, url: str, secret: str | None, allow_private: bool, alert: Alert
) -> SendResult:
    """Post one alert as JSON. The secret goes in a header, only when there is one."""
    if not is_webhook_url(url):
        logger.info("Webhook send: URL not allowed")
        return SendResult.REFUSED
    if problem := await _check_target(url, allow_private):
        logger.info("Webhook send: not sent, %s", problem)
        return problem
    body = {
        "event_type": alert.event_type,
        "source": alert.source,
        "severity": alert.severity,
        "title": alert.title,
        "message": alert.message,
        "timestamp": datetime.fromtimestamp(alert.at_ms / 1000, TIME_ZONE).isoformat(timespec="seconds"),
        "metadata": {"app": APP_NAME},
    }
    headers = {SECRET_HEADER: secret} if secret else {}
    return await post_with_retries(client, "Webhook", url, json=body, headers=headers)
