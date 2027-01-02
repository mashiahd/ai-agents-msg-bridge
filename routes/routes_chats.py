"""The chat list and the chat details, the same screens for both platforms."""

import time
from collections.abc import Iterable
from enum import StrEnum
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_chats import (
    MAX_CUSTOM_TITLE, MAX_DESCRIPTION, MAX_RETENTION_DAYS, MAX_SLUG, MIN_RETENTION_DAYS, Chat, ChatForm, ChatFormError,
    ChatNotFound, Problem, accept_chat, alias_problem, approve_chat, count_chats, exclude_chat, exclude_waiting, find_decided, get_chat,
    is_discovery_locked, list_categories, list_chats, set_discovery_lock, suggest_form,
)  # fmt: skip
from functions.funcs_forget import forget_all, forget_chat
from functions.funcs_pages import page_by_key
from functions.funcs_people import list_members
from functions.funcs_secrets import SecretName, secret_status
from functions.funcs_transcript import list_readers
from functions.funcs_ui import known, read_database, render_fragment, render_page
from functions.funcs_waiting import read_waiting
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import ChatState, ChatType, Platform
from routes.routes_contacts import display_name as person_name
from routes.routes_contacts import telling_identity

MAX_SEARCH = 100
LIMITS = {
    "alias": {"max": MAX_SLUG},
    "category": {"max": MAX_SLUG},
    "description": {"max": MAX_DESCRIPTION},
    "custom_title": {"max": MAX_CUSTOM_TITLE},
    "retention_days": {"min": MIN_RETENTION_DAYS, "max": MAX_RETENTION_DAYS},
}
# where the messages of a platform come from
SOURCE_PAGES = {Platform.WHATSAPP: "whatsapp_provider", Platform.TELEGRAM: "telegram_connection"}
ChatId = Annotated[int, Path(ge=1, le=2**63 - 1)]  # what the database can hold

router = APIRouter()


class ListDone(StrEnum):
    """What the list can report after a change."""

    LOCKED = "locked"
    UNLOCKED = "unlocked"
    FORGOTTEN = "forgotten"
    FORGOTTEN_ALL = "forgotten_all"


class ChatDone(StrEnum):
    """What the details page can report after a change."""

    APPROVED = "approved"
    SAVED = "saved"
    EXCLUDED = "excluded"
    PERSON_SAVED = "person_saved"
    PERSON_LINKED = "person_linked"
    COMMUNITY_FOUND = "community_found"
    COMMUNITY_NONE = "community_none"
    COMMUNITY_UNNAMED = "community_unnamed"
    COMMUNITY_NO_ANSWER = "community_no_answer"
    COMMUNITY_NO_KEY = "community_no_key"
    COMMUNITY_NEVER = "community_never"


def display_name(chat: Chat) -> str:
    """The name a chat goes by. A group: the admin's name, else its own with its community, else its id. Never who wrote in it."""
    number = chat.external_id.partition("@")[0]
    if chat.chat_type == ChatType.GROUP:
        return chat.custom_title or chat.own_title or number
    return chat.person_name or chat.title or chat.last_sender_name or number


def list_filters(q: str, kind: str, number: str) -> tuple[str, ChatType | None, int]:
    """The search, the kind and the page number of a list, from what a client sent."""
    page = int(number) if number.isascii() and number.isdigit() and len(number) <= 6 else 1
    return q.strip()[:MAX_SEARCH], known(ChatType, kind), page


def read_decided(connection: Connection, chat_id: str, platforms: Iterable[Platform]) -> tuple[Chat, list[str]] | None:
    """Return the chat that was just decided and who reads it now."""
    chat = find_decided(connection, chat_id, platforms)
    return None if chat is None else (chat, list_readers(connection, chat.id))


def _add_platform(platform: Platform) -> None:
    """Register the chat screens of one platform."""
    page = page_by_key(f"{platform}_chats")

    async def list_page(
        request: Request,
        state: ChatState = ChatState.PENDING,
        search: str = "",
        number: int = 1,
        done: ListDone | None = None,
        busy: bool = False,
        decided: str = "",
        kind: ChatType | None = None,
    ) -> HTMLResponse:
        """Render the list."""

        def query(connection: Connection) -> tuple:
            return (
                read_decided(connection, decided, [platform]),
                list_chats(connection, platform, state, search, number, kind),
                count_chats(connection, platform),
                is_discovery_locked(connection, platform),
                secret_status(connection, SecretName.WASENDER_API_KEY).is_set,
            )

        decision, result, counts, locked, has_key = await read_database(request, query)
        waiting = await read_database(request, lambda connection: read_waiting(connection, [chat.id for chat in result.items]))

        def page_url(target: int) -> str:
            values = {"state": state.value} | ({"kind": kind.value} if kind else {}) | ({"q": search} if search else {}) | {"page": target}
            return f"{page.path}?{urlencode(values)}"

        return render_page(
            request, page, "chats.html", 503 if busy else 200,
            needs_key=platform is Platform.WHATSAPP and not has_key and any(chat.is_unnamed_group for chat in result.items),
            waiting=waiting, state=state, kind=kind, kinds=list(ChatType), q=search, result=result, counts=counts, locked=locked, done=done, busy=busy,
            source=page_by_key(SOURCE_PAGES[platform]), name_of=display_name, page_url=page_url, decision=decision,
        )  # fmt: skip

    async def details_page(
        request: Request,
        chat_id: int,
        status_code: int = 200,
        form: ChatForm | None = None,
        problems: dict[str, Problem] | None = None,
        done: ChatDone | None = None,
        busy: bool = False,
    ) -> HTMLResponse:
        """Render one chat. Without `form`, the fields show what is stored."""
        try:
            chat, categories, suggested, (members, member_count), waiting = await read_database(
                request,
                lambda connection: (
                    chat := get_chat(connection, platform, chat_id), list_categories(connection), suggest_form(connection, chat),
                    list_members(connection, chat_id), read_waiting(connection, [chat_id]),
                ),
            )
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        stored = ChatForm(
            chat.alias or suggested.alias, chat.category or suggested.category, chat.description,
            str(chat.retention_days), bool(chat.allow_sending), chat.custom_title or "",
        )  # fmt: skip
        return render_page(
            request, page, "chat.html", status_code,
            chat=chat, name=display_name(chat), url=f"{page.path}/{chat.id}", categories=categories,
            form=form or stored, problems=problems or {}, limits=LIMITS, done=done, busy=busy,
            waiting=waiting, members=members, member_count=member_count, person_name=person_name, identity_of=telling_identity,
        )  # fmt: skip

    async def show_list(
        request: Request,
        state: str = "",
        q: str = "",
        number: Annotated[str, Query(alias="page")] = "1",
        done: str = "",
        decided: str = "",
        kind: str = "",
    ) -> HTMLResponse:
        """List the chats of one state."""
        search, chosen, target = list_filters(q, kind, number)
        return await list_page(
            request,
            known(ChatState, state) or ChatState.PENDING,
            search,
            target,
            known(ListDone, done),
            decided=decided,
            kind=chosen,
        )

    async def lock(request: Request, locked: Annotated[str, Form()] = "") -> Response:
        """Turn Lock Discovery on or off."""
        if locked not in ("on", "off"):
            raise HTTPException(422)
        try:
            await request.app.state.write_queue.execute(
                "set discovery lock",
                lambda connection: set_discovery_lock(connection, platform, locked == "on", int(time.time())),
            )
        except (QueueFull, QueueClosed):
            return await list_page(request, busy=True)
        done = ListDone.LOCKED if locked == "on" else ListDone.UNLOCKED
        return RedirectResponse(f"{page.path}?done={done}", status_code=303)

    async def show_chat(request: Request, chat_id: ChatId, done: str = "") -> HTMLResponse:
        """Show one chat and its form."""
        return await details_page(request, chat_id, done=known(ChatDone, done))

    async def approve(
        request: Request,
        chat_id: ChatId,
        alias: Annotated[str, Form()] = "",
        category: Annotated[str, Form()] = "",
        description: Annotated[str, Form()] = "",
        retention_days: Annotated[str, Form()] = "",
        allow_sending: Annotated[str, Form()] = "",
        custom_title: Annotated[str, Form()] = "",
    ) -> Response:
        """Approve a chat or save its details."""
        # a browser sends every new line of a textarea as CR LF
        text = description.replace("\r\n", "\n")
        form = ChatForm(alias.strip(), category.strip(), text, retention_days, allow_sending == "on", " ".join(custom_title.split()))

        def job(connection: Connection) -> ChatDone:
            was_approved = get_chat(connection, platform, chat_id).state is ChatState.APPROVED
            approve_chat(connection, platform, chat_id, form)
            return ChatDone.SAVED if was_approved else ChatDone.APPROVED

        try:
            done = await request.app.state.write_queue.execute("approve chat", job)
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        except ChatFormError as error:
            return await details_page(request, chat_id, 422, form, error.problems)
        except (QueueFull, QueueClosed):
            return await details_page(request, chat_id, 503, form, busy=True)
        return RedirectResponse(f"{page.path}/{chat_id}?done={done}", status_code=303)

    def back_to(back: str, chat_id: int, q: str, kind: str, number: str) -> RedirectResponse:
        """Return to the list a decision was made in. A decision is made on waiting chats, the default list."""
        if back == "home":
            return RedirectResponse(f"{page_by_key('home').path}?decided={chat_id}", status_code=303)
        search, chosen, target = list_filters(q, kind, number)
        values = {"decided": chat_id} | ({"kind": chosen.value} if chosen else {}) | ({"q": search} if search else {})
        if target > 1:
            values["page"] = target
        return RedirectResponse(f"{page.path}?{urlencode(values)}", status_code=303)

    async def accept(
        request: Request,
        chat_id: ChatId,
        back: Annotated[str, Form()] = "",
        q: Annotated[str, Form()] = "",
        kind: Annotated[str, Form()] = "",
        number: Annotated[str, Form(alias="page")] = "1",
    ) -> Response:
        """Approve a waiting chat in one click, with a suggested alias and category."""
        try:
            await request.app.state.write_queue.execute(
                "accept chat", lambda connection: accept_chat(connection, platform, chat_id)
            )
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        except (QueueFull, QueueClosed):
            return await details_page(request, chat_id, 503, busy=True)
        return back_to(back, chat_id, q, kind, number)

    async def exclude(
        request: Request,
        chat_id: ChatId,
        back: Annotated[str, Form()] = "",
        q: Annotated[str, Form()] = "",
        kind: Annotated[str, Form()] = "",
        number: Annotated[str, Form(alias="page")] = "1",
    ) -> Response:
        """Exclude a chat and delete its messages. From a list, without a question: only a chat that still waits."""
        job = exclude_waiting if back in ("home", "list") else exclude_chat
        try:
            await request.app.state.write_queue.execute(
                "exclude chat", lambda connection: job(connection, platform, chat_id)
            )
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        except (QueueFull, QueueClosed):
            return await details_page(request, chat_id, 503, busy=True)
        if back in ("home", "list"):
            return back_to(back, chat_id, q, kind, number)
        return RedirectResponse(f"{page.path}/{chat_id}?done={ChatDone.EXCLUDED}", status_code=303)

    async def forget(
        request: Request,
        chat_id: ChatId,
        state: Annotated[str, Form()] = "",
        q: Annotated[str, Form()] = "",
        kind: Annotated[str, Form()] = "",
        number: Annotated[str, Form(alias="page")] = "1",
    ) -> Response:
        """Delete a chat from the list with everything in it. A new message brings it back as a new one."""
        expected = known(ChatState, state)
        if expected is None:
            raise HTTPException(422)
        try:
            await request.app.state.write_queue.execute(
                "forget chat", lambda connection: forget_chat(connection, platform, chat_id, expected, int(time.time()))
            )
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        except (QueueFull, QueueClosed):
            return await list_page(request, expected, busy=True)
        _after_forget(request)
        search, chosen, target = list_filters(q, kind, number)
        values = {"state": expected.value, "done": ListDone.FORGOTTEN.value} | ({"kind": chosen.value} if chosen else {}) | ({"q": search} if search else {})
        return RedirectResponse(f"{page.path}?{urlencode(values | ({'page': target} if target > 1 else {}))}", status_code=303)

    async def forget_list(request: Request, state: Annotated[str, Form()] = "") -> Response:
        """Delete every waiting or every excluded chat from the list."""
        chosen = known(ChatState, state)
        if chosen not in (ChatState.PENDING, ChatState.EXCLUDED):
            raise HTTPException(422)
        try:
            await request.app.state.write_queue.execute(
                "forget chats", lambda connection: forget_all(connection, platform, chosen, int(time.time()))
            )
        except (QueueFull, QueueClosed):
            return await list_page(request, chosen, busy=True)
        _after_forget(request)
        return RedirectResponse(f"{page.path}?state={chosen}&done={ListDone.FORGOTTEN_ALL}", status_code=303)

    def _after_forget(request: Request) -> None:
        """Names of groups are asked for again when they come back."""
        if inbox := getattr(request.app.state, "inbox", None):
            inbox.forget_lookups()

    async def ask_name(request: Request, chat_id: ChatId) -> Response:
        """Ask the provider now for the name and the community of a WhatsApp group."""
        try:
            chat = await read_database(request, lambda connection: get_chat(connection, platform, chat_id))
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        if platform is not Platform.WHATSAPP or chat.chat_type != ChatType.GROUP or chat.state is ChatState.EXCLUDED:
            raise HTTPException(422)
        try:
            answer = await request.app.state.inbox.ask_group(chat.external_id)
        except (QueueFull, QueueClosed):
            return await details_page(request, chat_id, 503, busy=True)
        return RedirectResponse(f"{page.path}/{chat_id}?done={ChatDone(f'community_{answer}')}", status_code=303)

    async def check_alias(request: Request, chat_id: ChatId, alias: str = "") -> HTMLResponse:
        """Say whether this chat could take the alias being typed."""

        def query(connection: Connection) -> Problem | None:
            get_chat(connection, platform, chat_id)
            return alias_problem(connection, platform, chat_id, alias.strip())

        try:
            problem = await read_database(request, query)
        except ChatNotFound:
            raise HTTPException(404) from None
        return render_fragment(request, "partials/alias_check.html", problem=problem, max=MAX_SLUG)

    for method, path, endpoint in (
        ("GET", "", show_list),
        ("POST", "/lock", lock),
        ("GET", "/{chat_id}", show_chat),
        ("POST", "/{chat_id}/approve", approve),
        ("POST", "/{chat_id}/accept", accept),
        ("POST", "/{chat_id}/exclude", exclude),
        ("POST", "/{chat_id}/forget", forget),
        ("POST", "/{chat_id}/ask-name", ask_name),
        ("POST", "/forget-all", forget_list),
        ("GET", "/{chat_id}/alias-check", check_alias),
    ):
        router.add_api_route(
            page.path + path,
            endpoint,
            methods=[method],
            name=f"{platform}_{endpoint.__name__}",
            include_in_schema=False,
        )


for _platform in Platform:
    _add_platform(_platform)
