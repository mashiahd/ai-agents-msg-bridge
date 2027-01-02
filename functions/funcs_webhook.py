"""What is known about the connection from the provider: when its test arrived, and when somebody had a wrong secret."""

import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, delete

from functions.funcs_secrets import SecretName, secret_status
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from models.tables import settings

TEST_EVENT = "webhook.test"


@dataclass(frozen=True)
class WebhookNews:
    """Times in UTC seconds. `refused_at` is forgotten at a restart: strangers can cause it, so it is never written."""

    tested_at: int | None
    refused_at: int | None
    message_at: int | None
    secret_at: int | None  # when the secret was saved

    @property
    def is_silent(self) -> bool:
        """Say whether nothing that was accepted ever arrived."""
        return self.tested_at is None and self.message_at is None

    @property
    def shows_test(self) -> bool:
        """On the Home page the test is news until real messages come."""
        return self.tested_at is not None and self.tested_at > (self.message_at or 0)

    @property
    def is_refused_last(self) -> bool:
        """Say whether a wrong secret is newer than everything that worked."""
        return self.refused_at is not None and self.refused_at >= max(self.tested_at or 0, self.message_at or 0)

    @property
    def shows_refused(self) -> bool:
        """A wrong secret matters there only while nothing worked with the secret of today: later it is a stranger knocking."""
        worked_at = max(self.tested_at or 0, self.message_at or 0)
        return self.refused_at is not None and worked_at < max(self.secret_at or 0, 1)


def is_test(payload: Any) -> bool:
    """Say whether this is the test button of the provider. Nothing else of it is used: it can hold a key."""
    return isinstance(payload, dict) and payload.get("event") == TEST_EVENT


def note_test(queue: WriteQueue) -> None:
    """Remember when the test arrived."""
    now = int(time.time())
    try:
        queue.submit("note webhook test", lambda db: save_setting(db, SettingName.WASENDER_TESTED_AT, str(now), now))
    except (QueueFull, QueueClosed):
        pass  # already logged by the queue, and the button can be pressed again


def read_news(connection: Connection, refused_at: int | None, message_at_ms: int | None) -> WebhookNews:
    """Collect what the pages show."""
    tested_at = read_settings(connection).get(SettingName.WASENDER_TESTED_AT)
    secret = secret_status(connection, SecretName.WASENDER_WEBHOOK_SECRET)
    message_at = message_at_ms // 1000 if message_at_ms else None
    return WebhookNews(int(tested_at) if tested_at else None, refused_at, message_at, secret.updated_at)


def forget_test(connection: Connection) -> None:
    """The secret was changed or removed, so an earlier test says nothing any more."""
    connection.execute(delete(settings).where(settings.c.name == SettingName.WASENDER_TESTED_AT.value))
