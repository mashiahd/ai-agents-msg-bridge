"""Applies incoming events to the database. Only approved chats ever have content stored."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, Connection, Row, delete, func, insert, or_, select, update
from sqlalchemy.dialects.sqlite import insert as upsert

from functions.funcs_chats import is_discovery_locked, MAX_TITLE
from functions.funcs_contacts import MAX_NAME, find_contacts, resolve_contact
from functions.funcs_people import note_member
from functions.funcs_retention import DAY_MS
from functions.funcs_waiting import edit_waiting, note_waiting, wipe_waiting
from models.events import (
    ChatRef, ChatState, ChatType, MessageType, NormalizedChatTitle, NormalizedEdit, NormalizedEvent,
    NormalizedMessage, NormalizedRevoke, Platform, Quote, shorten,
)  # fmt: skip
from models.tables import chat_identities, chats, messages, revocations

COMMUNITY_AGAIN_SECONDS = 7 * 24 * 3600  # a group can join a community, and a community can change its name
CLOCK_MARGIN_MS = 5 * 60 * 1000
PRIVATE, UNNAMED = "private", "unnamed"  # revocations.scope when it is not the id of a group
CHANNEL_ID_LENGTH = 14  # Telegram writes channels and large groups as -100 and at least 10 digits


@dataclass(frozen=True)
class Outcome:
    """What the caller may want to follow up on."""

    new_group: str | None = None
    unnamed_group: str | None = None  # known, but nobody told us its name yet
    unchecked_group: str | None = None  # has a name, but its community was not asked for lately


def apply_event(connection: Connection, event: NormalizedEvent, now_ms: int) -> Outcome:
    """Store what this event changes, if its chat allows it."""
    if isinstance(event, NormalizedEdit | NormalizedRevoke):
        change = _edit_message if isinstance(event, NormalizedEdit) else _revoke_message
        found = _chats_with_message(connection, event)
        allowed = [chat_id for chat_id in found if _may_change(connection, chat_id, event)]
        for chat_id in allowed:
            change(connection, chat_id, event)
        wiped = bool(allowed)
        if isinstance(event, NormalizedEdit):
            edit_waiting(connection, event, _is_named(event))
        else:
            wiped |= wipe_waiting(connection, event.platform.value, event.external_msg_id, _is_named(event))
        if isinstance(event, NormalizedRevoke) and (wiped or not found):
            _remember_revoke(connection, event, now_ms, wiped)
        return Outcome()

    chat = _find_chat(connection, event.platform, event.chat)
    approved = chat is not None and chat.state == ChatState.APPROVED
    if not approved and is_discovery_locked(connection, event.platform):
        return Outcome()
    if chat is not None and chat.state != ChatState.EXCLUDED and event.chat.title:
        connection.execute(
            update(chats).where(chats.c.id == chat.id).values(title=event.chat.title[:MAX_TITLE])
        )
    match event:
        case NormalizedMessage() if approved:
            _store_message(connection, chat, event, now_ms)
        case NormalizedMessage() if chat is None:
            return _add_pending(connection, event)
        case NormalizedMessage() if chat.state == ChatState.PENDING:
            _touch_pending(connection, chat, event)
        case NormalizedChatTitle() if chat is not None:
            connection.execute(update(chats).where(chats.c.id == chat.id).values(title=event.title[:MAX_TITLE]))
            return Outcome()
    is_unnamed = (
        chat is not None and chat.state != ChatState.EXCLUDED and chat.chat_type == ChatType.GROUP
        and not chat.title and not event.chat.title
    )  # fmt: skip
    group_id = event.chat.external_ids[0]
    if is_unnamed:
        return Outcome(unnamed_group=group_id)
    is_group = chat is not None and chat.state != ChatState.EXCLUDED and chat.chat_type == ChatType.GROUP
    is_old = is_group and (chat.community_checked_at or 0) < now_ms // 1000 - COMMUNITY_AGAIN_SECONDS
    return Outcome(unchecked_group=group_id if is_old else None)


def _find_chat(connection: Connection, platform: Platform, ref: ChatRef) -> Row | None:
    """Return the chat behind any of the ids, and learn the ids it did not have yet.

    A private chat can show up first under one id and later under another. When both already exist, a
    pending one is joined into the other. Two chats the admin decided on are never joined.
    """
    query = (
        select(chats, chat_identities.c.external_id)
        .join(chat_identities, chat_identities.c.chat_id == chats.c.id)
        .where(chat_identities.c.platform == platform.value, chat_identities.c.external_id.in_(ref.external_ids))
    )
    found = {row.external_id: row for row in connection.execute(query)}
    if not found:
        return None
    main = found.get(ref.external_ids[0]) or next(iter(found.values()))
    if main.state == ChatState.PENDING:
        main = next((row for row in found.values() if row.state != ChatState.PENDING), main)
    for twin_id in {row.id for row in found.values() if row.id != main.id and row.state == ChatState.PENDING}:
        connection.execute(
            update(chat_identities).where(chat_identities.c.chat_id == twin_id).values(chat_id=main.id)
        )
        connection.execute(delete(chats).where(chats.c.id == twin_id))
    _learn_ids(connection, platform, main.id, ref)
    return main


def _chats_with_message(connection: Connection, event: NormalizedEdit | NormalizedRevoke) -> list[int]:
    """Return the approved chats where an edited or deleted message, or a reply to it, is stored.

    Only the chat that the event names counts. One exception: a private deletion may name the person by
    an id we never saw, and deleted text must not stay, so there the message id decides. The same goes for a
    deletion on Telegram that names no chat: it never means a channel or a large group.
    """
    holds = or_(
        messages.c.external_msg_id == event.external_msg_id, messages.c.reply_to_msg_id == event.external_msg_id
    )
    query = (
        select(chats.c.id)
        .join(messages, messages.c.chat_id == chats.c.id)
        .where(
            holds,
            chats.c.platform == event.platform.value,
            chats.c.state == ChatState.APPROVED.value,
            _is_named(event),
        )
        .distinct()
    )
    return list(connection.scalars(query))


def _is_named(event: NormalizedEdit | NormalizedRevoke) -> ColumnElement[bool]:
    """Return which chats an edit or deletion may be about."""
    if event.chat is None:
        channels = select(chat_identities.c.chat_id).where(
            chat_identities.c.platform == event.platform.value,
            chat_identities.c.external_id.startswith("-"),
            func.length(chat_identities.c.external_id) >= CHANNEL_ID_LENGTH,
        )
        return chats.c.id.not_in(channels)
    named = select(chat_identities.c.chat_id).where(
        chat_identities.c.platform == event.platform.value,
        chat_identities.c.external_id.in_(event.chat.external_ids),
    )
    if isinstance(event, NormalizedRevoke) and event.chat.chat_type is ChatType.PRIVATE:
        return chats.c.chat_type == ChatType.PRIVATE.value
    return chats.c.id.in_(named)


def _learn_ids(connection: Connection, platform: Platform, chat_id: int, ref: ChatRef) -> None:
    """Remember every id of a chat."""
    rows = [{"platform": platform.value, "external_id": value, "chat_id": chat_id} for value in ref.external_ids]
    connection.execute(upsert(chat_identities).on_conflict_do_nothing(), rows)


def _sender_name(event: NormalizedMessage) -> str | None:
    """Return the name that helps the admin recognise a pending chat."""
    name = event.sender.push_name if event.sender else None
    return name[:MAX_NAME] if name else None


def _add_pending(connection: Connection, event: NormalizedMessage) -> Outcome:
    """List an unknown chat as pending, with its last message."""
    chat_id = connection.execute(
        insert(chats).values(
            platform=event.platform.value,
            chat_type=event.chat.chat_type.value,
            state=ChatState.PENDING.value,
            title=event.chat.title[:MAX_TITLE] if event.chat.title else None,
            last_sender_name=_sender_name(event),
            last_seen_at=event.timestamp_ms,
            seen_count=1,
        )
    ).inserted_primary_key[0]
    _learn_ids(connection, event.platform, chat_id, event.chat)
    _keep_last(connection, chat_id, event)
    return Outcome(new_group=event.chat.external_ids[0] if event.chat.chat_type is ChatType.GROUP and not event.chat.title else None)


def _touch_pending(connection: Connection, chat: Row, event: NormalizedMessage) -> None:
    """Note that a pending chat is active."""
    connection.execute(
        update(chats)
        .where(chats.c.id == chat.id)
        .values(
            last_seen_at=max(chat.last_seen_at, event.timestamp_ms),
            seen_count=chats.c.seen_count + 1,
            last_sender_name=_sender_name(event) or chat.last_sender_name,
        )
    )
    _keep_last(connection, chat.id, event)


def _keep_last(connection: Connection, chat_id: int, event: NormalizedMessage) -> None:
    """Keep the message for the admin to see, unless its writer deleted it already."""
    if not _is_late_copy(connection, event):
        note_waiting(connection, chat_id, event)


def _is_late_copy(connection: Connection, event: NormalizedMessage) -> bool:
    """Say whether this message was deleted before it came. A newer message with its id is another message."""
    revoked_at = _revoked_at(connection, event.platform, event.chat, event.external_msg_id)
    return revoked_at is not None and event.timestamp_ms <= revoked_at + CLOCK_MARGIN_MS


def _store_message(connection: Connection, chat: Row, event: NormalizedMessage, now_ms: int) -> None:
    """Store a message of an approved chat once."""
    if event.timestamp_ms < now_ms - chat.retention_days * DAY_MS:
        return
    seen = select(messages.c.id).where(
        messages.c.chat_id == chat.id, messages.c.external_msg_id == event.external_msg_id
    )
    if connection.scalar(seen) is not None:
        return
    if _is_late_copy(connection, event):
        return
    sender = event.sender
    contact_id = resolve_contact(connection, event.platform, sender) if sender else None
    if contact_id and not event.from_me and chat.chat_type == ChatType.GROUP:
        note_member(connection, chat.id, contact_id, event.timestamp_ms)
    connection.execute(
        insert(messages).values(
            chat_id=chat.id,
            external_msg_id=event.external_msg_id,
            contact_id=contact_id,
            from_me=int(event.from_me),
            timestamp=event.timestamp_ms,
            msg_type=event.msg_type.value,
            text=event.text,
            media_meta=json.dumps(event.media_meta, ensure_ascii=False) if event.media_meta else None,
            **(_quote_values(connection, event, chat.id, event.quote) if event.quote else {}),
        )
    )
    connection.execute(
        update(chats)
        .where(chats.c.id == chat.id)
        .values(last_seen_at=max(chat.last_seen_at, event.timestamp_ms), seen_count=chats.c.seen_count + 1)
    )


def _quote_values(connection: Connection, event: NormalizedMessage, chat_id: int, quote: Quote) -> dict:
    """Return the quote columns. A reply can carry a made-up quote, so what we stored wins over it."""
    original = connection.execute(
        select(messages).where(
            messages.c.chat_id == chat_id, messages.c.external_msg_id == quote.external_msg_id
        )
    ).one_or_none()
    if original:
        return {
            "reply_to_msg_id": quote.external_msg_id,
            "quoted_type": original.msg_type,
            "quoted_preview": shorten(original.text),
            "quoted_from_me": original.from_me,
            "quoted_contact_id": original.contact_id,
        }
    if _revoked_at(connection, event.platform, event.chat, quote.external_msg_id) is not None:
        return {"reply_to_msg_id": quote.external_msg_id, "quoted_type": MessageType.REVOKED.value}
    return {
        "reply_to_msg_id": quote.external_msg_id,
        "quoted_type": quote.msg_type.value,
        "quoted_preview": quote.preview,
        "quoted_from_me": 0,
        "quoted_contact_id": resolve_contact(connection, event.platform, quote.sender) if quote.sender else None,
    }


def _may_change(connection: Connection, chat_id: int, event: NormalizedEdit | NormalizedRevoke) -> bool:
    """Say whether this person may change the message. A modified client can name anyone's message."""
    query = select(messages.c.from_me, messages.c.contact_id).where(
        messages.c.chat_id == chat_id, messages.c.external_msg_id == event.external_msg_id
    )
    original = connection.execute(query).one_or_none()
    if original is None:
        return True  # nothing to edit, and a deletion only wipes quotes
    if isinstance(event, NormalizedRevoke) and event.from_me is None:
        return True  # the platform itself says it is gone
    in_group = event.chat.chat_type is ChatType.GROUP
    if isinstance(event, NormalizedRevoke) and in_group:
        return True  # group admins delete for others, and the event does not say who is an admin
    if bool(original.from_me) != event.from_me:
        return False
    if event.from_me or not in_group:
        return True  # a private chat has one other person
    return event.sender is not None and original.contact_id in find_contacts(
        connection, event.platform, event.sender
    )


def _remember_revoke(connection: Connection, event: NormalizedRevoke, now_ms: int, wiped: bool) -> None:
    """Keep the id of a deleted message, never its content: a late copy or an old backup may still hold it.

    Always when something was wiped. Else only for a chat that may store messages, or one we do not know yet.
    """
    if event.chat is None:
        scopes = (UNNAMED,)
    else:
        states = set(
            connection.scalars(
                select(chats.c.state)
                .join(chat_identities, chat_identities.c.chat_id == chats.c.id)
                .where(
                    chat_identities.c.platform == event.platform.value,
                    chat_identities.c.external_id.in_(event.chat.external_ids),
                )
            )
        )
        is_private = event.chat.chat_type is ChatType.PRIVATE
        may_store = states <= {ChatState.APPROVED.value, ChatState.PENDING.value} and (bool(states) or is_private)  # a person can come under a new id
        if not wiped and not may_store:
            return
        scopes = (PRIVATE,) if is_private else event.chat.external_ids
    rows = [
        {
            "platform": event.platform.value,
            "scope": scope,
            "external_msg_id": event.external_msg_id,
            "revoked_at": now_ms,
        }
        for scope in scopes
    ]
    for row in rows:
        _add_revocation(connection, row)


def _add_revocation(connection: Connection, row: Mapping[str, Any]) -> None:
    """Store one deletion. An id that was used and deleted again counts from the latest time."""
    new = upsert(revocations).values(**row)
    latest = func.max(revocations.c.revoked_at, new.excluded.revoked_at)
    connection.execute(
        new.on_conflict_do_update(index_elements=["platform", "scope", "external_msg_id"], set_={"revoked_at": latest})
    )


def _revoked_at(connection: Connection, platform: Platform, ref: ChatRef, message_id: str) -> int | None:
    """Return when a message of this chat was deleted, or None."""
    if ref.chat_type is ChatType.PRIVATE:
        scopes = (PRIVATE, UNNAMED)
    elif any(name.startswith("-") and len(name) >= CHANNEL_ID_LENGTH for name in ref.external_ids):
        scopes = ref.external_ids
    else:
        scopes = (*ref.external_ids, UNNAMED)
    return connection.scalar(
        select(func.max(revocations.c.revoked_at)).where(
            revocations.c.platform == platform.value,
            revocations.c.scope.in_(scopes),
            revocations.c.external_msg_id == message_id,
        )
    )


def replay_revocations(current: Connection, restored: Connection) -> None:
    """Delete in a restored database what was deleted in the current one."""
    for row in current.execute(select(revocations)):
        _add_revocation(restored, row._mapping)
        if row.scope == UNNAMED:
            chat = None
        elif row.scope == PRIVATE:
            chat = ChatRef(ChatType.PRIVATE, ())
        else:
            chat = ChatRef(ChatType.GROUP, (row.scope,))
        event = NormalizedRevoke(Platform(row.platform), chat, row.external_msg_id)
        wipe_waiting(restored, row.platform, row.external_msg_id, _is_named(event), row.revoked_at + CLOCK_MARGIN_MS)
        for chat_id in _chats_with_message(restored, event):
            used_again = select(messages.c.id).where(
                messages.c.chat_id == chat_id,
                messages.c.external_msg_id == row.external_msg_id,
                messages.c.timestamp > row.revoked_at + CLOCK_MARGIN_MS,
            )
            if restored.scalar(used_again) is None:
                _revoke_message(restored, chat_id, event)


def _edit_message(connection: Connection, chat_id: int, event: NormalizedEdit) -> None:
    """Replace the text, unless the message is deleted or already has a newer edit."""
    connection.execute(
        update(messages)
        .where(
            messages.c.chat_id == chat_id,
            messages.c.external_msg_id == event.external_msg_id,
            messages.c.is_deleted == 0,
            (messages.c.edited_at.is_(None)) | (messages.c.edited_at <= event.edited_at_ms),
        )
        .values(text=event.text, is_edited=1, edited_at=event.edited_at_ms)
    )


def _revoke_message(connection: Connection, chat_id: int, event: NormalizedRevoke) -> None:
    """Wipe a deleted message, and every quote of it."""
    connection.execute(
        update(messages)
        .where(messages.c.chat_id == chat_id, messages.c.external_msg_id == event.external_msg_id)
        .values(
            is_deleted=1,
            msg_type=MessageType.REVOKED.value,
            text=None,
            media_meta=None,
            reply_to_msg_id=None,
            quoted_type=None,
            quoted_preview=None,
            quoted_contact_id=None,
            quoted_from_me=0,
        )
    )
    connection.execute(
        update(messages)
        .where(messages.c.chat_id == chat_id, messages.c.reply_to_msg_id == event.external_msg_id)
        .values(quoted_type=MessageType.REVOKED.value, quoted_preview=None)
    )
