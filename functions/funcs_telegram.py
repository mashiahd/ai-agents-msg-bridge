"""Keeps the Telegram account connected: login, reconnect, restart, logout."""

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy import Connection, Engine

from functions.funcs_crypto import SecretBox, SecretUnreadable
from functions.funcs_inbox import Inbox
from functions.funcs_secrets import SecretName, delete_secret, read_secret, save_secret, secret_status
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue
from integrations.integration_telegram import (
    BadApiKey, LinkError, LoggedOut, PasswordNeeded, TelegramFile, TelegramLink, TryLater, WrongPassword,
)  # fmt: skip
from models.events import NormalizedEvent

logger = logging.getLogger(__name__)

LOGIN_SECONDS = 5 * 60
LOGOUT_SECONDS = 10
CONNECT_SECONDS = 60
FETCH_SECONDS = 60
MAX_FETCHES = 2  # each one is a whole file in memory
SAVE_PLACE_SECONDS = 5 * 60
FIRST_RETRY_SECONDS, LONGEST_RETRY_SECONDS = 5, 5 * 60
FULL_QUEUE_WAIT_SECONDS = 0.5

LinkFactory = Callable[..., TelegramLink]


class TelegramState(StrEnum):
    """Where the connection is. The page has a text for each."""

    NO_API_KEY = "no_api_key"
    LOGGED_OUT = "logged_out"
    STARTING = "starting"
    SCAN = "scan"
    PASSWORD = "password"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    LOST = "lost"


class LoginProblem(StrEnum):
    """Why the last login did not work."""

    TIMED_OUT = "timed_out"
    WRONG_PASSWORD = "wrong_password"
    BAD_API_KEY = "bad_api_key"
    TRY_LATER = "try_later"
    FAILED = "failed"


class NotConnected(Exception):
    """There is no live connection to Telegram."""


@dataclass(frozen=True)
class TelegramStatus:
    """What the page shows. The code logs a device in, so it stays out of logs."""

    state: TelegramState
    problem: LoginProblem | None = None
    code: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _Keys:
    """What is stored for Telegram."""

    api_id: int
    api_hash: str = field(repr=False)
    session: str | None = field(repr=False)
    place: str | None = field(repr=False)


_LOGIN_STATES = frozenset({TelegramState.STARTING, TelegramState.SCAN, TelegramState.PASSWORD})
_PROBLEMS = {
    TimeoutError: LoginProblem.TIMED_OUT,
    BadApiKey: LoginProblem.BAD_API_KEY,
    TryLater: LoginProblem.TRY_LATER,
}


class TelegramConnector:
    """The one Telegram account of this app. One background task at a time: a login or the live connection."""

    def __init__(
        self, queue: WriteQueue, engine: Engine, box: SecretBox, inbox: Inbox, link_factory: LinkFactory = TelegramLink
    ) -> None:
        self._queue = queue
        self._engine = engine
        self._box = box
        self._inbox = inbox
        self._make_link = link_factory
        self._link: TelegramLink | None = None
        self._task: asyncio.Task | None = None
        self._state = TelegramState.LOGGED_OUT
        self._problem: LoginProblem | None = None
        self._code: str | None = None
        self._passwords: asyncio.Queue[str] = asyncio.Queue(1)
        self._is_cancelled = False  # by the admin
        self._change = asyncio.Lock()  # one start, login or logout at a time
        self._fetches = asyncio.Semaphore(MAX_FETCHES)

    @property
    def status(self) -> TelegramStatus:
        """Return what is going on."""
        state = self._state
        if state is TelegramState.CONNECTED and not (self._link and self._link.is_connected):
            state = TelegramState.RECONNECTING
        return TelegramStatus(state, self._problem, self._code)

    async def start(self) -> None:
        """Connect with the stored session, if there is one. Also after the stored data changed."""
        async with self._change:
            await self._end_task()
            self._set(TelegramState.LOGGED_OUT)
            keys = await asyncio.to_thread(self._read_keys)
            if keys is None:
                self._set(TelegramState.NO_API_KEY)
            elif keys.session:
                self._set(TelegramState.RECONNECTING)
                self._task = asyncio.create_task(self._stay_connected(), name="telegram")

    async def stop(self) -> None:
        """Disconnect and remember the place. Call before the write queue stops."""
        async with self._change:
            await self._end_task()

    async def begin_login(self) -> None:
        """Start showing codes. Does nothing while a login or a connection is active."""
        async with self._change:
            if self._task and not self._task.done():
                return
            keys = await asyncio.to_thread(self._read_keys)
            if keys is None:
                self._set(TelegramState.NO_API_KEY)
                return
            self._set(TelegramState.STARTING)
            self._task = asyncio.create_task(self._log_in(keys), name="telegram-login")

    async def cancel_login(self) -> None:
        """Stop a login that is not finished. It may just have been accepted or stored, so undo that too."""
        async with self._change:
            if self._state in _LOGIN_STATES:
                self._is_cancelled = True
                await self._end_task()
                await self._queue.execute("forget telegram session", _forget_session)
                self._set(TelegramState.LOGGED_OUT)

    def give_password(self, password: str) -> None:
        """Hand the two-step verification password to the waiting login. It is never stored."""
        if self._state is TelegramState.PASSWORD and self._passwords.empty():
            self._problem = None
            self._state = TelegramState.STARTING
            self._passwords.put_nowait(password)

    async def log_out(self) -> bool:
        """Forget the account. Returns whether Telegram confirmed that the session has ended."""
        async with self._change:
            confirmed = self._state is TelegramState.LOST  # Telegram ended it already
            if self._link and self._state is TelegramState.CONNECTED:
                confirmed = await _end_session(self._link)
            await self._end_task()
            had_session = await self._queue.execute("forget telegram session", _forget_session)
            confirmed = confirmed or not had_session
            self._set(TelegramState.LOGGED_OUT)
            logger.info("telegram: logged out, confirmed: %s", confirmed)
            return confirmed

    async def fetch_file(self, peer: list, message_id: int, max_bytes: int) -> TelegramFile:
        """Download one file. Raises NotConnected, FileGone or FileTooLarge."""
        async with self._fetches:
            link = self._link
            if link is None or self.status.state is not TelegramState.CONNECTED:
                raise NotConnected
            try:
                async with asyncio.timeout(FETCH_SECONDS):
                    return await link.fetch_file(peer, message_id, max_bytes)
            except (TimeoutError, ConnectionError, OSError, LoggedOut, TryLater) as error:
                logger.warning("telegram: file not fetched, %s", type(error).__name__)
                raise NotConnected from None

    def _set(self, state: TelegramState, problem: LoginProblem | None = None, code: str | None = None) -> None:
        """Change what the page shows."""
        self._state, self._problem, self._code = state, problem, code

    def _read_keys(self) -> _Keys | None:
        """Read what is stored. None without an API key."""
        names = (SecretName.TELEGRAM_API_ID, SecretName.TELEGRAM_API_HASH, SecretName.TELEGRAM_SESSION,
                 SecretName.TELEGRAM_PLACE)  # fmt: skip
        with self._engine.connect() as connection:
            api_id, api_hash, session, place = (self._read(connection, name) for name in names)
        return _Keys(int(api_id), api_hash, session, place) if api_id and api_hash else None

    def _read(self, connection: Connection, name: SecretName) -> str | None:
        """Read one secret. One that another FERNET_KEY wrote counts as missing, so it can be made again."""
        try:
            return read_secret(connection, self._box, name)
        except SecretUnreadable:
            logger.error("telegram: %s cannot be read with this FERNET_KEY", name.value)
            return None

    async def _end_task(self) -> None:
        """Stop the background task and wait until it has cleaned up."""
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _log_in(self, keys: _Keys) -> None:
        """Run one login. When it works, stay connected."""
        self._passwords = asyncio.Queue(1)
        self._is_cancelled = False
        self._link = link = self._make_link(keys.api_id, keys.api_hash, self._deliver)
        try:
            async with asyncio.timeout(LOGIN_SECONDS):
                await link.connect()
                try:
                    await link.login_by_code(lambda code: self._set(TelegramState.SCAN, code=code))
                except PasswordNeeded:
                    await self._ask_password(link)
            session = link.session
            await self._queue.execute("save telegram session", lambda db: self._save_session(db, session))
            logger.info("telegram: logged in")
        except (LinkError, OSError, TimeoutError, QueueFull, QueueClosed) as error:
            logger.warning("telegram: login failed, %s", type(error).__name__)
            self._set(TelegramState.LOGGED_OUT, _PROBLEMS.get(type(error), LoginProblem.FAILED))
            await self._drop_link()
            return
        except asyncio.CancelledError:
            if self._is_cancelled:  # not when the app stops: a stored login stays
                await _end_session(link)
            await self._drop_link()
            raise
        except Exception:
            logger.exception("telegram: login failed")
            self._set(TelegramState.LOGGED_OUT, LoginProblem.FAILED)
            await self._drop_link()
            return
        # A connection that was made for the login does not notice when the account logs it out later, a new one does.
        self._set(TelegramState.RECONNECTING)
        await self._drop_link()
        await self._stay_connected()

    async def _ask_password(self, link: TelegramLink) -> None:
        """Wait for the right password. Telegram itself limits the tries."""
        self._set(TelegramState.PASSWORD)
        while True:
            try:
                await link.give_password(await self._passwords.get())
                return
            except WrongPassword:
                self._set(TelegramState.PASSWORD, LoginProblem.WRONG_PASSWORD)

    async def _stay_connected(self) -> None:
        """Receive messages, and connect again whenever the connection ends. Stops when logged out."""
        wait = FIRST_RETRY_SECONDS
        while True:
            try:
                keys = await asyncio.to_thread(self._read_keys)
                if keys is None or not keys.session:
                    self._set(TelegramState.LOST)
                    return
                self._link = link = self._make_link(
                    keys.api_id, keys.api_hash, self._deliver, keys.session, keys.place
                )
                async with asyncio.timeout(CONNECT_SECONDS):
                    await link.connect()
                    await link.check_login()
                self._set(TelegramState.CONNECTED)
                logger.info("telegram: connected")
                wait = FIRST_RETRY_SECONDS
                await self._receive(link)
            except LoggedOut:
                logger.error("telegram: the session is not valid any more, a new login is needed")
                self._set(TelegramState.LOST)
                return
            except (LinkError, OSError, TimeoutError) as error:
                logger.warning("telegram: connection ended, %s", type(error).__name__)
            except Exception:
                logger.exception("telegram: connection failed")
            finally:
                await self._drop_link()
            self._set(TelegramState.RECONNECTING)
            await asyncio.sleep(wait)
            wait = min(wait * 2, LONGEST_RETRY_SECONDS)

    async def _receive(self, link: TelegramLink) -> None:
        """Run a connection, and write down the place every few minutes and at the end."""
        saver = asyncio.create_task(self._save_place_forever(link), name="telegram-place")
        try:
            await link.run()
        finally:
            saver.cancel()
            await asyncio.gather(saver, return_exceptions=True)
            await self._save_place(link)

    async def _save_place_forever(self, link: TelegramLink) -> None:
        """Save the place at once and then now and then: after a crash some messages are read twice, none is lost."""
        await link.learn_chats()
        while True:
            await self._save_place(link)
            await asyncio.sleep(SAVE_PLACE_SECONDS)

    async def _save_place(self, link: TelegramLink) -> None:
        """Store where the next start continues. Only while logged in."""
        try:
            place = await link.write_place()
            if place:
                await self._queue.execute("save telegram place", lambda db: self._store_place(db, place))
        except (QueueFull, QueueClosed):
            pass  # already logged by the queue
        except Exception:
            logger.exception("telegram: place not saved")

    def _store_place(self, connection: Connection, place: str) -> None:
        """Write the place, unless the account was forgotten meanwhile."""
        if secret_status(connection, SecretName.TELEGRAM_SESSION).is_set:
            save_secret(connection, self._box, SecretName.TELEGRAM_PLACE, place, int(time.time()))

    def _save_session(self, connection: Connection, session: str) -> None:
        """Store a new session. The place belonged to the old one."""
        save_secret(connection, self._box, SecretName.TELEGRAM_SESSION, session, int(time.time()))
        delete_secret(connection, SecretName.TELEGRAM_PLACE)

    async def _drop_link(self) -> None:
        """Close the current connection."""
        link, self._link = self._link, None
        if link:
            await link.close()

    async def _deliver(self, events: Sequence[NormalizedEvent]) -> None:
        """Hand over events in order. Telegram does not send again, so wait while the queue is full."""
        for event in events:
            while True:
                try:
                    self._inbox.accept([event])
                    break
                except QueueFull:
                    await asyncio.sleep(FULL_QUEUE_WAIT_SECONDS)
                except QueueClosed:
                    return


async def _end_session(link: TelegramLink) -> bool:
    """End the session at Telegram. Returns whether Telegram confirmed it in time."""
    try:
        async with asyncio.timeout(LOGOUT_SECONDS):
            return await link.log_out()
    except TimeoutError:
        return False


def _forget_session(connection: Connection) -> bool:
    """Delete everything that belongs to the logged in account. Returns whether there was a session."""
    had_session = secret_status(connection, SecretName.TELEGRAM_SESSION).is_set
    for name in (SecretName.TELEGRAM_SESSION, SecretName.TELEGRAM_PLACE):
        delete_secret(connection, name)
    return had_session
