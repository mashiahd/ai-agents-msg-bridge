"""Asks GREEN-API from time to time whether the phone is still connected. Its own news can get lost."""

import asyncio
import logging
import time
from functools import partial

import httpx2
from sqlalchemy import Engine

from functions.funcs_crypto import SecretBox
from functions.funcs_secrets import SecretName, secret_status
from functions.funcs_whatsapp import note_state, read_green
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from integrations.integration_greenapi import GreenAccount, GreenError, read_state

logger = logging.getLogger(__name__)
EVERY_SECONDS = 10 * 60


class PhoneChecker:
    """Notes the state of the account. The watchdog alerts when it is bad."""

    def __init__(self, queue: WriteQueue, engine: Engine, box: SecretBox, client: httpx2.AsyncClient) -> None:
        self._queue, self._engine, self._box, self._client = queue, engine, box, client

    async def run(self) -> None:
        """Check every ten minutes. One failure never stops the next check."""
        while True:
            await asyncio.sleep(EVERY_SECONDS)
            try:
                await self.check()
            except (GreenError, QueueFull, QueueClosed):
                pass  # already logged
            except Exception:
                logger.exception("phone check failed")

    async def check(self) -> None:
        """Ask once, if GREEN-API is set up. No answer says nothing about the phone."""
        account = await asyncio.to_thread(self._read_account)
        if account is None:
            return
        state = await read_state(self._client, account)
        await self._queue.execute("note provider state", partial(note_state, state=state.value, at=int(time.time())))

    def _read_account(self) -> GreenAccount | None:
        """Return the account once it was connected, not only saved."""
        with self._engine.connect() as connection:
            if not secret_status(connection, SecretName.GREENAPI_WEBHOOK_SECRET).is_set:
                return None
            return read_green(connection, self._box)
