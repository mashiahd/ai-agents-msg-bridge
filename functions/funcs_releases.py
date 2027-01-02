"""Looks once a day whether a newer version of this app is out. It never installs anything: the admin does, on the server."""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx2
from sqlalchemy import Connection, Engine

from functions.funcs_settings import SettingName, is_valid_setting, read_settings, save_setting
from functions.funcs_version import VERSION
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from integrations.integration_github import fetch_latest_tag, fetch_notes, version_parts

logger = logging.getLogger(__name__)

EVERY_SECONDS = 24 * 3600
TICK_SECONDS = 3600
MAX_VERSIONS, MAX_LINES, MAX_LINE = 30, 12, 300
LANGUAGES = ("he", "en")


@dataclass(frozen=True)
class Release:
    """One version and what changed in it, per language."""

    tag: str
    changes: dict[str, list[str]]


@dataclass(frozen=True)
class ReleaseNews:
    """What is known about newer versions."""

    latest: str | None = None
    checked_at: int | None = None
    releases: tuple[Release, ...] = ()  # newer than this one, the newest first
    hidden: str | None = None  # the admin does not want the bar for this one

    @property
    def is_new(self) -> bool:
        """Say whether a newer version is out."""
        return self.latest is not None and version_parts(self.latest) > version_parts(VERSION)

    @property
    def shows_bar(self) -> bool:
        """Say whether every page should tell."""
        return self.is_new and self.hidden != self.latest


def clean_notes(found: Any, newest: str) -> list[dict[str, Any]]:
    """Take what can be shown from a file of the network: known fields, short plain lines, only newer versions."""
    kept = []
    for item in found if isinstance(found, list) else []:
        if not isinstance(item, dict) or not isinstance(tag := item.get("version"), str):
            continue
        if not version_parts(VERSION) < version_parts(tag) <= version_parts(newest) or not version_parts(tag):
            continue
        changes = {name: _lines(item.get(name)) for name in LANGUAGES}
        if all(changes.values()):
            kept.append({"version": tag, **changes})
    return sorted(kept, key=lambda item: version_parts(item["version"]), reverse=True)[:MAX_VERSIONS]


def _lines(value: Any) -> list[str]:
    """Keep short lines of text."""
    lines = [line for line in value if isinstance(line, str)] if isinstance(value, list) else []
    return [" ".join(line.split())[:MAX_LINE] for line in lines if line.strip()][:MAX_LINES]


def read_news(connection: Connection) -> ReleaseNews:
    """Return what the last check found."""
    stored = read_settings(connection)
    latest, checked = stored.get(SettingName.RELEASE_LATEST), stored.get(SettingName.RELEASE_CHECKED_AT)
    try:
        notes = clean_notes(json.loads(stored.get(SettingName.RELEASE_NOTES, "[]")), latest or "")
    except ValueError:
        notes = []
    releases = tuple(Release(item["version"], {name: item[name] for name in LANGUAGES}) for item in notes)
    return ReleaseNews(latest, int(checked) if checked else None, releases, stored.get(SettingName.RELEASE_HIDDEN))


class ReleaseChecker:
    """Asks GitHub. What it found is also kept in memory, because every page asks for it."""

    def __init__(
        self, queue: WriteQueue, engine: Engine, client: httpx2.AsyncClient, clock: Callable[[], float] = time.time
    ) -> None:
        self._queue, self._engine, self._client, self._clock = queue, engine, client, clock
        self.news = ReleaseNews()

    def load(self) -> None:
        """Read the last news from the database."""
        with self._engine.connect() as connection:
            self.news = read_news(connection)

    async def check(self) -> bool:
        """Ask now. Returns whether there was an answer."""
        latest = await fetch_latest_tag(self._client)
        if latest is None:
            return False
        is_newer = version_parts(latest) > version_parts(VERSION)
        notes = json.dumps(clean_notes(await fetch_notes(self._client, latest), latest), ensure_ascii=False) if is_newer else "[]"
        now = int(self._clock())

        def save(connection: Connection) -> None:
            save_setting(connection, SettingName.RELEASE_LATEST, latest, now)
            save_setting(connection, SettingName.RELEASE_NOTES, notes if is_valid_setting(SettingName.RELEASE_NOTES, notes) else "[]", now)
            save_setting(connection, SettingName.RELEASE_CHECKED_AT, str(now), now)

        await self._queue.execute("save newest version", save)
        await asyncio.to_thread(self.load)
        return True

    async def hide(self) -> None:
        """Show no bar until the version after this one."""
        if latest := self.news.latest:
            now = int(self._clock())
            await self._queue.execute("hide update bar", lambda db: save_setting(db, SettingName.RELEASE_HIDDEN, latest, now))
            await asyncio.to_thread(self.load)

    async def tick(self) -> None:
        """Ask when a day has passed."""
        if self.news.checked_at is None or self._clock() - self.news.checked_at >= EVERY_SECONDS:
            await self.check()

    async def run(self) -> None:
        """Look every hour whether a day has passed. One failure never stops the next."""
        while True:
            try:
                await self.tick()
            except (QueueFull, QueueClosed):
                pass  # already logged by the queue
            except Exception:
                logger.exception("version check failed")
            await asyncio.sleep(TICK_SECONDS)
