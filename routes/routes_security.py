"""The Login & security screen: the second step (OTP) and who is logged in. The password changes on the server only."""

import logging
import re
import time
from enum import StrEnum
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_account import (
    LONGEST_SECONDS, close_other_sessions, close_session, count_recovery_codes, enable_otp, list_sessions, matching_step, otp_link, read_account,
    replace_recovery_codes, stop_otp,
)  # fmt: skip
from functions.funcs_guard import LOGIN_PATH
from functions.funcs_login import LoginRefused
from functions.funcs_pages import page_by_key
from functions.funcs_qr import draw_qr
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_writer import QueueClosed, QueueFull
from routes.routes_confirm import ask_password

PAGE = page_by_key("security")
logger = logging.getLogger(__name__)
router = APIRouter()


class SecurityDone(StrEnum):
    """What the page can report after a change."""

    OTP_ON = "otp_on"
    OTP_OFF = "otp_off"
    OTHERS_OUT = "others_out"
    ONE_OUT = "one_out"


def _address(request: Request) -> str:
    """Return the caller's address."""
    return request.client.host if request.client else "unknown"


def _session(request: Request) -> str:
    """Return which login this browser uses. Empty in development, where there is none."""
    session = getattr(request.state, "session", None)
    return session.token_hash if session else ""


def _record(request: Request, message: str) -> None:
    """Write a security line with the caller's address. Never a code or a secret."""
    logger.info("%s, from %s", message, _address(request))


async def _security_page(
    request: Request, status_code: int = 200, done: SecurityDone | None = None, busy: bool = False, **context: Any
) -> HTMLResponse:
    """Render the page. `secret`: only while OTP is being set up."""
    now = int(time.time())

    def query(connection: Connection) -> tuple:
        codes = count_recovery_codes(connection, request.app.state.secret_box)
        return read_account(connection), list_sessions(connection, now), read_settings(connection), codes

    account, sessions, settings, codes_left = await read_database(request, query)
    values = {"problem": None, "seconds": 0, "secret": None} | context
    qr = None
    if values["secret"] and account:
        host = settings.get(SettingName.PUBLIC_HOST) or request.app.state.settings.host
        qr = draw_qr(otp_link(values["secret"], account.username, f"msg-bridge {host}"))
    return render_page(
        request, PAGE, "security.html", status_code, account=account, sessions=sessions, qr=qr, codes_left=codes_left,
        current=_session(request), days=LONGEST_SECONDS // 86400,
        folder=request.app.state.folder, done=done, busy=busy, **values,
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_security(request: Request, done: str = "") -> HTMLResponse:
    """Show the account, OTP and who is logged in."""
    return await _security_page(request, done=known(SecurityDone, done))


async def _refused(request: Request, field: str, error: LoginRefused, **context: Any) -> Response:
    """Say that the password or code was wrong."""
    _record(request, f"OTP change refused: {error.reason}")
    if error.reason == "logged_out":
        return RedirectResponse(f"{LOGIN_PATH}?ended=1", status_code=303)
    problem = (field, "wait" if error.retry_after else "wrong")
    status_code = 429 if error.retry_after else 422
    return await _security_page(request, status_code, problem=problem, seconds=error.retry_after or 0, **context)


@router.post(f"{PAGE.path}/otp/start", include_in_schema=False)
async def begin_otp(request: Request, password: Annotated[str, Form()] = "") -> Response:
    """Make a new secret and show it as a QR code. The password first: a stolen browser must not lock the owner out."""
    login = request.app.state.login
    try:
        await login.check_again(_session(request), password, _address(request))
    except LoginRefused as error:
        return await _refused(request, "password", error)
    account = await read_database(request, read_account)
    if account is None or account.otp_enabled_at is not None:
        return RedirectResponse(PAGE.path, status_code=303)
    return await _security_page(request, secret=login.start_otp_setup(_session(request)))


@router.post(f"{PAGE.path}/otp/confirm", include_in_schema=False)
async def finish_otp(request: Request, code: Annotated[str, Form()] = "") -> Response:
    """Turn OTP on, once the phone gives the right code. Other browsers have to log in again."""
    box, login, session = request.app.state.secret_box, request.app.state.login, _session(request)
    secret, now = login.otp_setup(session), int(time.time())
    if secret is None:  # not started in this browser, or too long ago
        return RedirectResponse(PAGE.path, status_code=303)
    step = matching_step(secret, code.replace(" ", ""), now, None)
    if step is None:
        return await _security_page(request, 422, problem=("code", "wrong"), secret=secret)

    def job(connection: Connection) -> list[str] | None:
        account = read_account(connection)
        if account is None or account.otp_enabled_at is not None:
            return None
        enable_otp(connection, box, secret, step, now)
        close_other_sessions(connection, session)
        return replace_recovery_codes(connection, box, now)

    try:
        codes = await request.app.state.write_queue.execute("turn otp on", job)
    except (QueueFull, QueueClosed):
        return await _security_page(request, 503, busy=True, secret=secret)
    login.end_otp_setup(session)
    if codes is None:
        return RedirectResponse(PAGE.path, status_code=303)
    _record(request, "OTP turned on")
    return _codes_page(request, codes, SecurityDone.OTP_ON)


def _codes_page(request: Request, codes: list[str], done: SecurityDone | None = None) -> HTMLResponse:
    """Show new recovery codes. This answer is the only place they ever appear."""
    shown = [" ".join(re.findall("....", code)) for code in codes]
    return render_page(request, PAGE, "recovery_codes.html", codes=shown, done=done, busy=False)


@router.post(f"{PAGE.path}/otp/codes", include_in_schema=False)
async def make_recovery_codes(request: Request) -> Response:
    """Replace the recovery codes and show the new ones."""
    if ask := await ask_password(request):
        return ask
    box = request.app.state.secret_box

    def job(connection: Connection) -> list[str] | None:
        account = read_account(connection)
        if account is None or account.otp_enabled_at is None:
            return None
        return replace_recovery_codes(connection, box, int(time.time()))

    try:
        codes = await request.app.state.write_queue.execute("replace recovery codes", job)
    except (QueueFull, QueueClosed):
        return await _security_page(request, 503, busy=True)
    if codes is None:
        return RedirectResponse(PAGE.path, status_code=303)
    _record(request, "recovery codes replaced")
    return _codes_page(request, codes)


@router.post(f"{PAGE.path}/end", include_in_schema=False)
async def log_one_out(request: Request, session: Annotated[str, Form()] = "") -> Response:
    """Log out one browser of the list. `session`: the stored hash, which opens nothing."""
    try:
        await request.app.state.write_queue.execute(
            "close one session", lambda connection: close_session(connection, session)
        )
    except (QueueFull, QueueClosed):
        return await _security_page(request, 503, busy=True)
    _record(request, "one login ended")
    return RedirectResponse(f"{PAGE.path}?done={SecurityDone.ONE_OUT}", status_code=303)


@router.post(f"{PAGE.path}/otp/stop", include_in_schema=False)
async def end_otp(request: Request, password: Annotated[str, Form()] = "") -> Response:
    """Turn OTP off."""
    try:
        await request.app.state.login.check_again(_session(request), password, _address(request))
        await request.app.state.write_queue.execute("stop otp", stop_otp)
    except LoginRefused as error:
        return await _refused(request, "password", error)
    except (QueueFull, QueueClosed):
        return await _security_page(request, 503, busy=True)
    _record(request, "OTP turned off")
    return RedirectResponse(f"{PAGE.path}?done={SecurityDone.OTP_OFF}", status_code=303)


@router.post(f"{PAGE.path}/otp/reminder", include_in_schema=False)
async def dismiss_otp_reminder(request: Request, page: Annotated[str, Form()] = "") -> Response:
    """Stop saying on every page that OTP is off. `page`: the key of the page to return to, never an address."""
    try:
        await request.app.state.write_queue.execute(
            "dismiss otp reminder",
            lambda connection: save_setting(connection, SettingName.OTP_REMINDER, "off", int(time.time())),
        )
    except (QueueFull, QueueClosed):
        return await _security_page(request, 503, busy=True)
    _record(request, "OTP reminder dismissed")
    return RedirectResponse((page_by_key(page) or page_by_key("home")).path, status_code=303)


@router.post(f"{PAGE.path}/others", include_in_schema=False)
async def log_others_out(request: Request) -> Response:
    """Log out every browser but this one."""
    session = _session(request)
    try:
        await request.app.state.write_queue.execute(
            "close other sessions",
            lambda connection: close_other_sessions(connection, session),
        )
    except (QueueFull, QueueClosed):
        return await _security_page(request, 503, busy=True)
    _record(request, "all other logins ended")
    return RedirectResponse(f"{PAGE.path}?done={SecurityDone.OTHERS_OUT}", status_code=303)
