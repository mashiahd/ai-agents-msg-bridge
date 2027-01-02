"""Asks for the password again before something that an open browser alone should not be able to do."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from functions.funcs_guard import LOGIN_PATH
from functions.funcs_login import CONFIRMED_SECONDS, LoginRefused
from functions.funcs_pages import PAGES, Page
from functions.funcs_ui import render_page

PATH = "/admin/confirm"
FIELD = "confirm_password"
_BACK = re.compile(r"/admin(/[a-z0-9-]+(\.[a-z0-9-]+)*){1,3}")
_DOWNLOAD = re.compile(r"(/admin/backups)/([a-z0-9.-]+)/download")
router = APIRouter()


@dataclass(frozen=True)
class Refusal:
    """Why an action may not go on yet. `kind`: missing, wrong or wait."""

    kind: str
    status_code: int
    seconds: int = 0


def is_confirmed(request: Request) -> bool:
    """Say whether this login gave the password lately. In development there is no login, so nothing to ask."""
    session = getattr(request.state, "session", None)
    return session is None or request.app.state.login.is_confirmed(session.token_hash)


async def check_password(request: Request) -> Refusal | Response | None:
    """None: go on. The password may come along with the action, in the field `confirm_password`."""
    if is_confirmed(request):
        return None
    password = (await request.form()).get(FIELD)
    if not isinstance(password, str) or not password:
        return Refusal("missing", 403)
    return await _check(request, password)


async def _check(request: Request, password: str) -> Refusal | Response | None:
    """Check a password that was typed inside a login. None: right."""
    login, session = request.app.state.login, getattr(request.state, "session", None)
    try:
        await login.check_again(
            session.token_hash if session else "", password, request.client.host if request.client else "unknown"
        )
    except LoginRefused as error:
        if error.reason == "logged_out":
            return RedirectResponse(f"{LOGIN_PATH}?ended=1", status_code=303)
        return Refusal("wait", 429, error.retry_after) if error.retry_after else Refusal("wrong", 422)
    if session is not None:
        login.confirm(session.token_hash)
    return None


async def ask_password(request: Request) -> Response | None:
    """Return the page that asks for the password, or None when the action may go on.

    That page sends everything that was typed again, to the same address, so the action simply happens after it.
    Not for a form with a file or a secret in it: see the restore.
    """
    if is_confirmed(request):
        return None
    path = request.url.path
    if request.method == "GET":
        return RedirectResponse(f"{PATH}?back={quote(path, safe='')}", status_code=303)
    found = await check_password(request)
    if not isinstance(found, Refusal):
        return found
    typed = [(name, value) for name, value in (await request.form()).multi_items() if name != FIELD and isinstance(value, str)]
    return _confirm_page(request, path, found, typed)


def _page_of(back: str) -> Page | None:
    """Return the page a path belongs to. Anything that is not ours: None."""
    if not _BACK.fullmatch(back):
        return None
    return next((page for page in PAGES if back == page.path or back.startswith(f"{page.path}/")), None)


def _confirm_page(
    request: Request, path: str, refusal: Refusal | None = None, typed: Sequence[tuple[str, str]] | None = None
) -> HTMLResponse:
    """Render the page inside the section it was asked from. `typed`: what an action carries along."""
    page = _page_of(path)
    return render_page(
        request, page or PAGES[0], "confirm.html", refusal.status_code if refusal else 200,
        back=path if page else PAGES[0].path, typed=typed, field=FIELD, minutes=CONFIRMED_SECONDS // 60,
        problem=refusal.kind if refusal and refusal.kind != "missing" else "", seconds=refusal.seconds if refusal else 0,
    )  # fmt: skip


@router.get(PATH, include_in_schema=False)
async def show_confirm(request: Request, back: str = "") -> HTMLResponse:
    """Ask for the password before a page opens."""
    return _confirm_page(request, back)


@router.post(PATH, include_in_schema=False)
async def confirm(
    request: Request, password: Annotated[str, Form()] = "", back: Annotated[str, Form()] = ""
) -> Response:
    """Check the password, and go on to the page."""
    found = await _check(request, password)
    if isinstance(found, Refusal):
        return _confirm_page(request, back, found)
    if found is not None:
        return found
    if not _page_of(back):
        return RedirectResponse(PAGES[0].path, status_code=303)
    if name := _DOWNLOAD.fullmatch(back):  # a download leaves the page as it is, so show the list and start it there
        return RedirectResponse(f"{name[1]}?download={name[2]}", status_code=303)
    return RedirectResponse(back, status_code=303)
