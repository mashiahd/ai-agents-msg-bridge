"""GREEN-API (WhatsApp): outbound calls.

Their URLs hold the key of the account. So no URL, and no text of an error that can quote one, is ever logged or shown.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx2

from integrations.integration_http import post_with_retries
from models.alerts import SendResult
from models.delivery import Content, Delivery, DeliveryResult

logger = logging.getLogger(__name__)

API_URL = re.compile(r"https://([a-z0-9-]+\.)*(greenapi|green-api)\.com")
INSTANCE = re.compile(r"[0-9]{1,12}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,100}")
GROUP_ID = re.compile(r"[0-9-]+@g\.us")
SEND_TIMEOUT, FILE_TIMEOUT = 20, 30  # for the whole call
RETRY_PAUSES = (1, 4)
MAX_WAIT = 3600


class GreenState(StrEnum):
    """How the WhatsApp account behind the instance is doing."""

    AUTHORIZED = "authorized"
    NOT_AUTHORIZED = "notAuthorized"
    BLOCKED = "blocked"
    SLEEP = "sleepMode"
    STARTING = "starting"
    SUSPENDED = "suspended"
    YELLOW_CARD = "yellowCard"  # the old word for suspended


class GreenProblem(StrEnum):
    """Why a question to GREEN-API has no answer."""

    REFUSED = "refused"  # the address, the number or the key is wrong
    NOT_READY = "not_ready"  # starting, logged out or not paid
    BUSY = "busy"
    UNREACHABLE = "unreachable"


class GreenError(Exception):
    """No answer. Holds only the reason."""

    def __init__(self, problem: GreenProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


@dataclass(frozen=True)
class GreenAccount:
    """What is needed to call the account."""

    api_url: str
    instance: str
    token: str = field(repr=False)

    def url(self, method: str) -> str:
        """Write the address of a method. It holds the key: never log it."""
        return f"{self.api_url}/waInstance{self.instance}/{method}/{self.token}"


def chat_address(to: str) -> str:
    """Write an address the way they do: +972… or 972…@s.whatsapp.net → 972…@c.us. Groups and LIDs stay."""
    bare = to.removeprefix("+").removesuffix("@s.whatsapp.net")
    return f"{bare}@c.us" if bare.isdigit() else to


async def _ask(client: httpx2.AsyncClient, account: GreenAccount, method: str, body: dict | None = None) -> Any:
    """Call a method and return its JSON, or raise GreenError."""
    started = time.perf_counter()
    try:
        response = await client.request("GET" if body is None else "POST", account.url(method), json=body)
        outcome = str(response.status_code)
    except (httpx2.HTTPError, httpx2.InvalidURL) as error:
        response, outcome = None, type(error).__name__
    logger.info("GREEN-API %s: %s in %.0fms", method, outcome, (time.perf_counter() - started) * 1000)
    if response is None or response.status_code >= 500:
        raise GreenError(GreenProblem.UNREACHABLE) from None
    if response.status_code in (429, 466):
        raise GreenError(GreenProblem.BUSY)
    if response.status_code == 400:
        raise GreenError(GreenProblem.NOT_READY)
    if response.status_code != 200:
        raise GreenError(GreenProblem.REFUSED)
    try:
        return response.json()
    except ValueError:
        raise GreenError(GreenProblem.UNREACHABLE) from None


async def read_state(client: httpx2.AsyncClient, account: GreenAccount) -> GreenState:
    """Ask whether the phone is connected."""
    answer = await _ask(client, account, "getStateInstance")
    state = answer.get("stateInstance") if isinstance(answer, dict) else None
    if state not in GreenState:
        raise GreenError(GreenProblem.UNREACHABLE)
    return GreenState(state)


async def set_up(client: httpx2.AsyncClient, account: GreenAccount, webhook: str, secret: str) -> None:
    """Tell them where to send, with which secret, and what. The instance restarts and needs up to 5 minutes."""
    wanted = dict.fromkeys(
        ("incomingWebhook", "outgoingMessageWebhook", "outgoingAPIMessageWebhook", "editedMessageWebhook", "deletedMessageWebhook",
         "pollMessageWebhook", "stateWebhook"),
        "yes",
    )  # fmt: skip
    answer = await _ask(client, account, "setSettings", {"webhookUrl": webhook, "webhookUrlToken": f"Bearer {secret}"} | wanted)
    if not (isinstance(answer, dict) and answer.get("saveSettings") is True):
        raise GreenError(GreenProblem.REFUSED)


async def stop(client: httpx2.AsyncClient, account: GreenAccount) -> None:
    """Tell them to send nothing more. The instance restarts."""
    await _ask(client, account, "setSettings", {"webhookUrl": "", "webhookUrlToken": ""})


async def fetch_group_title(client: httpx2.AsyncClient, account: GreenAccount, group_id: str) -> str | None:
    """Return a group's name, or None when it cannot be had. Never raises on network trouble."""
    if not GROUP_ID.fullmatch(group_id):
        return None
    for pause in (*RETRY_PAUSES, None):
        try:
            answer = await _ask(client, account, "getGroupData", {"groupId": group_id})
        except GreenError as error:
            if pause is None or error.problem not in (GreenProblem.BUSY, GreenProblem.UNREACHABLE):
                return None
            await asyncio.sleep(pause)
            continue
        title = answer.get("subject") if isinstance(answer, dict) else None
        return title.strip() or None if isinstance(title, str) else None
    return None


async def fetch_file_link(client: httpx2.AsyncClient, account: GreenAccount, chat_id: str, message_id: str) -> str | None:
    """Ask for a fresh link to the file of a message. None: there is none any more, or no answer."""
    try:
        answer = await _ask(client, account, "downloadFile", {"chatId": chat_id, "idMessage": message_id})
    except GreenError:
        return None
    link = answer.get("downloadUrl") if isinstance(answer, dict) else None
    return link if isinstance(link, str) else None


async def send_whatsapp(client: httpx2.AsyncClient, account: GreenAccount, to: str, text: str) -> SendResult:
    """Send one alert from the connected number."""
    return await post_with_retries(client, "WhatsApp", account.url("sendMessage"), json={"chatId": chat_address(to), "message": text})


async def send(account: GreenAccount, to: str, content: Content, transport: httpx2.AsyncBaseTransport | None = None) -> Delivery:
    """Send one text or file. Tried once: a second try could write to a person twice."""
    limit = SEND_TIMEOUT if isinstance(content, str) else FILE_TIMEOUT
    started = time.perf_counter()
    async with httpx2.AsyncClient(timeout=limit, trust_env=False, transport=transport) as client:
        try:
            async with asyncio.timeout(limit):
                if isinstance(content, str):
                    body = {"chatId": chat_address(to), "message": content}
                    response = await client.post(account.url("sendMessage"), json=body)
                else:
                    form = {"chatId": chat_address(to), "fileName": content.name} | ({"caption": content.caption} if content.caption else {})
                    file = {"file": (content.name, content.content, content.mimetype)}
                    response = await client.post(account.url("sendFileByUpload"), data=form, files=file)
            delivery, outcome = _understand(response), str(response.status_code)
        except (httpx2.ConnectError, httpx2.ConnectTimeout) as error:
            delivery, outcome = Delivery(DeliveryResult.UNREACHABLE), type(error).__name__
        except Exception as error:  # only its type: the text can hold the address with the key
            delivery, outcome = Delivery(DeliveryResult.UNKNOWN), type(error).__name__
    logger.info("GREEN-API send: %s in %.0fms", outcome, (time.perf_counter() - started) * 1000)
    return delivery


def _understand(response: httpx2.Response) -> Delivery:
    """Say what an answer means for the message. When in doubt: it may have been sent."""
    status = response.status_code
    if status == 200:
        try:
            message_id = response.json()["idMessage"]
        except (ValueError, KeyError, TypeError):
            return Delivery(DeliveryResult.UNKNOWN)
        return Delivery(DeliveryResult.ACCEPTED, str(message_id)[:100])
    if status == 429:
        wait = response.headers.get("Retry-After", "")
        return Delivery(DeliveryResult.BUSY, retry_after=min(int(wait), MAX_WAIT) if wait.isascii() and wait.isdigit() and int(wait) else None)
    return Delivery(DeliveryResult.REFUSED if 300 <= status < 500 and status not in (408, 499) else DeliveryResult.UNKNOWN)
