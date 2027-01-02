"""The connection with the real Telethon client and an invented Telegram behind it. Never touches the network."""

import asyncio
import datetime as dt
import logging

import pytest
from telethon import errors, types
from telethon import functions as calls
from telethon._updates.session import ChannelState, SessionState

from adapters.adapter_telegram import telegram_message
from functions.funcs_logging import LINE_FORMAT, PrivateFormatter
from integrations.integration_telegram import FileGone, TelegramLink

AT = dt.datetime.now(dt.UTC)
USER = types.User(501, first_name="Noa", access_hash=5)
CHANNEL = types.Channel(1234567890, "Class", types.ChatPhotoEmpty(), AT, access_hash=77)
STATE = types.updates.State(60, 0, AT, 0, 0)
PLACE = '{"account": [10, 0, 1700000000, 0], "channels": []}'


class Network:
    """Stands in for the connection of the client."""

    def __init__(self):
        self.is_up, self.ended = True, asyncio.get_running_loop().create_future()

    def is_connected(self):
        return self.is_up

    async def disconnect(self):
        self.is_up = False
        if not self.ended.done():
            self.ended.set_result(None)

    @property
    def disconnected(self):
        return asyncio.shield(self.ended)


@pytest.fixture
def make(monkeypatch):
    """Build a link whose requests are answered by a function."""

    def build(answer, deliver=None, place=PLACE, channels=()):
        async def ignore(_):
            pass

        link = TelegramLink(1, "a" * 32, deliver or ignore, place=place)
        client = link._client
        client._sender, client._loop = Network(), asyncio.get_running_loop()

        async def call(_, request, *__, **___):
            await asyncio.sleep(0)
            found = answer(request)
            if isinstance(found, BaseException):
                raise found
            return found

        monkeypatch.setattr(type(client), "__call__", call)
        client._mb_entity_cache.set_self_user(1, False, 5)
        if place:
            client._message_box.load(
                SessionState(0, 0, 0, 10, 0, int(AT.timestamp()), 0, None), [ChannelState(*each) for each in channels]
            )
        return link

    return build


def listen(link):
    link._client._updates_handle = asyncio.create_task(link._client._update_loop())


def message(number):
    return types.Message(number, types.PeerUser(501), AT, f"m{number}", from_id=types.PeerUser(501))


def missed(request, count=50):
    """Answer like Telegram does after a break: first what was missed, then nothing more."""
    if isinstance(request, calls.updates.GetDifferenceRequest):
        if request.pts == 10:
            return types.updates.Difference([message(n) for n in range(count)], [], [], [], [USER], STATE)
        return types.updates.DifferenceEmpty(AT, 0)
    return STATE if isinstance(request, calls.updates.GetStateRequest) else errors.BadRequestError(request, "x")


def test_a_stop_while_catching_up_loses_nothing(make):
    """Telethon moves its place on when it fetches, before the messages were handed over."""
    got = []

    async def deliver(events):
        got.extend(events)
        await asyncio.sleep(0.01)

    async def main():
        link = make(missed, deliver)
        listen(link)
        while len(got) < 5:
            await asyncio.sleep(0.005)
        assert await link.write_place() in (None, PLACE)
        while len(got) < 50:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert '"account": [60,' in await link.write_place()
        await link.close()

    asyncio.run(main())


def test_a_place_that_was_loaded_is_kept_when_nothing_was_finished(make):
    async def main():
        stuck = asyncio.Event()

        async def deliver(_):
            stuck.set()
            await asyncio.sleep(9)

        link = make(missed, deliver)
        listen(link)
        await stuck.wait()
        await link.close()
        assert await link.write_place() in (None, PLACE)

    asyncio.run(main())


def test_a_name_that_cannot_be_looked_up_does_not_lose_the_message(make):
    got = []

    async def deliver(events):
        got.extend(events)

    async def main():
        link = make(lambda _: ConnectionError("Connection to Telegram failed 5 time(s)"), deliver)
        [update] = await link._client._preprocess_updates([types.UpdateShortMessage(5, 501, "hello", 11, 1, AT)], [], [])
        await link._client._dispatch_update(update)
        assert [event.text for event in got] == ["hello"]
        await link.close()

    asyncio.run(main())


def test_after_a_login_every_channel_has_a_place(make):
    dialog = types.Dialog(types.PeerChannel(CHANNEL.id), 1, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings(), pts=42)
    asked = []

    def answer(request):
        asked.append(type(request).__name__)
        if isinstance(request, calls.messages.GetDialogsRequest):
            last = types.Message(1, types.PeerChannel(CHANNEL.id), AT, "x")
            return types.messages.Dialogs([dialog], [last], [CHANNEL], [])
        return errors.BadRequestError(request, "x")

    async def main():
        link = make(answer, place=None)
        await link.learn_chats()
        assert link._client._message_box.map[CHANNEL.id].pts == 42
        await link.close()
        asked.clear()
        link = make(answer)  # a place was stored, so it is known already
        await link.learn_chats()
        assert asked == []
        await link.close()

    asyncio.run(main())


def test_learning_the_chats_may_fail(make):
    async def main():
        for error in (errors.FloodWaitError(None, 9999), ConnectionError(), errors.BadRequestError(None, "x")):
            link = make(lambda _, error=error: error, place=None)
            await link.learn_chats()
            await link.close()

    asyncio.run(main())


def code_answers(*answers):
    left = list(answers)

    def answer(_):
        return left.pop(0) if len(left) > 1 else left[0]

    return answer


def fresh(seconds=30):
    return types.auth.LoginToken(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=seconds), b"code")


def test_a_scan_while_the_code_renews_works_for_every_data_centre(make, monkeypatch):
    done = types.auth.LoginTokenSuccess(types.auth.Authorization(types.User(1, is_self=True, access_hash=5)))
    moved, logged_in = [], []

    async def main():
        link = make(code_answers(types.auth.LoginTokenMigrateTo(4, b"moved"), done))

        async def switch(dc):
            moved.append(dc)

        async def on_login(user):
            logged_in.append(user.id)

        monkeypatch.setattr(link._client, "_switch_dc", switch)
        monkeypatch.setattr(link._client, "_on_login", on_login)
        async with asyncio.timeout(2):
            await link.login_by_code(lambda _: None)
        await link.close()

    asyncio.run(main())
    assert (moved, logged_in) == ([4], [1])


@pytest.mark.parametrize("seconds", [-10, 30, 4000])
def test_a_wrong_clock_does_not_burn_codes(make, seconds):
    shown = []

    async def main():
        link = make(lambda _: fresh(seconds))
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await link.login_by_code(shown.append)
        await link.close()

    asyncio.run(main())
    assert len(shown) == 1


def test_after_a_network_break_missed_messages_are_fetched(make):
    async def main():
        link = make(lambda _: [USER])
        await link._client._handle_auto_reconnect()
        assert isinstance(link._client._updates_queue.get_nowait(), types.UpdatesTooLong)
        await link.close()
        link = make(lambda _: [USER], place=None)  # during a login there is nothing to fetch
        await link._client._handle_auto_reconnect()
        assert link._client._updates_queue.empty()
        await link.close()

    asyncio.run(main())


def test_a_file_that_expires_during_the_download_is_gone(make, monkeypatch):
    async def main():
        link = make(lambda _: None)
        photo = types.Document(1, 1, b"", AT, "text/plain", 3, 1, [])
        found = types.Message(1, types.PeerUser(501), AT, "", media=types.MessageMediaDocument(document=photo))

        async def get_messages(*_, **__):
            return found

        async def iter_download(_):
            raise errors.FileReferenceExpiredError(None)
            yield

        monkeypatch.setattr(link._client, "get_messages", get_messages)
        monkeypatch.setattr(link._client, "iter_download", iter_download)
        with pytest.raises(FileGone):
            await link.fetch_file(["user", 501, 5], 1, 100)
        await link.close()

    asyncio.run(main())


def test_a_library_line_never_quotes_what_telegram_sent():
    values = ("Cannot read %s, rest %s", ("x", "secret chat words"), None)
    record = logging.LogRecord("telethon.client.updates", logging.WARNING, "f", 1, *values)
    line = PrivateFormatter(LINE_FORMAT).format(record)
    assert "Cannot read" in line and "secret" not in line
    ours = logging.LogRecord("functions.x", logging.WARNING, "f", 1, "count %s", (3,), None)
    assert "count 3" in PrivateFormatter(LINE_FORMAT).format(ours)


def test_the_own_notes_have_a_clear_name():
    notes = types.Message(9, types.PeerUser(1), AT, "note", out=True)
    found = telegram_message(notes, types.User(1, is_self=True, first_name="Dana"), None, None)
    assert found.chat.title == "Saved Messages"
