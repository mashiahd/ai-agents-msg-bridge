"""The Backups screen: make, download and restore encrypted copies of the database."""

import asyncio
import logging
import time
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_address import url_host
from functions.funcs_backup import (
    KEEP_DAYS, MAX_UPLOAD_BYTES, REMIND_AFTER_DAYS, NewerBackup, NoPassphrase, NotABackup, WrongPassphrase,
    new_passphrase,
)  # fmt: skip
from functions.funcs_pages import page_by_key
from functions.funcs_secrets import SecretName, save_secret, secret_status
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_writer import QueueClosed, QueueFull
from routes.routes_confirm import FIELD, Refusal, ask_password, check_password

PAGE = page_by_key("backups")
DAY_SECONDS = 24 * 3600
_LOCAL = ("127.0.0.1", "::1", "localhost")
UNITS = ("b", "kb", "mb", "gb")
# the field each refusal of a restore belongs to
REFUSALS = {WrongPassphrase: "passphrase", NotABackup: "source", NewerBackup: "source", NoPassphrase: "restore"}

logger = logging.getLogger(__name__)
router = APIRouter()


class BackupDone(StrEnum):
    """What the page can report after a change."""

    MADE = "backup_made"
    RESTORED = "restored"


def _record(request: Request, message: str, *values: object) -> None:
    """Write a security line with the caller's address. Never a passphrase."""
    logger.info(message, *values, request.client.host if request.client else "unknown")


def _readable(size: int) -> tuple[str, str]:
    """Return the unit and the number that show a file size."""
    amount, unit = float(size), 0
    while amount >= 1024 and unit < len(UNITS) - 1:
        amount, unit = amount / 1024, unit + 1
    return UNITS[unit], f"{amount:.1f}" if unit else str(size)


async def _backups_page(
    request: Request,
    status_code: int = 200,
    problems: dict[str, str] | None = None,
    chosen: str = "",
    done: BackupDone | None = None,
    busy: bool = False,
    seconds: int = 0,
    download: str = "",
) -> HTMLResponse:
    """Render the page. It only ever learns the status of the passphrase, never its value."""

    def query(connection: Connection) -> tuple:
        return secret_status(connection, SecretName.BACKUP_PASSPHRASE), read_settings(connection)

    passphrase, settings = await read_database(request, query)
    backups = await asyncio.to_thread(request.app.state.backups.list)
    stored = settings.get(SettingName.BACKUP_DOWNLOADED_AT)
    downloaded_at = None if stored is None else int(stored)
    overdue = downloaded_at is None or time.time() - downloaded_at >= REMIND_AFTER_DAYS * DAY_SECONDS
    own = request.app.state.settings
    is_inside = (request.url.hostname or "") == own.host
    return render_page(
        request, PAGE, "backups.html", status_code,
        direct=f"https://{url_host(own.host)}:{own.port}{PAGE.path}", is_inside=is_inside, is_local=own.host in _LOCAL, port=own.port,
        max_bytes=MAX_UPLOAD_BYTES if is_inside else MAX_UPLOAD_BYTES - 1024**2,  # the form around the file counts too
        passphrase=passphrase, backups=[(backup, *_readable(backup.size)) for backup in backups],
        downloaded_at=downloaded_at, remind=bool(backups) and overdue, remind_days=REMIND_AFTER_DAYS,
        keep_days=KEEP_DAYS, megabytes=MAX_UPLOAD_BYTES // 1024**2, problems=problems or {}, chosen=chosen,
        done=done, busy=busy, seconds=seconds,
        download=next((backup.name for backup in backups if backup.name == download), None),
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_backups(request: Request, done: str = "", download: str = "") -> HTMLResponse:
    """Show the status, the stored backups and the restore form."""
    return await _backups_page(request, done=known(BackupDone, done), download=download)


@router.post(f"{PAGE.path}/create", include_in_schema=False)
async def create_backup(request: Request) -> Response:
    """Make a backup now."""
    try:
        await asyncio.to_thread(request.app.state.backups.create)
    except NoPassphrase:
        return await _backups_page(request, 422, {"create": "no_passphrase"})
    return RedirectResponse(f"{PAGE.path}?done={BackupDone.MADE}", status_code=303)


@router.get(PAGE.path + "/{name}/download", include_in_schema=False)
async def download_backup(request: Request, name: str) -> Response:
    """Send one stored backup, and note when that happened."""
    if ask := await ask_password(request):
        return ask
    path = await asyncio.to_thread(request.app.state.backups.path, name)
    if path is None:
        raise HTTPException(404)
    now = int(time.time())
    try:
        request.app.state.write_queue.submit(
            "note backup download",
            lambda connection: save_setting(connection, SettingName.BACKUP_DOWNLOADED_AT, str(now), now),
        )
    except (QueueFull, QueueClosed):
        logger.warning("backup download not noted: the app is busy")
    _record(request, "backup downloaded: %s, from %s", path.name)
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@router.post(f"{PAGE.path}/passphrase", include_in_schema=False)
async def make_passphrase(request: Request) -> Response:
    """Replace the passphrase and show the new one. This answer is the only place it ever appears."""
    if ask := await ask_password(request):
        return ask
    value = new_passphrase()
    box = request.app.state.secret_box
    try:
        await request.app.state.write_queue.execute(
            "save backup passphrase",
            lambda connection: save_secret(connection, box, SecretName.BACKUP_PASSPHRASE, value, int(time.time())),
        )
    except (QueueFull, QueueClosed):
        return await _backups_page(request, 503, busy=True)
    _record(request, "backup passphrase changed, from %s")
    return render_page(
        request, PAGE, "backup_passphrase.html", passphrase=value, keep_days=KEEP_DAYS,
    )  # fmt: skip


@router.post(f"{PAGE.path}/restore", include_in_schema=False)
async def restore_backup(
    request: Request,
    backup: Annotated[str, Form()] = "",
    upload: Annotated[UploadFile | None, File()] = None,
    passphrase: Annotated[str, Form()] = "",
    understood: Annotated[str, Form()] = "",
) -> Response:
    """Replace the data with a stored or an uploaded backup."""
    refusal = await check_password(request)
    if isinstance(refusal, Refusal):
        return await _backups_page(
            request, refusal.status_code, {FIELD: refusal.kind}, backup, seconds=refusal.seconds
        )
    if refusal is not None:
        return refusal
    if upload is not None and not upload.filename:  # a file input with nothing picked
        upload = None
    problems = {}
    if bool(backup) == (upload is not None):
        problems["source"] = "one_source"
    if not passphrase.strip():
        problems["passphrase"] = "passphrase"
    if understood != "on":
        problems["understood"] = "understood"
    if problems:
        return await _backups_page(request, 422, problems, backup)
    store = request.app.state.backups
    if upload is not None:
        sealed = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(sealed) > MAX_UPLOAD_BYTES:
            return await _backups_page(request, 413, {"source": "too_large"})
    else:
        path = await asyncio.to_thread(store.path, backup)
        if path is None:
            return await _backups_page(request, 422, {"source": "gone"})
        sealed = await asyncio.to_thread(path.read_bytes)
    try:
        await request.app.state.write_queue.execute_exclusive(
            "restore", lambda engine: store.restore(sealed, passphrase, engine)
        )
    except tuple(REFUSALS) as error:
        kind = type(error).__name__
        _record(request, "restore refused (%s), from %s", kind)
        return await _backups_page(request, 422, {REFUSALS[type(error)]: kind}, backup)
    except (QueueFull, QueueClosed) as error:
        _record(request, "restore refused (%s), from %s", type(error).__name__)
        return await _backups_page(request, 503, chosen=backup, busy=True)
    request.app.state.capture.clear()  # its chats may have changed
    await request.app.state.telegram.start()  # a new server just got its session
    _record(request, "restore finished, from %s")
    return RedirectResponse(f"{PAGE.path}?done={BackupDone.RESTORED}", status_code=303)
