"""Webhooks: check who is calling, queue, answer. Everything else happens later."""

import asyncio
import hmac
import json
import logging
import time
from collections.abc import Sequence
from functools import partial
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from adapters.adapter_greenapi import hides_its_source, parse_greenapi, read_state_change
from adapters.adapter_wasender import parse_wasender
from functions.funcs_crypto import SecretUnreadable
from functions.funcs_secrets import SecretName, read_secret
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_webhook import is_test, note_test
from functions.funcs_whatsapp import LOGGED_OUT, note_state
from functions.funcs_writer import QueueClosed, QueueFull
from integrations.integration_greenapi import GreenState
from models.events import NormalizedEvent

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhook", tags=["webhooks"])

MAX_BODY_BYTES = 5 * 1024 * 1024


@router.post("/wasender", responses={code: {} for code in (400, 401, 413, 503)})
async def wasender(request: Request) -> dict[str, bool]:
    """Take WhatsApp events from WasenderAPI. It sends its secret as is in X-Webhook-Signature."""
    given = request.headers.get("X-Webhook-Signature", "")
    if not await _is_known(request, given, SecretName.WASENDER_WEBHOOK_SECRET):
        request.app.state.webhook_refused_at = int(time.time())
        raise HTTPException(401)
    payload = await _read_json(request)
    if is_test(payload):
        note_test(request.app.state.write_queue)
        logger.info("the test of the webhook arrived")
        return {"received": True}
    await _take(request, payload, parse_wasender(payload, time.time_ns() // 10**6))
    return {"received": True}


@router.post("/greenapi", responses={code: {} for code in (400, 401, 413, 503)})
async def greenapi(request: Request) -> dict[str, bool]:
    """Take WhatsApp events from GREEN-API. It sends the secret we gave it as `Authorization: Bearer <secret>`."""
    given = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not await _is_known(request, given, SecretName.GREENAPI_WEBHOOK_SECRET):
        raise HTTPException(401)
    payload = await _read_json(request)
    if change := read_state_change(payload):
        logger.info("GREEN-API says that its state changed")
        _note_state(request, *change)
        return {"received": True}
    events = parse_greenapi(payload, time.time_ns() // 10**6)
    if events and await asyncio.to_thread(_was_logged_out, request):
        _note_state(request, GreenState.AUTHORIZED, int(time.time()))  # messages come, so the phone is connected
    await _take(request, payload, events, may_capture=not hides_its_source(payload))
    return {"received": True}


async def _is_known(request: Request, given: str, name: SecretName) -> bool:
    """Compare what the caller sent with the stored secret, before its body is read."""
    try:
        secret = await asyncio.to_thread(_read_secret, request, name)
    except SecretUnreadable:
        logger.error("the stored webhook secret cannot be read: FERNET_KEY changed? Save it again in the UI")
        raise HTTPException(503) from None
    if secret and hmac.compare_digest(given.encode("latin-1", "replace"), secret.encode()):
        return True
    logger.warning("bad webhook signature, from %s", request.client.host if request.client else "unknown")
    return False


async def _take(request: Request, payload: Any, events: Sequence[NormalizedEvent], may_capture: bool = True) -> None:
    """Queue the events, and offer the payload to Raw Capture."""
    try:
        request.app.state.inbox.accept(events)
    except (QueueFull, QueueClosed):
        raise HTTPException(503) from None  # the provider can send it again
    capture = request.app.state.capture
    capture.forget_revoked(events)
    if capture.is_on and may_capture:
        try:
            await asyncio.to_thread(capture.offer, payload, events)
        except Exception:  # only a tool for the admin: the message itself is already queued
            logger.error("raw capture failed")


def _note_state(request: Request, state: str, at: int) -> None:
    """Store how the GREEN-API account is doing."""
    try:
        request.app.state.write_queue.submit("note provider state", partial(note_state, state=state, at=at))
    except (QueueFull, QueueClosed):
        raise HTTPException(503) from None


def _was_logged_out(request: Request) -> bool:
    """Say whether the last thing GREEN-API told us is that the phone is not connected."""
    with request.app.state.read_engine.connect() as connection:
        return read_settings(connection).get(SettingName.GREENAPI_STATE) in LOGGED_OUT


def _read_secret(request: Request, name: SecretName) -> str | None:
    """Read the secret that a provider must send."""
    with request.app.state.read_engine.connect() as connection:
        return read_secret(connection, request.app.state.secret_box, name)


async def _read_json(request: Request) -> Any:
    """Read the body, but never more than the limit."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413)
    try:
        return json.loads(bytes(body))
    except (ValueError, RecursionError):
        raise HTTPException(400) from None
