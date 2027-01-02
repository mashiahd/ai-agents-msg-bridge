"""AI agents: who they are, their keys, and what each one may read."""

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field

from sqlalchemy import Connection, Row, delete, func, insert, select, update
from sqlalchemy.dialects.sqlite import insert as upsert

from functions.funcs_chats import Problem, slug_problem
from functions.funcs_crypto import SecretBox, SecretUnreadable
from models.events import Platform
from models.tables import agent_ips, ai_agents

KEY_PREFIX = "hub_"
MAX_NAME = 80
MAX_PATTERN = 200
MAX_REPEATS = 2
DEFAULT_MESSAGES, MAX_MESSAGES = 400, 5000
MAX_SENDS = 1000
DEFAULT_REQUESTS, MAX_REQUESTS = 60, 300  # a minute
KEPT_IPS = 50


class AgentNotFound(Exception):
    """No such agent."""


class AgentFormError(Exception):
    """The form was refused. `problems` maps a field name to its problem."""

    def __init__(self, problems: dict[str, Problem]) -> None:
        super().__init__(", ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class AgentForm:
    """What the admin types about an agent, untouched."""

    name: str = ""
    slug: str = ""
    user_agent_regex: str = ""
    platforms: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    max_messages: str = str(DEFAULT_MESSAGES)
    max_sends_per_day: str = "0"  # 0: may not send
    max_requests_per_minute: str = str(DEFAULT_REQUESTS)


@dataclass(frozen=True)
class Agent:
    """One agent. No platform or no category means it can read nothing."""

    id: int
    name: str
    slug: str
    is_active: bool
    key_last4: str | None  # None: the key was revoked
    key_changed_at: int
    user_agent_regex: str | None
    platforms: tuple[str, ...]
    categories: tuple[str, ...]
    max_messages: int
    max_sends_per_day: int  # 0: may not send
    max_requests_per_minute: int


@dataclass(frozen=True)
class NewKey:
    """A new key. Stored as a hash, to check it, and encrypted, to show it again after the password."""

    value: str = field(repr=False)

    @classmethod
    def generate(cls) -> NewKey:
        """Make a random key."""
        return cls(KEY_PREFIX + secrets.token_urlsafe(32))

    def columns(self, now: int, box: SecretBox | None) -> dict:
        """What the database keeps of it. Without a box it can never be shown again."""
        return {
            "key_hash": hash_key(self.value), "key_last4": self.value[-4:], "key_changed_at": now,
            "key_cipher": box.encrypt(self.value) if box else None,
        }  # fmt: skip


def hash_key(key: str) -> str:
    """Hash a key. Keys are random and long, so a fast hash is enough."""
    return hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()


def _to_agent(row: Row) -> Agent:
    """Build an Agent from a row. The hash stays behind."""
    return Agent(
        id=row.id,
        name=row.name,
        slug=row.slug,
        is_active=bool(row.is_active),
        key_last4=row.key_last4,
        key_changed_at=row.key_changed_at,
        user_agent_regex=row.user_agent_regex,
        platforms=tuple(json.loads(row.allowed_platforms)),
        categories=tuple(json.loads(row.allowed_categories)),
        max_messages=row.max_messages,
        max_sends_per_day=row.max_sends_per_day,
        max_requests_per_minute=row.max_requests_per_minute,
    )


def list_agents(connection: Connection) -> list[Agent]:
    """Return every agent, by name."""
    rows = connection.execute(select(ai_agents).order_by(ai_agents.c.name, ai_agents.c.id))
    return [_to_agent(row) for row in rows]


def get_agent(connection: Connection, agent_id: int) -> Agent:
    """Return one agent."""
    row = connection.execute(select(ai_agents).where(ai_agents.c.id == agent_id)).one_or_none()
    if row is None:
        raise AgentNotFound
    return _to_agent(row)


def find_agent_by_key(connection: Connection, key: str) -> Agent | None:
    """Return the active agent that owns this key."""
    query = select(ai_agents).where(ai_agents.c.key_hash == hash_key(key), ai_agents.c.is_active == 1)
    row = connection.execute(query).one_or_none()
    return _to_agent(row) if row else None


def create_agent(
    connection: Connection, form: AgentForm, now: int, box: SecretBox | None = None
) -> tuple[int, NewKey]:
    """Store a new agent."""
    values = _checked(connection, form, None)
    key = NewKey.generate()
    result = connection.execute(insert(ai_agents).values(**values, **key.columns(now, box)))
    return result.inserted_primary_key[0], key


def update_agent(connection: Connection, agent_id: int, form: AgentForm) -> None:
    """Change an agent's details. Its key stays."""
    get_agent(connection, agent_id)
    connection.execute(
        update(ai_agents).where(ai_agents.c.id == agent_id).values(**_checked(connection, form, agent_id))
    )


def rotate_key(connection: Connection, agent_id: int, now: int, box: SecretBox | None = None) -> NewKey:
    """Give an agent a new key. The old one stops working at once."""
    get_agent(connection, agent_id)
    key = NewKey.generate()
    connection.execute(update(ai_agents).where(ai_agents.c.id == agent_id).values(**key.columns(now, box)))
    return key


def revoke_key(connection: Connection, agent_id: int, now: int) -> None:
    """Take an agent's key away."""
    get_agent(connection, agent_id)
    connection.execute(
        update(ai_agents)
        .where(ai_agents.c.id == agent_id)
        .values(key_hash=None, key_last4=None, key_cipher=None, key_changed_at=now)
    )


def set_agent_active(connection: Connection, agent_id: int, active: bool) -> None:
    """Switch an agent on or off. Its key is kept."""
    get_agent(connection, agent_id)
    connection.execute(update(ai_agents).where(ai_agents.c.id == agent_id).values(is_active=int(active)))


def note_ip(connection: Connection, agent_id: int, ip: str, now: int) -> None:
    """Remember an address an agent called from. Only the latest ones are kept."""
    if connection.scalar(select(ai_agents.c.id).where(ai_agents.c.id == agent_id)) is None:
        return
    row = {"agent_id": agent_id, "ip": ip, "first_seen_at": now, "last_seen_at": now}
    connection.execute(
        upsert(agent_ips)
        .values(**row)
        .on_conflict_do_update(index_elements=["agent_id", "ip"], set_={"last_seen_at": now})
    )
    latest = (
        select(agent_ips.c.ip)
        .where(agent_ips.c.agent_id == agent_id)
        .order_by(agent_ips.c.last_seen_at.desc(), agent_ips.c.ip)
        .limit(KEPT_IPS)
    )
    connection.execute(delete(agent_ips).where(agent_ips.c.agent_id == agent_id, agent_ips.c.ip.not_in(latest)))


def read_key(connection: Connection, box: SecretBox, agent_id: int) -> str | None:
    """Return the key that works now, or None when it cannot be shown: made by an older version, or on another server."""
    row = connection.execute(select(ai_agents).where(ai_agents.c.id == agent_id)).one_or_none()
    if row is None or not row.key_cipher:
        return None
    try:
        key = box.decrypt(row.key_cipher)
    except SecretUnreadable:
        return None
    return key if hash_key(key) == row.key_hash else None


def read_last_calls(connection: Connection) -> dict[int, int]:
    """Return when each agent was last here, in UTC seconds."""
    query = select(agent_ips.c.agent_id, func.max(agent_ips.c.last_seen_at)).group_by(agent_ips.c.agent_id)
    return dict(connection.execute(query).all())


def list_ips(connection: Connection, agent_id: int) -> list[Row]:
    """Return the addresses an agent called from (ip, first_seen_at, last_seen_at), latest first."""
    query = select(agent_ips.c.ip, agent_ips.c.first_seen_at, agent_ips.c.last_seen_at)
    return list(
        connection.execute(query.where(agent_ips.c.agent_id == agent_id).order_by(agent_ips.c.last_seen_at.desc()))
    )


def _checked(connection: Connection, form: AgentForm, agent_id: int | None) -> dict:
    """Check every field and return the columns. Raises AgentFormError."""
    problems = {
        "name": _name_problem(form.name),
        "slug": slug_problem(form.slug),
        "user_agent_regex": _pattern_problem(form.user_agent_regex),
        "platforms": None if set(form.platforms) <= set(Platform) else Problem.BAD_SLUG,
        "categories": next((found for value in form.categories if (found := slug_problem(value))), None),
        "max_messages": None if _is_number(form.max_messages, 1, MAX_MESSAGES) else Problem.BAD_LIMIT,
        "max_requests_per_minute": None if _is_number(form.max_requests_per_minute, 1, MAX_REQUESTS) else Problem.BAD_LIMIT,
        "max_sends_per_day": None if _is_number(form.max_sends_per_day, 0, MAX_SENDS) else Problem.BAD_LIMIT,
    }
    if problems["slug"] is None:
        taken = select(ai_agents.c.id).where(ai_agents.c.slug == form.slug)
        if connection.scalar(taken) not in (None, agent_id):
            problems["slug"] = Problem.TAKEN
    found = {name: problem for name, problem in problems.items() if problem}
    if found:
        raise AgentFormError(found)
    return {
        "name": form.name,
        "slug": form.slug,
        "user_agent_regex": form.user_agent_regex or None,
        "allowed_platforms": json.dumps(sorted(set(form.platforms))),
        "allowed_categories": json.dumps(sorted(set(form.categories))),
        "max_messages": int(form.max_messages),
        "max_sends_per_day": int(form.max_sends_per_day),
        "max_requests_per_minute": int(form.max_requests_per_minute),
    }


def _is_number(text: str, lowest: int, highest: int) -> bool:
    """Say whether a typed text is a whole number in this range."""
    return text.isascii() and text.isdigit() and len(text) <= 5 and lowest <= int(text) <= highest


def _name_problem(name: str) -> Problem | None:
    """Check a name."""
    if not name.strip():
        return Problem.REQUIRED
    return Problem.TOO_LONG if len(name) > MAX_NAME else None


def _pattern_problem(pattern: str) -> Problem | None:
    """Check a User-Agent pattern."""
    if len(pattern) > MAX_PATTERN:
        return Problem.TOO_LONG
    try:
        re.compile(pattern)
    except (re.PatternError, RecursionError, OverflowError):
        return Problem.BAD_PATTERN
    # A slow pattern would freeze the whole app, so only plain ones: no repeated group, no special group.
    bare = re.sub(r"\\.", "", pattern.removeprefix("(?i)"))
    is_slow = len(re.findall(r"[*+?{]", bare)) > MAX_REPEATS or re.search(r"\)[*+?{]|\(\?", bare)
    if is_slow or bare.count("(") > 1:
        return Problem.BAD_PATTERN
    return None
