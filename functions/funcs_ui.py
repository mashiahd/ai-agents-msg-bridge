"""What every admin screen shares: templates, language and theme, navigation and database reads."""

import asyncio
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from sqlalchemy import Connection

from functions.funcs_i18n import Language, Theme, translator
from functions.funcs_pages import PAGES, Page, PageGroup
from functions.funcs_transcript import TIME_ZONE

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"

templates = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
templates.filters["local_time"] = lambda seconds: datetime.fromtimestamp(seconds, TIME_ZONE)


def known[Choice: StrEnum](kind: type[Choice], value: str | None) -> Choice | None:
    """Return the enum member for a client value, or None when it is not one."""
    return kind(value) if value in kind else None


def chosen_language(request: Request) -> Language:
    """The language chosen in the cookie."""
    return known(Language, request.cookies.get("lang")) or Language.EN


def render_page(request: Request, page: Page, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    """Build one page in the language and theme chosen in the cookies."""
    language = chosen_language(request)
    html = templates.get_template(template).render(
        t=translator(language),
        language=language,
        language_names=[(choice, translator(choice)("language.name")) for choice in Language],
        theme=known(Theme, request.cookies.get("theme")) or Theme.SYSTEM,
        themes=list(Theme),
        page=page,
        groups=[(group, [item for item in PAGES if item.group is group]) for group in PageGroup],
        otp_missing=_otp_missing(request, page),
        new_version=_new_version(request),
        **context,
    )
    return HTMLResponse(html, status_code)


def _otp_missing(request: Request, page: Page) -> bool:
    """Say whether to remind of the second step. Not on the page that turns it on."""
    session = getattr(request.state, "session", None)
    return session is not None and not session.otp_on and session.remind_otp and page.key != "security"


def _new_version(request: Request) -> str | None:
    """Return the version to tell about on top of every page."""
    checker = getattr(request.app.state, "releases", None)
    return checker.news.latest if checker and checker.news.shows_bar else None


def render_plain(request: Request, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    """Build a page without the navigation, for somebody who is not logged in."""
    language = chosen_language(request)
    html = templates.get_template(template).render(
        t=translator(language), language=language, theme=known(Theme, request.cookies.get("theme")) or Theme.SYSTEM,
        language_names=[(choice, translator(choice)("language.name")) for choice in Language], **context,
    )  # fmt: skip
    return HTMLResponse(html, status_code)


def render_fragment(request: Request, template: str, **context: Any) -> HTMLResponse:
    """Build a piece of a page, without the layout."""
    return HTMLResponse(templates.get_template(template).render(t=translator(chosen_language(request)), **context))


async def read_database[Result](request: Request, query: Callable[[Connection], Result]) -> Result:
    """Run a read on the read-only engine, off the event loop."""

    def run() -> Result:
        with request.app.state.read_engine.connect() as connection:
            return query(connection)

    return await asyncio.to_thread(run)
