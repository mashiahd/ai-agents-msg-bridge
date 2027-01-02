"""The single database writer: every write waits in one queue and runs in its own transaction."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, Engine

logger = logging.getLogger(__name__)

WriteJob = Callable[[Connection], Any]


class QueueFull(Exception):
    """No room for another job. The caller should ask the sender to retry."""


class QueueClosed(Exception):
    """The app is shutting down."""


@dataclass(frozen=True)
class _Item:
    name: str
    job: WriteJob
    result: asyncio.Future | None
    exclusive: Callable[[Engine], Any] | None = None


def _no_job(_: Connection) -> None:
    """Stand in for the job of an exclusive item."""


class WriteQueue:
    """Runs write jobs one at a time, in order, off the event loop.

    The queue lives in memory: a crash loses what is still waiting. A normal stop drains it.
    Job names go to the log, so they must never hold chat content.
    """

    def __init__(self, engine: Engine, max_size: int, drain_timeout: float) -> None:
        self._engine = engine
        self._queue: asyncio.Queue[_Item] = asyncio.Queue(max_size)
        self._drain_timeout = drain_timeout
        self._closed = False
        self._current: _Item | None = None
        self._worker: asyncio.Task | None = None

    @property
    def size(self) -> int:
        """Number of jobs waiting."""
        return self._queue.qsize()

    def start(self) -> None:
        """Start the writer."""
        self._worker = asyncio.create_task(self._work(), name="db-writer")

    def submit(self, name: str, job: WriteJob) -> None:
        """Queue a job and return at once. A failure is only logged."""
        self._put(_Item(name, job, None))

    def enqueue(self, name: str, job: WriteJob) -> asyncio.Future:
        """Queue a job and return a future with its result or error."""
        result = asyncio.get_running_loop().create_future()
        self._put(_Item(name, job, result))
        return result

    async def execute(self, name: str, job: WriteJob) -> Any:
        """Queue a job, wait for it, and return its result or raise its error."""
        return await self.enqueue(name, job)

    async def execute_exclusive(self, name: str, job: Callable[[Engine], Any]) -> Any:
        """Run a job that handles its own transactions. No other write runs until it is done."""
        result = asyncio.get_running_loop().create_future()
        self._put(_Item(name, _no_job, result, job))
        return await result

    async def stop(self) -> None:
        """Refuse new jobs and finish the waiting ones, within the drain timeout."""
        self._closed = True
        try:
            async with asyncio.timeout(self._drain_timeout):
                await self._queue.join()
        except TimeoutError:
            self._abandon()
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)

    def _put(self, item: _Item) -> None:
        """Add an item, or say why not."""
        if self._closed:
            raise QueueClosed
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.error("write queue is full (%d jobs), refused: %s", self.size, item.name)
            raise QueueFull from None

    def _abandon(self) -> None:
        """Give up on everything unfinished and tell whoever is waiting."""
        items = [self._current] if self._current else []
        while not self._queue.empty():
            items.append(self._queue.get_nowait())
        logger.error("stopped after %ss: %d write jobs did not finish", self._drain_timeout, len(items))
        for item in items:
            if item.result and not item.result.done():
                item.result.set_exception(QueueClosed())

    async def _work(self) -> None:
        """Run jobs forever. One bad job never stops the next."""
        while True:
            self._current = item = await self._queue.get()
            try:
                value = await asyncio.to_thread(self._run, item)
            except Exception as error:
                if item.result is None:
                    logger.exception("write job failed, rolled back: %s", item.name)
                elif not item.result.done():
                    item.result.set_exception(error)
            else:
                if item.result and not item.result.done():
                    item.result.set_result(value)
            finally:
                self._current = None
                self._queue.task_done()

    def _run(self, item: _Item) -> Any:
        """Run one job in its own transaction, or hand an exclusive one the engine."""
        if item.exclusive:
            return item.exclusive(self._engine)
        with self._engine.begin() as connection:
            return item.job(connection)
