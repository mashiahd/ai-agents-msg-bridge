"""GREEN-API (WhatsApp) webhook payloads → our event objects. Pure: odd input is skipped, never raised.

It writes people as 972…@c.us. We store 972…@s.whatsapp.net like every other WhatsApp source, so a chat and its
messages stay the same when the provider changes.
"""

import re
from typing import Any

from models.events import (
    ChatRef, ChatType, IdentifierType, MessageType, NormalizedEdit, NormalizedEvent, NormalizedMessage, NormalizedRevoke,
    Person, Platform, Quote, shorten,
)  # fmt: skip

_INCOMING = "incomingMessageReceived"
_OUTGOING = frozenset({"outgoingMessageReceived", "outgoingAPIMessageReceived"})
_STATE = "stateInstanceChanged"
_GROUP = re.compile(r"[0-9-]+@g\.us")
_PHONE = re.compile(r"([0-9]{5,20})@(?:c\.us|s\.whatsapp\.net)")
_LID = re.compile(r"[0-9]+@lid")
_TROUBLE = re.compile(r"\s*\{\{SWE[0-9]{3}\}\}")  # their mark for a message that WhatsApp did not hand over
_MAX_AHEAD_MS = 5 * 60 * 1000
_MAX_LINK = 2000
# their servers keep the file, already decrypted. The webhook carries our secret, so the link is theirs and not the sender's
SAFE_FILE_LINK = re.compile(r"https://([a-z0-9-]+\.)+[a-z]{2,}/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*")

_KINDS = {
    "textMessage": MessageType.TEXT,
    "extendedTextMessage": MessageType.TEXT,
    "quotedMessage": MessageType.TEXT,
    "imageMessage": MessageType.IMAGE,
    "videoMessage": MessageType.VIDEO,
    "audioMessage": MessageType.AUDIO,
    "documentMessage": MessageType.DOCUMENT,
    "stickerMessage": MessageType.STICKER,
    "locationMessage": MessageType.LOCATION,
    "contactMessage": MessageType.CONTACT,
    "contactsArrayMessage": MessageType.CONTACT,
    "pollMessage": MessageType.POLL,
}
_FILES = frozenset({MessageType.IMAGE, MessageType.VIDEO, MessageType.AUDIO, MessageType.DOCUMENT, MessageType.STICKER})
_SKIPPED = frozenset({"reactionMessage", "pollUpdateMessage"})


def parse_greenapi(payload: object, now_ms: int) -> list[NormalizedEvent]:
    """Turn one webhook payload into events, skipping whatever cannot be understood."""
    if not isinstance(payload, dict):
        return []
    kind = payload.get("typeWebhook")
    if not isinstance(kind, str) or (kind != _INCOMING and kind not in _OUTGOING):
        return []
    from_me = kind != _INCOMING
    sender, content, msg_id = _dict(payload.get("senderData")), _dict(payload.get("messageData")), _string(payload.get("idMessage"))
    chat = _chat(sender, from_me)
    if chat is None or msg_id is None:
        return []
    at_ms = _time(payload.get("timestamp"), now_ms)
    event = _event(content, chat, msg_id, from_me, None if from_me else _sender(sender, chat), at_ms, sender["chatId"])
    return [] if event is None else [event]


def read_state_change(payload: object) -> tuple[str, int] | None:
    """Return the new state of the account and when it changed (UTC seconds), when this payload says so."""
    if not isinstance(payload, dict) or payload.get("typeWebhook") != _STATE:
        return None
    state, at = payload.get("stateInstance"), payload.get("timestamp")
    return (state, at) if isinstance(state, str) and type(at) is int and at > 0 else None


def hides_its_source(payload: object) -> bool:
    """Say whether this is a reply in a private chat. It can quote a message of another chat, and does not say so."""
    if not isinstance(payload, dict):
        return False
    content, chat_id = _dict(payload.get("messageData")), _dict(payload.get("senderData")).get("chatId")
    is_group = isinstance(chat_id, str) and chat_id.endswith("@g.us")
    return not is_group and _quoted(content) is not None


def whatsapp_id(value: object) -> str | None:
    """Write the id of a person or a group the way it is stored here."""
    if not isinstance(value, str):
        return None
    if phone := _PHONE.fullmatch(value):
        return f"{phone[1]}@s.whatsapp.net"
    return value if _GROUP.fullmatch(value) or _LID.fullmatch(value) else None


def _dict(value: object) -> dict:
    """Accept an object, or nothing."""
    return value if isinstance(value, dict) else {}


def _string(value: object) -> str | None:
    """Keep a string that has something besides whitespace, exactly as written."""
    return value if isinstance(value, str) and value.strip() else None


def _time(value: object, now_ms: int) -> int:
    """Turn their seconds into milliseconds. An impossible time becomes now."""
    return value * 1000 if type(value) is int and 0 < value * 1000 <= now_ms + _MAX_AHEAD_MS else now_ms


def _chat(sender: dict, from_me: bool) -> ChatRef | None:
    """Find the chat, and its name: of a group always, of a person only as the owner of the phone calls them."""
    main = whatsapp_id(sender.get("chatId"))
    if main is None:
        return None
    if main.endswith("@g.us"):
        return ChatRef(ChatType.GROUP, (main,), _name(sender.get("chatName")))
    ids = [main] if from_me else [main, whatsapp_id(sender.get("sender"))]
    ids = [value for value in ids if value and not value.endswith("@g.us")]
    title = sender.get("chatName") if from_me else sender.get("senderContactName")
    return ChatRef(ChatType.PRIVATE, tuple(dict.fromkeys(ids)), _name(title))


def _name(value: object) -> str | None:
    """Keep a name. A bare phone number is none."""
    name = value.strip() if isinstance(value, str) else ""
    return name if any(char.isalpha() for char in name) and "@" not in name else None


def _person(*ids: object, push_name: object = None) -> Person | None:
    """Build a person from raw ids."""
    found = [value for raw in ids if (value := whatsapp_id(raw)) and not value.endswith("@g.us")]
    identifiers: list[tuple[IdentifierType, str]] = []
    for value in found:
        if value.endswith("@lid"):
            identifiers.append((IdentifierType.LID, value))
        else:
            identifiers += [(IdentifierType.JID, value), (IdentifierType.PHONE, value.partition("@")[0])]
    name = push_name.strip() if isinstance(push_name, str) else ""
    return Person(tuple(dict.fromkeys(identifiers)), name or None) if identifiers else None


def _sender(sender: dict, chat: ChatRef) -> Person | None:
    """Find who sent an incoming message."""
    ids = [sender.get("sender")] + ([sender.get("chatId")] if chat.chat_type is ChatType.PRIVATE else [])
    return _person(*ids, push_name=sender.get("senderName"))


def _event(content: dict, chat: ChatRef, msg_id: str, from_me: bool, sender: Person | None, at_ms: int, chat_id: str) -> NormalizedEvent | None:
    """Build what this message does: a new message, an edit or a deletion."""
    kind = content.get("typeMessage")
    if not isinstance(kind, str) or kind in _SKIPPED:
        return None
    if kind == "deletedMessage":
        target = _string(_dict(content.get("deletedMessageData")).get("stanzaId"))
        return NormalizedRevoke(Platform.WHATSAPP, chat, target, from_me=from_me) if target else None
    if kind == "editedMessage":
        edited = _dict(content.get("editedMessageData"))
        target, text = _string(edited.get("stanzaId")), _string(edited.get("textMessage")) or _string(edited.get("caption"))
        return NormalizedEdit(Platform.WHATSAPP, chat, target, at_ms, text, from_me, sender) if target and text else None
    msg_type, text = _KINDS.get(kind, MessageType.OTHER), _text(kind, content)
    if text and _TROUBLE.match(text):
        msg_type, text = MessageType.OTHER, None
    return NormalizedMessage(
        platform=Platform.WHATSAPP, chat=chat, external_msg_id=msg_id, from_me=from_me, timestamp_ms=at_ms, msg_type=msg_type,
        sender=sender, text=text, media_meta=_media_meta(msg_type, content, chat_id), quote=_quote(content, chat),
    )  # fmt: skip


def _text(kind: str, content: dict) -> str | None:
    """Return the text a message carries."""
    match kind:
        case "textMessage":
            return _string(_dict(content.get("textMessageData")).get("textMessage"))
        case "extendedTextMessage" | "quotedMessage":
            return _string(_dict(content.get("extendedTextMessageData")).get("text"))
        case "locationMessage":
            place = _dict(content.get("locationMessageData"))
            return ", ".join(part for name in ("nameLocation", "address") if (part := _string(place.get(name)))) or None
        case "contactMessage":
            return _string(_dict(content.get("contactMessageData")).get("displayName"))
        case "contactsArrayMessage":
            people = _dict(content.get("messageData")).get("contacts")
            names = [_string(_dict(person).get("displayName")) for person in people] if isinstance(people, list) else []
            return ", ".join(name for name in names if name) or None
        case "pollMessage":
            return _string(_dict(content.get("pollMessageData")).get("name"))
    return _string(_dict(content.get("fileMessageData")).get("caption"))


def _media_meta(msg_type: MessageType, content: dict, chat_id: str) -> dict[str, Any] | None:
    """Keep only what is needed to fetch and describe a file. Never the thumbnail."""
    file = _dict(content.get("fileMessageData"))
    link = file.get("downloadUrl")
    if msg_type not in _FILES or not isinstance(link, str) or len(link) > _MAX_LINK or not SAFE_FILE_LINK.fullmatch(link):
        return None
    meta = {"downloadUrl": link, "chatId": chat_id}  # their own id of the chat: needed to ask for a new link
    if mimetype := _string(file.get("mimeType")):
        meta["mimetype"] = mimetype
    if msg_type is MessageType.DOCUMENT and (name := _string(file.get("fileName"))):  # only theirs are the real names
        meta["fileName"] = name
    return meta


def _quoted(content: dict) -> dict | None:
    """Return the part that says which message this one replies to."""
    parts = (_dict(content.get("quotedMessage")), _dict(content.get("extendedTextMessageData")))
    return next((part for part in parts if _string(part.get("stanzaId"))), None)


def _quote(content: dict, chat: ChatRef) -> Quote | None:
    """Return the message a reply points at.

    In a private chat only its id: "Reply privately" quotes a message of a group, which may be excluded, and
    nothing in the payload tells. The transcript shows the original when it is stored here.
    """
    part = _quoted(content)
    if part is None:
        return None
    msg_id = part["stanzaId"]
    if chat.chat_type is not ChatType.GROUP:
        return Quote(msg_id, MessageType.OTHER)
    kind = part.get("typeMessage")
    text = next((found for name in ("textMessage", "text", "caption") if kind and (found := _string(part.get(name)))), None)
    return Quote(msg_id, _KINDS.get(kind, MessageType.OTHER) if isinstance(kind, str) else MessageType.OTHER, _person(part.get("participant")), shorten(text))
