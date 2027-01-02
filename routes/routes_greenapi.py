"""Setting up GREEN-API on the provider page: three values, one button, and how the account is doing."""

import logging
import secrets
import time
from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import Connection

from functions.funcs_address import public_url
from functions.funcs_crypto import SecretUnreadable
from functions.funcs_secrets import SecretName, delete_secret, read_secret, save_secret, secret_status
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_ui import known, read_database
from functions.funcs_whatsapp import forget_green, has_key, note_state, read_green
from functions.funcs_writer import QueueClosed, QueueFull
from integrations.integration_greenapi import API_URL, INSTANCE, TOKEN, GreenAccount, GreenError, read_state, set_up, stop
from models.providers import READY, Provider
from routes.routes_provider import PAGE, GreenDone, provider_page

URL = f"{PAGE.path}/greenapi"
logger = logging.getLogger(__name__)
router = APIRouter()


def _back(done: GreenDone, provider: Provider = Provider.GREENAPI) -> RedirectResponse:
    """Go back to the page of the provider."""
    return RedirectResponse(f"{PAGE.path}?provider={provider}&done={done}", status_code=303)


async def _again(request: Request, status_code: int, busy: bool = False, **green: Any) -> Response:
    """Show the page again with what went wrong."""
    return await provider_page(request, status_code, busy=busy, provider=Provider.GREENAPI, green=green)


async def _write(request: Request, name: str, job: Any) -> Any:
    """Run one write job."""
    return await request.app.state.write_queue.execute(name, job)


def _after_start(request: Request) -> None:
    """A provider that can answer now: ask it for the names of groups that have none."""
    if inbox := getattr(request.app.state, "inbox", None):
        inbox.name_groups()


@router.post(f"{PAGE.path}/use", include_in_schema=False)
async def use_provider(request: Request, provider: Annotated[str, Form()] = "") -> Response:
    """Choose which provider carries messages out."""
    chosen = known(Provider, provider)
    if chosen not in READY:
        raise HTTPException(422)

    def job(connection: Connection) -> None:
        if not has_key(connection, chosen):
            raise HTTPException(422)
        save_setting(connection, SettingName.WHATSAPP_PROVIDER, chosen.value, int(time.time()))

    try:
        await _write(request, "choose provider", job)
    except (QueueFull, QueueClosed):
        return await provider_page(request, 503, busy=True, provider=chosen)
    logger.info("messages go out through %s now", chosen)
    _after_start(request)
    return _back(GreenDone.IN_USE, chosen)


@router.post(URL, include_in_schema=False)
async def save_account(
    request: Request, api_url: Annotated[str, Form()] = "", instance: Annotated[str, Form()] = "", token: Annotated[str, Form()] = ""
) -> Response:
    """Store the three values of the account. An empty token keeps the stored one."""
    api_url, instance, token = api_url.strip().rstrip("/").lower(), instance.strip(), token.strip()
    has_token = (await read_database(request, lambda connection: secret_status(connection, SecretName.GREENAPI_TOKEN))).is_set
    invalid = {
        name
        for name, is_good in (
            ("api_url", API_URL.fullmatch(api_url)), ("instance", INSTANCE.fullmatch(instance)),
            ("token", TOKEN.fullmatch(token) or (not token and has_token)),
        )
        if not is_good
    }  # fmt: skip
    if invalid:
        return await _again(request, 422, invalid=invalid, api_url=api_url, instance=instance)
    box = request.app.state.secret_box

    def job(connection: Connection) -> None:
        now, before = int(time.time()), read_settings(connection)
        if before.get(SettingName.GREENAPI_INSTANCE, instance) != instance:
            forget_green(connection)  # another account: what is known about the old one is over
        save_setting(connection, SettingName.GREENAPI_URL, api_url, now)
        save_setting(connection, SettingName.GREENAPI_INSTANCE, instance, now)
        if token:
            save_secret(connection, box, SecretName.GREENAPI_TOKEN, token, now)
        elif not secret_status(connection, SecretName.GREENAPI_TOKEN).is_set:
            raise HTTPException(422)  # the old key does not open the new account

    try:
        await _write(request, "save greenapi account", job)
    except (QueueFull, QueueClosed):
        return await _again(request, 503, busy=True, api_url=api_url, instance=instance)
    logger.info("GREEN-API account saved")
    return _back(GreenDone.SAVED)


@router.post(f"{URL}/connect", include_in_schema=False)
async def connect(request: Request) -> Response:
    """Set up the account at GREEN-API: where to send, with which secret, and what."""
    account, address = await _read(request)
    if account is None or address is None:
        return await _again(request, 422, problem="no_address" if account else "no_account")
    box, client = request.app.state.secret_box, request.app.state.http_client

    def prepare(connection: Connection) -> tuple[str, bool]:
        """The secret first: they may call before their answer is here. An old one stays valid."""
        if old := read_secret(connection, box, SecretName.GREENAPI_WEBHOOK_SECRET):
            return old, False
        new = secrets.token_urlsafe(32)
        save_secret(connection, box, SecretName.GREENAPI_WEBHOOK_SECRET, new, int(time.time()))
        return new, True

    def finish(connection: Connection) -> None:
        now = int(time.time())
        save_setting(connection, SettingName.GREENAPI_SET_UP_AT, str(now), now)
        if not has_key(connection, Provider.WASENDER):
            save_setting(connection, SettingName.WHATSAPP_PROVIDER, Provider.GREENAPI.value, now)

    try:
        secret, is_new = await _write(request, "make greenapi secret", prepare)
        try:
            await set_up(client, account, f"{address}/webhook/{Provider.GREENAPI}", secret)
        except GreenError as error:
            if is_new:
                await _write(request, "drop greenapi secret", partial(delete_secret, name=SecretName.GREENAPI_WEBHOOK_SECRET))
            return await _again(request, 502, problem=error.problem)
        await _write(request, "greenapi set up", finish)
    except (QueueFull, QueueClosed):
        return await _again(request, 503, busy=True)
    logger.info("GREEN-API was set up")
    return _back(GreenDone.SET_UP)


@router.post(f"{URL}/check", include_in_schema=False)
async def check(request: Request) -> Response:
    """Ask GREEN-API how the account is doing."""
    account, _ = await _read(request)
    if account is None:
        return await _again(request, 422, problem="no_account")
    try:
        state = await read_state(request.app.state.http_client, account)
        await _write(request, "note provider state", partial(note_state, state=state.value, at=int(time.time())))
    except GreenError as error:
        return await _again(request, 502, problem=error.problem)
    except (QueueFull, QueueClosed):
        return await _again(request, 503, busy=True)
    _after_start(request)
    return _back(GreenDone.CHECKED)


@router.post(f"{URL}/remove", include_in_schema=False)
async def remove(request: Request) -> Response:
    """Tell GREEN-API to stop sending, when it can be reached, and forget everything about it."""
    account, _ = await _read(request)
    if account is not None:
        try:
            await stop(request.app.state.http_client, account)
        except GreenError as error:
            logger.warning("GREEN-API was not told to stop: %s", error)
    try:
        await _write(request, "remove greenapi", forget_green)
    except (QueueFull, QueueClosed):
        return await _again(request, 503, busy=True)
    logger.info("GREEN-API removed")
    return _back(GreenDone.REMOVED)


async def _read(request: Request) -> tuple[GreenAccount | None, str | None]:
    """Return the account and the public address of this app."""
    box = request.app.state.secret_box

    def query(connection: Connection) -> tuple[GreenAccount | None, str | None]:
        try:
            account = read_green(connection, box)
        except SecretUnreadable:  # FERNET_KEY changed: the key must be saved again
            account = None
        return account, public_url(read_settings(connection))

    return await read_database(request, query)
