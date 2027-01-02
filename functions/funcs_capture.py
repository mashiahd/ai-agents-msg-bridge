"""Raw Capture: keeps the next few webhook payloads of approved chats as they came, to look at an unknown shape.

In memory only: they hold message text, so they never reach the database, a backup or the log.
"""

import copy
import json
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, Engine, select

from adapters.adapter_greenapi import whatsapp_id
from models.events import ChatState, NormalizedEvent, NormalizedRevoke, Platform
from models.tables import chat_identities, chats

MAX_ITEMS = 10
LISTEN_SECONDS = KEEP_SECONDS = 3600
KEPT_REVOKED = 1000
HIDDEN = "[hidden]"
_SECRET_KEYS = frozenset({"sessionid", "apikey", "token", "secret", "accesstoken", "webhooksecret"})
_CHAT_KEYS = ("remoteJid", "chatId")  # of WasenderAPI, of GREEN-API


@dataclass(frozen=True)
class Captured:
    """One payload, without the provider's own keys."""

    at: int  # epoch seconds
    text: str = field(repr=False)
    chat_ids: frozenset[str] = field(repr=False)


class RawCapture:
    """Off until the admin turns it on. Turns itself off after MAX_ITEMS payloads or an hour."""

    def __init__(self, engine: Engine, clock: Callable[[], float] = time.time) -> None:
        self._engine = engine
        self._clock = clock
        self._until = 0.0
        self._items: list[Captured] = []
        self._revoked: deque[str] = deque(maxlen=KEPT_REVOKED)  # a payload can still be on its way
        self._lock = threading.Lock()  # deletions come from the event loop, the rest from threads

    @property
    def is_on(self) -> bool:
        """Say whether payloads are being kept."""
        return self._clock() < self._until and len(self._items) < MAX_ITEMS

    def start(self) -> None:
        """Forget the old payloads and listen for new ones."""
        self.clear()
        self._until = self._clock() + LISTEN_SECONDS

    def clear(self) -> None:
        """Turn off and forget everything."""
        with self._lock:
            self._until = 0.0
            self._items = []

    def forget_revoked(self, events: Sequence[NormalizedEvent]) -> None:
        """Drop payloads that hold a deleted message, also as a quote. Call for every webhook."""
        gone = {event.external_msg_id for event in events if isinstance(event, NormalizedRevoke)}
        if not gone or not (self._items or self.is_on):
            return
        with self._lock:
            self._revoked.extend(gone)
            self._items = [item for item in self._items if not any(name in item.text for name in gone)]

    def offer(self, payload: Any, events: Sequence[NormalizedEvent]) -> None:
        """Keep a payload if capture is on and every chat in it is approved. Reads the database: run in a thread."""
        if not self.is_on or any(isinstance(event, NormalizedRevoke) for event in events):
            return
        chat_ids = frozenset(_find_chats(payload))
        with self._engine.connect() as connection:
            if not _are_approved(connection, chat_ids):
                return
        text = json.dumps(_hide_secrets(copy.deepcopy(payload)), ensure_ascii=False, indent=2)
        with self._lock:
            if self.is_on and not any(name in text for name in self._revoked):
                self._items.append(Captured(int(self._clock()), text, chat_ids))

    def read(self, connection: Connection) -> list[Captured]:
        """Return the payloads whose chats are still approved, oldest first. Drops the others and the old ones."""
        oldest = self._clock() - KEEP_SECONDS
        gone = [item for item in self._items if item.at <= oldest or not _are_approved(connection, item.chat_ids)]
        with self._lock:  # only take away: something may have been deleted meanwhile
            self._items = [item for item in self._items if not any(item is old for old in gone)]
            return list(self._items)


def _find_chats(value: Any) -> set[str]:
    """Collect every chat id anywhere in a payload, also in parts that the adapter does not understand."""
    found, waiting = set(), [value]
    while waiting:
        part = waiting.pop()
        if isinstance(part, dict):
            found.update(_chat_id(part[name]) for name in _CHAT_KEYS if name in part)
            waiting.extend(part.values())
        elif isinstance(part, list):
            waiting.extend(part)
    return found


def _chat_id(value: Any) -> str:
    """Write an id the way it is stored. Something that is no id matches no chat."""
    return whatsapp_id(value) or (value if isinstance(value, str) else "")


def _are_approved(connection: Connection, chat_ids: frozenset[str]) -> bool:
    """Say whether there is a chat, and all of them are approved now."""
    query = (
        select(chat_identities.c.external_id)
        .join(chats, chats.c.id == chat_identities.c.chat_id)
        .where(
            chats.c.platform == Platform.WHATSAPP.value,
            chats.c.state == ChatState.APPROVED.value,
            chat_identities.c.external_id.in_(chat_ids),
        )
    )
    return bool(chat_ids) and set(connection.scalars(query)) == chat_ids


def _hide_secrets(value: Any) -> Any:
    """Blank the provider's own keys. Changes the value in place."""
    waiting = [value]
    while waiting:
        part = waiting.pop()
        if isinstance(part, dict):
            for name in part:
                if name.lower().replace("_", "") in _SECRET_KEYS:
                    part[name] = HIDDEN
            waiting.extend(part.values())
        elif isinstance(part, list):
            waiting.extend(part)
    return value
