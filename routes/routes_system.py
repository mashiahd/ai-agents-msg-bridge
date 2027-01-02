"""The system screen: your display name, the message path, speed, database size, cleaning up and the library."""

import time
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_pages import page_by_key
from functions.funcs_setup import read_setup
from functions.funcs_settings import SettingName, is_valid_setting, read_settings, save_setting
from functions.funcs_system import NoRoom, compact, read_size
from functions.funcs_transcript import DEFAULT_MY_NAME
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_updates import read_library
from functions.funcs_version import VERSION
from functions.funcs_writer import QueueClosed, QueueFull

PAGE = page_by_key("system")
LONGEST_NAME = 60
UNITS = ("b", "kb", "mb", "gb")  # see backups.size.*
PATH_STEPS = ("source", "check", "queue", "approval", "database", "ask", "scope", "transcript")

router = APIRouter()


class SystemDone(StrEnum):
    """What the page can report after a change."""

    SAVED = "saved"
    COMPACTED = "compacted"
    PURGED = "purged"
    LIBRARY_CHECKED = "library_checked"


def _readable(size: int) -> tuple[str, str]:
    """Return the unit and the number that show a size."""
    amount, unit = float(size), 0
    while amount >= 1024 and unit < len(UNITS) - 1:
        amount, unit = amount / 1024, unit + 1
    return UNITS[unit], f"{amount:.1f}" if unit else str(size)


async def _system_page(
    request: Request,
    status_code: int = 200,
    typed_name: str | None = None,
    invalid_name: bool = False,
    done: SystemDone | None = None,
    error: str = "",
    busy: bool = False,
) -> HTMLResponse:
    """Render the page. `error` is the text key of something that did not work."""
    path = request.app.state.settings.database_path

    def query(connection: Connection) -> tuple:
        return read_settings(connection), read_library(connection), read_size(connection, path), read_setup(connection)

    stored, library, size, setup = await read_database(request, query)
    name = stored.get(SettingName.MY_DISPLAY_NAME, DEFAULT_MY_NAME)
    medians = request.app.state.agent_gate.steps.medians()
    return render_page(
        request, PAGE, "system.html", status_code,
        name=name if typed_name is None else typed_name, invalid_name=invalid_name, longest=LONGEST_NAME,
        steps=PATH_STEPS, waiting=request.app.state.write_queue.size,
        speeds=[(step, None if value is None else f"{value:.1f}") for step, value in medians.items()],
        sizes=[(part, *_readable(getattr(size, f"{part}_bytes"))) for part in ("file", "wal", "free")],
        tables=[(table.name, *_readable(table.bytes)) for table in size.tables],
        last_purge=request.app.state.purger.last, library=library, setup=setup, version=f"v{VERSION}",
        done=done, error=error, busy=busy,
    )  # fmt: skip


def _back(done: SystemDone) -> RedirectResponse:
    """Go back to the page after a change."""
    return RedirectResponse(f"{PAGE.path}?done={done}", status_code=303)


@router.get(PAGE.path, include_in_schema=False)
async def show_system(request: Request, done: str = "") -> HTMLResponse:
    """Show the page."""
    return await _system_page(request, done=known(SystemDone, done))


@router.post(f"{PAGE.path}/name", include_in_schema=False)
async def save_name(request: Request, my_display_name: Annotated[str, Form()] = "") -> Response:
    """Store how agents see the owner's own messages."""
    name = my_display_name.strip()
    if not is_valid_setting(SettingName.MY_DISPLAY_NAME, name):
        return await _system_page(request, 422, typed_name=my_display_name, invalid_name=True)
    try:
        await request.app.state.write_queue.execute(
            "save display name",
            lambda connection: save_setting(connection, SettingName.MY_DISPLAY_NAME, name, int(time.time())),
        )
    except (QueueFull, QueueClosed):
        return await _system_page(request, 503, typed_name=name, busy=True)
    return _back(SystemDone.SAVED)


@router.post(f"{PAGE.path}/compact", include_in_schema=False)
async def free_space(request: Request) -> Response:
    """Rewrite the database file without gaps. Other writes wait meanwhile."""
    path = request.app.state.settings.database_path
    try:
        await request.app.state.write_queue.execute_exclusive("compact database", lambda engine: compact(engine, path))
    except NoRoom:
        return await _system_page(request, 507, error="system.size.no_room")
    except (QueueFull, QueueClosed):
        return await _system_page(request, 503, busy=True)
    return _back(SystemDone.COMPACTED)


@router.post(f"{PAGE.path}/purge", include_in_schema=False)
async def clean_up(request: Request) -> Response:
    """Delete expired messages now."""
    try:
        await request.app.state.purger.purge()
    except (QueueFull, QueueClosed):
        return await _system_page(request, 503, busy=True)
    return _back(SystemDone.PURGED)


@router.post(f"{PAGE.path}/library", include_in_schema=False)
async def check_library(request: Request) -> Response:
    """Ask for the newest library version now."""
    try:
        answered = await request.app.state.updates.check()
    except (QueueFull, QueueClosed):
        return await _system_page(request, 503, busy=True)
    if not answered:
        return await _system_page(request, 502, error="system.library.no_answer")
    return _back(SystemDone.LIBRARY_CHECKED)
