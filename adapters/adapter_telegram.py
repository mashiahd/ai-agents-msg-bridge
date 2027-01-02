"""Telethon messages → our event objects. Pure: it never asks Telegram for anything."""

from typing import Any

from telethon import types, utils

from models.events import (
    ChatRef, ChatType, IdentifierType, MessageType, NormalizedEdit, NormalizedMessage, NormalizedRevoke, Person,
    Platform, Quote, shorten,
)  # fmt: skip

OWN_NOTES = "Saved Messages"  # what Telegram calls the chat with yourself
TG = Platform.TELEGRAM
_PLACES = (types.MessageMediaGeo, types.MessageMediaGeoLive, types.MessageMediaVenue)
_TEXT_ONLY = (type(None), types.MessageMediaEmpty, types.MessageMediaWebPage)
_PEERS = {types.InputPeerUser: "user", types.InputPeerChannel: "channel"}


def telegram_message(message: Any, chat: Any, sender: Any, peer: Any) -> NormalizedMessage | None:
    """Turn a new message into an event. `chat` and `sender` are what Telegram told about them, or None."""
    kind, text = _classify(message)
    if kind is MessageType.TEXT and not text:
        return None
    from_me = bool(message.out)
    return NormalizedMessage(
        platform=TG,
        chat=_chat(message, chat),
        external_msg_id=str(message.id),
        from_me=from_me,
        timestamp_ms=_ms(message.date),
        msg_type=kind,
        sender=None if from_me else _person(message, sender),
        text=text,
        media_meta=_media_meta(message, kind, peer),
        quote=_quote(message),
    )


def telegram_edit(message: Any, chat: Any, sender: Any) -> NormalizedEdit | None:
    """Turn an edit into an event. A new reaction or link preview also arrives as an edit, but is hidden."""
    if message.edit_hide or message.edit_date is None:
        return None
    from_me = bool(message.out)
    return NormalizedEdit(
        platform=TG,
        chat=_chat(message, chat),
        external_msg_id=str(message.id),
        edited_at_ms=_ms(message.edit_date),
        text=_classify(message)[1] or "",
        from_me=from_me,
        sender=None if from_me else _person(message, sender),
    )


def telegram_deletions(message_ids: list[int], channel: Any) -> list[NormalizedRevoke]:
    """Turn a deletion into events. Telegram names the chat only for channels and large groups."""
    chat = ChatRef(ChatType.GROUP, (str(utils.get_peer_id(channel)),)) if channel else None
    return [NormalizedRevoke(TG, chat, str(message_id)) for message_id in message_ids]


def _ms(moment: Any) -> int:
    """Turn a time into milliseconds."""
    return int(moment.timestamp() * 1000)


def _chat(message: Any, chat: Any) -> ChatRef:
    """Name the chat. Its id says what it is: a person is positive, a group or channel negative."""
    chat_type = ChatType.PRIVATE if isinstance(message.peer_id, types.PeerUser) else ChatType.GROUP
    return ChatRef(chat_type, (str(utils.get_peer_id(message.peer_id)),), title=OWN_NOTES if getattr(chat, "is_self", False) else _name(chat))


def _name(entity: Any) -> str | None:
    """Return the name of a person, group or channel."""
    return (utils.get_display_name(entity).strip() or None) if entity else None


def _person(message: Any, sender: Any) -> Person:
    """Name the sender. A channel, or an admin who hides behind the group, counts as one."""
    peer_id = utils.get_peer_id(message.from_id or message.peer_id)
    identifiers = [(IdentifierType.TG_USER_ID, str(peer_id))]
    if sender is None or utils.get_peer_id(sender) != peer_id:
        return Person(tuple(identifiers))
    names = [name.username for name in getattr(sender, "usernames", None) or [] if name.active]
    if username := getattr(sender, "username", None) or next(iter(names), None):
        identifiers.append((IdentifierType.TG_USERNAME, username))
    phone = getattr(sender, "phone", None)
    if phone and phone.isdigit():
        identifiers.append((IdentifierType.PHONE, phone))
    return Person(tuple(identifiers), _name(sender))


def _classify(message: Any) -> tuple[MessageType, str | None]:
    """Return the type of a message and the text to show."""
    media, text = message.media, message.message or None
    if isinstance(media, _TEXT_ONLY):
        return MessageType.TEXT, text
    if isinstance(media, types.MessageMediaPhoto):
        return MessageType.IMAGE, text
    if isinstance(media, types.MessageMediaDocument):
        return _document_type(message), text
    if isinstance(media, _PLACES):
        parts = (getattr(media, "title", None), getattr(media, "address", None))
        return MessageType.LOCATION, ", ".join(part for part in parts if part) or text
    if isinstance(media, types.MessageMediaContact):
        return MessageType.CONTACT, f"{media.first_name} {media.last_name}".strip() or None
    if isinstance(media, types.MessageMediaPoll):
        return MessageType.POLL, media.poll.question.text or None
    return MessageType.OTHER, text


def _document_type(message: Any) -> MessageType:
    """Tell files apart."""
    if message.sticker:
        return MessageType.STICKER
    if message.voice or message.audio:
        return MessageType.AUDIO
    if message.video or message.video_note or message.gif:
        return MessageType.VIDEO
    return MessageType.DOCUMENT


def _media_meta(message: Any, kind: MessageType, peer: Any) -> dict[str, Any] | None:
    """Keep what is needed to describe a file and to ask Telegram for it later. The file itself stays there.

    A photo that destroys itself is not offered.
    """
    media = message.media
    if not isinstance(media, types.MessageMediaPhoto | types.MessageMediaDocument) or media.ttl_seconds:
        return None
    if message.file is None or (where := _stored_peer(peer)) is None:
        return None
    details = {
        "mimetype": message.file.mime_type,
        "fileSize": message.file.size,
        "fileName": None if kind is MessageType.STICKER else message.file.name,
        "duration": message.file.duration,
    }
    return {name: value for name, value in details.items() if value is not None} | {"peer": where}


def _stored_peer(peer: Any) -> list[Any] | None:
    """Write down how to address the chat. Not secret: it works for this account only."""
    if isinstance(peer, types.InputPeerChat):
        return ["chat", peer.chat_id, 0]
    if name := _PEERS.get(type(peer)):
        return [name, peer.user_id if name == "user" else peer.channel_id, peer.access_hash]
    return ["self", 0, 0] if isinstance(peer, types.InputPeerSelf) else None


def input_peer(stored: list[Any]) -> Any:
    """Turn what `_stored_peer` wrote back into an address."""
    name, peer_id, access_hash = stored
    if name == "self":
        return types.InputPeerSelf()
    if name == "chat":
        return types.InputPeerChat(peer_id)
    return (types.InputPeerUser if name == "user" else types.InputPeerChannel)(peer_id, access_hash)


def _quote(message: Any) -> Quote | None:
    """Return what a message replies to. Telegram sends only the id, so the stored original has the rest."""
    reply = message.reply_to
    if not isinstance(reply, types.MessageReplyHeader) or not reply.reply_to_msg_id:
        return None
    is_topic_only = reply.forum_topic and not reply.reply_to_top_id
    if is_topic_only or reply.reply_to_peer_id:  # not a reply, or to a message of another chat
        return None
    return Quote(str(reply.reply_to_msg_id), MessageType.OTHER, None, shorten(reply.quote_text))
