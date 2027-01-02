"""The notifications screen: how the message sources are doing, quiet hours and the alert channels."""

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection, delete

from functions.funcs_notify import ROUTES, needs, read_severities
from functions.funcs_pages import page_by_key
from functions.funcs_secrets import SecretName, delete_secret, save_secret, secret_status
from functions.funcs_settings import SettingName, is_valid_setting, read_settings, save_setting
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_watchdog import DEFAULT_QUIET, DEFAULT_STALE_HOURS, STALE_SETTINGS, ConnectorState
from functions.funcs_writer import QueueClosed, QueueFull
from integrations.integration_webhook import is_webhook_url
from models.alerts import Channel, SendResult, Severity
from models.tables import settings as settings_table

PAGE = page_by_key("notifications")
STALE_HOURS = range(1, 169)
QUIET_SETTINGS = (SettingName.QUIET_FROM, SettingName.QUIET_TO)
SAVED = "saved"
OUTLOOK_REMOVED = "outlook_removed"
# what ?done= may say after a test
TESTS = {f"{channel}.{result}": (channel, result) for channel in Channel for result in SendResult}
_PUSHOVER_KEY = re.compile(r"[A-Za-z0-9]{30}")
_TYPED_SECRET = re.compile(r"[!-~]{8,200}")  # printable ASCII without spaces, so it fits in a header
_APP_PASSWORD = re.compile(r"[A-Za-z]{16}")
SOURCE_ICONS = {
    ConnectorState.OK: "ready",
    ConnectorState.STALE: "waiting",
    ConnectorState.DISCONNECTED: "missing",
    ConnectorState.NOT_SET_UP: "connection",
}

logger = logging.getLogger(__name__)
router = APIRouter()


@dataclass(frozen=True)
class _Field:
    """One input of a channel. Where it is stored says whether it is a secret and names its texts."""

    name: str
    store: SecretName | SettingName
    kind: str = "password"  # the input type
    clean: Callable[[str], str] = str.strip
    valid: Callable[[str], object] | None = None  # secrets only: settings have their rules in funcs_settings
    optional: bool = False


FIELDS = {
    Channel.PUSHOVER: (
        _Field("user", SecretName.PUSHOVER_USER, valid=_PUSHOVER_KEY.fullmatch),
        _Field("token", SecretName.PUSHOVER_TOKEN, valid=_PUSHOVER_KEY.fullmatch),
        _Field("sound", SettingName.PUSHOVER_SOUND, "text", optional=True),
    ),
    Channel.WEBHOOK: (
        _Field("url", SecretName.ALERT_WEBHOOK_URL, valid=is_webhook_url),
        _Field("secret", SecretName.ALERT_WEBHOOK_SECRET, valid=_TYPED_SECRET.fullmatch, optional=True),
        _Field("private", SettingName.ALERT_WEBHOOK_PRIVATE, "checkbox", optional=True),
    ),
    Channel.WHATSAPP: (
        _Field("to", SettingName.ALERT_WHATSAPP_TO, "tel", lambda value: re.sub(r"[\s-]", "", value)),
    ),
    Channel.GMAIL: (
        _Field("address", SettingName.GMAIL_ADDRESS, "email"),
        _Field(
            "password", SecretName.GMAIL_APP_PASSWORD,
            clean=lambda value: "".join(value.split()), valid=_APP_PASSWORD.fullmatch,
        ),  # fmt: skip
        _Field("to", SettingName.GMAIL_TO, "email"),
    ),
}


def _record(request: Request, message: str, *what: str) -> None:
    """Write a security line with the caller's address. Never a value."""
    logger.info(message, *what, request.client.host if request.client else "unknown")


def _card(connection: Connection, stored: dict[SettingName, str], channel: Channel, typed: dict[str, str]) -> dict:
    """Collect what one channel shows. A secret gives only its status."""
    fields = []
    for field in FIELDS[channel]:
        key = f"{channel}-{field.name}"
        is_secret = isinstance(field.store, SecretName)
        fields.append({
            "id": key,
            "name": field.name,
            "store": field.store.value,
            "kind": field.kind,
            "optional": field.optional,
            "status": secret_status(connection, field.store) if is_secret else None,
            "value": "" if is_secret else typed.get(key, stored.get(field.store, "")),
        })  # fmt: skip
    missing = [
        need
        for need in needs(channel, stored)
        if not (need in stored if isinstance(need, SettingName) else secret_status(connection, need).is_set)
    ]
    return {
        "channel": channel,
        "fields": fields,
        "missing": [need.value for need in missing],
        "severities": read_severities(stored, channel),
    }


def _outlook(connection: Connection, stored: dict[SettingName, str], typed: dict[str, str]) -> dict:
    """Collect what the Outlook card shows. The secret gives only its status."""
    status = secret_status(connection, SecretName.OUTLOOK_CLIENT_SECRET)
    return {
        "client_id": typed.get("outlook-client-id", stored.get(SettingName.OUTLOOK_CLIENT_ID, "")),
        "secret": status,
        "stored": status.is_set or SettingName.OUTLOOK_CLIENT_ID in stored,
    }


async def _notifications_page(
    request: Request,
    status_code: int = 200,
    typed: dict[str, str] | None = None,
    ticked: dict[Channel, frozenset[str]] | None = None,
    invalid: dict[str, tuple[str, str]] | None = None,
    done: str = "",
    busy: bool = False,
) -> HTMLResponse:
    """Render the page. `invalid` maps a field id to the text keys of its label and its problem."""
    typed = typed or {}
    watchdog = request.app.state.watchdog

    def query(connection: Connection) -> tuple:
        stored = read_settings(connection)
        cards = [_card(connection, stored, channel, typed) for channel in Channel]
        return stored, cards, watchdog.look(connection), _outlook(connection, stored, typed)

    stored, cards, views, outlook = await read_database(request, query)
    last = request.app.state.notifier.last
    for card in cards:
        card["last"] = last.get(card["channel"])
        card["severities"] = (ticked or {}).get(card["channel"], card["severities"])
    hours = [
        {
            "id": setting.value,
            "platform": platform,
            "value": typed.get(setting.value, stored.get(setting, str(DEFAULT_STALE_HOURS[view.source]))),
        }
        for platform, view in views.items()
        for setting in (STALE_SETTINGS[view.source],)
    ]
    quiet = [
        {"id": setting.value, "value": typed.get(setting.value, stored.get(setting, default))}
        for setting, default in zip(QUIET_SETTINGS, DEFAULT_QUIET, strict=True)
    ]
    return render_page(
        request, PAGE, "notifications.html", status_code,
        sources=views, icons=SOURCE_ICONS, hours=hours, fewest=STALE_HOURS[0], most=STALE_HOURS[-1], quiet=quiet,
        cards=cards, choices=list(Severity), provider=page_by_key("whatsapp_provider"),
        invalid=invalid or {}, done=done if done in (SAVED, OUTLOOK_REMOVED) else None, tested=TESTS.get(done),
        outlook=outlook, busy=busy,
    )  # fmt: skip


def _back(done: str) -> RedirectResponse:
    """Go back to the page after a change or a test."""
    return RedirectResponse(f"{PAGE.path}?done={done}", status_code=303)


async def _save_settings(request: Request, name: str, values: dict[SettingName, str]) -> Response:
    """Store checked settings in one job."""

    def save(connection: Connection) -> None:
        now = int(time.time())
        for setting, value in values.items():
            save_setting(connection, setting, value, now)

    try:
        await request.app.state.write_queue.execute(name, save)
    except (QueueFull, QueueClosed):
        typed = {setting.value: value for setting, value in values.items()}
        return await _notifications_page(request, 503, typed=typed, busy=True)
    return _back(SAVED)


@router.get(PAGE.path, include_in_schema=False)
async def show_notifications(request: Request, done: str = "") -> HTMLResponse:
    """Show the sources, the quiet hours and the channels."""
    return await _notifications_page(request, done=done)


# the two fixed paths come before /{channel}, which would take them too
@router.post(f"{PAGE.path}/stale-hours", include_in_schema=False)
async def save_stale_hours(
    request: Request,
    stale_hours_wasender: Annotated[str, Form()] = "",
    stale_hours_telegram: Annotated[str, Form()] = "",
) -> Response:
    """Store how long each source may be silent before a warning."""
    values = {
        SettingName.STALE_HOURS_WASENDER: stale_hours_wasender.strip(),
        SettingName.STALE_HOURS_TELEGRAM: stale_hours_telegram.strip(),
    }
    invalid = {
        setting.value: (f"notify.field.{setting.value}", "notify.invalid.stale_hours")
        for setting, value in values.items()
        if not is_valid_setting(setting, value)
    }
    if invalid:
        typed = {setting.value: value for setting, value in values.items()}
        return await _notifications_page(request, 422, typed=typed, invalid=invalid)
    return await _save_settings(request, "save stale hours", values)


@router.post(f"{PAGE.path}/quiet-hours", include_in_schema=False)
async def save_quiet_hours(
    request: Request, quiet_from: Annotated[str, Form()] = "", quiet_to: Annotated[str, Form()] = ""
) -> Response:
    """Store when warnings wait."""
    values = dict(zip(QUIET_SETTINGS, (quiet_from.strip(), quiet_to.strip()), strict=True))
    invalid = {
        setting.value: (f"notify.field.{setting.value}", "notify.invalid.quiet")
        for setting, value in values.items()
        if not is_valid_setting(setting, value)
    }
    if invalid:
        typed = {setting.value: value for setting, value in values.items()}
        return await _notifications_page(request, 422, typed=typed, invalid=invalid)
    return await _save_settings(request, "save quiet hours", values)


@router.post(f"{PAGE.path}/outlook", include_in_schema=False)
async def save_outlook(
    request: Request, client_id: Annotated[str, Form()] = "", client_secret: Annotated[str, Form()] = ""
) -> Response:
    """Store the Microsoft app's id and secret. An empty secret keeps the stored one."""
    client_id, client_secret = client_id.strip(), client_secret.strip()
    is_set = await read_database(
        request, lambda connection: secret_status(connection, SecretName.OUTLOOK_CLIENT_SECRET).is_set
    )
    invalid: dict[str, tuple[str, str]] = {}
    if not is_valid_setting(SettingName.OUTLOOK_CLIENT_ID, client_id):
        invalid["outlook-client-id"] = ("outlook.field.client_id", "outlook.invalid.client_id")
    if not (_TYPED_SECRET.fullmatch(client_secret) if client_secret else is_set):
        invalid["outlook-client-secret"] = ("outlook.field.client_secret", "outlook.invalid.client_secret")
    typed = {"outlook-client-id": client_id}
    if invalid:
        return await _notifications_page(request, 422, typed=typed, invalid=invalid)
    box = request.app.state.secret_box

    def save(connection: Connection) -> None:
        now = int(time.time())
        save_setting(connection, SettingName.OUTLOOK_CLIENT_ID, client_id, now)
        if client_secret:
            save_secret(connection, box, SecretName.OUTLOOK_CLIENT_SECRET, client_secret, now)

    try:
        await request.app.state.write_queue.execute("save outlook app", save)
    except (QueueFull, QueueClosed):
        return await _notifications_page(request, 503, typed=typed, busy=True)
    _record(request, "outlook app saved, from %s")
    return _back(SAVED)


@router.post(f"{PAGE.path}/outlook/remove", include_in_schema=False)
async def remove_outlook(request: Request) -> Response:
    """Delete the Microsoft app's id and secret."""

    def remove(connection: Connection) -> None:
        delete_secret(connection, SecretName.OUTLOOK_CLIENT_SECRET)
        connection.execute(delete(settings_table).where(settings_table.c.name == SettingName.OUTLOOK_CLIENT_ID.value))

    try:
        await request.app.state.write_queue.execute("remove outlook app", remove)
    except (QueueFull, QueueClosed):
        return await _notifications_page(request, 503, busy=True)
    _record(request, "outlook app removed, from %s")
    return _back(OUTLOOK_REMOVED)


@router.post(PAGE.path + "/{channel}", include_in_schema=False)
async def save_channel(request: Request, channel: str) -> Response:
    """Store the fields and severities of one channel, all or nothing. An empty secret keeps the stored one."""
    chosen = known(Channel, channel)
    if chosen is None:
        raise HTTPException(404)
    form = await request.form()
    secret_names = [field.store for field in FIELDS[chosen] if isinstance(field.store, SecretName)]
    is_set = await read_database(
        request, lambda connection: {name: secret_status(connection, name).is_set for name in secret_names}
    )
    ticked = frozenset(form.getlist("severity"))
    settings = {ROUTES[chosen]: ",".join(severity for severity in Severity if severity in ticked)}
    secrets: dict[SecretName, str] = {}
    removed: list[SecretName] = []
    typed: dict[str, str] = {}
    invalid: dict[str, tuple[str, str]] = {}

    for field in FIELDS[chosen]:
        key = f"{chosen}-{field.name}"
        value = field.clean(str(form.get(field.name, "")))
        if field.kind == "checkbox":
            value = "on" if value == "on" else "off"  # an unticked box is not sent at all
        problem = (f"notify.field.{field.store.value}", f"notify.invalid.{field.store.value}")
        if isinstance(field.store, SettingName):
            typed[key] = value
            settings[field.store] = value
            if not is_valid_setting(field.store, value):
                invalid[key] = problem
            continue
        remove = field.optional and form.get(f"remove_{field.name}") == "on"
        if remove:
            typed[f"remove_{key}"] = "on"
            removed.append(field.store)
        if value:
            secrets[field.store] = value
            if remove:
                invalid[key] = (problem[0], "notify.invalid.remove_and_new")
            elif not field.valid(value):
                invalid[key] = problem
        elif not (field.optional or is_set[field.store]):
            invalid[key] = problem

    if invalid:
        return await _notifications_page(request, 422, typed=typed, ticked={chosen: ticked}, invalid=invalid)
    box = request.app.state.secret_box

    def save(connection: Connection) -> None:
        now = int(time.time())
        for name, value in secrets.items():
            save_secret(connection, box, name, value, now)
        for name in removed:
            delete_secret(connection, name)
        for setting, value in settings.items():
            save_setting(connection, setting, value, now)

    try:
        await request.app.state.write_queue.execute("save alert channel", save)
    except (QueueFull, QueueClosed):
        return await _notifications_page(request, 503, typed=typed, ticked={chosen: ticked}, busy=True)
    _record(request, "alert channel %s changed, from %s", chosen)
    return _back(SAVED)


@router.post(PAGE.path + "/{channel}/test", include_in_schema=False)
async def send_test(request: Request, channel: str) -> Response:
    """Send a test alert to one channel and say how it went."""
    chosen = known(Channel, channel)
    if chosen is None:
        raise HTTPException(404)
    _record(request, "alert test %s, from %s", chosen)
    result = await request.app.state.notifier.test(chosen)
    return _back(f"{chosen}.{result}")
