"""Who is in a chat: everybody who wrote in an approved group, and the one person of a private chat.

Only information. It never decides what is collected.
"""

from dataclasses import dataclass

from sqlalchemy import Connection, func, select
from sqlalchemy.dialects.sqlite import insert as upsert

from functions.funcs_chats import Chat
from functions.funcs_contacts import Contact, find_contacts, get_contacts, resolve_contact
from models.events import ChatState, ChatType, IdentifierType, Person, Platform
from models.tables import chat_identities, chat_members

SHOWN_MEMBERS = 200
_PHONE, _LID = "@s.whatsapp.net", "@lid"


class NotInChat(Exception):
    """This person is not known in this chat."""


@dataclass(frozen=True)
class Member:
    """One person in a group. Times in milliseconds."""

    contact: Contact
    message_count: int
    last_seen_at: int


def note_member(connection: Connection, chat_id: int, contact_id: int, seen_at: int) -> None:
    """Remember that somebody wrote in an approved group."""
    row = {"chat_id": chat_id, "contact_id": contact_id, "first_seen_at": seen_at, "last_seen_at": seen_at}
    new = upsert(chat_members).values(**row, message_count=1)
    connection.execute(
        new.on_conflict_do_update(
            index_elements=["chat_id", "contact_id"],
            set_={
                "first_seen_at": func.min(chat_members.c.first_seen_at, seen_at),
                "last_seen_at": func.max(chat_members.c.last_seen_at, seen_at),
                "message_count": chat_members.c.message_count + 1,
            },
        )
    )


def list_members(connection: Connection, chat_id: int) -> tuple[list[Member], int]:
    """Return the people of a group, the last who wrote first, and how many there are."""
    here = chat_members.c.chat_id == chat_id
    total = connection.scalar(select(func.count()).select_from(chat_members).where(here))
    order = (chat_members.c.last_seen_at.desc(), chat_members.c.contact_id)
    rows = connection.execute(select(chat_members).where(here).order_by(*order).limit(SHOWN_MEMBERS)).all()
    people = {contact.id: contact for contact in get_contacts(connection, [row.contact_id for row in rows])}
    return [Member(people[row.contact_id], row.message_count, row.last_seen_at) for row in rows], total


def find_person(connection: Connection, chat: Chat) -> int | None:
    """Return the contact of a private chat, when there is one."""
    person = _person(connection, chat)
    return next(iter(find_contacts(connection, chat.platform, person)), None) if person else None


def make_person(connection: Connection, chat: Chat) -> int:
    """Return the contact of an approved private chat, made now when nothing was stored yet."""
    person = _person(connection, chat)
    if person is None or chat.state is not ChatState.APPROVED:
        raise NotInChat
    return resolve_contact(connection, chat.platform, person)


def check_in_chat(connection: Connection, chat: Chat, contact_id: int) -> None:
    """Raise NotInChat unless this person belongs to this chat."""
    here = (chat_members.c.chat_id == chat.id) & (chat_members.c.contact_id == contact_id)
    if connection.scalar(select(chat_members.c.contact_id).where(here)) is None and find_person(connection, chat) != contact_id:
        raise NotInChat


def _person(connection: Connection, chat: Chat) -> Person | None:
    """Return the person a private chat is with, by every id it is known under."""
    if chat.chat_type != ChatType.PRIVATE:
        return None
    found: list[tuple[IdentifierType, str]] = []
    for value in connection.scalars(select(chat_identities.c.external_id).where(chat_identities.c.chat_id == chat.id)):
        if chat.platform is Platform.TELEGRAM:
            found.append((IdentifierType.TG_USER_ID, value))
        elif value.endswith(_LID):
            found.append((IdentifierType.LID, value))
        else:
            found.append((IdentifierType.JID, value))
            if (number := value.removesuffix(_PHONE)).isdigit():
                found.append((IdentifierType.PHONE, number))
    return Person(tuple(found), None) if found else None
