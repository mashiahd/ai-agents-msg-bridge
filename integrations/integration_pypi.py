"""PyPI: the newest version of a library."""

import logging
import re
import time

import httpx2

logger = logging.getLogger(__name__)

VERSION = re.compile(r"[0-9]{1,6}(\.[0-9]{1,6}){0,4}")  # released versions only


async def fetch_latest_version(client: httpx2.AsyncClient, package: str) -> str | None:
    """Return the newest released version, or None when it cannot be had. Never raises on network trouble."""
    started = time.perf_counter()
    try:
        response = await client.get(f"https://pypi.org/pypi/{package}/json", follow_redirects=False)
        outcome = str(response.status_code)
        version = response.json()["info"]["version"] if response.status_code == 200 else None
    except httpx2.HTTPError as error:
        outcome, version = type(error).__name__, None
    except (ValueError, KeyError, TypeError):
        outcome, version = "unreadable", None
    logger.info("PyPI %s: %s in %.0fms", package, outcome, (time.perf_counter() - started) * 1000)
    return version if isinstance(version, str) and VERSION.fullmatch(version) else None
