"""The context and rules screen: what every agent is told, and a preview of it."""

import json
import time
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from functions.funcs_agents import list_agents
from functions.funcs_context import agent_context, read_agent_rules
from functions.funcs_pages import page_by_key
from functions.funcs_settings import MAX_AGENT_RULES, SettingName, save_setting
from functions.funcs_ui import read_database, render_fragment, render_page
from functions.funcs_writer import QueueClosed, QueueFull

PAGE = page_by_key("context")

router = APIRouter()


def _normalised(rules: str) -> str:
    """A browser sends every new line of a textarea as CR LF."""
    return rules.replace("\r\n", "\n")


def _as_agents_get_it(rules: str) -> str:
    """The answer of /api/context, laid out for reading."""
    return json.dumps(agent_context(rules), ensure_ascii=False, indent=2)


async def _context_page(
    request: Request,
    status_code: int = 200,
    typed: str | None = None,
    too_long: bool = False,
    done: str | None = None,
    busy: bool = False,
) -> HTMLResponse:
    """Render the page. The preview shows what is saved, the field what was typed."""
    saved, agents = await read_database(request, lambda db: (read_agent_rules(db), list_agents(db)))
    return render_page(
        request, PAGE, "context.html", status_code,
        rules=saved if typed is None else typed, preview=_as_agents_get_it(saved), too_long=too_long,
        max=MAX_AGENT_RULES, agents=agents, done=done, busy=busy,
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_context(request: Request, done: str = "") -> HTMLResponse:
    """Show the rules and what agents get."""
    return await _context_page(request, done="background_saved" if done == "saved" else None)


@router.post(PAGE.path, include_in_schema=False)
async def save_rules(request: Request, rules: Annotated[str, Form()] = "") -> Response:
    """Store the rules for all agents."""
    rules = _normalised(rules)
    if len(rules) > MAX_AGENT_RULES:
        return await _context_page(request, 422, rules, too_long=True)
    try:
        await request.app.state.write_queue.execute(
            "save agent rules",
            lambda connection: save_setting(connection, SettingName.AGENT_RULES, rules, int(time.time())),
        )
    except (QueueFull, QueueClosed):
        return await _context_page(request, 503, rules, busy=True)
    return RedirectResponse(f"{PAGE.path}?done=saved", status_code=303)


@router.post(f"{PAGE.path}/preview", include_in_schema=False)
async def preview_rules(request: Request, rules: Annotated[str, Form()] = "") -> HTMLResponse:
    """Show what agents would get with the typed text. Nothing is stored."""
    return render_fragment(request, "partials/context_preview.html", preview=_as_agents_get_it(_normalised(rules)))
