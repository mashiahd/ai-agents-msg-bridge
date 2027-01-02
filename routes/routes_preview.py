"""Preview for AI: an approved chat exactly as agents would read it."""

import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import Connection

from functions.funcs_agents import DEFAULT_MESSAGES
from functions.funcs_chats import ChatNotFound, get_chat
from functions.funcs_pages import page_by_key
from functions.funcs_transcript import (
    MAX_DAYS, BadWindow, build_transcript, estimate_tokens, read_window, verbose_json,
)  # fmt: skip
from functions.funcs_ui import read_database, render_page
from functions.funcs_watchdog import health_warning
from models.events import ChatState, Platform
from routes.routes_chats import ChatId, display_name

router = APIRouter()


def _add_platform(platform: Platform) -> None:
    """Register the preview of one platform."""
    page = page_by_key(f"{platform}_chats")

    async def show_preview(request: Request, chat_id: ChatId, days: str | None = None) -> HTMLResponse:
        """Show the transcript of one approved chat, and what it costs."""

        def query(connection: Connection) -> dict:
            chat = get_chat(connection, platform, chat_id)
            if chat.state is not ChatState.APPROVED:
                raise ChatNotFound
            values = {"name": display_name(chat), "url": f"{page.path}/{chat.id}", "result": None}
            values["days"] = str(chat.retention_days) if days is None else days
            now_ms = time.time_ns() // 10**6
            try:
                window = read_window(values["days"], None, now_ms)
            except BadWindow:  # its text is written for agents
                return values
            warning = health_warning(request.app.state.watchdog.look(connection)[platform])
            result = build_transcript(connection, chat_id, window, DEFAULT_MESSAGES, now_ms, warning=warning)
            tokens = estimate_tokens(result.text)
            plain = estimate_tokens(verbose_json(result.rows))
            saving = (plain - tokens) * 100 // plain
            return values | {"result": result, "tokens": tokens, "plain": plain, "saving": saving}

        try:
            values = await read_database(request, query)
        except ChatNotFound:
            return render_page(request, page, "chat_missing.html", 404)
        status_code = 200 if values["result"] else 422
        return render_page(request, page, "preview.html", status_code, max_days=MAX_DAYS, **values)

    router.add_api_route(
        page.path + "/{chat_id}/preview",
        show_preview,
        methods=["GET"],
        name=f"{platform}_show_preview",
        include_in_schema=False,
    )


for _platform in Platform:
    _add_platform(_platform)
