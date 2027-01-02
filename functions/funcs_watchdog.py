"""Watches the message sources, the backup and the certificate, and says once when something breaks or recovers."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from sqlalchemy import Connection, Engine, select
from sqlalchemy.dialects.sqlite import insert

from functions.funcs_backup import BackupStore
from functions.funcs_notify import Notifier
from functions.funcs_secrets import SecretName, secret_status
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_telegram import TelegramConnector, TelegramState
from functions.funcs_tls import days_left
from functions.funcs_transcript import TIME_ZONE
from functions.funcs_whatsapp import WEBHOOK_SECRETS, is_logged_out, provider_in_use
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from models.alerts import Alert, Severity, Source
from models.events import Platform
from models.tables import monitors

logger = logging.getLogger(__name__)

EVERY_SECONDS = 60
MINUTE_MS, HOUR_MS = 60_000, 3_600_000
DOWN_AFTER_MS = 5 * MINUTE_MS
QUIET_START_MS = 10 * MINUTE_MS  # after a start, give missed messages time to arrive
RETRY_MS = 5 * MINUTE_MS  # when an alert reached nobody
BACKUP_LATE_MS = 36 * HOUR_MS
CERTIFICATE_DAYS = 14
DEFAULT_QUIET = ("23:00", "07:00")
CONNECTORS = {Platform.WHATSAPP: Source.WASENDER, Platform.TELEGRAM: Source.TELEGRAM}
LABELS = {Source.WASENDER: "WhatsApp", Source.TELEGRAM: "Telegram", Source.BACKUP: "Backup",
          Source.CERTIFICATE: "Certificate"}  # fmt: skip
STALE_SETTINGS = {
    Source.WASENDER: SettingName.STALE_HOURS_WASENDER,
    Source.TELEGRAM: SettingName.STALE_HOURS_TELEGRAM,
}
DEFAULT_STALE_HOURS = {Source.WASENDER: 12, Source.TELEGRAM: 24}
_LOGIN = {
    Source.WASENDER: WEBHOOK_SECRETS,  # any of them: each provider brings messages
    Source.TELEGRAM: (SecretName.TELEGRAM_SESSION,),
}


class ConnectorState(StrEnum):
    """How a message source is doing. Agents and the pages see these words."""

    OK = "ok"
    STALE = "stale"
    DISCONNECTED = "disconnected"
    NOT_SET_UP = "not_set_up"


@dataclass(frozen=True)
class ConnectorView:
    """What is known about one message source."""

    source: Source
    state: ConnectorState
    last_event_at_ms: int | None
    silent_ms: int  # since the last message, or since it was set up
    name: str = ""  # of the connector, when agents should see another one than the source


@dataclass(frozen=True)
class _Trouble:
    """One thing that is wrong now."""

    kind: str  # stored: tells an old problem from a new one
    severity: Severity
    title: str
    message: str


def is_quiet(now_ms: int, start: str, end: str) -> bool:
    """Say whether it is quiet time in Israel. The range may pass midnight. Equal times: never."""
    clock = datetime.fromtimestamp(now_ms / 1000, TIME_ZONE).strftime("%H:%M")
    return start <= clock < end if start <= end else clock >= start or clock < end


def is_quiet_now(stored: dict[SettingName, str], now_ms: int) -> bool:
    """Say whether it is quiet time by the admin's settings."""
    start = stored.get(SettingName.QUIET_FROM, DEFAULT_QUIET[0])
    return is_quiet(now_ms, start, stored.get(SettingName.QUIET_TO, DEFAULT_QUIET[1]))


def _now_ms() -> int:
    """Return the time in milliseconds."""
    return time.time_ns() // 10**6


class Watchdog:
    """Knows how every source is doing. One task checks it once a minute."""

    def __init__(
        self, queue: WriteQueue, engine: Engine, telegram: Callable[[], TelegramConnector], notifier: Notifier,
        backups: BackupStore, certificate: Path | None, clock: Callable[[], int] = _now_ms,
    ) -> None:  # fmt: skip
        self._queue = queue
        self._engine = engine
        self._telegram = telegram
        self._notifier = notifier
        self._backups = backups
        self._certificate = certificate
        self._clock = clock
        self._started = clock()
        self._heard: dict[Source, int] = {}
        self._saved: dict[Source, int] = {}
        self._down_since: int | None = self._started
        self._back_since = 0
        self._retry_at: dict[Source, int] = {}

    def heard(self, platform: Platform) -> None:
        """Note that a source sent something, whatever happens to it later."""
        self._heard[CONNECTORS[platform]] = self._clock()

    def look(self, connection: Connection) -> dict[Platform, ConnectorView]:
        """Return how each message source is doing right now."""
        now = self._clock()
        self._follow_telegram(now)
        stored = read_settings(connection)
        rows = {row.source: row.last_event_at for row in connection.execute(select(monitors))}
        return {
            platform: self._look_at(connection, source, stored, rows.get(source), now)
            for platform, source in CONNECTORS.items()
        }

    def _follow_telegram(self, now: int) -> None:
        """Remember since when Telegram is down, or back after a long time."""
        if self._telegram().status.state is TelegramState.CONNECTED:
            if self._down_since is not None and now - self._down_since >= DOWN_AFTER_MS:
                self._back_since = now  # silence is counted from here, not from before the outage
            self._down_since = None
        elif self._down_since is None:
            self._down_since = now

    def _look_at(
        self, connection: Connection, source: Source, stored: dict[SettingName, str], saved: int | None, now: int
    ) -> ConnectorView:
        """Judge one message source."""
        last = max(saved or 0, self._heard.get(source, 0)) or None
        name = provider_in_use(stored).value if source is Source.WASENDER else source.value
        logins = [status for secret in _LOGIN[source] if (status := secret_status(connection, secret)).is_set]
        if not logins:
            return ConnectorView(source, ConnectorState.NOT_SET_UP, last, 0, name)
        since = max(last or 0, max(login.updated_at for login in logins) * 1000, int(stored.get(SettingName.RESTORED_AT, 0)) * 1000)
        state = ConnectorState.OK
        if source is Source.TELEGRAM:
            since = max(since, self._back_since)
            is_lost = self._telegram().status.state in (TelegramState.LOST, TelegramState.NO_API_KEY)
            if is_lost or (self._down_since is not None and now - self._down_since >= DOWN_AFTER_MS):
                state = ConnectorState.DISCONNECTED
        elif is_logged_out(stored):
            state = ConnectorState.DISCONNECTED
        hours = int(stored.get(STALE_SETTINGS[source], DEFAULT_STALE_HOURS[source]))
        if state is ConnectorState.OK and now - since >= hours * HOUR_MS:
            state = ConnectorState.STALE
        return ConnectorView(source, state, last, max(0, now - since), name)

    async def run(self) -> None:
        """Check every minute. One failure never stops the next check."""
        while True:
            try:
                await self.check()
            except (QueueFull, QueueClosed):
                pass  # already logged by the queue
            except Exception:
                logger.exception("watchdog check failed")
            await asyncio.sleep(EVERY_SECONDS)

    async def save(self) -> None:
        """Store when each source was last heard, so a restart does not forget."""
        heard = dict(self._heard)
        if heard != self._saved:
            await self._queue.execute("save last events", lambda connection: _save_heard(connection, heard))
            self._saved = heard

    async def check(self) -> None:
        """Compare now with what was last announced, and send what is new."""
        await self.save()
        announced, troubles, quiet = await asyncio.to_thread(self._read)
        for source, trouble in troubles.items():
            before = announced.get(source)
            if (trouble.kind if trouble else None) == before:
                continue
            alert = _problem(source, trouble, self._clock()) if trouble else _recovery(source, before, self._clock())
            urgent = trouble.severity is Severity.CRITICAL if trouble else before == ConnectorState.DISCONNECTED
            if (quiet and not urgent) or self._clock() < self._retry_at.get(source, 0):
                continue
            if await self._notifier.send(alert):
                kind = trouble.kind if trouble else None
                await self._queue.execute("save alert", lambda db, s=source, k=kind: _save_announced(db, s, k))
                self._retry_at.pop(source, None)
            else:
                self._retry_at[source] = self._clock() + RETRY_MS

    def _read(self) -> tuple[dict[str, str], dict[Source, _Trouble | None], bool]:
        """Read what was announced, what is wrong now, and whether it is quiet time."""
        now = self._clock()
        with self._engine.connect() as connection:
            announced = {row.source: row.announced for row in connection.execute(select(monitors))}
            stored = read_settings(connection)
            views = self.look(connection)
            passphrase = secret_status(connection, SecretName.BACKUP_PASSPHRASE)
        troubles = {view.source: _connector_trouble(view) for view in views.values()}
        if now - self._started < QUIET_START_MS:
            troubles = {
                source: trouble
                for source, trouble in troubles.items()
                if trouble is None or trouble.kind != ConnectorState.STALE
            }
        troubles[Source.BACKUP] = self._backup_trouble(passphrase.updated_at, now)
        troubles[Source.CERTIFICATE] = self._certificate_trouble()
        return announced, troubles, is_quiet_now(stored, now)

    def _backup_trouble(self, passphrase_at: int | None, now: int) -> _Trouble | None:
        """Say when the daily backup stopped coming. Without a passphrase none is expected."""
        if passphrase_at is None:
            return None
        last = max(passphrase_at, self._backups.latest(now // 1000) or 0) * 1000
        if now - last < BACKUP_LATE_MS:
            return None
        text = f"No new backup for {(now - last) // HOUR_MS} hours. Look at the Backups page and the log."
        return _Trouble("late", Severity.WARNING, "Backup is late", text)

    def _certificate_trouble(self) -> _Trouble | None:
        """Say when the certificate for Nginx is about to end."""
        if self._certificate is None:
            return None
        try:
            left = days_left(self._certificate)
        except (OSError, ValueError):
            return _Trouble("unreadable", Severity.WARNING, "Certificate cannot be read", "Look at the file and the log.")
        if left > CERTIFICATE_DAYS:
            return None
        text = f"It ends in {left} days. Make a new one, and update the copy that Nginx checks."
        if left < 0:
            text = "It has ended. Make a new one, and update the copy that Nginx checks."
        return _Trouble("ending", Severity.WARNING, "Certificate needs renewal", text)


def _connector_trouble(view: ConnectorView) -> _Trouble | None:
    """Turn the state of a source into a problem."""
    label = LABELS[view.source]
    if view.state is ConnectorState.STALE:
        text = f"No messages received for {_hours(view.silent_ms)} hours. Check the connection."
        return _Trouble(view.state, Severity.WARNING, f"{label} is silent", text)
    if view.state is ConnectorState.DISCONNECTED:
        text = "The app cannot connect. If it does not recover by itself, connect again on the Telegram page."
        if view.source is Source.WASENDER:
            text = "The WhatsApp provider says that the phone is not connected. Scan the code again in its console."
        return _Trouble(view.state, Severity.CRITICAL, f"{label} is disconnected", text)
    return None


def _problem(source: Source, trouble: _Trouble, now: int) -> Alert:
    """Write the alert for a new problem."""
    name = f"connector_{trouble.kind}" if source in _LOGIN else f"{source}_{trouble.kind}"
    return Alert(name, source, trouble.severity, trouble.title, trouble.message, now)


def _recovery(source: Source, before: str, now: int) -> Alert:
    """Write the alert that closes a problem."""
    name = "connector_recovered" if source in _LOGIN else f"{source}_recovered"
    return Alert(name, source, Severity.INFO, f"{LABELS[source]} is fine again", f"The problem is over: {before}.", now)


def _hours(milliseconds: int) -> str:
    """Write a duration in hours."""
    return f"{milliseconds / HOUR_MS:.1f}"


def health_warning(view: ConnectorView) -> str | None:
    """Return the line an agent sees above a transcript that may miss messages."""
    if view.state is ConnectorState.OK:
        return None
    last = "never"
    if view.last_event_at_ms:
        last = datetime.fromtimestamp(view.last_event_at_ms / 1000, TIME_ZONE).strftime("%d/%m/%Y %H:%M")
    what = {
        ConnectorState.STALE: f"STALE — no messages received for {_hours(view.silent_ms)} hours",
        ConnectorState.DISCONNECTED: "DISCONNECTED — new messages do not arrive",
        ConnectorState.NOT_SET_UP: "NOT SET UP — new messages do not arrive",
    }[view.state]
    return (
        f"[⚠️ SYSTEM WARNING: Connector '{view.name or view.source}' ({LABELS[view.source]}) is currently {what} (last: {last}). "
        "Data may be incomplete. Inform the user to check the connection.]"
    )


def _save_heard(connection: Connection, heard: dict[Source, int]) -> None:
    """Write when each source was last heard."""
    for source, at in heard.items():
        statement = insert(monitors).values(source=source.value, last_event_at=at)
        connection.execute(statement.on_conflict_do_update(index_elements=["source"], set_={"last_event_at": at}))


def _save_announced(connection: Connection, source: Source, kind: str | None) -> None:
    """Remember what the admin was told, so a restart does not tell it again."""
    statement = insert(monitors).values(source=source.value, announced=kind)
    connection.execute(statement.on_conflict_do_update(index_elements=["source"], set_={"announced": kind}))
