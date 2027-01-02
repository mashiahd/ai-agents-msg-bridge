"""People: one contact per person, however many ids a platform uses for them."""

import json
import unicodedata
from dataclasses import dataclass, field

from sqlalchemy import Connection, Row, delete, func, insert, or_, select, tuple_, update
from sqlalchemy.dialects.sqlite import insert as upsert

from models.events import IdentifierType, Person, Platform
from models.tables import chat_members, contact_identities, contacts, messages

MAX_NAME = 100
PAGE_SIZE = 50
# A Telegram username or number can move to another person, so only the id says who somebody is
_CAN_MOVE = {Platform.TELEGRAM: (IdentifierType.TG_USERNAME, IdentifierType.PHONE)}


def _can_move(platform: Platform, kind: IdentifierType) -> bool:
    """Say whether an identifier may belong to somebody else tomorrow."""
    return kind in _CAN_MOVE.get(platform, ())


def find_contacts(connection: Connection, platform: Platform, person: Person) -> list[int]:
    """Return the contacts that hold any identifier of this person. More than one: not merged yet."""
    known = select(contact_identities.c.contact_id).where(
        contact_identities.c.platform == platform.value,
        tuple_(contact_identities.c.identifier_type, contact_identities.c.identifier_value).in_(
            [(kind.value, value) for kind, value in person.identifiers if not _can_move(platform, kind)]
        ),
    )
    return sorted(set(connection.scalars(known)))


def resolve_contact(connection: Connection, platform: Platform, person: Person) -> int:
    """Return the contact of a sender. Creates it, learns new identifiers and the newest push name."""
    ids = find_contacts(connection, platform, person)
    if ids:
        contact_id, *twins = ids
        for twin in twins:
            merge_contacts(connection, contact_id, twin)
    else:
        contact_id = connection.execute(insert(contacts)).inserted_primary_key[0]
    if person.identifiers:
        rows = [
            {
                "platform": platform.value,
                "identifier_type": kind.value,
                "identifier_value": value,
                "contact_id": contact_id,
            }
            for kind, value in person.identifiers
        ]
        _forget_moved(connection, platform, contact_id, person)
        connection.execute(upsert(contact_identities).on_conflict_do_nothing(), rows)
    if person.push_name:
        connection.execute(
            update(contacts).where(contacts.c.id == contact_id).values(push_name=person.push_name[:MAX_NAME])
        )
    return contact_id


def _forget_moved(connection: Connection, platform: Platform, contact_id: int, person: Person) -> None:
    """Take a moved identifier from its last owner, and drop the one this person had before."""
    for kind, value in person.identifiers:
        if _can_move(platform, kind):
            same_kind = (
                contact_identities.c.platform == platform.value,
                contact_identities.c.identifier_type == kind.value,
            )
            is_new = contact_identities.c.identifier_value == value
            is_mine = contact_identities.c.contact_id == contact_id
            connection.execute(delete(contact_identities).where(*same_kind, is_new != is_mine))


def merge_contacts(connection: Connection, keep: int, other: int) -> None:
    """Turn two contacts into one. The kept name wins, the other one becomes an alias."""
    rows = {
        row.id: row for row in connection.execute(select(contacts).where(contacts.c.id.in_([keep, other])))
    }
    kept, gone = rows[keep], rows[other]
    aliases = json.loads(kept.aliases) + json.loads(gone.aliases)
    if kept.custom_name and gone.custom_name and gone.custom_name != kept.custom_name:
        aliases.append(gone.custom_name)
    connection.execute(
        update(contacts)
        .where(contacts.c.id == keep)
        .values(
            custom_name=kept.custom_name or gone.custom_name,
            push_name=kept.push_name or gone.push_name,
            aliases=json.dumps(list(dict.fromkeys(aliases)), ensure_ascii=False),
        )
    )
    for column in (messages.c.contact_id, messages.c.quoted_contact_id, contact_identities.c.contact_id):
        connection.execute(update(column.table).where(column == other).values({column.name: keep}))
    for row in connection.execute(select(chat_members).where(chat_members.c.contact_id == other)).all():
        both = upsert(chat_members).values(**dict(row._mapping) | {"contact_id": keep})
        connection.execute(
            both.on_conflict_do_update(
                index_elements=["chat_id", "contact_id"],
                set_={
                    "first_seen_at": func.min(chat_members.c.first_seen_at, row.first_seen_at),
                    "last_seen_at": func.max(chat_members.c.last_seen_at, row.last_seen_at),
                    "message_count": chat_members.c.message_count + row.message_count,
                },
            )
        )
    connection.execute(delete(chat_members).where(chat_members.c.contact_id == other))
    connection.execute(delete(contacts).where(contacts.c.id == other))


class ContactNotFound(Exception):
    """No such contact."""


class BadName(ValueError):
    """Not a name that fits on one line."""


@dataclass(frozen=True)
class Identity:
    """One id of a person on one platform."""

    platform: Platform
    kind: IdentifierType
    value: str = field(repr=False)


@dataclass(frozen=True)
class Contact:
    """One person as the admin sees them."""

    id: int
    custom_name: str | None = field(repr=False)
    push_name: str | None = field(repr=False)
    aliases: tuple[str, ...] = field(repr=False)
    identities: tuple[Identity, ...]
    message_count: int


@dataclass(frozen=True)
class ContactPage:
    """One page of the contact list."""

    items: list[Contact]
    total: int
    page: int

    @property
    def pages(self) -> int:
        """Number of pages, at least one."""
        return max(1, -(-self.total // PAGE_SIZE))


def list_contacts(connection: Connection, search: str = "", page: int = 1) -> ContactPage:
    """Return one page of contacts by name. Search looks in names, earlier names and identifiers."""
    where = []
    if search:
        by_id = select(contact_identities.c.contact_id).where(
            contact_identities.c.identifier_value.icontains(search.removeprefix("+"), autoescape=True)
        )
        columns = (contacts.c.custom_name, contacts.c.push_name, contacts.c.aliases)
        where.append(or_(*(column.icontains(search, autoescape=True) for column in columns), contacts.c.id.in_(by_id)))
    total = connection.scalar(select(func.count()).select_from(contacts).where(*where))
    page = min(max(page, 1), max(1, -(-total // PAGE_SIZE)))
    name = func.lower(func.coalesce(contacts.c.custom_name, contacts.c.push_name))
    rows = connection.execute(
        select(contacts)
        .where(*where)
        .order_by(contacts.c.custom_name.is_(None), name.is_(None), name, contacts.c.id)
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).all()
    return ContactPage(_to_contacts(connection, rows), total, page)


def get_contact(connection: Connection, contact_id: int) -> Contact:
    """Return one contact."""
    rows = connection.execute(select(contacts).where(contacts.c.id == contact_id)).all()
    if not rows:
        raise ContactNotFound
    return _to_contacts(connection, rows)[0]


def get_contacts(connection: Connection, ids: list[int]) -> list[Contact]:
    """Return several contacts, in any order."""
    return _to_contacts(connection, connection.execute(select(contacts).where(contacts.c.id.in_(ids))).all())


def _to_contacts(connection: Connection, rows: list[Row]) -> list[Contact]:
    """Add identifiers and message counts to rows of contacts."""
    ids = [row.id for row in rows]
    identities: dict[int, list[Identity]] = {}
    query = select(contact_identities).where(contact_identities.c.contact_id.in_(ids)).order_by(*contact_identities.c)
    for row in connection.execute(query):
        identity = Identity(Platform(row.platform), IdentifierType(row.identifier_type), row.identifier_value)
        identities.setdefault(row.contact_id, []).append(identity)
    counts = dict(
        connection.execute(
            select(messages.c.contact_id, func.count())
            .where(messages.c.contact_id.in_(ids))
            .group_by(messages.c.contact_id)
        ).all()
    )
    return [
        Contact(
            row.id, row.custom_name, row.push_name, tuple(json.loads(row.aliases)),
            tuple(identities.get(row.id, ())), counts.get(row.id, 0),
        )
        for row in rows
    ]  # fmt: skip


def clean_name(name: str) -> str | None:
    """Return a name the admin typed, None when it is empty. Raises BadName."""
    name = unicodedata.normalize("NFC", name).strip()
    if len(name) > MAX_NAME or any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in name):
        raise BadName
    return name or None


def rename_contact(connection: Connection, contact_id: int, name: str) -> None:
    """Give a contact the admin's own name, or take it away with an empty one. The old one becomes an alias."""
    wanted = clean_name(name)
    contact = get_contact(connection, contact_id)
    if wanted == contact.custom_name:
        return
    earlier = [*contact.aliases, *([contact.custom_name] if contact.custom_name else [])]
    aliases = [alias for alias in dict.fromkeys(earlier) if alias != wanted]
    connection.execute(
        update(contacts)
        .where(contacts.c.id == contact_id)
        .values(custom_name=wanted, aliases=json.dumps(aliases, ensure_ascii=False))
    )


def merge_by_admin(connection: Connection, keep: int, other: int) -> None:
    """Merge two contacts the admin says are one person. Cannot be undone."""
    if keep == other:
        raise ContactNotFound
    for contact_id in (keep, other):
        get_contact(connection, contact_id)
    merge_contacts(connection, keep, other)
