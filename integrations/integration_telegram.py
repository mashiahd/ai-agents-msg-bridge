"""One connection to Telegram as the admin's own account, through Telethon. It only ever reads."""

import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from telethon import TelegramClient, errors, events, functions, types
from telethon.sessions import StringSession

from adapters.adapter_telegram import input_peer, telegram_deletions, telegram_edit, telegram_message
from models.events import NormalizedEvent

logger = logging.getLogger(__name__)

APP_NAME = "ai-agents-msg-bridge"  # what Telegram lists under Settings > Devices
CONNECT_RETRIES = 5
CODE_SECONDS = 25  # Telegram renews a login code after about 30

Deliver = Callable[[Sequence[NormalizedEvent]], Awaitable[None]]


class LinkError(Exception):
    """Something the admin or the caller can act on."""


class PasswordNeeded(LinkError):
    """The account has two-step verification."""


class WrongPassword(LinkError):
    """Not the two-step verification password."""


class LoggedOut(LinkError):
    """Telegram does not accept this session any more."""


class BadApiKey(LinkError):
    """Telegram does not know this API ID and hash."""


class TryLater(LinkError):
    """Telegram asks to wait."""


class FileGone(LinkError):
    """The message or its file is not there any more."""


class FileTooLarge(LinkError):
    """The file is over the limit."""


@dataclass(frozen=True)
class TelegramFile:
    """A downloaded file."""

    content: bytes = field(repr=False)
    mimetype: str | None
    name: str | None = field(repr=False)


@contextlib.contextmanager
def _known_errors():
    """Turn Telethon's errors into ours. The first two are kinds of UnauthorizedError, so they go first."""
    try:
        yield
    except errors.SessionPasswordNeededError:
        raise PasswordNeeded from None
    except errors.PasswordHashInvalidError:
        raise WrongPassword from None
    except (errors.ApiIdInvalidError, errors.ApiIdPublishedFloodError):
        raise BadApiKey from None
    except errors.FloodError:
        raise TryLater from None
    except (errors.UnauthorizedError, errors.AuthKeyError):
        raise LoggedOut from None


class _Session(StringSession):
    """A session in memory that can also hand over its place in the stream of updates."""

    def load_place(self, text: str) -> None:
        """Take over the place an earlier run wrote down."""
        saved = json.loads(text)
        pts, qts, date, seq = saved["account"]
        self.set_update_state(0, types.updates.State(pts, qts, datetime.fromtimestamp(date, UTC), seq, 0))
        for channel_id, channel_pts, access_hash in saved["channels"]:
            self.set_update_state(channel_id, types.updates.State(channel_pts, 0, datetime.now(UTC), 0, 0))
            peer = types.InputPeerChannel(channel_id, access_hash)
            self.process_entities(types.contacts.ResolvedPeer(None, [peer], []))

    def write_place(self) -> str | None:
        """Write down the place: numbers only, no names."""
        account = self.get_update_state(0)
        if account is None or not account.pts or account.date is None:
            return None
        channels = []
        for entity_id, state in self.get_update_states():
            if entity_id:
                with contextlib.suppress(ValueError):
                    peer = self.get_input_entity(types.PeerChannel(entity_id))
                    channels.append([entity_id, state.pts, peer.access_hash])
        date = int(account.date.timestamp())
        return json.dumps({"account": [account.pts, account.qts, date, account.seq], "channels": channels})


class _Client(TelegramClient):
    """Telethon, plus two things it leaves out: what was fetched but not handed over, and catching up after a break."""

    unfinished = 0  # updates Telethon has fetched and our handlers have not finished with

    async def _preprocess_updates(self, updates: Any, users: Any, chats: Any) -> Any:
        """Count what was fetched. The place in the stream is already behind it at this point."""
        self.unfinished += len(updates)
        return await super()._preprocess_updates(updates, users, chats)

    async def _dispatch_update(self, update: Any) -> None:
        """Count what was handed over. A handler that was cancelled did not finish."""
        await super()._dispatch_update(update)
        self.unfinished -= 1

    async def _handle_auto_reconnect(self) -> None:
        """Fetch what was missed, instead of waiting for the next message in each chat."""
        await super()._handle_auto_reconnect()
        if not self._message_box.is_empty():
            await self.catch_up()


class TelegramLink:
    """One client. When it closes, make a new one."""

    def __init__(
        self, api_id: int, api_hash: str, deliver: Deliver, session: str = "", place: str | None = None
    ) -> None:
        self._session = _Session(session)
        if place:
            self._session.load_place(place)
        self._deliver = deliver
        self._place = place  # the last one with nothing unfinished behind it
        self._client = _Client(
            self._session, api_id, api_hash, device_model=APP_NAME, system_version="server", app_version="1",
            connection_retries=CONNECT_RETRIES, sequential_updates=True, catch_up=place is not None,
        )  # fmt: skip
        self._client.add_event_handler(self._on_message, events.NewMessage())
        self._client.add_event_handler(self._on_edit, events.MessageEdited())
        self._client.add_event_handler(self._on_deleted, events.MessageDeleted())

    @property
    def is_connected(self) -> bool:
        """Say whether there is a live connection right now."""
        return bool(self._client.is_connected())

    @property
    def session(self) -> str:
        """The session as text. It opens the whole account."""
        return self._session.save()

    async def connect(self) -> None:
        """Open the connection."""
        with _known_errors():
            await self._client.connect()

    async def check_login(self) -> None:
        """Raise LoggedOut if the session is not valid."""
        with _known_errors():
            if not await self._client.is_user_authorized():
                raise LoggedOut

    async def login_by_code(self, show: Callable[[str], None]) -> None:
        """Show one QR code after another until one is scanned. Raises PasswordNeeded."""
        with _known_errors():
            code = await self._client.qr_login()
            while True:
                answer = code._resp
                if isinstance(answer, types.auth.LoginTokenMigrateTo):  # scanned, and the account lives elsewhere
                    await self._client._switch_dc(answer.dc_id)
                    code._resp = await self._client(functions.auth.ImportLoginTokenRequest(answer.token))
                    continue
                if isinstance(answer, types.auth.LoginTokenSuccess):  # scanned just while a new code was being made
                    await self._client._on_login(answer.authorization.user)
                    return
                show(code.url)
                try:
                    await code.wait(_code_seconds(code.expires))
                    return
                except TimeoutError:
                    await code.recreate()

    async def give_password(self, password: str) -> None:
        """Finish the login of an account with two-step verification."""
        with _known_errors():
            await self._client.sign_in(password=password)

    async def run(self) -> None:
        """Receive until the connection is gone for good."""
        with _known_errors():
            await self._client.run_until_disconnected()

    async def write_place(self) -> str | None:
        """Return the place in the stream of updates, so a restart can continue from it.

        While something is unfinished, that is the place before it: reading a message twice is fine, losing one is not.
        """
        if self._client.session is None:  # logged out
            return None
        if not self._client.unfinished:
            await self._client._save_states_and_entities()
            if not self._client.unfinished:
                self._place = self._session.write_place()
        return self._place

    async def learn_chats(self) -> None:
        """Ask once for the place of every channel and large group. Telethon skips those it has no place for."""
        if self._place is not None:
            return
        try:
            async for _ in self._client.iter_dialogs():
                pass
        except (errors.RPCError, OSError) as error:
            logger.warning("telegram: not every chat is known yet, %s", type(error).__name__)

    async def close(self) -> None:
        """Close the connection. Never raises."""
        with contextlib.suppress(Exception):
            await self._client.disconnect()

    async def log_out(self) -> bool:
        """End the session at Telegram too. Returns whether Telegram confirmed it."""
        try:
            return bool(await self._client.log_out())
        except (ConnectionError, OSError):
            return False

    async def fetch_file(self, peer: list[Any], message_id: int, max_bytes: int) -> TelegramFile:
        """Download the file of one message into memory. The message is read again: its old link has expired."""
        with _known_errors():
            try:
                message = await self._client.get_messages(input_peer(peer), ids=message_id)
            except (errors.BadRequestError, errors.ForbiddenError, ValueError):
                raise FileGone from None
            if message is None or not message.file:
                raise FileGone
            if (message.file.size or 0) > max_bytes:
                raise FileTooLarge
            content = bytearray()
            try:
                async for chunk in self._client.iter_download(message.media):
                    content += chunk
                    if len(content) > max_bytes:
                        raise FileTooLarge
            except (errors.BadRequestError, errors.ForbiddenError):  # it expired or was deleted meanwhile
                raise FileGone from None
            return TelegramFile(bytes(content), message.file.mime_type, message.file.name)

    async def _on_message(self, event: Any) -> None:
        """Pass on a new message."""
        peer = await _or_none(event.get_input_chat())
        chat, sender = await _or_none(event.get_chat()), await _or_none(event.get_sender())
        if found := telegram_message(event.message, chat, sender, peer):
            await self._deliver([found])

    async def _on_edit(self, event: Any) -> None:
        """Pass on an edit."""
        if found := telegram_edit(event.message, None, None):
            await self._deliver([found])

    async def _on_deleted(self, event: Any) -> None:
        """Pass on deletions. A named chat is always a channel or a large group."""
        channel = types.PeerChannel(event._chat_peer.channel_id) if event._chat_peer else None
        await self._deliver(telegram_deletions(event.deleted_ids, channel))


def _code_seconds(expires: datetime) -> float:
    """How long a login code is shown. When the clock of this server is wrong: the usual time."""
    left = (expires - datetime.now(UTC)).total_seconds()
    return left if 5 <= left <= 60 else CODE_SECONDS


async def _or_none(lookup: Awaitable[Any]) -> Any:
    """Return what Telegram knows. A name that cannot be looked up must not lose the message."""
    try:
        return await lookup
    except (errors.RPCError, ValueError, TypeError, OSError):
        return None
