"""The list of Cloudflare addresses: only a believable answer is taken, and network trouble never raises."""

import asyncio
import ipaddress
import logging
from datetime import date

import httpx2
import pytest

from integrations.integration_cloudflare import (
    HTTPS_PORTS,
    RANGES_URL,
    SHIPPED_DATE,
    SHIPPED_RANGES,
    BadList,
    fetch_ranges,
    parse_ranges,
)

GOOD = "\n".join(SHIPPED_RANGES)  # no final newline, as Cloudflare sends it

BAD = {
    "empty": "",
    "only-blank-lines": "\n\n",
    "html": "<html>blocked</html>",
    "one-bad-line": f"{GOOD}\n1.2.3.4; allow all",
    "bare-address": f"{GOOD}\n8.8.8.8",
    "netmask": f"{GOOD}\n8.8.8.0/255.255.255.0",
    "host-bits": f"{GOOD}\n8.8.8.8/24",
    "all": f"{GOOD}\n0.0.0.0/0",
    "too-wide": f"{GOOD}\n8.0.0.0/11",
    "private": f"{GOOD}\n10.0.0.0/16",
    "ipv6": f"{GOOD}\n2606:4700::/32",
    "short": "\n".join(SHIPPED_RANGES[:7]),
    "short-after-dedupe": "\n".join(SHIPPED_RANGES[:7] * 2),
    "long": "\n".join(f"8.8.{number}.0/24" for number in range(201)),
}


def fetch(handler) -> tuple[str, ...] | None:
    """Ask for the list through a made-up network."""

    async def run() -> tuple[str, ...] | None:
        """Open a client for one question."""
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            return await fetch_ranges(client)

    return asyncio.run(run())


def test_the_shipped_list_passes_its_own_check():
    assert parse_ranges(GOOD) == SHIPPED_RANGES
    assert len(SHIPPED_RANGES) == 15
    assert date.fromisoformat(SHIPPED_DATE)
    assert all(ipaddress.ip_network(item).version == 4 for item in SHIPPED_RANGES)
    assert HTTPS_PORTS == (443, 2053, 2083, 2087, 2096, 8443)


def test_blank_lines_and_repeats_are_dropped_and_the_order_stays():
    backwards = list(reversed(SHIPPED_RANGES))
    assert parse_ranges("\r\n".join(["", *backwards, "  ", backwards[0], ""])) == tuple(backwards)


@pytest.mark.parametrize("text", BAD.values(), ids=BAD.keys())
def test_a_bad_list_is_refused_as_a_whole(text):
    with pytest.raises(BadList):
        parse_ranges(text)


def test_a_good_answer_is_taken_from_the_one_address(caplog):
    asked = []

    def handler(request):
        asked.append((request.method, str(request.url)))
        return httpx2.Response(200, text=GOOD)

    with caplog.at_level(logging.INFO, logger="integrations.integration_cloudflare"):
        assert fetch(handler) == SHIPPED_RANGES
    assert asked == [("GET", RANGES_URL)]
    assert RANGES_URL == "https://www.cloudflare.com/ips-v4/"
    assert len(caplog.records) == 1 and "200" in caplog.text and "ms" in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(404, text=GOOD),
        httpx2.Response(200, text=""),
        httpx2.Response(200, text=f"{GOOD}\nnonsense"),
        httpx2.Response(200, text=GOOD + "\n" * 20_000),
    ],
    ids=["404", "empty", "one-bad-line", "huge"],
)
def test_a_wrong_answer_gives_nothing(response, caplog):
    with caplog.at_level(logging.INFO, logger="integrations.integration_cloudflare"):
        assert fetch(lambda _: response) is None
    assert len(caplog.records) == 1


def test_a_redirect_is_not_followed():
    asked = []

    def handler(request):
        asked.append(str(request.url))
        return httpx2.Response(302, headers={"Location": "https://evil.example/list"})

    assert fetch(handler) is None
    assert asked == [RANGES_URL]


def test_a_timeout_gives_nothing(caplog):
    def handler(request):
        raise httpx2.ConnectTimeout("too slow", request=request)

    with caplog.at_level(logging.INFO, logger="integrations.integration_cloudflare"):
        assert fetch(handler) is None
    assert "ConnectTimeout" in caplog.text


@pytest.mark.parametrize("line", ["192.160.0.0/12", "224.0.0.0/12", "172.0.0.0/12", "100.64.0.0/12"])
def test_a_range_that_holds_private_addresses_is_refused(line):
    """Nginx would believe a made-up address from any of them."""
    if line == "172.0.0.0/12":
        assert line in parse_ranges("\n".join((*SHIPPED_RANGES, line)))  # next to the private ones, not over them
        return
    with pytest.raises(BadList):
        parse_ranges("\n".join((*SHIPPED_RANGES, line)))
