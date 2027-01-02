"""The chat list: Pending → Approved / Excluded, aliases, retention, Lock Discovery."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy import Connection, Row, case, delete, func, or_, select, update

from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_waiting import drop_waiting
from models.events import ChatState, ChatType, GroupInfo, IdentifierType, Platform
from models.tables import chat_identities, chat_members, chats, contact_identities, contacts, messages

PAGE_SIZE = 50
MIN_RETENTION_DAYS, MAX_RETENTION_DAYS = 1, 365
MAX_DESCRIPTION = 500
MAX_TITLE, MAX_CUSTOM_TITLE = 200, 100  # the name a chat has, the name the admin gives
SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
MAX_SLUG = 64
SUGGESTED_ALIAS = 50
PHONE_DIGITS = 5
DEFAULT_CATEGORY = "general"

_LOCK_SETTING = {
    Platform.WHATSAPP: SettingName.LOCK_DISCOVERY_WHATSAPP,
    Platform.TELEGRAM: SettingName.LOCK_DISCOVERY_TELEGRAM,
}


class ChatNotFound(Exception):
    """No such chat on this platform."""


class Problem(StrEnum):
    """Why a form field was refused. The UI translates it."""

    REQUIRED = "required"
    BAD_SLUG = "bad_slug"
    TAKEN = "taken"
    TOO_LONG = "too_long"
    BAD_DAYS = "bad_days"
    BAD_LIMIT = "bad_limit"
    BAD_PATTERN = "bad_pattern"
    BAD_NAME = "bad_name"


class ChatFormError(Exception):
    """The form was refused. `problems` maps a field name to its problem."""

    def __init__(self, problems: dict[str, Problem]) -> None:
        super().__init__(", ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class ChatForm:
    """What the admin types when approving or editing a chat, untouched."""

    alias: str = ""
    category: str = ""
    description: str = ""
    retention_days: str = "3"
    allow_sending: bool = False  # agents may write to it. WhatsApp only
    custom_title: str = ""  # groups: what the admin calls it. Empty: its own name


@dataclass(frozen=True)
class Chat:
    """One chat as the admin sees it."""

    id: int
    platform: Platform
    chat_type: str
    state: ChatState
    title: str | None = field(repr=False)
    alias: str | None
    category: str | None
    description: str = field(repr=False)
    retention_days: int
    last_sender_name: str | None = field(repr=False)
    last_seen_at: int
    seen_count: int
    allow_sending: int
    custom_title: str | None = field(repr=False)
    community: str | None = field(repr=False)
    community_checked_at: int | None
    external_id: str = field(repr=False)
    person_name: str | None = field(repr=False)  # private chats: what the admin calls this person

    @property
    def is_unnamed_group(self) -> bool:
        """Say whether nobody told us the name of this group yet."""
        return self.chat_type == ChatType.GROUP and not self.title and not self.custom_title

    @property
    def own_title(self) -> str | None:
        """The name of the chat itself, with its community: a community often has a group called just "Updates"."""
        return with_community(self.title, self.community)


@dataclass(frozen=True)
class ChatPage:
    """One page of the chat list."""

    items: list[Chat]
    total: int
    page: int

    @property
    def pages(self) -> int:
        """Number of pages, at least one."""
        return max(1, -(-self.total // PAGE_SIZE))


_MAIN_ID = (
    select(func.min(chat_identities.c.external_id))
    .where(chat_identities.c.chat_id == chats.c.id)
    .correlate(chats)
    .scalar_subquery()
    .label("external_id")
)


PERSON_NAME = (
    select(func.min(contacts.c.custom_name))
    .join(contact_identities, contact_identities.c.contact_id == contacts.c.id)
    .join(
        chat_identities,
        (chat_identities.c.external_id == contact_identities.c.identifier_value)
        & (chat_identities.c.platform == contact_identities.c.platform),
    )
    .where(
        chat_identities.c.chat_id == chats.c.id,
        chats.c.chat_type == ChatType.PRIVATE.value,
        contact_identities.c.identifier_type.in_([IdentifierType.JID, IdentifierType.LID, IdentifierType.TG_USER_ID]),
    )
    .correlate(chats)
    .scalar_subquery()
    .label("person_name")
)


# what the admin calls a chat, else its own name with the community, for lists that read only a few columns
SHOWN_TITLE = func.coalesce(
    chats.c.custom_title, PERSON_NAME,
    case(
        ((chats.c.community != chats.c.title), chats.c.title.op("||")(" (").op("||")(chats.c.community).op("||")(")")),
        else_=chats.c.title,
    ),
)  # fmt: skip


def with_community(title: str | None, community: str | None) -> str | None:
    """Write the name of a group with its community. The announcements of a community carry its own name."""
    return f"{title} ({community})" if title and community and community != title else title


def _to_chat(row: Row) -> Chat:
    """Build a Chat from a row of chats + external_id."""
    values = dict(row._mapping)
    return Chat(**values | {"platform": Platform(row.platform), "state": ChatState(row.state)})


def list_chats(
    connection: Connection, platform: Platform, state: ChatState, search: str = "", page: int = 1,
    kind: ChatType | None = None,
) -> ChatPage:
    """Return one page of a platform's chats, last active first. Search looks in names, alias and category."""
    where = [chats.c.platform == platform.value, chats.c.state == state.value]
    if kind:
        where.append(chats.c.chat_type == kind.value)
    if search:
        columns = (chats.c.title, chats.c.custom_title, chats.c.community, chats.c.alias, chats.c.category, chats.c.last_sender_name, PERSON_NAME)
        where.append(or_(*(column.icontains(search, autoescape=True) for column in columns)))
    total = connection.scalar(select(func.count()).select_from(chats).where(*where))
    page = min(max(page, 1), max(1, -(-total // PAGE_SIZE)))
    rows = connection.execute(
        select(chats, _MAIN_ID, PERSON_NAME)
        .where(*where)
        .order_by(chats.c.last_seen_at.desc(), chats.c.id.desc())
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    )
    return ChatPage([_to_chat(row) for row in rows], total, page)


def list_unnamed_groups(connection: Connection, platform: Platform, limit: int, or_community: bool = False) -> list[str]:
    """Return the ids of groups whose name is not known, or also the community, the last active first."""
    unknown = chats.c.title.is_(None)
    if or_community:
        unknown = or_(unknown, chats.c.community_checked_at.is_(None))
    query = (
        select(_MAIN_ID)
        .where(
            chats.c.platform == platform.value,
            chats.c.chat_type == ChatType.GROUP.value,
            chats.c.state != ChatState.EXCLUDED.value,
            unknown,
        )
        .order_by(chats.c.last_seen_at.desc())
        .limit(limit)
    )
    return list(connection.scalars(query))


def store_group(connection: Connection, platform: Platform, group_id: str, info: GroupInfo, now: int) -> None:
    """Keep what a provider said about a group. Nothing about an excluded one."""
    known = select(chat_identities.c.chat_id).where(chat_identities.c.platform == platform.value, chat_identities.c.external_id == group_id)
    values: dict[str, str | int | None] = {"title": info.title[:MAX_TITLE]} if info.title else {}
    if info.knows_community:
        values |= {"community": info.community[:MAX_TITLE] if info.community else None, "community_checked_at": now}
    if values:
        connection.execute(update(chats).where(chats.c.id.in_(known), chats.c.state != ChatState.EXCLUDED.value).values(**values))


def count_chats(connection: Connection, platform: Platform) -> dict[ChatState, int]:
    """Return how many chats a platform has in each state."""
    rows = connection.execute(
        select(chats.c.state, func.count()).where(chats.c.platform == platform.value).group_by(chats.c.state)
    )
    return dict.fromkeys(ChatState, 0) | {ChatState(state): count for state, count in rows}


def get_chat(connection: Connection, platform: Platform, chat_id: int) -> Chat:
    """Return one chat of this platform."""
    query = select(chats, _MAIN_ID, PERSON_NAME).where(chats.c.id == chat_id, chats.c.platform == platform.value)
    row = connection.execute(query).one_or_none()
    if row is None:
        raise ChatNotFound
    return _to_chat(row)


def list_categories(connection: Connection) -> list[str]:
    """Return every category in use, on any platform."""
    query = select(chats.c.category).where(chats.c.category.is_not(None)).distinct().order_by(chats.c.category)
    return list(connection.scalars(query))


def alias_problem(connection: Connection, platform: Platform, chat_id: int, alias: str) -> Problem | None:
    """Say why this chat cannot have this alias, or None when it can."""
    if not alias:
        return Problem.REQUIRED
    if len(alias) > MAX_SLUG:
        return Problem.TOO_LONG
    if not SLUG.fullmatch(alias):
        return Problem.BAD_SLUG
    taken = select(chats.c.id).where(
        chats.c.platform == platform.value, chats.c.alias == alias, chats.c.id != chat_id
    )
    return Problem.TAKEN if connection.scalar(taken) is not None else None


def suggest_form(connection: Connection, chat: Chat) -> ChatForm:
    """Fill in the form of a chat that was never approved, so that it can be approved as it is."""
    title = chat.title or ""
    alias = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:SUGGESTED_ALIAS].strip("-")
    letters, digits = re.search("[a-z]", alias), sum(character.isdigit() for character in title)
    if not letters or digits >= PHONE_DIGITS or len(alias) < 2:  # agents see the alias: never a phone number
        alias = f"{chat.chat_type}-{chat.id}"
    wanted, number = alias, chat.id
    while alias_problem(connection, chat.platform, chat.id, alias):
        alias, number = f"{wanted}-{number}", number + 1
    return ChatForm(alias, chat.category or DEFAULT_CATEGORY)


def accept_chat(connection: Connection, platform: Platform, chat_id: int) -> None:
    """Approve a waiting chat in one step. A chat that was decided meanwhile stays as it is."""
    chat = get_chat(connection, platform, chat_id)
    if chat.state is ChatState.PENDING:
        approve_chat(connection, platform, chat_id, suggest_form(connection, chat))


def exclude_waiting(connection: Connection, platform: Platform, chat_id: int) -> None:
    """Exclude a waiting chat in one step. One that was approved meanwhile keeps its messages."""
    if get_chat(connection, platform, chat_id).state is ChatState.PENDING:
        exclude_chat(connection, platform, chat_id)


def find_decided(connection: Connection, chat_id: str, platforms: Iterable[Platform]) -> Chat | None:
    """Return the chat a page should report about. The id comes from the address bar."""
    if not (chat_id.isascii() and chat_id.isdigit() and len(chat_id) <= 18):
        return None
    for platform in platforms:
        try:
            chat = get_chat(connection, platform, int(chat_id))
        except ChatNotFound:
            continue
        return None if chat.state is ChatState.PENDING else chat
    return None


def slug_problem(value: str) -> Problem | None:
    """Say why a value is not a slug, or None when it is one."""
    if not value:
        return Problem.REQUIRED
    if len(value) > MAX_SLUG:
        return Problem.TOO_LONG
    return None if SLUG.fullmatch(value) else Problem.BAD_SLUG


def approve_chat(connection: Connection, platform: Platform, chat_id: int, form: ChatForm) -> None:
    """Approve a chat, or change the details of an approved one. Raises ChatFormError when a field is wrong."""
    chat = get_chat(connection, platform, chat_id)
    days = form.retention_days
    days_ok = days.isascii() and days.isdigit() and len(days) <= 4
    days_ok = days_ok and MIN_RETENTION_DAYS <= int(days) <= MAX_RETENTION_DAYS
    problems = {
        "alias": alias_problem(connection, platform, chat_id, form.alias),
        "category": slug_problem(form.category),
        "custom_title": _title_problem(form.custom_title),
        "description": Problem.TOO_LONG if len(form.description) > MAX_DESCRIPTION else None,
        "retention_days": None if days_ok else Problem.BAD_DAYS,
    }
    found = {name: problem for name, problem in problems.items() if problem}
    if found:
        raise ChatFormError(found)
    drop_waiting(connection, chat_id)
    connection.execute(
        update(chats)
        .where(chats.c.id == chat_id)
        .values(
            state=ChatState.APPROVED.value,
            alias=form.alias,
            category=form.category,
            description=form.description,
            retention_days=int(days),
            allow_sending=int(form.allow_sending and platform is Platform.WHATSAPP),
            custom_title=(form.custom_title or None) if chat.chat_type == ChatType.GROUP else chat.custom_title,
        )
    )


def _title_problem(name: str) -> Problem | None:
    """Say why the admin's name for a group cannot be used."""
    if len(name) > MAX_CUSTOM_TITLE:
        return Problem.TOO_LONG
    return None if all(char.isprintable() or char in "\u200d\u200e\u200f" for char in name) else Problem.BAD_NAME


def exclude_chat(connection: Connection, platform: Platform, chat_id: int) -> int:
    """Exclude a chat, free its alias and delete its stored messages. Returns how many were deleted."""
    get_chat(connection, platform, chat_id)
    drop_waiting(connection, chat_id)
    connection.execute(
        update(chats)
        .where(chats.c.id == chat_id)
        .values(state=ChatState.EXCLUDED.value, alias=None, last_sender_name=None, allow_sending=0)
    )
    connection.execute(delete(chat_members).where(chat_members.c.chat_id == chat_id))
    return connection.execute(delete(messages).where(messages.c.chat_id == chat_id)).rowcount


def is_discovery_locked(connection: Connection, platform: Platform) -> bool:
    """Say whether unknown chats of this platform are dropped instead of listed as Pending."""
    return read_settings(connection).get(_LOCK_SETTING[platform]) == "on"


def set_discovery_lock(connection: Connection, platform: Platform, locked: bool, now: int) -> None:
    """Turn Lock Discovery on or off for one platform."""
    save_setting(connection, _LOCK_SETTING[platform], "on" if locked else "off", now)
