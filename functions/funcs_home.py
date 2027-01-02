"""What the Home screen shows: today in numbers, what waits for a decision, and who reads."""

import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, func, select

from functions.funcs_agents import Agent, list_agents, read_last_calls
from functions.funcs_chats import Chat, count_chats, list_chats
from functions.funcs_sending import SendStatus
from functions.funcs_transcript import TIME_ZONE
from models.events import ChatState, Platform
from models.tables import chats, messages, sent_messages

SHOWN_WAITING = 5


@dataclass(frozen=True)
class AgentToday:
    """One agent, when it last came (UTC seconds), and how many messages it sent today."""

    agent: Agent
    last_seen_at: int | None
    sent: int


@dataclass(frozen=True)
class Home:
    """Everything on the screen, except how the sources are doing."""

    messages: dict[Platform, int]
    waiting: list[Chat]
    waiting_counts: dict[Platform, int]
    agents: list[AgentToday]

    @property
    def total(self) -> int:
        """All messages kept today."""
        return sum(self.messages.values())

    @property
    def waiting_total(self) -> int:
        """All chats that wait for a decision."""
        return sum(self.waiting_counts.values())


def _midnight_ms() -> int:
    """When today began, in Israel time."""
    now = datetime.fromtimestamp(time.time(), TIME_ZONE)
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def read_home(connection: Connection) -> Home:
    """Collect the screen."""
    since = _midnight_ms()
    kept = connection.execute(
        select(chats.c.platform, func.count())
        .select_from(chats.join(messages, messages.c.chat_id == chats.c.id))
        .where(messages.c.timestamp >= since)
        .group_by(chats.c.platform)
    )
    waiting = [
        chat for platform in Platform for chat in list_chats(connection, platform, ChatState.PENDING).items[:SHOWN_WAITING]
    ]
    sent = connection.execute(
        select(sent_messages.c.agent_id, func.count())
        .where(sent_messages.c.sent_at >= since, sent_messages.c.status != SendStatus.FAILED.value)
        .group_by(sent_messages.c.agent_id)
    )
    last_seen, sent_today = read_last_calls(connection), dict(sent.all())
    return Home(
        messages=dict.fromkeys(Platform, 0) | {Platform(platform): count for platform, count in kept},
        waiting=sorted(waiting, key=lambda chat: chat.last_seen_at, reverse=True)[:SHOWN_WAITING],
        waiting_counts={platform: count_chats(connection, platform)[ChatState.PENDING] for platform in Platform},
        agents=[
            AgentToday(agent, last_seen.get(agent.id), sent_today.get(agent.id, 0)) for agent in list_agents(connection)
        ],
    )
