"""The Home screen, the first page after the login."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import Connection

from functions.funcs_home import read_home
from functions.funcs_pages import page_by_key
from functions.funcs_ui import read_database, render_fragment, render_page
from functions.funcs_waiting import read_waiting
from functions.funcs_webhook import read_news
from models.events import Platform
from routes.routes_chats import SOURCE_PAGES, display_name, read_decided
from routes.routes_notifications import SOURCE_ICONS

PAGE = page_by_key("home")
router = APIRouter()


async def _home(request: Request, decided: str = "") -> dict[str, Any]:
    """Collect what the page shows."""

    def query(connection: Connection) -> tuple:
        sources = request.app.state.watchdog.look(connection)
        refused_at = getattr(request.app.state, "webhook_refused_at", None)
        news = read_news(connection, refused_at, sources[Platform.WHATSAPP].last_event_at_ms)
        home = read_home(connection)
        waiting = read_waiting(connection, [chat.id for chat in home.waiting])
        return home, sources, read_decided(connection, decided, Platform), news, waiting

    home, sources, decision, news, waiting = await read_database(request, query)
    return {
        "home": home, "waiting": waiting, "sources": sources, "decision": decision, "news": news, "icons": SOURCE_ICONS, "name_of": display_name,
        "source_pages": {platform: page_by_key(key).path for platform, key in SOURCE_PAGES.items()},
    }  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_home(request: Request, decided: str = "") -> HTMLResponse:
    """Show today, what waits for a decision, and the agents."""
    return render_page(request, PAGE, "home.html", moving=True, **await _home(request, decided))


@router.get(f"{PAGE.path}/live", include_in_schema=False)
async def refresh_home(request: Request, seen: str = "") -> HTMLResponse:
    """Render the changing part again. Messages cross the bridge only when new ones came since `seen`."""
    found = await _home(request)
    moving = seen.isascii() and seen.isdigit() and len(seen) < 10 and found["home"].total > int(seen)
    return render_fragment(request, "partials/home_live.html", moving=moving, **found)
