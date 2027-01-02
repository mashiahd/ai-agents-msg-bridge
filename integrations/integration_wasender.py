"""WasenderAPI: outbound calls."""

import asyncio
import logging
import re
import ssl
import time
from functools import cache

import httpx
import httpx2
from wasenderapi import WasenderAPIError, create_async_wasender
from wasenderapi.models import RetryConfig

from integrations.integration_http import post_with_retries
from models.alerts import SendResult
from models.delivery import Content, Delivery, DeliveryResult, OutgoingFile
from models.events import GroupInfo, MessageType

logger = logging.getLogger(__name__)

BASE_URL = "https://www.wasenderapi.com/api"
GROUP_ID = re.compile(r"[0-9-]+@g\.us")
RETRY_PAUSES = (1, 4)
SEND_TIMEOUT, FILE_TIMEOUT = 20, 30  # for the whole call
MAX_WAIT = 3600


async def fetch_group(client: httpx2.AsyncClient, api_key: str, group_id: str) -> GroupInfo | None:
    """Return the name of a group and of its community, or None without an answer. Never raises on network trouble.

    Their documentation does not mention the community. The fields are those of the library they are built on.
    """
    data = await _fetch_metadata(client, api_key, group_id)
    if data is None:
        return None
    community, parent = _name(data.get("linkedParentSubject")), data.get("linkedParent")
    logger.info("Wasender group lookup: %s", "has a community" if community or parent else "names no community")
    if not community and isinstance(parent, str) and parent != group_id:
        found = await _fetch_metadata(client, api_key, parent)
        if found is None:
            return GroupInfo(_name(data.get("subject")), has_community=True)  # we ask for the name another time
        community = _name(found.get("subject"))
    return GroupInfo(_name(data.get("subject")), community, has_community=bool(community or parent), knows_community=True)


def _name(value: object) -> str | None:
    """Keep a name that has something in it."""
    return value.strip() or None if isinstance(value, str) else None


async def _fetch_metadata(client: httpx2.AsyncClient, api_key: str, group_id: str) -> dict | None:
    """Ask for what they know about a group or a community."""
    if not GROUP_ID.fullmatch(group_id):
        return None
    started = time.perf_counter()
    for pause in (*RETRY_PAUSES, None):
        try:
            response = await client.get(
                f"{BASE_URL}/groups/{group_id}/metadata", headers={"Authorization": f"Bearer {api_key}"}
            )
            outcome = str(response.status_code)
            retry = response.status_code == 429 or response.status_code >= 500
        except httpx2.HTTPError as error:
            response, outcome, retry = None, type(error).__name__, True
        if not retry or pause is None:
            break
        await asyncio.sleep(pause)
    logger.info("Wasender group lookup: %s in %.0fms", outcome, (time.perf_counter() - started) * 1000)
    if response is None or response.status_code != 200:
        return None
    try:
        data = response.json()["data"]
    except (ValueError, KeyError, TypeError):
        return None
    return data if isinstance(data, dict) else None


async def send_whatsapp(client: httpx2.AsyncClient, api_key: str, to: str, text: str) -> SendResult:
    """Send one WhatsApp text from the connected number."""
    return await post_with_retries(
        client, "WhatsApp", f"{BASE_URL}/send-message", check_success=True,
        headers={"Authorization": f"Bearer {api_key}"}, json={"to": to, "text": text},
    )  # fmt: skip


@cache
def _tls() -> ssl.SSLContext:
    """Reading the certificates takes a while, so once is enough."""
    return httpx.create_ssl_context(trust_env=False)


async def send(
    api_key: str, to: str, content: Content, transport: httpx.AsyncBaseTransport | None = None
) -> Delivery:
    """Send one text or file through the provider's own library. Tried once: a second try could write to a person twice."""
    started = time.perf_counter()
    # our own client: the library's has a short timeout and takes a proxy from the environment
    limit = SEND_TIMEOUT if isinstance(content, str) else FILE_TIMEOUT
    options = {"timeout": limit, "trust_env": False, "verify": _tls(), "transport": transport}
    async with httpx.AsyncClient(**options) as client:
        library = create_async_wasender(
            api_key, base_url=BASE_URL, retry_options=RetryConfig(max_retries=0, enabled=False), http_client=client
        )
        try:
            async with asyncio.timeout(limit):
                if isinstance(content, str):
                    answer = (await library.send_text(to=to, text_body=content)).response
                else:
                    link = await _upload(client, api_key, content)
                    answer = (await _send_link(library, to, link, content)).response
            data = answer.data  # a plain dict when the library does not know the status in it
            message_id = data.get("msgId") if isinstance(data, dict) else getattr(data, "message_id", None)
            delivery = (
                Delivery(DeliveryResult.ACCEPTED, None if message_id is None else str(message_id)[:100])
                if answer.success
                else Delivery(DeliveryResult.REFUSED)
            )
            outcome = str(delivery.result)
        except _NotUploaded as error:
            delivery, outcome = error.delivery, str(error)
        except WasenderAPIError as error:
            delivery = _failed(error)
            outcome = str(error.status_code or type(error.__cause__).__name__)
        except Exception as error:  # an answer the library cannot read. Only its type: the text can hold the message
            delivery, outcome = Delivery(DeliveryResult.UNKNOWN), type(error).__name__
    logger.info("Wasender send: %s in %.0fms", outcome, (time.perf_counter() - started) * 1000)
    return delivery


class _NotUploaded(Exception):
    """The file is not on their server, so surely nothing was sent."""

    def __init__(self, delivery: Delivery, outcome: str) -> None:
        super().__init__(outcome)
        self.delivery = delivery


async def _upload(client: httpx.AsyncClient, api_key: str, file: OutgoingFile) -> str:
    """Put a file on their server, where it stays for a day, and return its link.

    Not with the library: it sends a form, which their documentation does not know, and drops the link of the answer.
    """
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": file.mimetype}
    try:
        answer = await client.post(f"{BASE_URL}/upload", content=file.content, headers=headers)
        status, link = answer.status_code, answer.json().get("publicUrl") if answer.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError) as error:
        raise _NotUploaded(Delivery(DeliveryResult.UNREACHABLE), f"upload {type(error).__name__}") from None
    if isinstance(link, str) and link.startswith("https://"):
        return link
    result = DeliveryResult.BUSY if status == 429 else DeliveryResult.REFUSED if status < 500 else DeliveryResult.UNREACHABLE
    raise _NotUploaded(Delivery(result), f"upload {status}")


async def _send_link(library, to: str, link: str, file: OutgoingFile):
    """Send a file that is on their server."""
    match file.kind:
        case MessageType.IMAGE:
            return await library.send_image(to=to, url=link, caption=file.caption)
        case MessageType.VIDEO:
            return await library.send_video(to=to, url=link, caption=file.caption)
        case MessageType.AUDIO:
            return await library.send_audio(to=to, url=link)
    return await library.send_document(to=to, url=link, filename=file.name, caption=file.caption)


def _failed(error: WasenderAPIError) -> Delivery:
    """Say what an error means for the message. When in doubt: it may have been sent."""
    status = error.status_code
    if status is None:
        never_left = isinstance(error.__cause__, httpx.ConnectError | httpx.ConnectTimeout)
        return Delivery(DeliveryResult.UNREACHABLE if never_left else DeliveryResult.UNKNOWN)
    if status == 429:
        wait = error.retry_after
        return Delivery(DeliveryResult.BUSY, retry_after=min(wait, MAX_WAIT) if type(wait) is int and wait > 0 else None)
    return Delivery(DeliveryResult.REFUSED if 300 <= status < 500 and status != 408 else DeliveryResult.UNKNOWN)
