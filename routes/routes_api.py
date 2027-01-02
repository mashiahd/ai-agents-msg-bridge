"""What AI agents call. The guard has already checked the key; every query checks the scope."""

import asyncio
import base64
import json
import re
import time
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response, Security
from fastapi.responses import PlainTextResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field

from functions.funcs_agent_gate import KEY_HEADER
from functions.funcs_context import agent_context, read_agent_rules
from functions.funcs_crypto import SecretUnreadable
from functions.funcs_outgoing_file import MAX_CAPTION, MAX_FILE_BYTES, TYPES, BadFile, read_file
from functions.funcs_sending import MAX_TEXT, REQUEST_ID, SendRefused, text_problem
from functions.funcs_settings import DEFAULT_MAX_MEDIA_MB, SettingName, read_settings
from functions.funcs_telegram import NotConnected
from functions.funcs_transcript import (
    BadWindow, NothingFound, StoredFile, build_transcript, find_agent_chat, find_file, list_agent_chats, read_window,
    whatsapp_answer,
)  # fmt: skip
from functions.funcs_watchdog import health_warning
from functions.funcs_whatsapp import read_green
from functions.funcs_writer import QueueClosed, QueueFull
from integrations.integration_greenapi import GreenAccount, fetch_file_link
from integrations.integration_telegram import FileGone, FileTooLarge
from models.delivery import Content
from models.events import Platform

MAX_BODY_BYTES = 64 * 1024
MAX_FILE_BODY_BYTES = 6_000_000  # under the limit of our Nginx file
MIME_TYPE = re.compile(r"[a-z]+/[A-Za-z0-9.+-]{1,100}")
RowId = Annotated[int, Path(ge=1, le=2**63 - 1)]  # what the database can hold

# for the API description only: the guard does the check
_key = Security(APIKeyHeader(name=KEY_HEADER, auto_error=False))
router = APIRouter(prefix="/api", tags=["agents"], dependencies=[_key], responses={401: {}, 403: {}, 429: {}})


@router.get("/chats")
def list_chats(
    request: Request, platform: Platform | None = None, category: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """List the chats this agent may read."""
    with request.app.state.read_engine.connect() as connection:
        states = {name.value: view.state.value for name, view in request.app.state.watchdog.look(connection).items()}
        return {"chats": list_agent_chats(connection, request.state.agent, platform, category, _now_ms(), states)}


@router.get("/{platform}/chats/{alias}/messages", response_class=PlainTextResponse, responses={404: {}})
def read_messages(
    request: Request,
    platform: str,
    alias: str,
    days: str | None = None,
    from_date: str | None = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
    before_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    format: str = "compact",
) -> PlainTextResponse:
    """Read one chat as a compact transcript. Needs `days` or `from_date`."""
    agent, now_ms = request.state.agent, _now_ms()
    if format != "compact":
        raise HTTPException(422, "The only format is compact.")
    if limit is not None and limit > agent.max_messages:
        raise HTTPException(422, f"limit can be at most {agent.max_messages} for this key.")
    try:
        window = read_window(days, from_date, now_ms)
        with request.app.state.read_engine.connect() as connection:
            started = time.perf_counter()
            chat_id = find_agent_chat(connection, agent, platform, alias)
            warning = health_warning(request.app.state.watchdog.look(connection)[Platform(platform)])
            result = build_transcript(
                connection, chat_id, window, limit or agent.max_messages, now_ms, before_id, warning
            )
            total_ms = (time.perf_counter() - started) * 1000
    except BadWindow as error:
        raise HTTPException(422, str(error)) from None
    except NothingFound:
        raise HTTPException(404) from None
    timing = f"db;dur={total_ms - result.render_ms:.1f}, render;dur={result.render_ms:.1f}"
    return PlainTextResponse(result.text, headers={"Server-Timing": timing})


class NewMessage(BaseModel):
    """What an agent wants to say."""

    model_config = ConfigDict(extra="forbid")  # a misspelled request_id must not go unnoticed

    text: str = Field(description=f"1 to {MAX_TEXT} characters.")
    request_id: str | None = Field(None, description="Your own id for this message. For 30 days a used id is not sent again, not even with another text.")


@router.post(
    "/{platform}/chats/{alias}/messages",
    status_code=202,
    responses={404: {}, 409: {}, 413: {}, 422: {}, 502: {}, 503: {}, 504: {}},
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": NewMessage.model_json_schema()}}}
    },
)
async def send_message(request: Request, platform: str, alias: str) -> dict[str, Any]:
    """Write to one chat from the owner's number. WhatsApp only, and only where the owner allowed it."""
    _check_platform(platform)
    message = await _read_body(request, NewMessage, MAX_BODY_BYTES, '{"text": "...", "request_id": "..."}')
    if problem := text_problem(message.text):
        raise HTTPException(422, problem)
    return await _send(request, alias, message.text, message.request_id)


class NewFile(BaseModel):
    """A file an agent wants to send."""

    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(description=f"A plain name that ends in one of: {', '.join(TYPES)}.")
    data: str = Field(description=f"The file in base64, up to {MAX_FILE_BYTES // 1024**2} MB before the encoding.")
    caption: str | None = Field(None, description=f"Up to {MAX_CAPTION} characters. Not for audio.")
    request_id: str | None = Field(None, description="Your own id for this message, shared with text messages.")


@router.post(
    "/{platform}/chats/{alias}/files",
    status_code=202,
    responses={404: {}, 409: {}, 413: {}, 422: {}, 502: {}, 503: {}, 504: {}},
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": NewFile.model_json_schema()}}}
    },
)
async def send_file(request: Request, platform: str, alias: str) -> dict[str, Any]:
    """Send one file to one chat from the owner's number. The same permissions and limits as a text."""
    _check_platform(platform)
    if request.state.agent.max_sends_per_day == 0:  # before megabytes are read
        raise HTTPException(403, "This agent may not send messages.")
    wanted = await _read_body(request, NewFile, MAX_FILE_BODY_BYTES, '{"file_name": "...", "data": "<base64>", "caption": "...", "request_id": "..."}')
    try:
        file = await asyncio.to_thread(read_file, wanted.file_name, wanted.data, wanted.caption)
    except BadFile as error:
        raise HTTPException(422, str(error)) from None
    return await _send(request, alias, file, wanted.request_id)


def _check_platform(platform: str) -> None:
    """Refuse everything but WhatsApp."""
    if platform != Platform.WHATSAPP:
        raise HTTPException(422, "Sending works only for whatsapp.")


async def _send(request: Request, alias: str, content: Content, request_id: str | None) -> dict[str, Any]:
    """Hand a text or a file to the sender, and turn what it says into an answer."""
    if request_id is not None and not REQUEST_ID.fullmatch(request_id):
        raise HTTPException(422, "request_id is 1 to 64 letters, digits, - or _.")
    try:
        ticket = await request.app.state.sender.send(request.state.agent, alias, content, request_id)
    except NothingFound:
        raise HTTPException(404) from None
    except SendRefused as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
        raise HTTPException(error.status, error.detail, headers) from None
    except (QueueFull, QueueClosed):
        raise HTTPException(503, "Busy. The message was not sent. Try again later.") from None
    return {"id": ticket.id, "status": "accepted", "repeated": ticket.to is None}


@router.get(
    "/messages/{message_id}/media",
    response_model=None,
    responses={200: {"content": {"application/octet-stream": {}}}, 404: {}, 413: {}, 503: {}},
)
async def get_media(
    request: Request, message_id: RowId, format: Literal["binary", "base64"] = "binary"
) -> dict[str, Any] | Response:
    """Return a file. WhatsApp: what is needed to download and decrypt it. Telegram: the file itself."""
    file, max_mb = await asyncio.to_thread(_find_file, request, message_id)
    if file.platform is Platform.WHATSAPP:
        link = await _renew_link(request, file)
        file, _ = await asyncio.to_thread(_find_file, request, message_id)  # it may have been deleted meanwhile
        return whatsapp_answer(file, link)
    try:
        found = await request.app.state.telegram.fetch_file(
            file.meta["peer"], int(file.external_msg_id), max_mb * 1024**2
        )
    except FileTooLarge:
        raise HTTPException(413, f"The file is larger than {max_mb} MB.") from None
    except FileGone:
        raise HTTPException(404) from None
    except NotConnected:
        raise HTTPException(503, "Telegram is not connected. Try again later.") from None
    await asyncio.to_thread(_find_file, request, message_id)  # it may have been deleted meanwhile
    mimetype = found.mimetype if MIME_TYPE.fullmatch(found.mimetype or "") else "application/octet-stream"
    if format == "base64":
        data = await asyncio.to_thread(base64.b64encode, found.content)
        return {
            "id": file.id, "type": file.msg_type, "mimetype": mimetype, "fileName": found.name, "data": data.decode(),
        }  # fmt: skip
    disposition = f"attachment; filename*=UTF-8''{quote(found.name or f'{file.msg_type}-{file.id}', safe='')}"
    return Response(found.content, headers={"Content-Type": mimetype, "Content-Disposition": disposition})


async def _renew_link(request: Request, file: StoredFile) -> str | None:
    """Links to files on the server of GREEN-API end after a while, so ask for a new one. None: use the stored one."""
    chat_id = file.meta.get("chatId")
    if not isinstance(chat_id, str) or "downloadUrl" not in file.meta:
        return None
    account = await asyncio.to_thread(_read_green, request)
    return await fetch_file_link(request.app.state.http_client, account, chat_id, file.external_msg_id) if account else None


def _read_green(request: Request) -> GreenAccount | None:
    """Return the GREEN-API account. An unreadable key counts as none."""
    with request.app.state.read_engine.connect() as connection:
        try:
            return read_green(connection, request.app.state.secret_box)
        except SecretUnreadable:
            return None


async def _read_body[Body: BaseModel](request: Request, kind: type[Body], largest: int, example: str) -> Body:
    """Read the body ourselves: the framework would answer a mistake with everything that was sent, at any size."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > largest:
            raise HTTPException(413, "The body is too large.")
    try:
        return kind.model_validate(json.loads(bytes(body)))
    except (ValueError, RecursionError):  # a ValidationError is a ValueError
        raise HTTPException(422, f"Send JSON like {example}, with no other fields.") from None


def _find_file(request: Request, message_id: int) -> tuple[StoredFile, int]:
    """Return a file in the agent's scope and the size limit, or answer 404."""
    with request.app.state.read_engine.connect() as connection:
        try:
            file = find_file(connection, request.state.agent, message_id, _now_ms())
        except NothingFound:
            raise HTTPException(404) from None
        return file, int(read_settings(connection).get(SettingName.MAX_MEDIA_MB, DEFAULT_MAX_MEDIA_MB))


@router.get("/context")
def get_context(request: Request) -> dict[str, Any]:
    """Return how to read the messages, and the owner's rules."""
    with request.app.state.read_engine.connect() as connection:
        return agent_context(read_agent_rules(connection), request.state.agent.max_sends_per_day > 0)


def _now_ms() -> int:
    """The current time in milliseconds."""
    return time.time_ns() // 10**6
