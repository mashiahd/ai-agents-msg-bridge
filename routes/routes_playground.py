"""The playground: play an agent, choose chats and a range for each, and see every answer the agent would get."""

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import Connection, Row
from starlette.datastructures import FormData

from functions.funcs_agents import DEFAULT_MESSAGES, Agent, list_agents
from functions.funcs_chats import list_categories
from functions.funcs_context import agent_context, read_agent_rules
from functions.funcs_pages import page_by_key
from functions.funcs_transcript import (
    MAX_DAYS, BadWindow, build_transcript, estimate_tokens, find_agent_chat, list_agent_chats, list_readable, read_window,
)  # fmt: skip
from functions.funcs_ui import read_database, render_fragment, render_page
from functions.funcs_watchdog import health_warning
from models.events import ChatType, Platform

PAGE = page_by_key("playground")
EVERYTHING = "all"  # no agent: every approved chat
MAX_FIELDS = 20_000  # four for each chat
_COUNT = re.compile(r"[1-9][0-9]{0,5}")

router = APIRouter()


@dataclass(frozen=True)
class _Ask:
    """What to ask for one chat, as typed. `from_date` wins over `days`: an agent sends one of them."""

    days: str
    from_date: str
    limit: str

    def query(self) -> str:
        """Write it the way an agent does."""
        window = f"from_date={self.from_date}" if self.from_date else f"days={self.days}"
        return f"{window}&limit={self.limit}" if self.limit else window


def _everything(connection: Connection) -> Agent:
    """Stand in for an agent that may read every approved chat."""
    return Agent(0, "", "", True, None, 0, None, tuple(Platform), tuple(list_categories(connection)), DEFAULT_MESSAGES, 0, 1)


def _choose(connection: Connection, wanted: str) -> tuple[list[Agent], Agent]:
    """Return the working agents and the one to play: the wanted one, else the first, else everything."""
    agents = [agent for agent in list_agents(connection) if agent.is_active and agent.key_last4]
    if wanted != EVERYTHING and agents:
        return agents, next((agent for agent in agents if str(agent.id) == wanted), agents[0])
    return agents, _everything(connection)


def _read_ask(form: FormData, chat: Row) -> _Ask:
    """Take what was typed for one chat."""

    def typed(name: str) -> str:
        return str(form.get(f"{name}-{chat.id}", "")).strip()[:20]

    return _Ask(typed("days"), typed("from"), typed("limit"))


def _answer(request: Request, connection: Connection, agent: Agent, chat: Row, ask: _Ask, now_ms: int) -> dict[str, Any]:
    """Do what the API does for one chat: the same checks, the same text."""
    answer = {
        "chat": chat, "path": f"GET /api/{chat.platform}/chats/{chat.alias}/messages?{ask.query()}",
        "text": "", "shown": 0, "total": 0, "tokens": 0, "problem": None,
    }  # fmt: skip
    if ask.limit and (not _COUNT.fullmatch(ask.limit) or int(ask.limit) > agent.max_messages):
        return answer | {"problem": f"limit can be at most {agent.max_messages} for this key."}
    try:
        window = read_window(None if ask.from_date else ask.days, ask.from_date or None, now_ms)
    except BadWindow as error:
        return answer | {"problem": str(error)}
    chat_id = find_agent_chat(connection, agent, chat.platform, chat.alias)
    warning = health_warning(request.app.state.watchdog.look(connection)[Platform(chat.platform)])
    result = build_transcript(connection, chat_id, window, int(ask.limit or agent.max_messages), now_ms, warning=warning)
    return answer | {"text": result.text, "shown": result.shown, "total": result.total, "tokens": estimate_tokens(result.text)}


def _first_calls(request: Request, connection: Connection, agent: Agent, now_ms: int) -> list[dict[str, Any]]:
    """Return what an agent reads before any message: the rules, and the list of its chats."""
    states = {name.value: view.state.value for name, view in request.app.state.watchdog.look(connection).items()}
    context = agent_context(read_agent_rules(connection), agent.max_sends_per_day > 0)
    chats = {"chats": list_agent_chats(connection, agent, None, None, now_ms, states)}
    texts = (("context", context), ("chats", chats))
    return [
        {
            "key": key, "path": f"GET /api/{key}", "text": json.dumps(value, ensure_ascii=False, indent=2),
            "tokens": estimate_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":"))),
        }
        for key, value in texts
    ]  # fmt: skip


def _groups(chats: list[Row]) -> list[tuple[ChatType, list[Row]]]:
    """Put groups and personal chats apart, without an empty part."""
    parts = [(kind, [chat for chat in chats if chat.chat_type == kind]) for kind in (ChatType.GROUP, ChatType.PRIVATE)]
    return [part for part in parts if part[1]]


@router.get(PAGE.path, include_in_schema=False)
async def show_playground(request: Request, agent: str = "") -> HTMLResponse:
    """Show the agents and the chats to choose from."""

    def query(connection: Connection) -> dict[str, Any]:
        agents, playing = _choose(connection, agent)
        chats, _ = list_readable(connection, playing, None)
        return {"agents": agents, "playing": playing, "kinds": _groups(chats), "asks": {}, "picked": set()}

    values = await read_database(request, query)
    return render_page(request, PAGE, "playground.html", most_days=MAX_DAYS, everything=EVERYTHING, output=None, **values)


@router.post(PAGE.path, include_in_schema=False)
async def run_playground(request: Request) -> HTMLResponse:
    """Show what the agent would get for the chosen chats. Nothing is stored, and no agent is called."""
    form = await request.form(max_files=0, max_fields=MAX_FIELDS)
    wanted = {str(value) for value in form.getlist("chat")}
    now_ms = time.time_ns() // 10**6

    def query(connection: Connection) -> dict[str, Any]:
        agents, playing = _choose(connection, str(form.get("agent", "")))
        chats, _ = list_readable(connection, playing, None)
        picked = [chat for chat in chats if str(chat.id) in wanted]
        asks = {chat.id: _read_ask(form, chat) for chat in chats}
        answers = [_answer(request, connection, playing, chat, asks[chat.id], now_ms) for chat in picked]
        first = _first_calls(request, connection, playing, now_ms) if answers else []
        output = {
            "first": first, "answers": answers, "shown": sum(answer["shown"] for answer in answers),
            "tokens": sum(answer["tokens"] for answer in [*first, *answers]),
        }  # fmt: skip
        return {
            "agents": agents, "playing": playing, "kinds": _groups(chats), "asks": asks,
            "picked": {chat.id for chat in picked}, "output": output,
        }  # fmt: skip

    values = await read_database(request, query)
    if "HX-Request" in request.headers:
        return render_fragment(request, "partials/playground_output.html", output=values["output"])
    return render_page(request, PAGE, "playground.html", most_days=MAX_DAYS, everything=EVERYTHING, **values)
