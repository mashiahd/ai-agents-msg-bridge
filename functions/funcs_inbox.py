"""Takes normalized events from any source, queues them, and follows up outside the request."""

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from functools import partial

import httpx2
from sqlalchemy import Engine

from functions.funcs_chats import list_unnamed_groups, store_group
from functions.funcs_crypto import SecretBox
from functions.funcs_ingest import Outcome, apply_event
from functions.funcs_whatsapp import Account, fetch_group, read_account
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from integrations.integration_greenapi import GreenAccount
from models.events import GroupInfo, NormalizedEvent, Platform

logger = logging.getLogger(__name__)

ASK_AGAIN_SECONDS = 3600
MAX_LOOKUPS = 100


class Inbox:
    """The one door for incoming events."""

    def __init__(
        self,
        queue: WriteQueue,
        engine: Engine,
        box: SecretBox,
        client: httpx2.AsyncClient,
        heard: Callable[[Platform], None] = lambda _: None,
    ) -> None:
        self._queue = queue
        self._engine = engine
        self._box = box
        self._client = client
        self._heard = heard  # told about every event, also of chats that are never stored
        self._tasks: set[asyncio.Task] = set()
        self._asked: dict[str, float] = {}  # when the name of a group was asked for
        self._one_lookup = asyncio.Lock()  # a burst of new groups must not become a burst of calls

    def accept(self, events: Sequence[NormalizedEvent]) -> None:
        """Queue the events and return at once. Raises QueueFull or QueueClosed: the sender should retry."""
        now_ms = time.time_ns() // 10**6
        for event in events:
            self._heard(event.platform)
            result = self._queue.enqueue("ingest", partial(_apply, event=event, now_ms=now_ms))
            task = asyncio.create_task(self._follow_up(event.platform, result))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        """Drop follow-ups that are still running. Call after the queue has stopped."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _follow_up(self, platform: Platform, result: asyncio.Future) -> None:
        """Wait for the write, then look up the name of a new group."""
        try:
            outcome: Outcome = await result
            group_id = outcome.new_group or outcome.unnamed_group or outcome.unchecked_group
            if group_id and platform is Platform.WHATSAPP:
                async with self._one_lookup:
                    await self._name_group(group_id, has_name=outcome.unchecked_group is not None)
        except (QueueClosed, QueueFull):
            pass  # already logged by the queue
        except Exception:
            logger.exception("incoming event failed, skipped")

    def forget_lookups(self) -> None:
        """A chat was deleted. When it comes back, its name is asked for again at once."""
        self._asked.clear()

    def name_groups(self) -> None:
        """Look up every group that has no name yet. Call when the API key was just saved."""
        task = asyncio.create_task(self._name_all())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _name_all(self) -> None:
        """One after the other, in the background."""
        try:
            self._asked.clear()
            for group_id in await asyncio.to_thread(self._read_unnamed):
                async with self._one_lookup:
                    await self._name_group(group_id)
        except (QueueClosed, QueueFull):
            pass  # already logged by the queue
        except Exception:
            logger.exception("group names not looked up")

    def _read_unnamed(self) -> list[str]:
        """Return the WhatsApp groups without a name, the last active first."""
        with self._engine.connect() as connection:
            or_community = not isinstance(read_account(connection, self._box), GreenAccount)
            return list_unnamed_groups(connection, Platform.WHATSAPP, MAX_LOOKUPS, or_community)

    async def _name_group(self, group_id: str, has_name: bool = False) -> None:
        """Ask the provider for the name of a group and of its community, and store them."""
        now = time.monotonic()
        if now - self._asked.get(group_id, float("-inf")) < ASK_AGAIN_SECONDS:
            return
        account = await asyncio.to_thread(self._read_account)
        if not account or (has_name and isinstance(account, GreenAccount)):  # GREEN-API never tells the community
            return
        self._asked = {name: at for name, at in self._asked.items() if now - at < ASK_AGAIN_SECONDS} | {group_id: now}
        await self._ask(account, group_id)

    async def _ask(self, account: Account, group_id: str) -> GroupInfo | None:
        """Ask, and store what was answered."""
        if info := await fetch_group(self._client, account, group_id):
            job = partial(store_group, platform=Platform.WHATSAPP, group_id=group_id, info=info, now=int(time.time()))
            await self._queue.execute("group name", job)
        return info

    async def ask_group(self, group_id: str) -> str:
        """Ask now, because the admin wants to know. Returns what came out of it in one word."""
        account = await asyncio.to_thread(self._read_account)
        if not account:
            return "no_key"
        async with self._one_lookup:
            info = await self._ask(account, group_id)
        if info is None:
            return "no_answer"
        if info.community:
            return "found"
        if isinstance(account, GreenAccount):
            return "never"
        return "unnamed" if info.has_community else "none"

    def _read_account(self) -> Account | None:
        """Read the account of the provider in use."""
        with self._engine.connect() as connection:
            return read_account(connection, self._box)


def _apply(connection, event: NormalizedEvent, now_ms: int) -> Outcome:
    """Run apply_event as a write job."""
    return apply_event(connection, event, now_ms)
