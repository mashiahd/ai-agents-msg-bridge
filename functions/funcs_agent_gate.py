"""The door of /api/*: key, rate limit, User-Agent, and where each agent calls from."""

import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from collections.abc import Callable
from functools import partial

from sqlalchemy import Engine
from starlette.datastructures import Headers

from functions.funcs_agents import Agent, find_agent_by_key, note_ip
from functions.funcs_system import StepTimes
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue

logger = logging.getLogger(__name__)

KEY_HEADER = "X-API-Key"
WINDOW_SECONDS = 60
IP_NOTE_SECONDS = 60
MAX_KEY = 200
MAX_USER_AGENT = 300
KEPT_TIMINGS = 100


class AgentRefused(Exception):
    """The request may not go on. The text is a reason for the log, `detail` is for the agent."""

    def __init__(self, reason: str, status: int, detail: str, retry_after: int | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after


class AgentGate:
    """Checks every agent request. State is in memory: one process serves everything."""

    def __init__(self, engine: Engine, queue: WriteQueue, clock: Callable[[], float] = time.monotonic) -> None:
        self._engine = engine
        self._queue = queue
        self._clock = clock
        self._calls: defaultdict[int, deque[float]] = defaultdict(deque)
        self._noted: dict[tuple[int, str], float] = {}
        self.steps = StepTimes()
        self._timings: defaultdict[int, deque[float]] = defaultdict(partial(deque, maxlen=KEPT_TIMINGS))

    async def check(self, headers: Headers, address: str) -> Agent:
        """Return the agent behind this request, or raise AgentRefused."""
        key = headers.get(KEY_HEADER, "")
        agent = await asyncio.to_thread(self._find, key) if 0 < len(key) <= MAX_KEY else None
        if agent is None:
            raise AgentRefused("no valid key", 401, f"Send a valid key in the {KEY_HEADER} header.")
        self._count(agent)
        user_agent = headers.get("User-Agent", "")[:MAX_USER_AGENT]
        if agent.user_agent_regex and not re.search(agent.user_agent_regex, user_agent):
            raise AgentRefused(f"wrong User-Agent for agent {agent.id}", 403, "This key does not fit this client.")
        self._note(agent.id, address)
        return agent

    def add_timing(self, agent_id: int, milliseconds: float) -> None:
        """Remember how long a request took."""
        self._timings[agent_id].append(milliseconds)

    def timings(self, agent_id: int) -> list[float]:
        """Return the latest request times in milliseconds, since the app started."""
        return list(self._timings.get(agent_id, ()))

    def _find(self, key: str) -> Agent | None:
        """Look the key up."""
        with self._engine.connect() as connection:
            return find_agent_by_key(connection, key)

    def _count(self, agent: Agent) -> None:
        """Refuse an agent that asks too often."""
        now = self._clock()
        calls = self._calls[agent.id]
        while calls and calls[0] <= now - WINDOW_SECONDS:
            calls.popleft()
        if len(calls) >= agent.max_requests_per_minute:
            wait = int(calls[-agent.max_requests_per_minute] + WINDOW_SECONDS - now) + 1  # the limit may have become smaller
            detail = f"Too many requests. Wait {wait} seconds."
            raise AgentRefused(f"rate limit for agent {agent.id}", 429, detail, wait)
        calls.append(now)

    def _note(self, agent_id: int, address: str) -> None:
        """Store the caller's address, at most once a minute."""
        now = self._clock()
        if now - self._noted.get((agent_id, address), -IP_NOTE_SECONDS) < IP_NOTE_SECONDS:
            return
        self._noted = {key: at for key, at in self._noted.items() if now - at < IP_NOTE_SECONDS}
        self._noted[agent_id, address] = now
        job = partial(note_ip, agent_id=agent_id, ip=address, now=int(time.time()))
        try:
            self._queue.submit("note agent address", job)
        except (QueueFull, QueueClosed):
            pass  # only statistics, and the queue logs it
