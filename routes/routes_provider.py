"""The WhatsApp provider page: providers, set up instructions, write-only secrets and Raw Capture."""

import logging
import time
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from sqlalchemy import Connection

from functions.funcs_address import public_url
from functions.funcs_capture import MAX_ITEMS
from functions.funcs_pages import page_by_key
from functions.funcs_secrets import SecretName, delete_secret, save_secret, secret_status
from functions.funcs_settings import read_settings
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_webhook import forget_test, read_news
from functions.funcs_whatsapp import KEYS, provider_in_use
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import Platform
from models.providers import READY, Provider

SHORTEST, LONGEST = 8, 500
PAGE = page_by_key("whatsapp_provider")
NAMES = (SecretName.WASENDER_WEBHOOK_SECRET, SecretName.WASENDER_API_KEY)  # the order on the page

logger = logging.getLogger(__name__)
router = APIRouter()


class SecretDone(StrEnum):
    """What the page can report after a change."""

    SAVED = "saved"
    REMOVED = "removed"


class CaptureDone(StrEnum):
    """What the page can report after turning Raw Capture on or off."""

    STARTED = "capture_on"
    CLEARED = "capture_off"


class GreenDone(StrEnum):
    """What the page can report about GREEN-API, and after another provider was chosen."""

    SAVED = "green_saved"
    SET_UP = "green_set_up"
    CHECKED = "green_checked"
    REMOVED = "green_removed"
    IN_USE = "provider_in_use"


def _known_name(name: str) -> SecretName:
    """Return the secret a form names, or refuse the request."""
    if name not in NAMES:
        raise HTTPException(422)
    return SecretName(name)


def _after_change(connection: Connection, name: SecretName) -> None:
    """What the pages say about the webhook belongs to the secret it was tested with."""
    if name is SecretName.WASENDER_WEBHOOK_SECRET:
        forget_test(connection)


async def provider_page(
    request: Request,
    status_code: int = 200,
    invalid: SecretName | None = None,
    done: str | None = None,
    busy: bool = False,
    provider: Provider | None = None,
    green: dict | None = None,
) -> HTMLResponse:
    """Render the page of one provider. It only ever learns the status of a secret, never its value."""
    state = request.app.state

    def query(connection: Connection) -> tuple:
        message_at_ms = state.watchdog.look(connection)[Platform.WHATSAPP].last_event_at_ms
        news = read_news(connection, getattr(state, "webhook_refused_at", None), message_at_ms)
        names = (*NAMES, SecretName.GREENAPI_TOKEN, SecretName.GREENAPI_WEBHOOK_SECRET)
        return {name: secret_status(connection, name) for name in names}, news, read_settings(connection)

    statuses, news, stored = await read_database(request, query)
    address, in_use = public_url(stored), provider_in_use(stored)
    shown = provider if provider in READY else in_use
    secrets = {name: statuses[name] for name in NAMES}
    capture = request.app.state.capture
    captured = await read_database(request, capture.read)  # before is_on: it drops the old ones
    return render_page(
        request, PAGE, "provider.html", status_code,
        secrets=secrets, receiving=secrets[SecretName.WASENDER_WEBHOOK_SECRET].is_set, invalid=invalid,
        news=news, webhook=(address or "") + "/webhook/wasender", is_public=address is not None,
        shortest=SHORTEST, longest=LONGEST, done=done, busy=busy,
        providers=list(Provider), ready=READY, shown=shown, in_use=in_use, chosen=[name for name in Provider if name in READY],
        can_send={name: statuses[KEYS[name]].is_set for name in READY}, stored=stored, token=statuses[SecretName.GREENAPI_TOKEN],
        is_green_set_up=statuses[SecretName.GREENAPI_WEBHOOK_SECRET].is_set, green=green or {}, capture_on=capture.is_on, captured=captured, max_items=MAX_ITEMS,
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_provider(request: Request, done: str = "", provider: str = "") -> HTMLResponse:
    """Show the providers, the set up steps, the secrets' status and Raw Capture."""
    secret = known(SecretDone, done)
    shown = f"secret_{secret}" if secret else known(CaptureDone, done) or known(GreenDone, done)
    return await provider_page(request, done=shown, provider=known(Provider, provider))


@router.post(f"{PAGE.path}/secret", include_in_schema=False)
async def store_secret(
    request: Request, name: Annotated[str, Form()] = "", value: Annotated[str, Form()] = ""
) -> Response:
    """Store one secret, encrypted."""
    secret_name = _known_name(name)
    value = value.strip()
    if not (SHORTEST <= len(value) <= LONGEST and value.isascii() and value.isprintable()):
        return await provider_page(request, 422, invalid=secret_name)
    box = request.app.state.secret_box

    def job(connection: Connection) -> None:
        save_secret(connection, box, secret_name, value, now=int(time.time()))
        _after_change(connection, secret_name)

    try:
        await request.app.state.write_queue.execute(
            "save secret",
            job,
        )
    except (QueueFull, QueueClosed):
        return await provider_page(request, 503, busy=True)
    if secret_name is SecretName.WASENDER_WEBHOOK_SECRET:
        request.app.state.webhook_refused_at = None
    if secret_name is SecretName.WASENDER_API_KEY and (inbox := getattr(request.app.state, "inbox", None)):
        inbox.name_groups()
    return RedirectResponse(f"{PAGE.path}?done={SecretDone.SAVED}", status_code=303)


@router.post(f"{PAGE.path}/secret/remove", include_in_schema=False)
async def remove_secret(request: Request, name: Annotated[str, Form()] = "") -> Response:
    """Delete one secret."""
    secret_name = _known_name(name)

    def job(connection: Connection) -> None:
        delete_secret(connection, secret_name)
        _after_change(connection, secret_name)

    try:
        await request.app.state.write_queue.execute(
            "remove secret", job
        )
    except (QueueFull, QueueClosed):
        return await provider_page(request, 503, busy=True)
    if secret_name is SecretName.WASENDER_WEBHOOK_SECRET:
        request.app.state.webhook_refused_at = None
    return RedirectResponse(f"{PAGE.path}?done={SecretDone.REMOVED}", status_code=303)


def _after_capture(request: Request, what: str, done: CaptureDone) -> RedirectResponse:
    """Log who changed Raw Capture, never what it holds, and go back to the page."""
    logger.info("raw capture %s, from %s", what, request.client.host if request.client else "unknown")
    return RedirectResponse(f"{PAGE.path}?done={done}", status_code=303)


@router.post(f"{PAGE.path}/capture/start", include_in_schema=False)
async def start_capture(request: Request) -> Response:
    """Keep the next deliveries of approved chats in memory."""
    request.app.state.capture.start()
    return _after_capture(request, "started", CaptureDone.STARTED)


@router.post(f"{PAGE.path}/capture/clear", include_in_schema=False)
async def clear_capture(request: Request) -> Response:
    """Turn Raw Capture off and forget what it holds."""
    request.app.state.capture.clear()
    return _after_capture(request, "cleared", CaptureDone.CLEARED)
