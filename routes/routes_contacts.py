"""The contacts screen: one person per contact, their names and ids, and merging two into one."""

from enum import StrEnum
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_contacts import (
    MAX_NAME, BadName, Contact, ContactNotFound, Identity, get_contact, list_contacts, merge_by_admin,
    rename_contact,
)  # fmt: skip
from functions.funcs_pages import page_by_key
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import IdentifierType

PAGE = page_by_key("contacts")
MAX_SEARCH = 100
ContactId = Annotated[int, Path(ge=1, le=2**63 - 1)]  # what the database can hold
# which id tells two people of the same name apart best, the most readable first
_READABLE = (
    IdentifierType.PHONE, IdentifierType.TG_USERNAME, IdentifierType.TG_USER_ID, IdentifierType.JID,
    IdentifierType.LID,
)  # fmt: skip

router = APIRouter()


class ContactDone(StrEnum):
    """What a contact's page can report after a change."""

    SAVED = "saved"
    MERGED = "contacts_merged"


def display_name(contact: Contact) -> str | None:
    """The name a contact goes by: the admin's, else "~" and their own, else an id. None when there is nothing."""
    if contact.custom_name:
        return contact.custom_name
    if contact.push_name:
        return f"~{contact.push_name}"
    return contact.identities[0].value if contact.identities else None


def telling_identity(contact: Contact) -> Identity | None:
    """The id shown to tell this contact from others with the same name."""
    return min(contact.identities, key=lambda identity: _READABLE.index(identity.kind), default=None)


def platforms_of(contact: Contact) -> list[str]:
    """The platforms a person is on."""
    return sorted({identity.platform for identity in contact.identities})


async def _contact_page(
    request: Request,
    contact_id: int,
    status_code: int = 200,
    typed: str | None = None,
    bad_name: bool = False,
    merge_failed: bool = False,
    other_q: str = "",
    done: ContactDone | None = None,
    busy: bool = False,
) -> HTMLResponse:
    """Render one contact. Without `typed`, the name field shows what is stored."""

    def query(connection: Connection) -> tuple:
        contact = get_contact(connection, contact_id)
        return contact, list_contacts(connection, other_q) if other_q else None

    try:
        contact, found = await read_database(request, query)
    except ContactNotFound:
        return render_page(request, PAGE, "contact_missing.html", 404)
    platforms = {
        platform: [identity for identity in contact.identities if identity.platform == platform]
        for platform in platforms_of(contact)
    }
    return render_page(
        request, PAGE, "contact.html", status_code,
        contact=contact, url=f"{PAGE.path}/{contact.id}", platforms=platforms,
        typed=(contact.custom_name or "") if typed is None else typed, max_name=MAX_NAME, bad_name=bad_name,
        merge_failed=merge_failed, other_q=other_q,
        others=[other for other in found.items if other.id != contact.id] if found else [],
        more=bool(found) and found.total > len(found.items),
        name_of=display_name, identity_of=telling_identity, done=done, busy=busy,
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_contacts(
    request: Request, q: str = "", number: Annotated[str, Query(alias="page")] = "1"
) -> HTMLResponse:
    """List the contacts by name."""
    search = q.strip()[:MAX_SEARCH]
    wanted = int(number) if number.isascii() and number.isdigit() and len(number) <= 6 else 1
    result = await read_database(request, lambda connection: list_contacts(connection, search, wanted))

    def page_url(target: int) -> str:
        values = ({"q": search} if search else {}) | {"page": target}
        return f"{PAGE.path}?{urlencode(values)}"

    return render_page(
        request, PAGE, "contacts.html",
        q=search, result=result, name_of=display_name, platforms_of=platforms_of, page_url=page_url,
    )  # fmt: skip


@router.get(PAGE.path + "/{contact_id}", include_in_schema=False)
async def show_contact(request: Request, contact_id: ContactId, other_q: str = "", done: str = "") -> HTMLResponse:
    """Show one contact, and the others that match a search for the same person."""
    return await _contact_page(
        request, contact_id, other_q=other_q.strip()[:MAX_SEARCH], done=known(ContactDone, done)
    )


@router.post(PAGE.path + "/{contact_id}/name", include_in_schema=False)
async def save_name(request: Request, contact_id: ContactId, name: Annotated[str, Form()] = "") -> Response:
    """Give a contact the admin's own name, or take it away."""
    try:
        await request.app.state.write_queue.execute(
            "rename contact", lambda connection: rename_contact(connection, contact_id, name)
        )
    except ContactNotFound:
        return render_page(request, PAGE, "contact_missing.html", 404)
    except BadName:
        return await _contact_page(request, contact_id, 422, typed=name, bad_name=True)
    except (QueueFull, QueueClosed):
        return await _contact_page(request, contact_id, 503, typed=name, busy=True)
    return RedirectResponse(f"{PAGE.path}/{contact_id}?done={ContactDone.SAVED}", status_code=303)


@router.post(PAGE.path + "/{contact_id}/merge", include_in_schema=False)
async def merge_contact(request: Request, contact_id: ContactId, other: Annotated[str, Form()] = "") -> Response:
    """Move another contact into this one. Cannot be undone."""
    if not (other.isascii() and other.isdigit() and len(other) <= 18):
        return await _contact_page(request, contact_id, 422, merge_failed=True)
    try:
        await request.app.state.write_queue.execute(
            "merge contacts", lambda connection: merge_by_admin(connection, contact_id, int(other))
        )
    except ContactNotFound:
        # this one or the other one: the page answers 404 by itself when it is this one
        return await _contact_page(request, contact_id, 422, merge_failed=True)
    except (QueueFull, QueueClosed):
        return await _contact_page(request, contact_id, 503, busy=True)
    return RedirectResponse(f"{PAGE.path}/{contact_id}?done={ContactDone.MERGED}", status_code=303)
