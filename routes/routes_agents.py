"""The AI agents screens: who may read what, their keys and how they use them."""

import logging
import time
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_agent_message import agent_message
from functions.funcs_agents import (
    DEFAULT_MESSAGES, DEFAULT_REQUESTS, KEY_PREFIX, MAX_MESSAGES, MAX_NAME, MAX_PATTERN, MAX_REQUESTS, MAX_SENDS, Agent, AgentForm, AgentFormError,
    AgentNotFound, create_agent, get_agent, list_agents, list_ips, read_key, read_last_calls, revoke_key, rotate_key,
    set_agent_active, update_agent,
)  # fmt: skip
from functions.funcs_address import public_url, url_host
from functions.funcs_chats import MAX_SLUG, Problem, list_categories
from functions.funcs_context import read_agent_rules
from functions.funcs_pages import page_by_key
from functions.funcs_sending import list_sent
from functions.funcs_settings import read_settings
from functions.funcs_transcript import list_readable
from functions.funcs_ui import chosen_language, known, read_database, render_page
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import Platform
from routes.routes_confirm import ask_password

PAGE = page_by_key("agents")
SHOWN_CHATS = 10
LIMITS = {
    "name": {"max": MAX_NAME},
    "slug": {"max": MAX_SLUG},
    "platforms": {},
    "categories": {"max": MAX_SLUG},
    "max_messages": {"min": 1, "max": MAX_MESSAGES},
    "max_sends_per_day": {"min": 0, "max": MAX_SENDS},
    "max_requests_per_minute": {"min": 1, "max": MAX_REQUESTS},
    "user_agent_regex": {"max": MAX_PATTERN},
}
AgentId = Annotated[int, Path(ge=1, le=2**63 - 1)]  # what the database can hold

logger = logging.getLogger(__name__)
router = APIRouter()


class AgentDone(StrEnum):
    """What the details page can report after a change."""

    SAVED = "saved"
    REVOKED = "agent_revoked"
    ON = "agent_on"
    OFF = "agent_off"


class MessageDone(StrEnum):
    """What just happened before the message is shown."""

    CREATED = "agent_created"
    KEY_MADE = "key_made"


def _typed_form(
    name: Annotated[str, Form()] = "",
    slug: Annotated[str, Form()] = "",
    user_agent_regex: Annotated[str, Form()] = "",
    platforms: Annotated[list[str] | None, Form()] = None,
    categories: Annotated[list[str] | None, Form()] = None,
    max_messages: Annotated[str, Form()] = "",
    max_sends_per_day: Annotated[str, Form()] = "0",
    max_requests_per_minute: Annotated[str, Form()] = str(DEFAULT_REQUESTS),
) -> AgentForm:
    """Collect what was typed. The checks happen when it is stored."""
    return AgentForm(
        name.strip(), slug.strip(), user_agent_regex.strip(), tuple(platforms or ()), tuple(categories or ()),
        max_messages.strip(), max_sends_per_day.strip(), max_requests_per_minute.strip(),
    )  # fmt: skip


TypedForm = Annotated[AgentForm, Depends(_typed_form)]


def _form_context(form: AgentForm, problems: dict[str, Problem] | None, categories: list[str]) -> dict:
    """What the form template needs. A ticked category stays listed even when no chat has it any more."""
    return {
        "form": form,
        "problems": problems or {},
        "limits": LIMITS,
        "platforms": list(Platform),
        "categories": sorted(set(categories) | set(form.categories)),
    }


def _not_found(request: Request) -> HTMLResponse:
    """Say there is no such agent."""
    return render_page(request, PAGE, "agent_missing.html", 404)


def _record(request: Request, message: str, *values: object) -> None:
    """Write a security line with the caller's address. Never the key, never the name."""
    logger.info(message, *values, request.client.host if request.client else "unknown")


async def _new_page(
    request: Request,
    status_code: int = 200,
    form: AgentForm | None = None,
    problems: dict[str, Problem] | None = None,
    busy: bool = False,
) -> HTMLResponse:
    """Render the form of a new agent."""
    categories = await read_database(request, list_categories)
    return render_page(
        request, PAGE, "agent_new.html", status_code,
        busy=busy, done=None, **_form_context(form or AgentForm(), problems, categories),
    )  # fmt: skip


async def _details_page(
    request: Request,
    agent_id: int,
    status_code: int = 200,
    form: AgentForm | None = None,
    problems: dict[str, Problem] | None = None,
    done: AgentDone | None = None,
    busy: bool = False,
) -> HTMLResponse:
    """Render one agent. Without `form`, the fields show what is stored."""

    def query(connection: Connection) -> tuple:
        agent = get_agent(connection, agent_id)
        sent = list_sent(connection, agent_id, time.time_ns() // 10**6)
        readable = list_readable(connection, agent, SHOWN_CHATS)
        return agent, list_categories(connection), list_ips(connection, agent_id), sent, readable

    try:
        agent, categories, addresses, (sent, sent_today), (readable, readable_total) = await read_database(request, query)
    except AgentNotFound:
        return _not_found(request)
    stored = AgentForm(
        agent.name, agent.slug, agent.user_agent_regex or "", agent.platforms, agent.categories,
        str(agent.max_messages), str(agent.max_sends_per_day), str(agent.max_requests_per_minute),
    )  # fmt: skip
    times = request.app.state.agent_gate.timings(agent_id)
    return render_page(
        request, PAGE, "agent.html", status_code,
        agent=agent, url=f"{PAGE.path}/{agent.id}", prefix=KEY_PREFIX, addresses=addresses,
        sent=sent, sent_today=sent_today, readable=readable, readable_total=readable_total,
        timing=(sum(times) / len(times), max(times)) if times else None, done=done, busy=busy,
        **_form_context(form or stored, problems, categories),
    )  # fmt: skip


@router.get(PAGE.path + "/{agent_id}/message", include_in_schema=False)
async def show_message(request: Request, agent_id: AgentId, done: str = "") -> Response:
    """Show the text that connects an agent: its key, the addresses, the rules and the background."""
    if ask := await ask_password(request):
        return ask
    box, settings = request.app.state.secret_box, request.app.state.settings

    def query(connection: Connection) -> tuple:
        agent, key = get_agent(connection, agent_id), read_key(connection, box, agent_id)
        return agent, key, public_url(read_settings(connection)), read_agent_rules(connection)

    try:
        agent, key, address, rules = await read_database(request, query)
    except AgentNotFound:
        return _not_found(request)
    base = address or f"https://{url_host(settings.host)}:{settings.port}"
    if key:
        _record(request, "message with the key shown, agent %d, from %s", agent_id)
    return render_page(
        request, PAGE, "agent_message.html", agent=agent, url=f"{PAGE.path}/{agent_id}", key=key,
        message=agent_message(agent, key, base, rules, chosen_language(request)) if key else None,
        is_public=address is not None, made=known(MessageDone, done),
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_agents(request: Request, ready: str = "") -> HTMLResponse:
    """List the agents. `ready`: the one whose key was just saved."""

    def query(connection: Connection) -> list[tuple[Agent, int, int | None]]:
        seen = read_last_calls(connection)
        return [(agent, list_readable(connection, agent, 1)[1], seen.get(agent.id)) for agent in list_agents(connection)]

    rows = await read_database(request, query)
    name = next((agent.name for agent, _, _ in rows if str(agent.id) == ready), None)
    return render_page(request, PAGE, "agents.html", rows=rows, prefix=KEY_PREFIX, ready=name)


@router.get(f"{PAGE.path}/new", include_in_schema=False)
async def show_new_agent(request: Request) -> Response:
    """Show the form of a new agent. The password first, so that a filled form is not lost."""
    if ask := await ask_password(request):
        return ask
    return await _new_page(request, form=AgentForm(max_messages=str(DEFAULT_MESSAGES)))


@router.post(PAGE.path, include_in_schema=False)
async def add_agent(request: Request, form: TypedForm) -> Response:
    """Create an agent, then show the message that connects it."""
    if ask := await ask_password(request):
        return ask
    box = request.app.state.secret_box
    try:
        agent_id, _ = await request.app.state.write_queue.execute(
            "create agent", lambda connection: create_agent(connection, form, int(time.time()), box)
        )
    except AgentFormError as error:
        return await _new_page(request, 422, form, error.problems)
    except (QueueFull, QueueClosed):
        return await _new_page(request, 503, form, busy=True)
    _record(request, "agent key created, agent %d, from %s", agent_id)
    return RedirectResponse(f"{PAGE.path}/{agent_id}/message?done={MessageDone.CREATED}", status_code=303)


@router.get(PAGE.path + "/{agent_id}", include_in_schema=False)
async def show_agent(request: Request, agent_id: AgentId, done: str = "") -> HTMLResponse:
    """Show one agent, its key and its use."""
    return await _details_page(request, agent_id, done=known(AgentDone, done))


@router.post(PAGE.path + "/{agent_id}", include_in_schema=False)
async def save_agent(request: Request, agent_id: AgentId, form: TypedForm) -> Response:
    """Change an agent's details."""
    try:
        await request.app.state.write_queue.execute(
            "update agent", lambda connection: update_agent(connection, agent_id, form)
        )
    except AgentNotFound:
        return _not_found(request)
    except AgentFormError as error:
        return await _details_page(request, agent_id, 422, form, error.problems)
    except (QueueFull, QueueClosed):
        return await _details_page(request, agent_id, 503, form, busy=True)
    return RedirectResponse(f"{PAGE.path}/{agent_id}?done={AgentDone.SAVED}", status_code=303)


@router.post(PAGE.path + "/{agent_id}/rotate", include_in_schema=False)
async def rotate_agent_key(request: Request, agent_id: AgentId) -> Response:
    """Replace an agent's key and show the new one."""
    if ask := await ask_password(request):
        return ask
    box = request.app.state.secret_box
    try:
        await request.app.state.write_queue.execute(
            "rotate agent key", lambda connection: rotate_key(connection, agent_id, int(time.time()), box)
        )
    except AgentNotFound:
        return _not_found(request)
    except (QueueFull, QueueClosed):
        return await _details_page(request, agent_id, 503, busy=True)
    _record(request, "agent key rotated, agent %d, from %s", agent_id)
    return RedirectResponse(f"{PAGE.path}/{agent_id}/message?done={MessageDone.KEY_MADE}", status_code=303)


@router.post(PAGE.path + "/{agent_id}/revoke", include_in_schema=False)
async def revoke_agent_key(request: Request, agent_id: AgentId) -> Response:
    """Take an agent's key away."""
    try:
        await request.app.state.write_queue.execute(
            "revoke agent key", lambda connection: revoke_key(connection, agent_id, int(time.time()))
        )
    except AgentNotFound:
        return _not_found(request)
    except (QueueFull, QueueClosed):
        return await _details_page(request, agent_id, 503, busy=True)
    _record(request, "agent key revoked, agent %d, from %s", agent_id)
    return RedirectResponse(f"{PAGE.path}/{agent_id}?done={AgentDone.REVOKED}", status_code=303)


@router.post(PAGE.path + "/{agent_id}/active", include_in_schema=False)
async def switch_agent(request: Request, agent_id: AgentId, active: Annotated[str, Form()] = "") -> Response:
    """Switch an agent on or off."""
    if active not in ("on", "off"):
        raise HTTPException(422)
    try:
        await request.app.state.write_queue.execute(
            "switch agent", lambda connection: set_agent_active(connection, agent_id, active == "on")
        )
    except AgentNotFound:
        return _not_found(request)
    except (QueueFull, QueueClosed):
        return await _details_page(request, agent_id, 503, busy=True)
    _record(request, "agent %d switched %s, from %s", agent_id, active)
    done = AgentDone.ON if active == "on" else AgentDone.OFF
    return RedirectResponse(f"{PAGE.path}/{agent_id}?done={done}", status_code=303)
