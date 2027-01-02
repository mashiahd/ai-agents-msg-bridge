"""What every adapter turns a provider's payload into. Private fields stay out of repr, so out of logs."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

PREVIEW_LENGTH = 60


class Platform(StrEnum):
    WHATSAPP = "whatsapp"
    TELEGRAM = "telegram"


class ChatType(StrEnum):
    PRIVATE = "private"
    GROUP = "group"


class ChatState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    EXCLUDED = "excluded"


class MessageType(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    DOCUMENT = "document"
    STICKER = "sticker"
    LOCATION = "location"
    CONTACT = "contact"
    POLL = "poll"
    OTHER = "other"
    REVOKED = "revoked"


class IdentifierType(StrEnum):
    JID = "jid"
    LID = "lid"
    PHONE = "phone"
    TG_USER_ID = "tg_user_id"
    TG_USERNAME = "tg_username"


@dataclass(frozen=True)
class ChatRef:
    """A chat, by every id the platform uses for it. The first one is the main one."""

    chat_type: ChatType
    external_ids: tuple[str, ...] = field(repr=False)
    title: str | None = field(default=None, repr=False)  # only some platforms send it with every message


@dataclass(frozen=True)
class Person:
    """A sender, by every identifier the event gave."""

    identifiers: tuple[tuple[IdentifierType, str], ...] = field(repr=False)
    push_name: str | None = field(default=None, repr=False)


def shorten(text: str | None) -> str | None:
    """Cut a text down to the one-line preview that a quote shows."""
    line = " ".join(text.split()) if text else ""
    return (line[:PREVIEW_LENGTH] + "…" if len(line) > PREVIEW_LENGTH else line) or None


@dataclass(frozen=True)
class Quote:
    """The message that a reply points at."""

    external_msg_id: str
    msg_type: MessageType
    sender: Person | None = field(default=None, repr=False)
    preview: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class NormalizedMessage:
    platform: Platform
    chat: ChatRef
    external_msg_id: str
    from_me: bool
    timestamp_ms: int
    msg_type: MessageType
    sender: Person | None = field(default=None, repr=False)
    text: str | None = field(default=None, repr=False)
    media_meta: dict[str, Any] | None = field(default=None, repr=False)
    quote: Quote | None = None


@dataclass(frozen=True)
class NormalizedEdit:
    platform: Platform
    chat: ChatRef
    external_msg_id: str
    edited_at_ms: int
    text: str = field(repr=False)
    from_me: bool  # who edits, not who wrote the message
    sender: Person | None = field(repr=False)


@dataclass(frozen=True)
class NormalizedRevoke:
    platform: Platform
    chat: ChatRef | None  # None: Telegram, some private chat or small group. Message ids are unique there
    external_msg_id: str
    from_me: bool | None = None  # who deletes. None: the platform does not say


@dataclass(frozen=True)
class NormalizedChatTitle:
    platform: Platform
    chat: ChatRef
    title: str = field(repr=False)


NormalizedEvent = NormalizedMessage | NormalizedEdit | NormalizedRevoke | NormalizedChatTitle


@dataclass(frozen=True)
class GroupInfo:
    """What a provider tells about a group when it is asked."""

    title: str | None = field(default=None, repr=False)
    community: str | None = field(default=None, repr=False)
    has_community: bool = False  # it belongs to one, also when its name is not known
    knows_community: bool = False  # False: this provider never says, so an empty community means nothing
