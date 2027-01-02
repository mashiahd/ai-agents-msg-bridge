"""The Telegram account: storage rules, login, reconnect, and files for agents. Never touches the network."""

import asyncio
import base64
import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app import create_app
from functions import funcs_telegram
from functions.funcs_agents import AgentForm, create_agent
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat
from functions.funcs_crypto import SecretBox
from functions.funcs_inbox import Inbox
from functions.funcs_ingest import apply_event
from functions.funcs_secrets import SecretName, read_secret, save_secret, secret_status
from functions.funcs_settings import SettingName, save_setting
from functions.funcs_telegram import LoginProblem, NotConnected, TelegramConnector, TelegramState
from functions.funcs_transcript import Window, build_transcript
from functions.funcs_writer import WriteQueue
from integrations.integration_telegram import (
    BadApiKey, FileGone, FileTooLarge, LoggedOut, PasswordNeeded, TelegramFile, WrongPassword,
)  # fmt: skip
from models.events import (
    ChatRef, ChatType, IdentifierType, MessageType, NormalizedEdit, NormalizedMessage, NormalizedRevoke, Person,
    Platform, Quote,
)  # fmt: skip
from models.tables import chat_identities, chats, contact_identities, contacts, messages
from waiting import wait_for

TG = Platform.TELEGRAM
NOW = 1_800_000_000_000
SMALL, LARGE, FRIEND = "-4001234567", "-1001234567890", "501"
CODE = "tg://login?token=invented"


def person(user_id="501", name="Noa", username=None):
    names = ((IdentifierType.TG_USERNAME, username),) if username else ()
    return Person(((IdentifierType.TG_USER_ID, user_id), *names), name)


def ref(chat_id, title="Title"):
    return ChatRef(ChatType.PRIVATE if chat_id == FRIEND else ChatType.GROUP, (chat_id,), title)


def send(db, chat_id, message_id, text="hi", **changes):
    values = {
        "platform": TG, "chat": ref(chat_id), "external_msg_id": message_id, "from_me": False, "timestamp_ms": NOW,
        "msg_type": MessageType.TEXT, "sender": person(), "text": text,
    }  # fmt: skip
    apply_event(db, NormalizedMessage(**values | changes), NOW)


def add_chat(db, chat_id, alias):
    send(db, chat_id, "0")
    row = db.scalar(select(chat_identities.c.chat_id).where(chat_identities.c.external_id == chat_id))
    approve_chat(db, TG, row, ChatForm(alias, "school"))
    return row


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


def texts(db):
    return [tuple(row) for row in db.execute(select(messages.c.chat_id, messages.c.text).order_by(messages.c.id))]


# --- storage


def test_a_deletion_without_a_chat_never_touches_a_large_group(db):
    small, large, friend = (add_chat(db, chat, f"c{n}") for n, chat in enumerate((SMALL, LARGE, FRIEND)))
    for chat in (SMALL, LARGE, FRIEND):
        send(db, chat, "7", "words")
    apply_event(db, NormalizedRevoke(TG, None, "7"), NOW)
    assert texts(db) == [(small, None), (large, "words"), (friend, None)]
    apply_event(db, NormalizedRevoke(TG, ref(LARGE), "7"), NOW)
    assert (large, None) in texts(db)


def test_a_deletion_without_a_chat_stays_on_telegram(db):
    whatsapp = {"platform": Platform.WHATSAPP, "chat": ChatRef(ChatType.GROUP, ("1@g.us",))}
    send(db, "x", "0", **whatsapp)
    approve_chat(db, Platform.WHATSAPP, 1, ChatForm("wa", "school"))
    send(db, "x", "7", "words", **whatsapp)
    apply_event(db, NormalizedRevoke(TG, None, "7"), NOW)
    assert texts(db) == [(1, "words")]


def test_a_deletion_wipes_quotes_too(db):
    chat_id = add_chat(db, SMALL, "a")
    send(db, SMALL, "9", "reply", quote=Quote("7", MessageType.OTHER, None, "quoted words"))
    apply_event(db, NormalizedRevoke(TG, None, "7"), NOW)
    assert db.scalar(select(messages.c.quoted_preview)) is None
    assert "message deleted" in build_transcript(db, chat_id, Window(0, "x"), 9, NOW).text


def test_titles_follow_the_group_but_not_an_excluded_one(db):
    send(db, LARGE, "1", chat=ref(LARGE, "Old"))
    assert db.scalar(select(chats.c.title)) == "Old"
    send(db, LARGE, "2", chat=ref(LARGE, "New"))
    send(db, LARGE, "3", chat=ref(LARGE, None))
    assert db.scalar(select(chats.c.title)) == "New" and texts(db) == []
    exclude_chat(db, TG, 1)
    send(db, LARGE, "4", chat=ref(LARGE, "Newest"))
    assert db.scalar(select(chats.c.title)) == "New"


def test_a_username_that_moves_does_not_join_two_people(db):
    add_chat(db, LARGE, "a")
    send(db, LARGE, "1", sender=person("501", "Noa", "nice_name"))
    send(db, LARGE, "2", sender=person("502", "Dan", "nice_name"))
    send(db, LARGE, "3", sender=person("502", "Dan", "other_name"))
    owners = dict(db.execute(select(contact_identities.c.identifier_value, contact_identities.c.contact_id)).all())
    assert set(owners) == {"501", "502", "other_name"} and owners["501"] != owners["502"] == owners["other_name"]
    assert set(db.scalars(select(contacts.c.push_name))) == {"Noa", "Dan"}


def test_the_new_owner_of_a_username_cannot_edit_old_messages(db):
    add_chat(db, LARGE, "a")
    send(db, LARGE, "1", "original", sender=person("501", "Noa", "nice_name"))
    forged = NormalizedEdit(TG, ref(LARGE), "1", NOW, "forged", False, person("502", "Dan", "nice_name"))
    apply_event(db, forged, NOW)
    assert texts(db) == [(1, "original")]


def test_a_reply_to_something_not_stored_says_so(db):
    chat_id = add_chat(db, LARGE, "a")
    send(db, LARGE, "9", "reply", quote=Quote("7", MessageType.OTHER))
    send(db, LARGE, "10", "again", quote=Quote("9", MessageType.OTHER))
    lines = build_transcript(db, chat_id, Window(0, "x"), 9, NOW).text.splitlines()
    assert lines[-2].endswith("~Noa (↩ a message that is not stored): reply")
    assert lines[-1].endswith('~Noa (↩ ~Noa: "reply"): again')


# --- the connection


class FakeLink:
    """Stands in for one connection. `script` says what happens to each new one."""

    made: list
    script: list

    def __init__(self, api_id, api_hash, deliver, session="", place=None):
        self.keys, self.deliver, self.session, self.place = (api_id, api_hash), deliver, session, place
        self.plan = self.script.pop(0) if self.script else {}
        self.is_connected, self.ended, self.passwords = False, asyncio.Event(), []
        self.scanned = asyncio.Event()
        self.learned = False
        self.made.append(self)

    async def connect(self):
        if error := self.plan.get("connect"):
            raise error
        self.is_connected = True

    async def check_login(self):
        if self.plan.get("revoked"):
            raise LoggedOut

    async def learn_chats(self):
        self.learned = True

    async def login_by_code(self, show):
        show(CODE)
        await self.scanned.wait()
        if self.plan.get("password"):
            raise PasswordNeeded
        self.session = "new-session"

    async def give_password(self, password):
        self.passwords.append(password)
        if password != self.plan["password"]:
            raise WrongPassword
        self.session = "new-session"

    async def run(self):
        await self.ended.wait()
        self.is_connected = False
        if error := self.plan.get("end"):
            raise error

    async def write_place(self):
        return f"place-{len(self.made)}"

    async def close(self):
        self.is_connected = False

    async def log_out(self):
        self.ended.set()
        return self.plan.get("confirms", True)

    async def fetch_file(self, peer, message_id, max_bytes):
        result = self.plan["file"]
        if isinstance(result, Exception):
            raise result
        self.asked = (peer, message_id, max_bytes)
        return result


@pytest.fixture
def link(monkeypatch):
    monkeypatch.setattr(funcs_telegram, "FIRST_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(funcs_telegram, "LONGEST_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(funcs_telegram, "FULL_QUEUE_WAIT_SECONDS", 0.01)
    return type("Link", (FakeLink,), {"made": [], "script": []})


class World:
    """A connector with a real queue and database."""

    def __init__(self, settings, write_engine, read_engine, link):
        self.box = SecretBox(settings.fernet_key)
        self.engine, self.read_engine, self.link = write_engine, read_engine, link

    def store(self, **values):
        with self.engine.begin() as connection:
            for name, value in values.items():
                save_secret(connection, self.box, SecretName(f"telegram_{name}"), value, 1)

    def stored(self, name):
        with self.read_engine.connect() as connection:
            return read_secret(connection, self.box, SecretName(f"telegram_{name}"))

    def run(self, scenario):
        async def main():
            queue = WriteQueue(self.engine, 100, 5)
            queue.start()
            inbox = Inbox(queue, self.read_engine, self.box, None)
            self.queue = queue
            self.connector = TelegramConnector(queue, self.read_engine, self.box, inbox, self.link)
            try:
                async with asyncio.timeout(10):
                    await self.connector.start()
                    await scenario(self.connector)
            finally:
                await self.connector.stop()
                await queue.stop()
                await inbox.stop()

        asyncio.run(main())

    async def until(self, state):
        while self.connector.status.state is not state:
            await asyncio.sleep(0.005)
        return self.connector.status


@pytest.fixture
def world(settings, write_engine, read_engine, link):
    return World(settings, write_engine, read_engine, link)


KEYS = {"api_id": "12345", "api_hash": "0123456789abcdef0123456789abcdef"}


def test_without_a_key_or_a_session_nothing_connects(world):
    async def scenario(connector):
        assert connector.status.state is TelegramState.NO_API_KEY
        await connector.begin_login()
        assert connector.status.state is TelegramState.NO_API_KEY
        world.store(**KEYS)
        await connector.start()
        assert connector.status.state is TelegramState.LOGGED_OUT

    world.run(scenario)
    assert world.link.made == []


def test_login_with_code_and_password(world, caplog):
    world.store(**KEYS, place="old-place")
    world.link.script = [{"password": "my secret"}]

    async def scenario(connector):
        await connector.begin_login()
        status = await world.until(TelegramState.SCAN)
        assert status.code == CODE and CODE not in repr(status)
        await connector.begin_login()  # a second click changes nothing
        [link] = world.link.made
        link.scanned.set()
        assert (await world.until(TelegramState.PASSWORD)).code is None
        connector.give_password("wrong")
        while connector.status.problem is not LoginProblem.WRONG_PASSWORD:
            await asyncio.sleep(0.005)
        connector.give_password("my secret")
        await world.until(TelegramState.CONNECTED)
        assert world.stored("session") == "new-session" and world.stored("place") != "old-place"

        assert len(world.link.made) == 2  # a connection made for the login never notices a later logout
        assert world.link.made[1].session == "new-session"
        while not world.link.made[1].learned:  # starts right after the connection
            await asyncio.sleep(0.005)

    world.run(scenario)
    assert world.stored("place") == "place-2"
    assert "my secret" not in caplog.text and CODE not in caplog.text and "new-session" not in caplog.text


@pytest.mark.parametrize(
    ("error", "problem"),
    [(BadApiKey(), LoginProblem.BAD_API_KEY), (OSError(), LoginProblem.FAILED), (KeyError(), LoginProblem.FAILED)],
)
def test_a_failed_login_says_why(world, error, problem):
    world.store(**KEYS)
    world.link.script = [{"connect": error}]

    async def scenario(connector):
        await connector.begin_login()
        while connector.status.problem is None:
            await asyncio.sleep(0.005)
        assert (connector.status.state, connector.status.problem) == (TelegramState.LOGGED_OUT, problem)

    world.run(scenario)
    assert world.stored("session") is None


def test_an_unfinished_login_ends(world, monkeypatch):
    monkeypatch.setattr(funcs_telegram, "LOGIN_SECONDS", 0.05)
    world.store(**KEYS)

    async def scenario(connector):
        await connector.begin_login()
        await world.until(TelegramState.SCAN)
        assert (await world.until(TelegramState.LOGGED_OUT)).problem is LoginProblem.TIMED_OUT
        monkeypatch.setattr(funcs_telegram, "LOGIN_SECONDS", 9)
        await connector.begin_login()
        await world.until(TelegramState.SCAN)
        await connector.cancel_login()
        assert connector.status.state is TelegramState.LOGGED_OUT and connector.status.code is None

    world.run(scenario)
    assert not any(link.is_connected for link in world.link.made)


def test_cancel_wins_over_a_login_that_is_being_saved(world):
    world.store(**KEYS)

    async def scenario(connector):
        real = world.queue.execute

        async def slow_save(name, job):
            result = await real(name, job)
            if name == "save telegram session":
                saved.set()
                await asyncio.sleep(9)
            return result

        saved, world.queue.execute = asyncio.Event(), slow_save
        await connector.begin_login()
        await world.until(TelegramState.SCAN)
        [link] = world.link.made
        link.scanned.set()
        await saved.wait()
        await connector.cancel_login()
        assert connector.status.state is TelegramState.LOGGED_OUT
        assert link.ended.is_set()  # Telegram was told too

    world.run(scenario)
    assert world.stored("session") is None


def test_stopping_the_app_keeps_a_login_that_was_just_saved(world):
    world.store(**KEYS, session="kept")

    async def scenario(_):
        await world.until(TelegramState.CONNECTED)

    world.run(scenario)
    assert world.stored("session") == "kept" and not world.link.made[0].ended.is_set()


def test_logout_forgets_a_session_the_page_does_not_know_of(world):
    async def scenario(connector):
        world.store(**KEYS)
        await connector.start()
        world.store(session="left over")
        assert not await connector.log_out()

    world.run(scenario)
    assert world.stored("session") is None


def test_a_restart_continues_where_it_stopped(world):
    world.store(**KEYS, session="kept", place="somewhere")

    async def scenario(_):
        await world.until(TelegramState.CONNECTED)

    world.run(scenario)
    [link] = world.link.made
    assert (link.keys, link.session, link.place) == ((12345, KEYS["api_hash"]), "kept", "somewhere")
    assert world.stored("place") == "place-1"


def test_a_lost_connection_is_made_again(world):
    world.store(**KEYS, session="kept")
    world.link.script = [{"connect": OSError()}, {"end": ConnectionError()}, {}]

    async def scenario(connector):
        await world.until(TelegramState.CONNECTED)
        world.link.made[1].ended.set()
        while len(world.link.made) < 3:
            await asyncio.sleep(0.005)
        await world.until(TelegramState.CONNECTED)
        world.link.made[2].is_connected = False  # Telethon is trying by itself
        assert connector.status.state is TelegramState.RECONNECTING

    world.run(scenario)


@pytest.mark.parametrize("plan", [{"revoked": True}, {"end": LoggedOut()}])
def test_a_session_ended_by_telegram_is_not_tried_again(world, plan):
    world.store(**KEYS, session="kept")
    world.link.script = [plan]

    async def scenario(connector):
        if "end" in plan:
            await world.until(TelegramState.CONNECTED)
            world.link.made[0].ended.set()
        await world.until(TelegramState.LOST)
        await asyncio.sleep(0.05)
        assert len(world.link.made) == 1
        await connector.begin_login()
        await world.until(TelegramState.SCAN)

    world.run(scenario)


@pytest.mark.parametrize("confirms", [True, False])
def test_logout_forgets_everything(world, confirms):
    world.store(**KEYS, session="kept", place="somewhere")
    world.link.script = [{"confirms": confirms}]

    async def scenario(connector):
        await world.until(TelegramState.CONNECTED)
        assert await connector.log_out() is confirms
        assert connector.status.state is TelegramState.LOGGED_OUT
        assert await connector.log_out()  # a second click has nothing left to end

    world.run(scenario)
    assert (world.stored("session"), world.stored("place")) == (None, None)
    assert world.stored("api_id") and len(world.link.made) == 1


def test_a_full_queue_delays_messages_but_loses_none(world, monkeypatch):
    world.store(**KEYS, session="kept")
    with world.engine.begin() as connection:
        add_chat(connection, LARGE, "a")
    refusals = iter([True, True, False])
    real = Inbox.accept

    def accept(self, events):
        if next(refusals, False):
            raise funcs_telegram.QueueFull
        real(self, events)

    monkeypatch.setattr(Inbox, "accept", accept)

    async def scenario(_):
        await world.until(TelegramState.CONNECTED)
        event = NormalizedMessage(TG, ref(LARGE), "7", False, 4 * 10**12, MessageType.TEXT, person(), "words")
        await world.link.made[0].deliver([event])

    world.run(scenario)
    with world.read_engine.connect() as connection:
        assert texts(connection) == [(1, "words")]


def test_no_part_of_the_session_is_ever_shown(world):
    world.store(session="a-very-long-session-text", api_id="123456789012", place="x" * 40)
    with world.read_engine.connect() as connection:
        for name in (SecretName.TELEGRAM_SESSION, SecretName.TELEGRAM_API_ID, SecretName.TELEGRAM_PLACE):
            assert secret_status(connection, name).last4 == ""


# --- files for agents

FILE = TelegramFile(b"%PDF-content", "application/pdf", 'a"b\r\nשלום.pdf')
PEER = ["channel", 1234567890, 77]


@pytest.fixture
def files(world, settings, write_engine, link, monkeypatch):
    """An agent, a running app and one stored file. Returns a function that asks for it."""
    monkeypatch.setattr("routes.routes_api._now_ms", lambda: NOW)
    world.store(**KEYS, session="kept")
    with write_engine.begin() as connection:
        add_chat(connection, LARGE, "a")
        meta = {"mimetype": "application/pdf", "fileSize": 12, "peer": PEER}
        send(connection, LARGE, "7", None, msg_type=MessageType.DOCUMENT, media_meta=meta)
        key = create_agent(connection, AgentForm("A", "a", "", ("telegram",), ("school",)), 1)[1].value
        other = create_agent(connection, AgentForm("B", "b", "", ("telegram",), ("work",)), 1)[1].value

    def ask(result, query="", key=key, during=None):
        link.script = [{"file": result}]
        monkeypatch.setattr("app.Purger.run", lambda _: asyncio.sleep(0))  # NOW is not the real time
        app = create_app(settings, telegram_link=link)
        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            wait_for(lambda: app.state.telegram.status.state is TelegramState.CONNECTED)
            if during:
                original = app.state.telegram.fetch_file

                async def fetch(*values):
                    during()
                    return await original(*values)

                app.state.telegram.fetch_file = fetch
            return client.get(f"/api/messages/1/media{query}", headers={"X-API-Key": key})

    ask.other = other
    return ask


def test_an_agent_gets_the_file_itself(files, link):
    answer = files(FILE)
    assert (answer.status_code, answer.content) == (200, FILE.content)
    assert answer.headers["content-type"] == "application/pdf"
    assert answer.headers["content-disposition"].startswith("attachment; filename*=UTF-8''a%22b%0D%0A%D7")
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert link.made[-1].asked == (PEER, 7, 15 * 1024**2)


def test_or_the_file_as_text(files):
    answer = files(FILE, "?format=base64").json()
    assert base64.b64decode(answer.pop("data")) == FILE.content
    assert answer == {"id": 1, "type": "document", "mimetype": "application/pdf", "fileName": FILE.name}


def test_a_strange_type_is_not_passed_on(files):
    answer = files(TelegramFile(b"x", "text/html\r\nX-Evil: 1", None))
    assert answer.headers["content-type"] == "application/octet-stream" and "x-evil" not in answer.headers
    assert answer.headers["content-disposition"].endswith("document-1")


@pytest.mark.parametrize(("error", "status"), [(FileTooLarge(), 413), (FileGone(), 404), (ConnectionError(), 503)])
def test_a_file_that_cannot_be_had(files, error, status):
    assert files(error).status_code == status


def test_a_file_out_of_scope_is_not_even_asked_for(files, link):
    answer = files(FILE, key=files.other)
    assert answer.status_code == 404 and not hasattr(link.made[-1], "asked")


def test_a_message_deleted_during_the_download_is_not_sent(files, write_engine):
    def delete_it():
        with write_engine.begin() as connection:
            apply_event(connection, NormalizedRevoke(TG, ref(LARGE), "7"), NOW)

    answer = files(FILE, during=delete_it)
    assert answer.status_code == 404 and FILE.content not in answer.content


def test_the_admin_sets_the_limit(files, link, write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.MAX_MEDIA_MB, "3", 1)
    files(FILE)
    assert link.made[-1].asked[2] == 3 * 1024**2


def test_not_connected_is_said(world, write_engine):
    async def scenario(connector):
        with pytest.raises(NotConnected):
            await connector.fetch_file(PEER, 7, 100)

    world.run(scenario)


def test_the_address_never_leaves(files, write_engine):
    with write_engine.begin() as connection:
        assert json.loads(connection.scalar(select(messages.c.media_meta)))["peer"] == PEER
        connection.execute(update(messages).values(text="caption"))
    assert "peer" not in files(FILE, "?format=base64").text


def test_the_place_is_stored_at_once(world):
    """A crash in the first minutes must not lose what comes until the next start."""
    world.store(**KEYS, session="kept")

    async def scenario(_):
        await world.until(TelegramState.CONNECTED)
        while world.stored("place") is None:
            await asyncio.sleep(0.005)

    world.run(scenario)


def test_a_session_from_another_server_key_can_be_replaced(world, settings):
    world.store(**KEYS, session="old")
    world.box = SecretBox(Fernet.generate_key().decode())
    world.store(**KEYS)  # the admin types the API key again

    async def scenario(connector):
        assert connector.status.state is TelegramState.LOGGED_OUT
        await connector.begin_login()
        await world.until(TelegramState.SCAN)

    world.run(scenario)


def test_a_lost_account_can_be_forgotten(world):
    world.store(**KEYS, session="kept")
    world.link.script = [{"revoked": True}]

    async def scenario(connector):
        await world.until(TelegramState.LOST)
        assert await connector.log_out()  # Telegram ended it already, so nothing is left to confirm
        assert connector.status.state is TelegramState.LOGGED_OUT

    world.run(scenario)
    assert world.stored("session") is None
