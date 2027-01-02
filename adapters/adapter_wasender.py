"""WasenderAPI (WhatsApp) webhook payloads → our event objects. Pure: odd input is skipped, never raised."""

import math
import re
from typing import Any

from models.events import (
    ChatRef,
    ChatType,
    IdentifierType,
    MessageType,
    NormalizedChatTitle,
    NormalizedEdit,
    NormalizedEvent,
    NormalizedMessage,
    NormalizedRevoke,
    Person,
    Platform,
    Quote,
    shorten,
)

_MESSAGE_EVENTS = {
    "messages.upsert",
    "messages.received",
    "messages-group.received",
    "messages-personal.received",
}
_GROUP_EVENTS = {"groups.upsert", "groups.update"}
_GROUP_SUFFIX, _PHONE_SUFFIX, _LID_SUFFIX = "@g.us", "@s.whatsapp.net", "@lid"
_DEVICE = re.compile(r":[0-9]+(?=@)")
_BARE_PHONE = re.compile(r"\+?([0-9]+)")

_WRAPPERS = (
    "ephemeralMessage",
    "viewOnceMessage",
    "viewOnceMessageV2",
    "viewOnceMessageV2Extension",
    "documentWithCaptionMessage",
    "deviceSentMessage",
)
_MAX_SECONDS = 1_000_000  # of a recording, about 11 days
_MAX_WRAPPERS = 5
_CONTENT = {
    "conversation": MessageType.TEXT,
    "extendedTextMessage": MessageType.TEXT,
    "imageMessage": MessageType.IMAGE,
    "videoMessage": MessageType.VIDEO,
    "ptvMessage": MessageType.VIDEO,
    "audioMessage": MessageType.AUDIO,
    "documentMessage": MessageType.DOCUMENT,
    "stickerMessage": MessageType.STICKER,
    "locationMessage": MessageType.LOCATION,
    "liveLocationMessage": MessageType.LOCATION,
    "contactMessage": MessageType.CONTACT,
    "contactsArrayMessage": MessageType.CONTACT,
    "pollCreationMessage": MessageType.POLL,
    "pollCreationMessageV2": MessageType.POLL,
    "pollCreationMessageV3": MessageType.POLL,
}
_SIDE_KEYS = {"senderKeyDistributionMessage", "messageContextInfo"}
_SKIPPED_KEYS = {"reactionMessage", "pollUpdateMessage"}
_MEDIA_TYPES = {
    MessageType.IMAGE,
    MessageType.VIDEO,
    MessageType.AUDIO,
    MessageType.DOCUMENT,
    MessageType.STICKER,
}
_MEDIA_KEYS = (
    "url",
    "directPath",
    "mediaKey",
    "fileSha256",
    "fileEncSha256",
    "mimetype",
    "fileName",
    "fileLength",
)

_REVOKE_TYPES = (0, "REVOKE")
_EDIT_TYPES = (14, "MESSAGE_EDIT")
_MS_FROM = 100_000_000_000
_MAX_AHEAD_MS = 5 * 60 * 1000


def parse_wasender(payload: object, now_ms: int) -> list[NormalizedEvent]:
    """Turn one webhook payload into events, skipping whatever cannot be understood."""
    if not isinstance(payload, dict) or not isinstance(payload.get("event"), str):
        return []
    name, data = payload["event"], payload.get("data")
    stamp = payload.get("timestamp")
    if name in _MESSAGE_EVENTS:
        items = _as_list(data.get("messages")) if isinstance(data, dict) else []
        events = [_message(item, stamp, now_ms) for item in items]
    elif name == "messages.delete":
        keys = _as_list(data.get("keys")) if isinstance(data, dict) else []
        if not keys:
            keys = [item.get("key") for item in _as_list(data) if isinstance(item, dict)]
        events = [_revoke(key) for key in keys]
    elif name == "messages.update":
        events = [_update(item, stamp, now_ms) for item in _as_list(data)]
    elif name in _GROUP_EVENTS:
        events = [_title(group) for group in _as_list(data)]
    else:
        return []
    return [event for event in events if event is not None]


def _as_list(value: object) -> list:
    """Accept one object or a list of them."""
    if isinstance(value, dict):
        return [value]
    return value if isinstance(value, list) else []


def _string(value: object) -> str | None:
    """Keep a string that has something besides whitespace, exactly as written."""
    return value if isinstance(value, str) and value.strip() else None


def _private_id(value: object) -> str | None:
    """Normalize the id of one person: a phone JID or a LID, without the device part."""
    if not isinstance(value, str):
        return None
    bare = _BARE_PHONE.fullmatch(value)
    if bare:
        return bare[1] + _PHONE_SUFFIX
    value = _DEVICE.sub("", value)
    for suffix in (_PHONE_SUFFIX, _LID_SUFFIX):
        if value.endswith(suffix) and len(value) > len(suffix):
            return value
    return None


def _chat(key: dict) -> ChatRef | None:
    """Find the chat of a message key, by every id the key gives for it."""
    remote = key.get("remoteJid")
    if isinstance(remote, str) and remote.endswith(_GROUP_SUFFIX):
        group = _DEVICE.sub("", remote)
        return ChatRef(ChatType.GROUP, (group,)) if len(group) > len(_GROUP_SUFFIX) else None
    main = _private_id(remote)
    if main is None:
        return None
    ids = [main]
    if key.get("fromMe") is not True:
        ids += [other for name in ("senderPn", "cleanedSenderPn", "senderLid") if (other := _private_id(key.get(name)))]
    return ChatRef(ChatType.PRIVATE, tuple(dict.fromkeys(ids)))


def _person(ids: list[object], cleaned: object = None, push_name: object = None) -> Person | None:
    """Build a sender from raw ids and an already cleaned phone number."""
    found = [jid for value in ids if (jid := _private_id(value))]
    if isinstance(cleaned, str) and (phone := _BARE_PHONE.fullmatch(cleaned)):
        found.append(phone[1] + _PHONE_SUFFIX)
    jids = [value for value in found if value.endswith(_PHONE_SUFFIX)]
    identifiers = [(IdentifierType.JID, jid) for jid in jids]
    identifiers += [(IdentifierType.LID, value) for value in found if value.endswith(_LID_SUFFIX)]
    phones = (jid.removesuffix(_PHONE_SUFFIX) for jid in jids)
    identifiers += [(IdentifierType.PHONE, phone) for phone in phones if phone.isdigit()]
    if not identifiers:
        return None
    name = push_name.strip() if isinstance(push_name, str) else ""
    return Person(tuple(dict.fromkeys(identifiers)), name or None)


def _sender(key: dict, chat: ChatRef, push_name: object) -> Person | None:
    """Find who sent an incoming message."""
    if chat.chat_type == ChatType.GROUP:
        ids = [key.get("participant"), key.get("participantPn"), key.get("participantLid")]
        return _person(ids, key.get("cleanedParticipantPn"), push_name)
    ids = [key.get("remoteJid"), key.get("senderPn"), key.get("senderLid")]
    return _person(ids, key.get("cleanedSenderPn"), push_name)


def _number(value: object) -> int | float | None:
    """Read a number: int, float, numeric string or a 64-bit {low, high} pair."""
    if isinstance(value, dict):
        low, high = value.get("low"), value.get("high")
        if type(low) is not int or type(high) is not int:
            return None
        return (high << 32) + (low & 0xFFFFFFFF)
    if isinstance(value, str):
        try:
            value = int(value) if value.isascii() and value.isdigit() else float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return None if isinstance(value, float) and math.isnan(value) else value


def _to_ms(number: int | float, now_ms: int) -> int:
    """Turn seconds or milliseconds into milliseconds. An impossible time becomes now."""
    millis = number if number > _MS_FROM else number * 1000
    if not 0 < millis <= now_ms + _MAX_AHEAD_MS:
        return now_ms
    return int(millis) or now_ms


def _time(item: dict, payload_stamp: object, now_ms: int) -> int:
    """Time of an item: its own, else the payload's, else now."""
    for value in (item.get("messageTimestamp"), payload_stamp):
        number = _number(value)
        if number is not None:
            return _to_ms(number, now_ms)
    return now_ms


def _inner(value: object) -> object:
    """The message held by a {"message": {...}} envelope."""
    return value.get("message") if isinstance(value, dict) else None


def _unwrap(message: object) -> object:
    """Take the content out of disappearing, view-once, caption and device-sent envelopes."""
    for _ in range(_MAX_WRAPPERS):
        if not isinstance(message, dict):
            break
        wrapper = next((name for name in _WRAPPERS if isinstance(_inner(message.get(name)), dict)), None)
        if wrapper is None:
            break
        message = message[wrapper]["message"]
    return message


def _own_text(kind: str, content: Any) -> str | None:
    """The text a content object carries itself."""
    if kind == "conversation":
        return _string(content)
    msg_type = _CONTENT.get(kind)
    if msg_type is None or not isinstance(content, dict):
        return None
    if kind == "extendedTextMessage":
        return _string(content.get("text"))
    if msg_type == MessageType.LOCATION:
        parts = (_string(content.get("name")), _string(content.get("address")))
        return ", ".join(part for part in parts if part) or None
    if kind == "contactsArrayMessage":
        contacts = content.get("contacts")
        contacts = contacts if isinstance(contacts, list) else []
        names = [_string(c.get("displayName")) for c in contacts if isinstance(c, dict)]
        return ", ".join(name for name in names if name) or _string(content.get("displayName"))
    if msg_type == MessageType.CONTACT:
        return _string(content.get("displayName"))
    if msg_type == MessageType.POLL:
        return _string(content.get("name"))
    return _string(content.get("caption"))


def _classify(message: object, body: object) -> tuple[MessageType, str | None, object] | None:
    """Type, text and content object of an unwrapped message. None means: not a message to keep."""
    body = _string(body)
    if message is None or message == {}:
        return (MessageType.TEXT, body, None) if body else None
    if not isinstance(message, dict):
        return None
    for kind, msg_type in _CONTENT.items():
        content = message.get(kind)
        if content is None:
            continue
        if not isinstance(content, str if kind == "conversation" else dict):
            return None
        return msg_type, _own_text(kind, content) or body, content
    rest = [value for name, value in message.items() if name not in _SIDE_KEYS]
    if not rest or _SKIPPED_KEYS & message.keys():
        return None
    content = next((value for value in rest if isinstance(value, dict)), None)
    return (MessageType.TEXT if body else MessageType.OTHER), body, content


def _media_meta(msg_type: MessageType, content: object) -> dict[str, Any] | None:
    """Keep only what is needed to fetch and describe a media file."""
    if msg_type not in _MEDIA_TYPES or not isinstance(content, dict):
        return None
    meta = {name: content[name] for name in _MEDIA_KEYS if content.get(name) is not None}
    seconds = content.get("seconds")
    if type(seconds) is int and 0 <= seconds <= _MAX_SECONDS:
        meta["duration"] = seconds
    return meta or None


def _quote(content: object, chat: ChatRef) -> Quote | None:
    """The message a reply points at, when the content says so."""
    context = content.get("contextInfo") if isinstance(content, dict) else None
    if not isinstance(context, dict):
        return None
    quoted_id = _string(context.get("stanzaId"))
    if quoted_id is None or not _is_same_chat(context.get("remoteJid"), chat):
        return None
    found = _classify(_unwrap(context.get("quotedMessage")), None)
    msg_type, text = (found[0], found[1]) if found else (MessageType.OTHER, None)
    return Quote(quoted_id, msg_type, _person([context.get("participant")]), shorten(text))


def _is_same_chat(remote: object, chat: ChatRef) -> bool:
    """Say whether a quote comes from this chat. "Reply privately" quotes another one, which may be excluded."""
    if remote is None:
        return True
    source = _chat({"remoteJid": remote})
    return source is not None and source.external_ids[0] in chat.external_ids


def _protocol(message: object) -> dict | None:
    """The protocolMessage of a message, also when it arrives inside editedMessage."""
    if not isinstance(message, dict):
        return None
    inner = _inner(message.get("editedMessage"))
    if isinstance(inner, dict) and "protocolMessage" in inner:
        message = inner
    if "protocolMessage" not in message:
        return None
    protocol = message["protocolMessage"]
    return protocol if isinstance(protocol, dict) else {}


def _edit(
    key: dict, chat: ChatRef, msg_id: str, message: object, edited_at_ms: int
) -> NormalizedEdit | None:
    """An edit of one message, by the owner of `key`. Without a new text there is nothing to change."""
    found = _classify(_unwrap(message), None)
    if found is None or found[1] is None:
        return None
    from_me = key.get("fromMe") is True
    return NormalizedEdit(
        platform=Platform.WHATSAPP,
        chat=chat,
        external_msg_id=msg_id,
        edited_at_ms=edited_at_ms,
        text=found[1],
        from_me=from_me,
        sender=None if from_me else _sender(key, chat, None),
    )


def _apply_protocol(
    protocol: dict, key: dict, chat: ChatRef, item_ms: int, now_ms: int
) -> NormalizedEdit | NormalizedRevoke | None:
    """A revoke or an edit of an earlier message, by the owner of the outer `key`. Other protocol messages are skipped."""
    target = protocol.get("key")
    msg_id = _string(target.get("id")) if isinstance(target, dict) else None
    kind = protocol.get("type")
    if msg_id is None or isinstance(kind, bool):
        return None
    if kind in _REVOKE_TYPES:
        return NormalizedRevoke(Platform.WHATSAPP, chat, msg_id, from_me=key.get("fromMe") is True)
    if kind in _EDIT_TYPES:
        number = _number(protocol.get("timestampMs"))
        edited_at = item_ms if number is None else _to_ms(number, now_ms)
        return _edit(key, chat, msg_id, protocol.get("editedMessage"), edited_at)
    return None


def _keyed(key: object) -> tuple[dict, ChatRef, str] | None:
    """A message key with its chat and message id, when it has both."""
    if not isinstance(key, dict):
        return None
    chat, msg_id = _chat(key), _string(key.get("id"))
    return None if chat is None or msg_id is None else (key, chat, msg_id)


def _message(item: object, stamp: object, now_ms: int) -> NormalizedEvent | None:
    """One item of a message event: a new message, or an edit or revoke of an earlier one."""
    if not isinstance(item, dict) or (keyed := _keyed(item.get("key"))) is None:
        return None
    key, chat, msg_id = keyed
    timestamp = _time(item, stamp, now_ms)
    message = _unwrap(item.get("message"))
    protocol = _protocol(message)
    if protocol is not None:
        return _apply_protocol(protocol, key, chat, timestamp, now_ms)
    found = _classify(message, item.get("messageBody"))
    if found is None:
        return None
    msg_type, text, content = found
    from_me = key.get("fromMe") is True
    return NormalizedMessage(
        platform=Platform.WHATSAPP,
        chat=chat,
        external_msg_id=msg_id,
        from_me=from_me,
        timestamp_ms=timestamp,
        msg_type=msg_type,
        sender=None if from_me else _sender(key, chat, item.get("pushName")),
        text=text,
        media_meta=_media_meta(msg_type, content),
        quote=_quote(content, chat),
    )


def _revoke(key: object) -> NormalizedRevoke | None:
    """One deleted message."""
    if (keyed := _keyed(key)) is None:
        return None
    return NormalizedRevoke(Platform.WHATSAPP, keyed[1], keyed[2])


def _update(item: object, stamp: object, now_ms: int) -> NormalizedEvent | None:
    """One messages.update entry. Only an edit or a deletion matters, a status change gives nothing."""
    if not isinstance(item, dict) or (keyed := _keyed(item.get("key"))) is None:
        return None
    key, chat, msg_id = keyed
    change = item.get("update")
    message = _unwrap(change.get("message")) if isinstance(change, dict) else None
    if not isinstance(message, dict):
        return None
    timestamp = _time(item, stamp, now_ms)
    protocol = _protocol(message)
    if protocol is None:
        return _edit(key, chat, msg_id, _inner(message.get("editedMessage")), timestamp)
    return _apply_protocol(protocol, key, chat, timestamp, now_ms)


def _title(group: object) -> NormalizedChatTitle | None:
    """The subject of one group."""
    if not isinstance(group, dict):
        return None
    chat = _chat({"remoteJid": group.get("jid") or group.get("id")})
    subject = _string(group.get("subject"))
    if chat is None or chat.chat_type != ChatType.GROUP or subject is None:
        return None
    return NormalizedChatTitle(Platform.WHATSAPP, chat, subject.strip())
