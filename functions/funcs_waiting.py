"""The last message of a chat that waits for a decision, so that the admin sees what the chat is about.

One message per chat: a newer one replaces it, and any decision deletes it. Agents never get it.
"""

from collections.abc import Iterable

from sqlalchemy import ColumnElement, Connection, Row, delete, select, update
from sqlalchemy.dialects.sqlite import insert as upsert

from models.events import ChatState, NormalizedEdit, NormalizedMessage
from models.tables import chats, waiting_messages

MAX_TEXT, MAX_SENDER = 300, 60


def _cut(text: str | None) -> str | None:
    """Keep the beginning of a text, on one line."""
    line = " ".join(text.split()) if text else ""
    return (line[:MAX_TEXT] + "…" if len(line) > MAX_TEXT else line) or None


def note_waiting(connection: Connection, chat_id: int, event: NormalizedMessage) -> None:
    """Keep this message instead of the one before, unless it is older."""
    name = event.sender.push_name if event.sender else None
    row = {
        "external_msg_id": event.external_msg_id, "timestamp": event.timestamp_ms, "from_me": int(event.from_me),
        "sender_name": name[:MAX_SENDER] if name else None, "msg_type": event.msg_type.value, "text": _cut(event.text),
    }  # fmt: skip
    new = upsert(waiting_messages).values(chat_id=chat_id, **row)
    connection.execute(
        new.on_conflict_do_update(index_elements=["chat_id"], set_=row, where=waiting_messages.c.timestamp <= event.timestamp_ms)
    )


def _held(named: ColumnElement[bool], platform: str, message_id: str) -> ColumnElement[bool]:
    """Match the kept message with this id, in the chats an event names."""
    waiting = select(chats.c.id).where(chats.c.platform == platform, chats.c.state == ChatState.PENDING.value, named)
    return (waiting_messages.c.external_msg_id == message_id) & waiting_messages.c.chat_id.in_(waiting)


def edit_waiting(connection: Connection, event: NormalizedEdit, named: ColumnElement[bool]) -> None:
    """Show the corrected text."""
    connection.execute(
        update(waiting_messages)
        .where(_held(named, event.platform.value, event.external_msg_id), waiting_messages.c.from_me == int(event.from_me))
        .values(text=_cut(event.text))
    )


def wipe_waiting(connection: Connection, platform: str, message_id: str, named: ColumnElement[bool], up_to_ms: int | None = None) -> bool:
    """Delete a message that its writer deleted. `up_to_ms`: a newer message with this id is another one."""
    where = [_held(named, platform, message_id)]
    if up_to_ms is not None:
        where.append(waiting_messages.c.timestamp <= up_to_ms)
    return connection.execute(delete(waiting_messages).where(*where)).rowcount > 0


def drop_waiting(connection: Connection, chat_id: int) -> None:
    """The chat was decided."""
    connection.execute(delete(waiting_messages).where(waiting_messages.c.chat_id == chat_id))


def read_waiting(connection: Connection, chat_ids: Iterable[int]) -> dict[int, Row]:
    """Return the last message of each of these chats, for the admin only."""
    query = (
        select(waiting_messages)
        .join(chats, chats.c.id == waiting_messages.c.chat_id)
        .where(waiting_messages.c.chat_id.in_(list(chat_ids)), chats.c.state == ChatState.PENDING.value)
    )
    return {row.chat_id: row for row in connection.execute(query)}
