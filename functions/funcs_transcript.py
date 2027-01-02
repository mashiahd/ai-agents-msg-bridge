"""What agents read: the chat list, one chat as a compact transcript, and media data.

Everything people wrote is untrusted. It must never look like a line, a header or a mark of ours.
"""

import json
import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Connection, Row, and_, func, or_, select

from adapters.adapter_greenapi import SAFE_FILE_LINK
from functions.funcs_agents import Agent, list_agents
from functions.funcs_chats import PERSON_NAME
from functions.funcs_retention import DAY_MS
from functions.funcs_settings import SettingName, read_settings
from models.events import ChatState, IdentifierType, MessageType, Platform, shorten
from models.tables import chats, contact_identities, contacts, messages

TIME_ZONE = ZoneInfo("Asia/Jerusalem")
MAX_DAYS = 365
DEFAULT_MY_NAME = "Me"
LINE_BREAK = " ⏎ "
MAX_FILE_NAME = 60
# The sender's app wrote these and an agent will follow them: WhatsApp's own servers only, and no
# character that two programs could read differently.
SAFE_PATH = r"/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*"
SAFE_LINKS = {
    "url": re.compile(r"https://([a-z0-9-]+\.)+whatsapp\.net" + SAFE_PATH),
    "directPath": re.compile(SAFE_PATH),
}
OUR_MARKS = re.compile(r"[()\[\]\":~↩\s]+")
EMOJI_JOINER = "\u200d"
FILE_TYPES = frozenset(
    {MessageType.IMAGE, MessageType.VIDEO, MessageType.AUDIO, MessageType.DOCUMENT, MessageType.STICKER}
)
DECRYPT_FIELDS = (
    "url", "directPath", "mediaKey", "fileSha256", "fileEncSha256", "mimetype", "fileName", "fileLength", "duration",
)  # fmt: skip


class NothingFound(Exception):
    """Not there, or not for this agent. The caller must not learn which."""


class BadWindow(Exception):
    """The time window is missing or wrong. The text tells the agent how to fix it."""


@dataclass(frozen=True)
class Window:
    """The time range an agent asked for."""

    start_ms: int
    label: str


@dataclass(frozen=True)
class Transcript:
    """One rendered chat, with the numbers behind it."""

    text: str = field(repr=False)
    shown: int
    total: int
    rows: list[Row] = field(repr=False)
    render_ms: float


def read_window(days: str | None, from_date: str | None, now_ms: int) -> Window:
    """Turn `days` or `from_date` into a time range. There is no default on purpose."""
    if (days is None) == (from_date is None):
        raise BadWindow("Send exactly one of: days=N (last N * 24 hours) or from_date=YYYY-MM-DD.")
    if days is not None:
        if not re.fullmatch(r"[0-9]{1,3}", days) or not 1 <= int(days) <= MAX_DAYS:
            raise BadWindow(f"days must be a whole number from 1 to {MAX_DAYS}.")
        return Window(now_ms - int(days) * DAY_MS, f"{int(days)}d")
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", from_date):
            raise ValueError
        day = date.fromisoformat(from_date)
        start = datetime(day.year, day.month, day.day, tzinfo=TIME_ZONE)
        return Window(int(start.timestamp() * 1000), f"from {day:%d/%m/%Y}")
    except (ValueError, OverflowError):
        raise BadWindow("from_date must be a real date written as YYYY-MM-DD.") from None


def _in_scope(agent: Agent) -> ColumnElement[bool]:
    """The chats this agent may read. Every agent query must use it."""
    return and_(
        chats.c.state == ChatState.APPROVED.value,
        chats.c.platform.in_(agent.platforms),
        chats.c.category.in_(agent.categories),
    )


def list_readable(connection: Connection, agent: Agent, limit: int | None) -> tuple[list[Row], int]:
    """Return the chats this agent may read, last active first, and how many there are. For the admin."""
    total = connection.scalar(select(func.count()).select_from(chats).where(_in_scope(agent)))
    query = (
        select(
            chats.c.id, chats.c.platform, chats.c.chat_type, func.coalesce(PERSON_NAME, chats.c.title).label("title"), chats.c.alias,
            chats.c.retention_days,
        )  # fmt: skip
        .where(_in_scope(agent))
        .order_by(chats.c.last_seen_at.desc(), chats.c.id.desc())
        .limit(limit)
    )
    return list(connection.execute(query)), total


def list_readers(connection: Connection, chat_id: int) -> list[str]:
    """Return the names of the agents that can read this chat now."""
    agents = [agent for agent in list_agents(connection) if agent.is_active and agent.key_last4]
    is_read = select(chats.c.id).where(chats.c.id == chat_id)
    return [agent.name for agent in agents if connection.scalar(is_read.where(_in_scope(agent))) is not None]


def _is_kept(now_ms: int) -> ColumnElement[bool]:
    """Messages inside their chat's retention, also when the hourly cleanup has not run yet."""
    return messages.c.timestamp >= now_ms - chats.c.retention_days * DAY_MS


def list_agent_chats(
    connection: Connection,
    agent: Agent,
    platform: str | None,
    category: str | None,
    now_ms: int,
    states: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Return the chats an agent may read, with the range of messages that is stored. `states`: per platform."""
    query = (
        select(
            chats.c.platform, chats.c.alias, chats.c.chat_type, chats.c.category, chats.c.description,
            chats.c.retention_days, chats.c.allow_sending, func.min(messages.c.timestamp).label("first"),
            func.max(messages.c.timestamp).label("last"),
        )
        .outerjoin(messages, and_(messages.c.chat_id == chats.c.id, _is_kept(now_ms)))
        .where(_in_scope(agent))
        .group_by(chats.c.id)
        .order_by(chats.c.platform, chats.c.alias)
    )  # fmt: skip
    if platform is not None:
        query = query.where(chats.c.platform == platform)
    if category is not None:
        query = query.where(chats.c.category == category)
    return [
        {
            "platform": row.platform,
            "alias": row.alias,
            "type": row.chat_type,
            "category": row.category,
            "description": row.description,
            "retention_days": row.retention_days,
            "first_message_at": _iso(row.first),
            "last_message_at": _iso(row.last),
            "connector_status": states[row.platform],
            "can_send": bool(row.allow_sending and agent.max_sends_per_day),
        }
        for row in connection.execute(query)
    ]


def _iso(milliseconds: int | None) -> str | None:
    """Write a time with its offset."""
    return None if milliseconds is None else _local(milliseconds).isoformat(timespec="seconds")


def _local(milliseconds: int) -> datetime:
    """Turn a stored time into Israel time."""
    return datetime.fromtimestamp(milliseconds / 1000, TIME_ZONE)


def find_agent_chat(connection: Connection, agent: Agent, platform: str, alias: str) -> int:
    """Return the id of a chat in the agent's scope."""
    query = select(chats.c.id).where(_in_scope(agent), chats.c.platform == platform, chats.c.alias == alias)
    chat_id = connection.scalar(query)
    if chat_id is None:
        raise NothingFound
    return chat_id


def build_transcript(
    connection: Connection,
    chat_id: int,
    window: Window,
    limit: int,
    now_ms: int,
    before_id: int | None = None,
    warning: str | None = None,
) -> Transcript:
    """Render the latest messages of an approved chat. The caller has checked who may read it.

    `warning` goes on top: messages may be missing.
    """
    chat = connection.execute(select(chats).where(chats.c.id == chat_id)).one()
    where = [messages.c.chat_id == chat_id, messages.c.timestamp >= window.start_ms, _is_kept(now_ms)]
    if before_id is not None:
        where.append(_before(connection, chat_id, before_id))
    source = messages.join(chats, chats.c.id == messages.c.chat_id)
    total = connection.scalar(select(func.count()).select_from(source).where(*where))
    original = messages.alias("original")
    source = source.outerjoin(
        original,
        and_(
            original.c.chat_id == messages.c.chat_id, original.c.external_msg_id == messages.c.reply_to_msg_id
        ),
    )
    rows = connection.execute(
        select(
            messages,
            original.c.id.label("original_id"),
            original.c.msg_type.label("original_type"),
            original.c.text.label("original_text"),
            original.c.from_me.label("original_from_me"),
            original.c.contact_id.label("original_contact_id"),
        )
        .select_from(source)
        .where(*where)
        .order_by(messages.c.timestamp.desc(), messages.c.id.desc())
        .limit(limit)
    ).all()[::-1]
    names = _read_names(connection, rows)
    started = time.perf_counter()
    text = (f"{warning}\n" if warning else "") + _render(chat, window, rows, total, names, now_ms)
    return Transcript(text, len(rows), total, rows, (time.perf_counter() - started) * 1000)


def _before(connection: Connection, chat_id: int, before_id: int) -> ColumnElement[bool]:
    """Everything older than one message. Ids do not follow time: a late message gets a high id."""
    query = select(messages.c.timestamp).where(messages.c.id == before_id, messages.c.chat_id == chat_id)
    timestamp = connection.scalar(query)
    if timestamp is None:
        raise BadWindow("before_id is not a stored message of this chat. It may have expired.")
    return or_(
        messages.c.timestamp < timestamp, and_(messages.c.timestamp == timestamp, messages.c.id < before_id)
    )


def _render(chat: Row, window: Window, rows: list[Row], total: int, names: dict, now_ms: int) -> str:
    """Write the header, a date line per day, and one line per message."""
    kept = f" (kept {chat.retention_days}d)" if window.start_ms < now_ms - chat.retention_days * DAY_MS else ""
    count = f"{len(rows)}/{total}"
    if rows and len(rows) < total:
        count += f" (truncated to latest; use before_id={rows[0].id} for older)"
    lines = [f"=== Chat: {chat.platform}/{chat.alias} | Range: {window.label}{kept} | Messages: {count} ==="]
    today = None
    for row in rows:
        at = _local(row.timestamp)
        if at.date() != today:
            today = at.date()
            lines.append(f"--- {at:%d/%m/%Y} ---")
        lines.append(f"[{at:%H:%M:%S}] {_line(row, names)}")
    return "\n".join(lines) + "\n"


def _line(row: Row, names: dict) -> str:
    """Write one message without its time."""
    who = names[None if row.from_me else row.contact_id, bool(row.from_me)]
    if row.is_deleted:
        return f"{who}: [message deleted]"
    parts = [_mark(row), one_line(row.text), "(edited)" if row.is_edited else ""]
    return f"{who}{_quote(row, names)}: {' '.join(part for part in parts if part)}"


def _mark(row: Row) -> str:
    """Write what kind of message it is. Text has no mark. A number means its file can be fetched."""
    kind = MessageType(row.msg_type)
    if kind is MessageType.TEXT:
        return ""
    if kind is MessageType.OTHER:
        return "[unsupported message]"
    meta = json.loads(row.media_meta) if row.media_meta else None
    if kind not in FILE_TYPES or not isinstance(meta, dict):
        return f"[{kind}]"
    details = [f"{kind} #{row.id}"]
    if isinstance(meta.get("duration"), int | float):
        details.append(f"{meta['duration']:.0f}s")
    if isinstance(meta.get("fileName"), str) and (name := one_line(meta["fileName"])):
        details.append(name[:MAX_FILE_NAME].replace("]", ")"))
    return f"[{' | '.join(details)}]"


def _quote(row: Row, names: dict) -> str:
    """Write what a message replies to. Without the original, the quote is only a claim, and says so."""
    if not row.reply_to_msg_id:
        return ""
    known = row.original_id is not None
    if known:
        kind, text = row.original_type, shorten(row.original_text)
        who = names[None if row.original_from_me else row.original_contact_id, bool(row.original_from_me)]
    else:
        kind, text = row.quoted_type, row.quoted_preview
        who = names[None if row.quoted_from_me else row.quoted_contact_id, bool(row.quoted_from_me)]
    if not known and kind == MessageType.OTHER and not text and row.quoted_contact_id is None:
        return " (↩ a message that is not stored)"
    if kind == MessageType.REVOKED:
        body = "[message deleted]"
    elif text:
        body = '"' + one_line(text).replace('"', "'") + '"'
    else:
        body = f"[{kind or MessageType.OTHER}]"
    return f" (↩ {'' if known or kind == MessageType.REVOKED else 'unverified '}{who}: {body})"


def one_line(text: str | None) -> str:
    """Keep a text on one line, so it can never start a line of its own. Control characters are dropped."""
    joined = LINE_BREAK.join(part.strip() for part in (text or "").splitlines() if part.strip())
    return "".join(char for char in joined if unicodedata.category(char) != "Cc" or char == "\t")


def _read_names(connection: Connection, rows: list[Row]) -> dict[tuple[int | None, bool], str]:
    """Return the display name for every (contact id, from me) in these rows."""
    ids = {row.contact_id for row in rows} | {row.quoted_contact_id for row in rows}
    ids = (ids | {row.original_contact_id for row in rows}) - {None}
    mine = read_settings(connection).get(SettingName.MY_DISPLAY_NAME, DEFAULT_MY_NAME)
    names = {(None, True): one_line(mine), (None, False): "unknown"}
    identities: dict[int, dict[str, str]] = {}
    for row in connection.execute(select(contact_identities).where(contact_identities.c.contact_id.in_(ids))):
        identities.setdefault(row.contact_id, {})[row.identifier_type] = row.identifier_value
    for row in connection.execute(select(contacts).where(contacts.c.id.in_(ids))):
        names[row.id, False] = _display_name(row, identities.get(row.id, {}))
    return names


def _display_name(contact: Row, identifiers: dict[str, str]) -> str:
    """The admin's name, else the person's own with a ~, else a phone number or username."""
    if contact.custom_name:
        return one_line(contact.custom_name)
    pushed = chosen_name(contact.push_name)
    if any(char.isalnum() for char in pushed):
        return f"~{pushed}"
    if phone := identifiers.get(IdentifierType.PHONE):
        return local_phone(phone)
    if username := identifiers.get(IdentifierType.TG_USERNAME):
        return f"@{chosen_name(username)}"
    return f"unknown #{contact.id}"


def chosen_name(name: str | None) -> str:
    """Clean a name that a person gave themselves: without our marks it cannot imitate a quote or a file."""
    kept = (char for char in name or "" if char == EMOJI_JOINER or unicodedata.category(char) != "Cf")
    line = "".join(char if char.isprintable() or char == EMOJI_JOINER else " " for char in kept)
    return OUR_MARKS.sub(" ", line).strip()


def local_phone(digits: str) -> str:
    """Write an Israeli number the local way, any other one with a +."""
    if found := re.fullmatch(r"972([0-9]{1,2})([0-9]{7})", digits):
        return f"0{found[1]}-{found[2]}"
    return f"+{digits}"


@dataclass(frozen=True)
class StoredFile:
    """What is known about the file of one message."""

    id: int
    platform: Platform
    external_msg_id: str
    msg_type: str
    meta: dict[str, Any] = field(repr=False)


def find_file(connection: Connection, agent: Agent, message_id: int, now_ms: int) -> StoredFile:
    """Return the file of a message, if its chat is in the agent's scope."""
    query = (
        select(
            messages.c.id, chats.c.platform, messages.c.external_msg_id, messages.c.msg_type, messages.c.media_meta
        )
        .join(chats, chats.c.id == messages.c.chat_id)
        .where(
            messages.c.id == message_id,
            _in_scope(agent),
            _is_kept(now_ms),
            messages.c.is_deleted == 0,
            messages.c.media_meta.is_not(None),
        )
    )
    row = connection.execute(query).one_or_none()
    if row is None:
        raise NothingFound
    return StoredFile(row.id, Platform(row.platform), row.external_msg_id, row.msg_type, json.loads(row.media_meta))


def whatsapp_answer(file: StoredFile, fresh_link: str | None = None) -> dict[str, Any]:
    """Return what an agent needs to fetch a WhatsApp file: a link to it, or a link and the key to decrypt it."""
    links = (fresh_link, file.meta.get("downloadUrl"))
    if link := next((link for link in links if isinstance(link, str) and SAFE_FILE_LINK.fullmatch(link)), None):
        names = {"url": link} | {name: file.meta[name] for name in ("mimetype", "fileName") if name in file.meta}
        return {"id": file.id, "type": file.msg_type, "download": names}
    decrypt = {name: file.meta[name] for name in DECRYPT_FIELDS if name in file.meta}
    for name, safe in SAFE_LINKS.items():
        if not (isinstance(decrypt.get(name), str) and safe.fullmatch(decrypt[name])):
            decrypt.pop(name, None)
    return {"id": file.id, "type": file.msg_type, "decrypt": decrypt}


def estimate_tokens(text: str) -> int:
    """Guess how many tokens a text costs. Good for comparing, not for billing."""
    return -(-len(text.encode("utf-8", "replace")) // 4)


def verbose_json(rows: list[Row]) -> str:
    """The same messages the way a plain JSON API would send them, for the comparison."""
    fields = ("id", "external_msg_id", "contact_id", "from_me", "timestamp", "msg_type", "text", "reply_to_msg_id")
    return json.dumps([{name: getattr(row, name) for name in fields} for row in rows], ensure_ascii=False)
