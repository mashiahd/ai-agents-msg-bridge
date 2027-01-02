"""The login page: password, then a code when OTP is on. Open to everybody, so it reads little and says little."""

import logging
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from functions.funcs_account import LONGEST_SECONDS, close_session, read_account
from functions.funcs_guard import LOGIN_PATH
from functions.funcs_i18n import Language
from functions.funcs_login import CODE_SECONDS, LoginRefused, Passed, pending_cookie, session_cookie
from functions.funcs_pages import PAGES, page_by_key
from functions.funcs_ui import known, read_database, render_plain
from functions.funcs_writer import QueueClosed, QueueFull

MAX_FORM_BYTES = 4096
COOKIE_SECONDS = 365 * 24 * 60 * 60
logger = logging.getLogger(__name__)
router = APIRouter()


async def _read_form(request: Request) -> dict[str, str]:
    """Read a small form. Anybody can call this page, so a large body is refused before it is read."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise HTTPException(413)
    try:
        fields = parse_qs(body.decode("ascii"), keep_blank_values=True, max_num_fields=10)
    except ValueError:
        raise HTTPException(400) from None
    return {name: values[0] for name, values in fields.items()}


def _caller(request: Request) -> tuple[str, str]:
    """Return the address and the browser of the caller."""
    return request.client.host if request.client else "unknown", request.headers.get("User-Agent", "")


def _set_cookie(request: Request, response: Response, name: str, value: str, seconds: int) -> None:
    """Set a login cookie. Lax, so a link in an alert opens the page; changes are protected by the guard."""
    response.set_cookie(
        name, value, max_age=seconds, path="/", httponly=True, samesite="lax",
        secure=request.app.state.settings.cookie_secure,
    )  # fmt: skip


def _drop_cookie(request: Request, response: Response, name: str) -> None:
    """Remove a login cookie, with the same flags it was set with, or the browser keeps it."""
    _set_cookie(request, response, name, "", 0)


async def _login_page(request: Request, step: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    """Render the login page."""
    has_account = await read_database(request, read_account) is not None
    values = {"problem": None, "seconds": 0, "page_key": "", "username": ""} | context
    response = render_plain(
        request, "login.html", status_code, step=step if has_account else "no_account",
        folder=request.app.state.folder, **values,
    )  # fmt: skip
    if values["seconds"]:
        response.headers["Retry-After"] = str(values["seconds"])
    return response


async def _refused(request: Request, step: str, error: LoginRefused, **context: Any) -> HTMLResponse:
    """Say that the login did not work, without saying what exactly was wrong."""
    logger.warning("admin login refused: %s, from %s", error.reason, _caller(request)[0])
    status_code = 429 if error.retry_after else 403
    return await _login_page(
        request, step, status_code, problem=error.reason, seconds=error.retry_after or 0, **context
    )


def _logged_in(request: Request, token: str, page_key: str) -> RedirectResponse:
    """Go to the page that was asked for. Only our own pages: the name comes from the address bar."""
    logger.info("admin logged in, from %s", _caller(request)[0])
    settings = request.app.state.settings
    response = RedirectResponse((page_by_key(page_key) or PAGES[0]).path, status_code=303)
    _set_cookie(request, response, session_cookie(settings), token, LONGEST_SECONDS)
    _drop_cookie(request, response, pending_cookie(settings))
    return response


@router.get(LOGIN_PATH, include_in_schema=False)
async def show_login(request: Request, page: str = "", ended: str = "") -> Response:
    """Show the step this browser is at."""
    state = request.app.state
    if await state.login.find(request.cookies.get(session_cookie(state.settings), "")):
        return RedirectResponse((page_by_key(page) or PAGES[0]).path, status_code=303)
    waits_for_code = state.login.is_pending(request.cookies.get(pending_cookie(state.settings), ""))
    page_key = page if page_by_key(page) else ""
    return await _login_page(request, "code" if waits_for_code else "password", page_key=page_key, problem="ended" if ended == "1" else None)


@router.post(LOGIN_PATH, include_in_schema=False)
async def give_password(request: Request) -> Response:
    """Check the username and password."""
    form = await _read_form(request)
    username, page_key = form.get("username", "").strip().lower(), form.get("page", "")
    shown = {"page_key": page_key if page_by_key(page_key) else "", "username": username[:32]}
    try:
        passed: Passed = await request.app.state.login.give_password(
            username, form.get("password", ""), *_caller(request)
        )
    except LoginRefused as error:
        return await _refused(request, "password", error, **shown)
    except (QueueFull, QueueClosed):
        return await _login_page(request, "password", 503, problem="busy", **shown)
    if passed.session:
        return _logged_in(request, passed.session, page_key)
    response = RedirectResponse(f"{LOGIN_PATH}?page={shown['page_key']}", status_code=303)
    _set_cookie(request, response, pending_cookie(request.app.state.settings), passed.pending, CODE_SECONDS)
    return response


@router.post(f"{LOGIN_PATH}/code", include_in_schema=False)
async def give_code(request: Request) -> Response:
    """Check the code from the authenticator app."""
    form = await _read_form(request)
    pending = request.cookies.get(pending_cookie(request.app.state.settings), "")
    page_key = form.get("page", "")
    shown = {"page_key": page_key if page_by_key(page_key) else ""}
    code = form.get("code", "").replace(" ", "").replace("-", "")
    try:
        token = await request.app.state.login.give_code(pending, code, *_caller(request))
    except LoginRefused as error:
        return await _refused(request, "password" if error.reason == "start_again" else "code", error, **shown)
    except (QueueFull, QueueClosed):
        return await _login_page(request, "code", 503, problem="busy", **shown)
    return _logged_in(request, token, page_key)


@router.post(f"{LOGIN_PATH}/language", include_in_schema=False)
async def choose_language(request: Request) -> Response:
    """Remember the language of somebody who is not logged in yet."""
    form = await _read_form(request)
    page_key = form.get("page", "")
    response = RedirectResponse(f"{LOGIN_PATH}?page={page_key if page_by_key(page_key) else ''}", status_code=303)
    if chosen := known(Language, form.get("lang")):
        _set_cookie(request, response, "lang", chosen.value, COOKIE_SECONDS)
    return response


@router.post("/admin/logout", include_in_schema=False)
async def log_out(request: Request) -> Response:
    """End this login."""
    session = getattr(request.state, "session", None)
    if session is not None:
        await request.app.state.write_queue.execute(
            "close session", lambda connection: close_session(connection, session.token_hash)
        )
    response = RedirectResponse(LOGIN_PATH, status_code=303)
    _drop_cookie(request, response, session_cookie(request.app.state.settings))
    return response
