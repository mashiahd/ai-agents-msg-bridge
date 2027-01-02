"""Deletes messages that are older than their chat keeps them."""

import asyncio
import logging
import time
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, delete, select

from functions.funcs_account import delete_old_sessions
from functions.funcs_writer import QueueClosed, WriteQueue
from models.tables import chats, forgotten_chats, messages, revocations, sent_messages

logger = logging.getLogger(__name__)

DAY_MS = 86_400_000
KEEP_SENT_DAYS = 30
KEEP_REVOCATIONS_DAYS = 366  # longer than any chat keeps a message
PURGE_EVERY_SECONDS = 3600


def purge_messages(connection: Connection, now_ms: int) -> int:
    """Delete expired messages of every chat. Returns how many."""
    expired = (
        select(messages.c.id)
        .join(chats, chats.c.id == messages.c.chat_id)
        .where(messages.c.timestamp < now_ms - chats.c.retention_days * DAY_MS)
    )
    connection.execute(delete(revocations).where(revocations.c.revoked_at < now_ms - KEEP_REVOCATIONS_DAYS * DAY_MS))
    connection.execute(delete(forgotten_chats).where(forgotten_chats.c.forgotten_at < now_ms // 1000 - KEEP_REVOCATIONS_DAYS * 86_400))
    delete_old_sessions(connection, now_ms // 1000)
    connection.execute(delete(sent_messages).where(sent_messages.c.sent_at < now_ms - KEEP_SENT_DAYS * DAY_MS))
    return connection.execute(delete(messages).where(messages.c.id.in_(expired))).rowcount


def truncate_wal(engine: Engine) -> None:
    """Empty the write-ahead log, which can still hold text that was deleted from the database."""
    connection = engine.raw_connection()
    try:
        connection.driver_connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    finally:
        connection.close()


async def _finish(work: asyncio.Task) -> None:
    """Wait for work in a thread, also when cancelled: the thread runs on and still holds a connection."""
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait([work])
        raise


@dataclass(frozen=True)
class LastPurge:
    """The latest cleanup since the app started."""

    at: int  # epoch seconds
    deleted: int


class Purger:
    """Deletes expired messages now and then every hour."""

    def __init__(self, queue: WriteQueue, engine: Engine) -> None:
        self._queue = queue
        self._engine = engine
        self.last: LastPurge | None = None

    async def purge(self) -> int:
        """Purge once. Returns how many messages were deleted."""
        now_ms = time.time_ns() // 10**6
        count = await self._queue.execute("purge", lambda connection: purge_messages(connection, now_ms))
        await _finish(asyncio.create_task(asyncio.to_thread(truncate_wal, self._engine)))
        self.last = LastPurge(now_ms // 1000, count)
        logger.info("purge: %d expired messages deleted", count)
        return count

    async def run(self) -> None:
        """Purge every hour. One failure never stops the next run."""
        while True:
            try:
                await self.purge()
            except QueueClosed:
                return
            except Exception:
                logger.exception("purge failed, next try in %ds", PURGE_EVERY_SECONDS)
            await asyncio.sleep(PURGE_EVERY_SECONDS)
