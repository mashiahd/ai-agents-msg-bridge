"""Deleting a chat from the list: everything about it goes, and the next message brings it back as a new chat.

What stays is a hash of its ids and the time, so that restoring an older backup does not bring its messages back.
"""

import hashlib

from sqlalchemy import Connection, delete, exists, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as upsert

from functions.funcs_chats import ChatNotFound, get_chat
from models.events import ChatState, Platform
from models.tables import chat_identities, chat_members, chats, contact_identities, contacts, forgotten_chats, messages


def forget_chat(connection: Connection, platform: Platform, chat_id: int, expected: ChatState | None, now: int) -> None:
    """Delete a chat with its messages. `expected`: a list can be old, so only a chat that is still in that state."""
    chat = get_chat(connection, platform, chat_id)
    if expected is not None and chat.state is not expected:
        raise ChatNotFound
    _forget(connection, platform, chat_id, now)


def forget_all(connection: Connection, platform: Platform, state: ChatState, now: int) -> int:
    """Delete every chat of a state that holds no messages. Returns how many."""
    if state is ChatState.APPROVED:
        raise ValueError("approved chats are deleted one by one")
    found = list(connection.scalars(select(chats.c.id).where(chats.c.platform == platform.value, chats.c.state == state.value)))
    for chat_id in found:
        _forget(connection, platform, chat_id, now)
    return len(found)


def _forget(connection: Connection, platform: Platform, chat_id: int, now: int) -> None:
    """Remember the hash, then delete the chat and the people nobody needs any more."""
    ids = list(connection.scalars(select(chat_identities.c.external_id).where(chat_identities.c.chat_id == chat_id)))
    rows = [{"id_hash": _hash(platform.value, value), "forgotten_at": now} for value in ids]
    if rows:
        new = upsert(forgotten_chats)
        connection.execute(new.on_conflict_do_update(index_elements=["id_hash"], set_={"forgotten_at": new.excluded.forgotten_at}), rows)
    connection.execute(delete(chats).where(chats.c.id == chat_id))  # messages, ids, members and the list of sent ones go with it
    _delete_unneeded(connection)


def _delete_unneeded(connection: Connection) -> None:
    """Delete people whom no chat knows any more, also those an earlier exclusion left. Not those the admin named."""
    is_elsewhere = or_(
        exists().where(chat_members.c.contact_id == contacts.c.id),
        exists().where(messages.c.contact_id == contacts.c.id),
        exists().where(messages.c.quoted_contact_id == contacts.c.id),
        exists().where(
            contact_identities.c.contact_id == contacts.c.id,
            chat_identities.c.platform == contact_identities.c.platform,
            chat_identities.c.external_id == contact_identities.c.identifier_value,
        ),
    )
    connection.execute(delete(contacts).where(contacts.c.custom_name.is_(None), ~is_elsewhere))


def _hash(platform: str, external_id: str) -> str:
    """An id can be a phone number, so only its hash is kept."""
    return hashlib.sha256(f"{platform}:{external_id}".encode()).hexdigest()


def replay_forgotten(current: Connection, restored: Connection) -> None:
    """Delete in a restored database what the admin deleted after the backup was made."""
    gone = {row.id_hash: row.forgotten_at for row in current.execute(select(forgotten_chats))}
    for row in current.execute(select(forgotten_chats)):
        new = upsert(forgotten_chats).values(**row._mapping)
        latest = func.max(forgotten_chats.c.forgotten_at, new.excluded.forgotten_at)
        restored.execute(new.on_conflict_do_update(index_elements=["id_hash"], set_={"forgotten_at": latest}))
    if not gone:
        return
    decided = {
        _hash(row.platform, row.external_id)
        for row in current.execute(
            select(chat_identities.c.platform, chat_identities.c.external_id)
            .join(chats, chats.c.id == chat_identities.c.chat_id)
            .where(chats.c.state != ChatState.PENDING.value)
        )
    }
    found: dict[int, tuple[str, int, bool]] = {}
    for row in restored.execute(select(chat_identities)):
        name = _hash(row.platform, row.external_id)
        if name in gone:
            _, at, is_decided = found.get(row.chat_id, (row.platform, 0, False))
            found[row.chat_id] = (row.platform, max(at, gone[name]), is_decided or name in decided)
    for chat_id, (platform, at, is_decided) in found.items():
        if is_decided:  # it came back and was decided again: only what is older than the deletion goes
            restored.execute(delete(messages).where(messages.c.chat_id == chat_id, messages.c.timestamp <= at * 1000))
            restored.execute(update(chats).where(chats.c.id == chat_id).values(last_sender_name=None))
        else:
            _forget(restored, Platform(platform), chat_id, at)
