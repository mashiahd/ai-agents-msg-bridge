"""The door of the admin pages: checks the password and the code, slows down guessing, and knows who is logged in."""

import asyncio
import hmac
import logging
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from sqlalchemy import Connection, Engine

from functions.funcs_account import (
    RECOVERY_DIGITS, SEEN_EVERY_SECONDS, Session, check_otp, close_session, count_recovery_codes, find_session, hash_token, is_new_address, is_password, list_addresses, new_otp_secret, note_seen, open_session, read_account,
    read_login,
)  # fmt: skip
from functions.funcs_config import Settings
from functions.funcs_crypto import SecretBox
from functions.funcs_notify import Notifier
from functions.funcs_proxy import caller_group
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from models.alerts import Alert, Severity, Source

logger = logging.getLogger(__name__)

FREE_TRIES = 5
FIRST_WAIT_SECONDS, LONGEST_WAIT_SECONDS = 60, 900
FORGET_AFTER_SECONDS = 3600
MAX_ADDRESSES = 10_000
HASHES_AT_ONCE = 2
MAX_WAITING = 8
CODE_SECONDS = 300
CODE_TRIES = 3
MAX_PENDING = 100
MAX_KNOWN = 100
OTP_SETUP_SECONDS = 600
CONFIRMED_SECONDS = 600
CONFIRM_TRIES = 5
CODE_FAILURES, CODE_FAILURE_SECONDS = 10, 900
ALERT_FAILURES, ALERT_SECONDS = 20, 3600


class LoginRefused(Exception):
    """The login did not work. `retry_after`: seconds to wait, when there is something to wait for."""

    def __init__(self, reason: str, retry_after: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


@dataclass(frozen=True)
class Passed:
    """The password was right. Either this browser is logged in, or it still has to give a code."""

    session: str | None = None
    pending: str | None = None


@dataclass
class _Tries:
    """The wrong tries of one address."""

    count: int = 0
    last: float = 0
    blocked_until: float = 0


@dataclass
class _Pending:
    """A browser that gave the right password and still owes a code."""

    until: float
    password_changed_at: int
    tries: int = 0


def session_cookie(settings: Settings) -> str:
    """Name the login cookie. Browsers share cookies between ports, so each instance needs its own name."""
    return f"{'__Host-' if settings.cookie_secure else ''}session-{settings.port}"


def pending_cookie(settings: Settings) -> str:
    """Name the cookie between the password and the code."""
    return f"{'__Host-' if settings.cookie_secure else ''}login-{settings.port}"


class Login:
    """Checks every login. What it remembers about guessing is in memory: one process serves everything."""

    def __init__(
        self,
        queue: WriteQueue,
        engine: Engine,
        box: SecretBox,
        notifier: Notifier,
        clock: Callable[[], float] = time.time,
        ticks: Callable[[], float] = time.monotonic,
    ) -> None:
        self.clock = clock  # for sessions and codes
        self.ticks = ticks  # for waiting: a clock that is corrected must not lock anybody out
        self._queue = queue
        self._engine = engine
        self._box = box
        self._notifier = notifier
        self._tries: OrderedDict[str, _Tries] = OrderedDict()
        self._pending: OrderedDict[str, _Pending] = OrderedDict()
        self._code_failures: deque[float] = deque()
        self._failures: deque[float] = deque()
        self._alerted: dict[str, float] = {}
        self._known: OrderedDict[str, None] = OrderedDict()  # addresses that logged in
        self._has_loaded = False  # the known addresses of earlier runs
        self._confirmed: dict[str, float] = {}  # logins that typed the password lately
        self._wrong_confirms: dict[str, int] = {}  # wrong passwords inside a login, wherever they came from
        self._otp_setups: dict[str, tuple[str, float]] = {}
        self._hashing = asyncio.Semaphore(HASHES_AT_ONCE)
        self._waiting = 0
        self._tasks: set[asyncio.Task] = set()

    async def give_password(self, username: str, password: str, address: str, user_agent: str) -> Passed:
        """Check a username and password."""
        changed_at = await self.check_password(username, password, address)
        account = await self._read(read_account)
        if account is None:
            raise LoginRefused("wrong")
        if account.otp_enabled_at is None:
            token = await self._open(address, user_agent, changed_at, None)
            if token is None:  # something changed meanwhile
                raise LoginRefused("start_again")
            self._remember(address)
            return Passed(session=token)
        pending = secrets.token_urlsafe(32)
        self._pending[pending] = _Pending(self.ticks() + CODE_SECONDS, changed_at)
        while len(self._pending) > MAX_PENDING:
            self._pending.popitem(last=False)
        return Passed(pending=pending)

    async def check_password(self, username: str | None, password: str, address: str) -> int:
        """Return when the password was set, or raise LoginRefused. `username` None: whoever is logged in already."""
        if not self._has_loaded:
            self._has_loaded = True
            self._known = OrderedDict.fromkeys([*await self._read(list_addresses), *self._known])
        # who logged in from here before does not have to stand in line behind a crowd of guessers
        if self._waiting >= MAX_WAITING and caller_group(address) not in self._known:
            raise LoginRefused("busy", 5)
        self._count_try(address)
        self._waiting += 1
        try:
            async with self._hashing:
                known, stored, changed_at = await self._read(read_login)
                right = await asyncio.to_thread(is_password, password, stored)
        finally:
            self._waiting -= 1
        same_name = username is None or hmac.compare_digest(username.encode("utf-8", "replace"), known.encode())
        if not (right and same_name and known):
            self._note_failure()
            raise LoginRefused("wrong")
        self._uncount_try(address)
        return changed_at

    async def check_again(self, session: str, password: str, address: str) -> None:
        """Check the password inside a login. Too many wrong ones end that login: it may be a stolen browser."""
        count = self._wrong_confirms[session] = self._wrong_confirms.get(session, 0) + 1  # taken back when it was right
        try:
            await self.check_password(None, password, address)
        except LoginRefused as error:
            if error.reason != "wrong":  # the password was not looked at
                if session in self._wrong_confirms:
                    self._wrong_confirms[session] -= 1
            elif session and count >= CONFIRM_TRIES:
                try:
                    await self._queue.execute("end login", partial(close_session, token_hash=session))
                except (QueueFull, QueueClosed):
                    raise LoginRefused("busy", 5) from None  # the count stays, so the next wrong one ends it
                self._wrong_confirms.pop(session, None)
                self._confirmed.pop(session, None)
                logger.warning("a login was ended after %s wrong passwords, from %s", CONFIRM_TRIES, address)
                raise LoginRefused("logged_out") from error
            raise
        self._wrong_confirms.pop(session, None)

    def start_otp_setup(self, session: str) -> str:
        """Make a secret for the browser that asked. Only that browser sees it, for ten minutes."""
        now = self.ticks()
        self._otp_setups = {owner: found for owner, found in self._otp_setups.items() if found[1] > now}
        secret = new_otp_secret()
        self._otp_setups[session] = (secret, now + OTP_SETUP_SECONDS)
        return secret

    def otp_setup(self, session: str) -> str | None:
        """Return the secret this browser is setting up."""
        secret, until = self._otp_setups.get(session, ("", 0.0))
        return secret if secret and until > self.ticks() else None

    def end_otp_setup(self, session: str) -> None:
        """The setup is done."""
        self._otp_setups.pop(session, None)

    def is_pending(self, pending: str) -> bool:
        """Say whether this browser may give a code."""
        found = self._pending.get(pending)
        return found is not None and found.until > self.ticks()

    async def give_code(self, pending: str, code: str, address: str, user_agent: str) -> str:
        """Check the code of the second step. Returns the session token."""
        if not self.is_pending(pending):
            raise LoginRefused("start_again")
        self._count_try(address)
        now = self.ticks()
        while self._code_failures and self._code_failures[0] <= now - CODE_FAILURE_SECONDS:
            self._code_failures.popleft()
        if len(self._code_failures) >= CODE_FAILURES:
            raise LoginRefused("wait", int(self._code_failures[0] + CODE_FAILURE_SECONDS - now) + 1)
        waiting = self._pending[pending]
        waiting.tries += 1
        if waiting.tries >= CODE_TRIES:
            del self._pending[pending]
        self._code_failures.append(now)  # taken back when it was right, so parallel tries count too
        token = await self._open(address, user_agent, waiting.password_changed_at, code)
        if token is None:
            self._note_failure()
            if len(self._code_failures) >= CODE_FAILURES:
                self._alert(
                    "login_codes", Severity.CRITICAL, "Somebody may know your password",
                    "The right password was given, with many wrong codes after it. Change the password on the server.",
                )  # fmt: skip
            raise LoginRefused("wrong_code" if self.is_pending(pending) else "start_again")
        self._pending.pop(pending, None)
        self._code_failures.clear()
        self._remember(address)
        return token

    async def find(self, token: str, is_use: bool = True) -> Session | None:
        """Return the session behind a cookie. `is_use` False: a page that refreshes itself, nobody did anything."""
        if not 0 < len(token) <= 100:
            return None
        now = int(self.clock())
        found = await self._read(partial(find_session, token=token, now=now))
        if is_use and found is not None and now - found.last_seen_at >= SEEN_EVERY_SECONDS:
            try:
                self._queue.submit("note session", partial(note_seen, token_hash=found.token_hash, now=now))
            except (QueueFull, QueueClosed):
                pass  # it is noted at the next request
        return found

    async def _open(self, address: str, user_agent: str, password_changed_at: int, code: str | None) -> str | None:
        """Log in, in one write job: the code is used up and the account is read again."""
        now = int(self.clock())

        def job(connection: Connection) -> str | None:
            account = read_account(connection)
            if account is None or account.password_changed_at != password_changed_at:
                return None
            if account.otp_enabled_at is not None and not (code and check_otp(connection, self._box, code, now)):
                return None
            nonlocal is_new, left
            if code and len(code) == RECOVERY_DIGITS:
                left = count_recovery_codes(connection, self._box)
            is_new = is_new_address(connection, caller_group(address), now)
            return open_session(connection, address, user_agent, now)

        is_new, left = False, None
        token = await self._queue.execute("open session", job)
        if token is not None:
            self.confirm(hash_token(token))
            if left is not None:
                self._alert(
                    f"login_recovery_code {left}", Severity.WARNING, "A recovery code was used",
                    f"Somebody logged in with a recovery code instead of the phone. Codes left: {left}. Not you? "
                    "Change the password on the server.", "login_recovery_code",
                )  # fmt: skip
            if is_new:
                self._alert(
                    f"login_new_address {address}", Severity.WARNING, "Login from a new address",
                    f"Somebody logged in to the admin pages from {address}, for the first time. Not you? "
                    "Change the password on the server.", "login_new_address",
                )  # fmt: skip
        return token

    def confirm(self, session: str) -> None:
        """This login just gave the password: for a while it may do what needs it."""
        now = self.ticks()
        self._confirmed = {found: until for found, until in self._confirmed.items() if until > now}
        self._confirmed[session] = now + CONFIRMED_SECONDS

    def is_confirmed(self, session: str) -> bool:
        """Say whether this login gave the password lately."""
        return self._confirmed.get(session, 0.0) > self.ticks()

    def _count_try(self, address: str) -> None:
        """Refuse an address that failed too often. Every try counts as failed until it proves right."""
        now, group = self.ticks(), caller_group(address)
        tries = self._tries.setdefault(group, _Tries())
        if now - tries.last > FORGET_AFTER_SECONDS:
            tries.count = 0
        if tries.blocked_until > now:
            raise LoginRefused("wait", int(tries.blocked_until - now) + 1)
        tries.count += 1
        tries.last = now
        self._tries.move_to_end(group)
        if tries.count >= FREE_TRIES:
            wait = min(FIRST_WAIT_SECONDS * 2 ** (tries.count - FREE_TRIES), LONGEST_WAIT_SECONDS)
            tries.blocked_until = now + wait
        while len(self._tries) > MAX_ADDRESSES:
            self._tries.popitem(last=False)

    def _remember(self, address: str) -> None:
        """Forget the wrong tries of an address that logged in, and let it pass a crowd next time."""
        group = caller_group(address)
        self._tries.pop(group, None)
        self._known[group] = None
        self._known.move_to_end(group)
        while len(self._known) > MAX_KNOWN:
            self._known.popitem(last=False)

    def _uncount_try(self, address: str) -> None:
        """Take one try back: it was right."""
        if tries := self._tries.get(caller_group(address)):
            tries.count = max(0, tries.count - 1)
            tries.blocked_until = 0

    def _note_failure(self) -> None:
        """Tell the admin when somebody is guessing."""
        now = self.ticks()
        self._failures.append(now)
        while self._failures[0] <= now - ALERT_SECONDS or len(self._failures) > ALERT_FAILURES:
            self._failures.popleft()
        if len(self._failures) >= ALERT_FAILURES:
            self._alert(
                "login_failures", Severity.WARNING, "Many failed logins",
                f"{ALERT_FAILURES} or more wrong logins to the admin pages within an hour. The log shows from where.",
            )  # fmt: skip

    def _alert(self, key: str, severity: Severity, title: str, message: str, event: str = "") -> None:
        """Send an alert, at most once an hour for each key."""
        now = self.ticks()
        if now - self._alerted.get(key, float("-inf")) < ALERT_SECONDS:
            return
        self._alerted = {found: at for found, at in self._alerted.items() if now - at < ALERT_SECONDS} | {key: now}
        task = asyncio.create_task(
            self._notifier.send(Alert(event or key, Source.LOGIN, severity, title, message, int(self.clock() * 1000)))
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _read[Result](self, query: Callable[[Connection], Result]) -> Result:
        """Run a read off the event loop."""

        def run() -> Result:
            with self._engine.connect() as connection:
                return query(connection)

        return await asyncio.to_thread(run)
