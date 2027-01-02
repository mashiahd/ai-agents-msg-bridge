"""Agents write to people: who may, to which chat, how much, and what became of it.

Two switches must be on: the agent has a daily limit above 0, and the chat allows sending. A message goes to
the chat behind an alias. An agent never names a number, so it cannot reach anybody else.
"""

import asyncio
import logging
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial

from sqlalchemy import Connection, Engine, Row, func, insert, select, update

from functions.funcs_agents import Agent, AgentNotFound, get_agent
from functions.funcs_crypto import SecretBox, SecretUnreadable
from functions.funcs_retention import DAY_MS
from functions.funcs_settings import read_settings
from functions.funcs_transcript import NothingFound, find_agent_chat
from functions.funcs_whatsapp import NOT_CONNECTED, Account, is_logged_out, read_account, send
from functions.funcs_writer import WriteQueue
from models.delivery import Content, Delivery, DeliveryResult
from models.events import ChatType, Platform
from models.tables import chat_identities, chats, sent_messages

logger = logging.getLogger(__name__)

SENDS_PER_MINUTE = 6
MINUTE_MS = 60_000
MAX_TEXT = 4096
MAX_WAIT_SECONDS = 25  # with the call itself still under a proxy's usual 60
MAX_WAITING = 3  # per agent, the one being sent included
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_GROUP = re.compile(r"[0-9-]+@g\.us")
_PHONE = re.compile(r"([0-9]{5,15})@s\.whatsapp\.net")
_LID = re.compile(r"[0-9]+@lid")
SHOWN = 20
UNSURE = "It is not known whether this message was sent. Do not send it again: read the chat or ask the owner."


class SendStatus(StrEnum):
    """What became of a message."""

    SENDING = "sending"
    ACCEPTED = "accepted"  # the provider took it. It does not say that it was delivered
    FAILED = "failed"
    UNKNOWN = "unknown"


class SendRefused(Exception):
    """The message was not accepted. `detail` tells the agent why."""

    def __init__(self, status: int, detail: str, retry_after: int | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after


@dataclass(frozen=True)
class Ticket:
    """A message that may go out now. `to` is empty when the same request was already accepted."""

    id: int
    to: str | None


def text_problem(text: str) -> str | None:
    """Say why a text cannot be sent, or None when it can."""
    if not text.strip():
        return "text is empty."
    if len(text) > MAX_TEXT:
        return f"text can have at most {MAX_TEXT} characters."
    if any(unicodedata.category(char) in ("Cc", "Cs") and char not in "\n\r\t" for char in text):
        return "text holds characters that cannot be sent."
    return None


def reserve(
    connection: Connection, asked_by: Agent, alias: str, request_id: str | None, now_ms: int
) -> Ticket:
    """Check everything and note the message, in one write job: two requests can never share the last free place.

    The request may have waited, so the agent is read again.
    """
    try:
        agent = get_agent(connection, asked_by.id)
    except AgentNotFound:
        raise NothingFound from None
    chat = connection.execute(
        select(chats).where(chats.c.id == find_agent_chat(connection, agent, Platform.WHATSAPP, alias))
    ).one()
    if (agent.key_last4, agent.key_changed_at) != (asked_by.key_last4, asked_by.key_changed_at):
        raise SendRefused(403, "The key of this agent was changed.")
    if not agent.is_active or agent.max_sends_per_day == 0:
        raise SendRefused(403, "This agent may not send messages.")
    if not chat.allow_sending:
        raise SendRefused(403, "Sending to this chat is not allowed.")
    if request_id is not None and (ticket := _find_repeat(connection, agent, chat.id, request_id)):
        return ticket
    _check_limits(connection, agent, now_ms)
    to = _address(connection, chat)
    new = insert(sent_messages).values(
        agent_id=agent.id, chat_id=chat.id, sent_at=now_ms, status=SendStatus.SENDING.value, request_id=request_id
    )
    return Ticket(connection.execute(new).inserted_primary_key[0], to)


def _find_repeat(connection: Connection, agent: Agent, chat_id: int, request_id: str) -> Ticket | None:
    """Return the message this request already made. A failed one gives its request_id free, see `finish`."""
    query = select(sent_messages).where(
        sent_messages.c.agent_id == agent.id, sent_messages.c.request_id == request_id
    )
    row = connection.execute(query).one_or_none()
    if row is None:
        return None
    if row.chat_id != chat_id:
        raise SendRefused(422, "This request_id was used for another chat. Use a new one for every message.")
    if row.status != SendStatus.ACCEPTED:
        raise SendRefused(409, UNSURE)
    return Ticket(row.id, None)


def _check_limits(connection: Connection, agent: Agent, now_ms: int) -> None:
    """Refuse an agent that sends too much. Failed ones count for the minute, not for the day."""
    of_agent = sent_messages.c.agent_id == agent.id
    minute = list(
        connection.scalars(
            select(sent_messages.c.sent_at)
            .where(of_agent, sent_messages.c.sent_at > now_ms - MINUTE_MS)
            .order_by(sent_messages.c.sent_at)
        )
    )
    if len(minute) >= SENDS_PER_MINUTE:
        wait = _seconds_until(minute[-SENDS_PER_MINUTE] + MINUTE_MS, now_ms)
        raise SendRefused(429, f"At most {SENDS_PER_MINUTE} messages a minute. Wait {wait} seconds.", wait)
    day = list(
        connection.scalars(
            select(sent_messages.c.sent_at)
            .where(
                of_agent,
                sent_messages.c.sent_at > now_ms - DAY_MS,
                sent_messages.c.status != SendStatus.FAILED.value,
            )
            .order_by(sent_messages.c.sent_at)
        )
    )
    if len(day) >= agent.max_sends_per_day:
        wait = _seconds_until(day[-agent.max_sends_per_day] + DAY_MS, now_ms)
        raise SendRefused(429, f"At most {agent.max_sends_per_day} messages in 24 hours for this agent.", wait)


def _seconds_until(at_ms: int, now_ms: int) -> int:
    """Whole seconds to wait, at least one."""
    return max(1, (at_ms - now_ms) // 1000 + 1)


def _address(connection: Connection, chat: Row) -> str:
    """Return where the provider must send to. Unclear → refuse: a message must never reach a wrong person."""
    ids = list(connection.scalars(select(chat_identities.c.external_id).where(chat_identities.c.chat_id == chat.id)))
    if chat.chat_type == ChatType.GROUP:
        found = [value for value in ids if _GROUP.fullmatch(value)]
    else:
        phones = [f"+{match[1]}" for value in ids if (match := _PHONE.fullmatch(value))]
        accounts = [value for value in ids if _LID.fullmatch(value)]
        # one number with two accounts: it moved to somebody else
        found = phones if len(phones) == 1 and len(accounts) < 2 else accounts
    if len(found) != 1:
        raise SendRefused(409, "There is no clear address for this chat, so nothing was sent.")
    return found[0]


def finish(connection: Connection, ticket: Ticket, delivery: Delivery) -> None:
    """Note what became of a message. A failed one can be tried again with the same request_id."""
    status = {
        DeliveryResult.ACCEPTED: SendStatus.ACCEPTED,
        DeliveryResult.UNKNOWN: SendStatus.UNKNOWN,
    }.get(delivery.result, SendStatus.FAILED)
    values = {"status": status.value, "provider_msg_id": delivery.message_id}
    if status is SendStatus.FAILED:
        values["request_id"] = None
    connection.execute(update(sent_messages).where(sent_messages.c.id == ticket.id).values(**values))


def list_sent(connection: Connection, agent_id: int, now_ms: int) -> tuple[list[Row], int]:
    """Return the latest messages of an agent (sent_at, status, alias, chat_id) and how many count for today's limit."""
    rows = connection.execute(
        select(sent_messages.c.sent_at, sent_messages.c.status, chats.c.alias, chats.c.id.label("chat_id"))
        .join(chats, chats.c.id == sent_messages.c.chat_id)
        .where(sent_messages.c.agent_id == agent_id)
        .order_by(sent_messages.c.id.desc())
        .limit(SHOWN)
    ).all()
    used = select(func.count()).where(
        sent_messages.c.agent_id == agent_id,
        sent_messages.c.sent_at > now_ms - DAY_MS,
        sent_messages.c.status != SendStatus.FAILED.value,
    )
    return rows, connection.scalar(used)


class Sender:
    """The one way out for messages of agents."""

    def __init__(
        self,
        queue: WriteQueue,
        engine: Engine,
        box: SecretBox,
        deliver: Callable[[Account, str, Content], Awaitable[Delivery]] = send,
    ) -> None:
        self._queue = queue
        self._engine = engine
        self._box = box
        self._deliver = deliver
        self._waiting: Counter[int] = Counter()
        self._one = asyncio.Lock()  # one at a time: the provider punishes parallel sending

    async def send(self, agent: Agent, alias: str, content: Content, request_id: str | None) -> Ticket:
        """Send one text or file to the chat behind an alias, or raise SendRefused / NothingFound."""
        if self._waiting[agent.id] >= MAX_WAITING:
            raise SendRefused(429, "Your earlier messages are still being sent. Wait 10 seconds.", 10)
        self._waiting[agent.id] += 1
        try:
            async with asyncio.timeout(MAX_WAIT_SECONDS):
                await self._one.acquire()
        except TimeoutError:
            raise SendRefused(503, "Busy. The message was not sent. Try again later.") from None
        else:
            try:
                return await self._send(agent, alias, content, request_id)
            finally:
                self._one.release()
        finally:
            self._waiting[agent.id] -= 1

    async def _send(self, agent: Agent, alias: str, content: Content, request_id: str | None) -> Ticket:
        """Check, send and note the result. Only one runs at a time."""
        account, is_out = await asyncio.to_thread(self._read_account)
        ticket: Ticket = await self._queue.execute(
            "reserve agent message",
            partial(
                reserve, asked_by=agent, alias=alias, request_id=request_id, now_ms=time.time_ns() // 10**6
            ),
        )
        if ticket.to is None:
            return ticket
        if account is None:
            delivery = Delivery(DeliveryResult.NOT_SET_UP)
        elif is_out:
            delivery = NOT_CONNECTED
        else:
            delivery = await self._deliver(account, ticket.to, content)
        logger.info("message %d of agent %d: %s", ticket.id, agent.id, delivery.result)
        try:
            await self._queue.execute("finish agent message", partial(finish, ticket=ticket, delivery=delivery))
        except Exception:
            logger.exception("the result of message %d was not stored", ticket.id)
        _raise_for(delivery)
        return ticket

    def _read_account(self) -> tuple[Account | None, bool]:
        """Read the account of the provider in use, and whether its phone is logged out. An unreadable key counts as missing."""
        with self._engine.connect() as connection:
            try:
                return read_account(connection, self._box), is_logged_out(read_settings(connection))
            except SecretUnreadable:
                logger.error("the key of the WhatsApp provider cannot be read with this FERNET_KEY")
                return None, False


def _raise_for(delivery: Delivery) -> None:
    """Turn anything but success into an answer for the agent."""
    match delivery.result:
        case DeliveryResult.ACCEPTED:
            return
        case DeliveryResult.BUSY:
            wait = delivery.retry_after or 60
            raise SendRefused(429, f"The WhatsApp provider asks to slow down. Wait {wait} seconds.", wait)
        case DeliveryResult.REFUSED:
            raise SendRefused(502, "The WhatsApp provider refused the message. It was not sent.")
        case DeliveryResult.UNREACHABLE:
            raise SendRefused(503, "The WhatsApp provider cannot be reached. The message was not sent.")
        case DeliveryResult.NOT_SET_UP:
            raise SendRefused(503, "Sending is not set up. The owner has to save the WhatsApp API key.")
        case DeliveryResult.UNKNOWN:
            raise SendRefused(504, UNSURE)
