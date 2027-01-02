"""The Telegram connection screen: the API key, logging in and out, and the media size limit."""

import hashlib
import logging
import re
import time
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_pages import page_by_key
from functions.funcs_qr import draw_qr
from functions.funcs_secrets import SecretName, save_secret, secret_status
from functions.funcs_settings import DEFAULT_MAX_MEDIA_MB, SettingName, read_settings, save_setting
from functions.funcs_telegram import TelegramState, TelegramStatus
from functions.funcs_ui import known, read_database, render_fragment, render_page
from functions.funcs_updates import read_library
from functions.funcs_writer import QueueClosed, QueueFull

PAGE = page_by_key("telegram_connection")
SYSTEM_PAGE = page_by_key("system")
CHATS_PAGE = page_by_key("telegram_chats")
LONGEST_PASSWORD = 256
MEDIA_MB = range(1, 51)
_API_ID = re.compile(r"[0-9]{1,12}")
_API_HASH = re.compile(r"[0-9a-f]{32}")

_LOGIN = frozenset({TelegramState.STARTING, TelegramState.SCAN, TelegramState.PASSWORD})
_IN_USE = _LOGIN | {TelegramState.CONNECTED, TelegramState.RECONNECTING}
# states that change by themselves. Not the password form: a refresh would wipe what is being typed
_POLLED = frozenset({TelegramState.STARTING, TelegramState.SCAN, TelegramState.RECONNECTING})
_ICONS = {
    TelegramState.NO_API_KEY: "lock",
    TelegramState.LOGGED_OUT: "connection",
    TelegramState.STARTING: "waiting",
    TelegramState.SCAN: "connection",
    TelegramState.PASSWORD: "lock",
    TelegramState.CONNECTED: "ready",
    TelegramState.RECONNECTING: "waiting",
    TelegramState.LOST: "missing",
}

logger = logging.getLogger(__name__)
router = APIRouter()


class TelegramDone(StrEnum):
    """What the page can report after a change."""

    KEY_SAVED = "secret_saved"
    SAVED = "saved"
    LOGGED_OUT = "logged_out"
    LOGOUT_UNCONFIRMED = "logout_unconfirmed"


def _record(request: Request, message: str) -> None:
    """Write a security line with the caller's address. Never a password, hash or code."""
    logger.info(message, request.client.host if request.client else "unknown")


def _connector(request: Request):
    """The one Telegram connection of the app."""
    return request.app.state.telegram


def _step(status: TelegramStatus) -> str:
    """Name the state and its problem: what is worth announcing."""
    return f"{status.state}.{status.problem or ''}."


def _shown(status: TelegramStatus) -> str:
    """Name everything on screen, so an unchanged status is not sent again."""
    return _step(status) + (hashlib.sha256(status.code.encode()).hexdigest()[:12] if status.code else "")


def _status_context(status: TelegramStatus, invalid_password: bool = False, announce: bool = False) -> dict:
    """What the status region needs. The code itself stays out of it."""
    return {
        "page": PAGE,
        "chats_path": CHATS_PAGE.path,
        "state": status.state,
        "problem": status.problem,
        "icon": _ICONS[status.state],
        "qr": draw_qr(status.code) if status.state is TelegramState.SCAN and status.code else None,
        "poll": _shown(status) if status.state in _POLLED else None,
        "invalid_password": invalid_password,
        "longest": LONGEST_PASSWORD,
        "announce": announce,
    }


async def _telegram_page(
    request: Request,
    status_code: int = 200,
    invalid: frozenset[str] = frozenset(),
    typed_megabytes: str | None = None,
    done: TelegramDone | None = None,
    refused: bool = False,
    busy: bool = False,
) -> HTMLResponse:
    """Render the page. It only ever learns the status of a secret, never its value."""

    def query(connection: Connection) -> tuple:
        names = (SecretName.TELEGRAM_API_ID, SecretName.TELEGRAM_API_HASH)
        statuses = (secret_status(connection, name) for name in names)
        return *statuses, read_settings(connection), read_library(connection)

    api_id, api_hash, settings, library = await read_database(request, query)
    status = _connector(request).status
    megabytes = settings.get(SettingName.MAX_MEDIA_MB, str(DEFAULT_MAX_MEDIA_MB))
    unconfirmed = done is TelegramDone.LOGOUT_UNCONFIRMED
    if done is TelegramDone.LOGGED_OUT:
        done = "telegram_logged_out"
    return render_page(
        request, PAGE, "telegram.html", status_code,
        **{key: value for key, value in _status_context(status, "password" in invalid).items() if key != "page"},
        api_id=api_id, api_hash=api_hash, locked=status.state in _IN_USE, invalid=invalid,
        megabytes=megabytes if typed_megabytes is None else typed_megabytes,
        smallest=MEDIA_MB[0], largest=MEDIA_MB[-1], library=library, system_path=SYSTEM_PAGE.path,
        done=None if unconfirmed else done, unconfirmed=unconfirmed, refused=refused, busy=busy,
    )  # fmt: skip


def _back(done: TelegramDone | None = None, anchor: str = "") -> RedirectResponse:
    """Go back to the page after a change, at the part of it that comes next."""
    address = f"{PAGE.path}?done={done}" if done else PAGE.path
    return RedirectResponse(f"{address}#{anchor}" if anchor else address, status_code=303)


@router.get(PAGE.path, include_in_schema=False)
async def show_telegram(request: Request, done: str = "") -> HTMLResponse:
    """Show the API key status, the connection and the media limit."""
    return await _telegram_page(request, done=known(TelegramDone, done))


@router.get(f"{PAGE.path}/status", include_in_schema=False)
async def show_status(request: Request, shown: str = "") -> Response:
    """Return the status region alone, or nothing when it has not changed."""
    status = _connector(request).status
    if shown == _shown(status):
        return Response(status_code=204)
    # outside a login the rest of the page changes too, and a swapped in dialog would not open
    if status.state not in _LOGIN and request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": PAGE.path})
    announce = bool(shown) and not shown.startswith(_step(status))
    return render_fragment(request, "partials/telegram_status.html", **_status_context(status, announce=announce))


@router.post(f"{PAGE.path}/api-key", include_in_schema=False)
async def store_api_key(
    request: Request, api_id: Annotated[str, Form()] = "", api_hash: Annotated[str, Form()] = ""
) -> Response:
    """Store the API ID and hash together, encrypted, and connect with them."""
    connector = _connector(request)
    if connector.status.state in _IN_USE:
        return await _telegram_page(request, 409, refused=True)
    values = {
        SecretName.TELEGRAM_API_ID: api_id.strip(),
        SecretName.TELEGRAM_API_HASH: api_hash.strip().lower(),
    }
    invalid = frozenset(
        field
        for field, pattern, value in zip(("api_id", "api_hash"), (_API_ID, _API_HASH), values.values(), strict=True)
        if not pattern.fullmatch(value)
    )
    if invalid:
        return await _telegram_page(request, 422, invalid=invalid)
    box = request.app.state.secret_box

    def save(connection: Connection) -> None:
        now = int(time.time())
        for name, value in values.items():
            save_secret(connection, box, name, value, now)

    try:
        await request.app.state.write_queue.execute("save telegram api key", save)
    except (QueueFull, QueueClosed):
        return await _telegram_page(request, 503, busy=True)
    _record(request, "telegram api key saved, from %s")
    await connector.start()
    return _back(TelegramDone.KEY_SAVED, "telegram-status")


@router.post(f"{PAGE.path}/login", include_in_schema=False)
async def begin_login(request: Request) -> Response:
    """Start a login by QR code."""
    _record(request, "telegram login started, from %s")
    await _connector(request).begin_login()
    return _back()


@router.post(f"{PAGE.path}/cancel", include_in_schema=False)
async def cancel_login(request: Request) -> Response:
    """Stop a login that is not finished."""
    try:
        await _connector(request).cancel_login()
    except (QueueFull, QueueClosed):
        return await _telegram_page(request, 503, busy=True)
    return _back()


@router.post(f"{PAGE.path}/password", include_in_schema=False)
async def give_password(request: Request, password: Annotated[str, Form()] = "") -> Response:
    """Hand the two-step verification password to the waiting login, exactly as typed."""
    if not 1 <= len(password) <= LONGEST_PASSWORD:
        return await _telegram_page(request, 422, invalid=frozenset({"password"}))
    _connector(request).give_password(password)
    return _back()


@router.post(f"{PAGE.path}/logout", include_in_schema=False)
async def log_out(request: Request) -> Response:
    """Forget the account."""
    _record(request, "telegram logout, from %s")
    try:
        confirmed = await _connector(request).log_out()
    except (QueueFull, QueueClosed):
        return await _telegram_page(request, 503, busy=True)
    return _back(TelegramDone.LOGGED_OUT if confirmed else TelegramDone.LOGOUT_UNCONFIRMED)


@router.post(f"{PAGE.path}/media-limit", include_in_schema=False)
async def save_media_limit(request: Request, megabytes: Annotated[str, Form()] = "") -> Response:
    """Store the largest file that is downloaded from Telegram."""
    megabytes = megabytes.strip()
    if megabytes not in map(str, MEDIA_MB):
        return await _telegram_page(request, 422, frozenset({"megabytes"}), megabytes)
    try:
        await request.app.state.write_queue.execute(
            "save media limit",
            lambda connection: save_setting(connection, SettingName.MAX_MEDIA_MB, megabytes, int(time.time())),
        )
    except (QueueFull, QueueClosed):
        return await _telegram_page(request, 503, typed_megabytes=megabytes, busy=True)
    return _back(TelegramDone.SAVED)
