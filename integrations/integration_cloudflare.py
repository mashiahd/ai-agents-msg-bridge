"""Cloudflare: the addresses it reaches a server from."""

import ipaddress
import logging
import re
import time

import httpx2

logger = logging.getLogger(__name__)

RANGES_URL = "https://www.cloudflare.com/ips-v4/"
HTTPS_PORTS = (443, 2053, 2083, 2087, 2096, 8443)  # the only HTTPS ports Cloudflare passes on
_NEVER = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
                                                "100.64.0.0/10", "224.0.0.0/3")))  # fmt: skip
MAX_ANSWER = 20_000  # characters
RANGE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}")

# the published list, for an instance that never fetched a newer one
SHIPPED_RANGES = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
)  # fmt: skip
SHIPPED_DATE = "2027-01-01"


class BadList(ValueError):
    """The answer is not a believable list of ranges."""


def parse_ranges(text: str) -> tuple[str, ...]:
    """Return the IPv4 ranges of the list, in its order. One bad line refuses the whole of it."""
    ranges: dict[str, None] = {}
    for line in filter(None, (line.strip() for line in text.splitlines())):
        if not RANGE.fullmatch(line):
            raise BadList("a line is not a range")
        try:
            network = ipaddress.IPv4Network(line)  # refuses host bits
        except ValueError as error:
            raise BadList("a line is not a range") from error
        # a wide range can hold private ones and still count as global
        if network.prefixlen < 12 or not network.is_global or any(network.overlaps(other) for other in _NEVER):
            raise BadList(f"refused range {network}")
        ranges[str(network)] = None
    if not 8 <= len(ranges) <= 200:
        raise BadList(f"{len(ranges)} ranges is not believable")
    return tuple(ranges)


async def fetch_ranges(client: httpx2.AsyncClient) -> tuple[str, ...] | None:
    """Return the current ranges, or None when they cannot be had. Never raises on network trouble."""
    started = time.perf_counter()
    ranges = None
    try:
        response = await client.get(RANGES_URL, follow_redirects=False)
        outcome = str(response.status_code)
        if response.status_code == 200:
            if len(response.text) > MAX_ANSWER:
                raise BadList("the answer is too long")
            ranges = parse_ranges(response.text)
    except httpx2.HTTPError as error:
        outcome = type(error).__name__
    except BadList as error:
        outcome = f"refused, {error}"
    logger.info("Cloudflare ranges: %s in %.0fms", outcome, (time.perf_counter() - started) * 1000)
    return ranges
