"""Looks once a day whether a library that must stay current has a new version, and says so once."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version

import httpx2
from sqlalchemy import Connection, Engine

from functions.funcs_notify import Notifier
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_watchdog import is_quiet_now
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from integrations.integration_pypi import fetch_latest_version
from models.alerts import Alert, Severity, Source

logger = logging.getLogger(__name__)

PACKAGE = "telethon"  # an old version can stop working when Telegram changes
EVERY_SECONDS = 24 * 3600
TICK_SECONDS = 3600


@dataclass(frozen=True)
class LibraryStatus:
    """What the pages show about the library."""

    package: str
    installed: str
    latest: str | None
    checked_at: int | None

    @property
    def is_outdated(self) -> bool:
        """Say whether a newer version is out."""
        return self.latest is not None and _parts(self.latest) > _parts(self.installed)


def _parts(text: str) -> tuple[int, ...]:
    """Turn 1.46.0 into numbers that compare. Trailing zeros do not count."""
    numbers = [int(part) for part in text.split(".") if part.isdigit()]
    while numbers and not numbers[-1]:
        numbers.pop()
    return tuple(numbers)


def read_library(connection: Connection) -> LibraryStatus:
    """Return what the last check found."""
    stored = read_settings(connection)
    checked = stored.get(SettingName.TELETHON_CHECKED_AT)
    return LibraryStatus(
        PACKAGE, version(PACKAGE), stored.get(SettingName.TELETHON_LATEST), int(checked) if checked else None
    )


class UpdateChecker:
    """Asks PyPI, and tells the admin once per new version."""

    def __init__(
        self, queue: WriteQueue, engine: Engine, client: httpx2.AsyncClient, notifier: Notifier,
        clock: Callable[[], float] = time.time,
    ) -> None:  # fmt: skip
        self._queue = queue
        self._engine = engine
        self._client = client
        self._notifier = notifier
        self._clock = clock

    async def check(self) -> bool:
        """Ask now. Returns whether there was an answer."""
        latest = await fetch_latest_version(self._client, PACKAGE)
        if latest is None:
            return False
        now = int(self._clock())

        def save(connection: Connection) -> None:
            save_setting(connection, SettingName.TELETHON_LATEST, latest, now)
            save_setting(connection, SettingName.TELETHON_CHECKED_AT, str(now), now)

        await self._queue.execute("save library version", save)
        return True

    async def tick(self) -> None:
        """Ask when a day has passed, then say what was not said yet. Quiet hours wait."""
        library, _, _ = await asyncio.to_thread(self._read)
        if library.checked_at is None or self._clock() - library.checked_at >= EVERY_SECONDS:
            await self.check()
        library, told, quiet = await asyncio.to_thread(self._read)
        if not library.is_outdated or library.latest == told or quiet:
            return
        now = int(self._clock())
        text = f"Installed: {library.installed}. New: {library.latest}. Read its changes before you update."
        alert = Alert("library_update", Source.LIBRARY, Severity.INFO, f"New {PACKAGE} version", text, now * 1000)
        if await self._notifier.send(alert):
            latest = library.latest
            await self._queue.execute(
                "save told version", lambda db: save_setting(db, SettingName.TELETHON_TOLD, latest, now)
            )

    async def run(self) -> None:
        """Look every hour whether something is due. One failure never stops the next."""
        while True:
            try:
                await self.tick()
            except (QueueFull, QueueClosed):
                pass  # already logged by the queue
            except Exception:
                logger.exception("library check failed")
            await asyncio.sleep(TICK_SECONDS)

    def _read(self) -> tuple[LibraryStatus, str | None, bool]:
        """Read the last check, the version that was told, and whether it is quiet time."""
        with self._engine.connect() as connection:
            stored = read_settings(connection)
            library = read_library(connection)
        return library, stored.get(SettingName.TELETHON_TOLD), is_quiet_now(stored, int(self._clock() * 1000))
