"""Who is who inside a chat: name a person, or say that it is somebody who exists already."""

from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_chats import ChatNotFound, get_chat
from functions.funcs_contacts import (
    MAX_NAME, BadName, ContactNotFound, get_contact, list_contacts, merge_by_admin, rename_contact,
)  # fmt: skip
from functions.funcs_pages import page_by_key
from functions.funcs_people import NotInChat, check_in_chat, make_person
from functions.funcs_ui import read_database, render_page
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import Platform
from routes.routes_chats import ChatId, display_name
from routes.routes_contacts import MAX_SEARCH, ContactId, telling_identity
from routes.routes_contacts import display_name as person_name

router = APIRouter()


class PersonDone(StrEnum):
    """What the page of the chat can report after a change."""

    SAVED = "person_saved"
    LINKED = "person_linked"


def _add_platform(platform: Platform) -> None:
    """Register the screens of one platform."""
    page = page_by_key(f"{platform}_chats")

    def missing(request: Request) -> HTMLResponse:
        return render_page(request, page, "chat_missing.html", 404)

    async def person_page(
        request: Request,
        chat_id: int,
        contact_id: int,
        status_code: int = 200,
        search: str = "",
        typed: str | None = None,
        bad_name: bool = False,
        failed: bool = False,
        busy: bool = False,
    ) -> HTMLResponse:
        """Render one person of a chat, and the people with a name it could be."""

        def query(connection: Connection) -> tuple:
            chat = get_chat(connection, platform, chat_id)
            check_in_chat(connection, chat, contact_id)
            return chat, get_contact(connection, contact_id), list_contacts(connection, search)

        try:
            chat, contact, found = await read_database(request, query)
        except (ChatNotFound, NotInChat, ContactNotFound):
            return missing(request)
        return render_page(
            request, page, "person.html", status_code,
            chat_name=display_name(chat), back=f"{page.path}/{chat.id}", url=f"{page.path}/{chat.id}/people/{contact.id}",
            contact=contact, name=person_name(contact), typed=(contact.custom_name or "") if typed is None else typed,
            others=[other for other in found.items if other.custom_name and other.id != contact.id], q=search,
            max_name=MAX_NAME, bad_name=bad_name, failed=failed, busy=busy, done=None,
            name_of=person_name, identity_of=telling_identity,
        )  # fmt: skip

    def to_chat(chat_id: int, done: PersonDone) -> RedirectResponse:
        return RedirectResponse(f"{page.path}/{chat_id}?done={done}#people", status_code=303)

    async def show_person(request: Request, chat_id: ChatId, contact_id: ContactId, q: str = "") -> HTMLResponse:
        """Show one person of a chat."""
        return await person_page(request, chat_id, contact_id, search=q.strip()[:MAX_SEARCH])

    async def open_person(request: Request, chat_id: ChatId) -> Response:
        """Go to the person of a private chat. Before the first stored message nobody made a contact for them."""
        try:
            contact_id = await request.app.state.write_queue.execute(
                "person of a chat", lambda connection: make_person(connection, get_chat(connection, platform, chat_id))
            )
        except (ChatNotFound, NotInChat):
            return missing(request)
        except (QueueFull, QueueClosed):
            return RedirectResponse(f"{page.path}/{chat_id}", status_code=303)
        return RedirectResponse(f"{page.path}/{chat_id}/people/{contact_id}", status_code=303)

    async def name_person(
        request: Request, chat_id: ChatId, contact_id: ContactId, name: Annotated[str, Form()] = ""
    ) -> Response:
        """Give a person the admin's own name."""

        def job(connection: Connection) -> None:
            check_in_chat(connection, get_chat(connection, platform, chat_id), contact_id)
            rename_contact(connection, contact_id, name)

        try:
            await request.app.state.write_queue.execute("name person", job)
        except (ChatNotFound, NotInChat, ContactNotFound):
            return missing(request)
        except BadName:
            return await person_page(request, chat_id, contact_id, 422, typed=name, bad_name=True)
        except (QueueFull, QueueClosed):
            return await person_page(request, chat_id, contact_id, 503, typed=name, busy=True)
        return to_chat(chat_id, PersonDone.SAVED)

    async def link_person(
        request: Request, chat_id: ChatId, contact_id: ContactId, other: Annotated[str, Form()] = ""
    ) -> Response:
        """Say that this is somebody who exists already. That one stays, and gets the messages and ids of this one."""
        existing = int(other) if other.isascii() and other.isdigit() and len(other) <= 18 else 0

        def job(connection: Connection) -> None:
            check_in_chat(connection, get_chat(connection, platform, chat_id), contact_id)
            merge_by_admin(connection, existing, contact_id)

        try:
            await request.app.state.write_queue.execute("link person", job)
        except (ChatNotFound, NotInChat):
            return missing(request)
        except ContactNotFound:
            return await person_page(request, chat_id, contact_id, 422, failed=True)
        except (QueueFull, QueueClosed):
            return await person_page(request, chat_id, contact_id, 503, busy=True)
        return to_chat(chat_id, PersonDone.LINKED)

    for method, path, endpoint in (
        ("POST", "/people", open_person),
        ("GET", "/people/{contact_id}", show_person),
        ("POST", "/people/{contact_id}/name", name_person),
        ("POST", "/people/{contact_id}/link", link_person),
    ):
        router.add_api_route(
            f"{page.path}/{{chat_id}}{path}", endpoint, methods=[method], name=f"{platform}_{endpoint.__name__}",
            include_in_schema=False,
        )  # fmt: skip


for _platform in Platform:
    _add_platform(_platform)
