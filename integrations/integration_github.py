"""GitHub: the newest version of this app, and what changed in it. Nothing about this installation is sent."""

import json
import logging
import re
import time
from typing import Any

import httpx2

logger = logging.getLogger(__name__)

REPOSITORY = "mashiahd/ai-agents-msg-bridge"
TAG = re.compile(r"v([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})")
MAX_BYTES = 200_000


def version_parts(version: str) -> tuple[int, ...]:
    """Turn v1.2.3 or 1.2.3 into numbers that compare. Anything else is older than everything."""
    found = TAG.fullmatch(version if version.startswith("v") else f"v{version}")
    return tuple(int(part) for part in found.groups()) if found else ()


async def _get(client: httpx2.AsyncClient, what: str, url: str) -> Any:
    """Read one JSON file, or None when it cannot be had. Never raises on network trouble."""
    started = time.perf_counter()
    found = None
    try:
        response = await client.get(url, follow_redirects=False)
        outcome = str(response.status_code)
        if response.status_code == 200 and len(response.content) <= MAX_BYTES:
            found = json.loads(response.content)
    except httpx2.HTTPError as error:
        outcome = type(error).__name__
    except (ValueError, RecursionError):
        outcome = "unreadable"
    logger.info("GitHub %s: %s in %.0fms", what, outcome, (time.perf_counter() - started) * 1000)
    return found


async def fetch_latest_tag(client: httpx2.AsyncClient) -> str | None:
    """Return the newest version, like v1.2.3."""
    answer = await _get(client, "versions", f"https://api.github.com/repos/{REPOSITORY}/tags?per_page=100")
    names = [item.get("name") for item in answer if isinstance(item, dict)] if isinstance(answer, list) else []
    return max((name for name in names if isinstance(name, str) and TAG.fullmatch(name)), key=version_parts, default=None)


async def fetch_notes(client: httpx2.AsyncClient, tag: str) -> Any:
    """Return what the file releases.json of that version holds, unchecked."""
    if not TAG.fullmatch(tag):
        return None
    return await _get(client, "changes", f"https://raw.githubusercontent.com/{REPOSITORY}/{tag}/releases.json")
