"""The tools behind the contacts, provider, firewall and system pages."""

import asyncio
import json
import time

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app import create_app
from functions import funcs_capture, funcs_system, funcs_updates
from functions.funcs_capture import HIDDEN, LISTEN_SECONDS, MAX_ITEMS, RawCapture
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat
from functions.funcs_contacts import (
    BadName, ContactNotFound, get_contact, list_contacts, merge_by_admin, rename_contact, resolve_contact,
)  # fmt: skip
from functions.funcs_crypto import SecretBox
from functions.funcs_ingest import apply_event
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_system import NoRoom, StepTimes, compact, read_size
from functions.funcs_updates import UpdateChecker, read_library
from functions.funcs_waf import Plan, Rule, build_rule, login_limit
from functions.funcs_writer import WriteQueue
from integrations.integration_pypi import fetch_latest_version
from models.events import (
    ChatRef, ChatType, IdentifierType, MessageType, NormalizedMessage, NormalizedRevoke, Person, Platform,
)  # fmt: skip
from models.networks import BadNetwork, Networks, parse_networks
from models.tables import messages

WA, TG = Platform.WHATSAPP, Platform.TELEGRAM
SECRET = "webhook-secret-1"


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


# --- contacts


def person(kind, value, name="Noa"):
    return Person(((kind, value),), name)


def test_find_rename_and_merge_across_platforms(db):
    phone = resolve_contact(db, WA, person(IdentifierType.PHONE, "972500000001"))
    telegram = resolve_contact(db, TG, person(IdentifierType.TG_USER_ID, "501", "נועה"))
    assert [found.id for found in list_contacts(db, "+97250").items] == [phone]
    assert [found.id for found in list_contacts(db, "נוע").items] == [telegram]
    assert list_contacts(db, "%").total == 0

    rename_contact(db, phone, "  Noa (teacher) ")
    rename_contact(db, phone, "Noa Levi")
    assert (get_contact(db, phone).custom_name, get_contact(db, phone).aliases) == ("Noa Levi", ("Noa (teacher)",))
    assert list_contacts(db, "teacher").total == 1
    merge_by_admin(db, phone, telegram)
    assert {identity.platform for identity in get_contact(db, phone).identities} == {WA, TG}
    assert resolve_contact(db, TG, person(IdentifierType.TG_USER_ID, "501")) == phone
    rename_contact(db, phone, "")
    assert get_contact(db, phone).custom_name is None


@pytest.mark.parametrize("name", ["a\nb", "a\u2028b", "x" * 101, "a\x00"])
def test_a_name_stays_on_one_line(db, name):
    contact = resolve_contact(db, WA, person(IdentifierType.PHONE, "1"))
    with pytest.raises(BadName):
        rename_contact(db, contact, name)


def test_merging_needs_two_real_contacts(db):
    contact = resolve_contact(db, WA, person(IdentifierType.PHONE, "1"))
    for other in (contact, 999):
        with pytest.raises(ContactNotFound):
            merge_by_admin(db, contact, other)
    assert get_contact(db, contact)


# --- raw capture


def payload(chat="1@g.us", message_id="M1", words="private words", **extra):
    key = {"remoteJid": chat, "id": message_id, "fromMe": False, "participant": "5@lid"}
    data = {"messages": {"key": key, "message": {"conversation": words}, "messageTimestamp": int(time.time())}}
    return {"event": "messages.upsert", "sessionId": "provider-key-1", "data": data, **extra}


def add_chat(db, chat, approve=True):
    ref = ChatRef(ChatType.GROUP, (chat,))
    event = NormalizedMessage(WA, ref, f"first-{chat}", True, 1, MessageType.TEXT, None, "x")
    apply_event(db, event, time.time_ns() // 10**6)
    chat_id = db.scalar(text("SELECT max(id) FROM chats"))
    if approve:
        approve_chat(db, WA, chat_id, ChatForm(f"chat-{chat_id}", "school"))
    return chat_id


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def capture(write_engine, read_engine):
    with write_engine.begin() as connection:
        add_chat(connection, "1@g.us")
        add_chat(connection, "2@g.us", approve=False)
    return RawCapture(read_engine, Clock())


def read(capture, engine):
    with engine.connect() as connection:
        return [item.text for item in capture.read(connection)]


def test_capture_is_off_until_asked(capture, read_engine):
    capture.offer(payload(), [])
    assert read(capture, read_engine) == []


def test_capture_hides_the_providers_key(capture, read_engine):
    capture.start()
    capture.offer(payload(), [])
    [kept] = read(capture, read_engine)
    assert json.loads(kept)["sessionId"] == HIDDEN and "provider-key-1" not in kept and "private words" in kept
    assert "private" not in repr(capture._items)


@pytest.mark.parametrize(
    "bad",
    [
        payload("2@g.us"), payload("9@g.us"), {"event": "x"}, payload(quoted={"remoteJid": "2@g.us"}),
        payload(more=[{"remoteJid": 5}]), [],
    ],
)  # fmt: skip
def test_capture_takes_nothing_of_a_chat_that_is_not_approved(capture, read_engine, bad):
    capture.start()
    capture.offer(bad, [])
    assert read(capture, read_engine) == []


def test_capture_turns_itself_off(capture, read_engine):
    capture.start()
    for _ in range(MAX_ITEMS + 3):
        capture.offer(payload(), [])
    assert len(read(capture, read_engine)) == MAX_ITEMS and not capture.is_on
    capture.start()
    assert read(capture, read_engine) == [] and capture.is_on
    capture.offer(payload(), [])
    capture._clock.now += LISTEN_SECONDS
    assert not capture.is_on and read(capture, read_engine) == []


def test_captured_text_goes_when_the_chat_is_excluded(capture, write_engine, read_engine):
    capture.start()
    capture.offer(payload(), [])
    with write_engine.begin() as connection:
        exclude_chat(connection, WA, 1)
    assert read(capture, read_engine) == [] and capture._items == []


@pytest.mark.parametrize("action", ["revoke", "clear"])
def test_a_deletion_during_a_view_is_not_undone(capture, read_engine, monkeypatch, action):
    revoke = NormalizedRevoke(WA, ChatRef(ChatType.GROUP, ("1@g.us",)), "M1")
    capture.start()
    capture.offer(payload(), [])
    check = funcs_capture._are_approved

    def slow_check(connection, chat_ids):
        """The deletion comes in while the view asks the database."""
        capture.forget_revoked([revoke]) if action == "revoke" else capture.clear()
        return check(connection, chat_ids)

    monkeypatch.setattr(funcs_capture, "_are_approved", slow_check)
    assert read(capture, read_engine) == [] and capture._items == []
    capture.offer(payload(), [])
    assert capture._items == []


def test_the_webhook_feeds_the_capture_and_a_deletion_empties_it(settings, write_engine):
    with write_engine.begin() as connection:
        add_chat(connection, "1@g.us")
        save_secret(connection, SecretBox(settings.fernet_key), SecretName.WASENDER_WEBHOOK_SECRET, SECRET, 1)
    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:

        def post(body):
            assert client.post("/webhook/wasender", json=body, headers={"X-Webhook-Signature": SECRET}).status_code == 200

        app.state.capture.start()
        post(payload())
        post(payload(message_id="M2", words="answer", quotes="M1"))
        post(payload(message_id="M3", words="other"))
        assert len(app.state.capture._items) == 3
        post({"event": "messages.delete", "data": {"keys": [{"remoteJid": "1@g.us", "id": "M1", "fromMe": False}]}})
        [left] = app.state.capture._items
        assert "other" in left.text
        post(payload())  # the provider sends it once more
        assert len(app.state.capture._items) == 1


# --- firewall rules


def test_networks_are_read_and_written():
    found = parse_networks("192.0.3.7/32, 8.8.8.0/24\nAS64500 64501  8.8.8.9/24 2606:4700::/32")
    assert found == Networks(("192.0.3.7", "8.8.8.0/24", "2606:4700::/32"), (64500, 64501))
    assert parse_networks(str(found)) == found
    assert found.covers("8.8.8.200") and not found.covers("9.9.9.9") and not found.covers("junk")


@pytest.mark.parametrize(
    "entry",
    ["0.0.0.0/0", "8.0.0.0/7", "::/0", "10.0.0.0/8", "192.168.1.1", "127.0.0.1", "224.0.0.0/8", "AS0", "AS4294967295",
     "example.com", "2606:4700::1%})or(true", '1.1.1.1"}', "1.1.1.1/33"],
)  # fmt: skip
def test_networks_that_open_too_much_or_break_the_rule_are_refused(entry):
    with pytest.raises(BadNetwork):
        parse_networks(entry)


def test_the_rules():
    assert build_rule(Rule.AGENTS, parse_networks("8.8.8.0/24 1.1.1.1 AS64500"), "hub.example.com") == (
        '(starts_with(lower(http.host), "hub.example.com") and starts_with(http.request.uri.path, "/api/") '
        "and not ip.src in {8.8.8.0/24 1.1.1.1} and not ip.src.asnum in {64500})"
    )
    assert build_rule(Rule.WEBHOOKS, parse_networks("8.8.8.8"), "") == (
        '(starts_with(http.request.uri.path, "/webhook/") and not ip.src in {8.8.8.8})'
    )


@pytest.mark.parametrize("rule", list(Rule))
def test_an_empty_list_gives_no_rule(rule):
    """It would block everybody."""
    assert build_rule(rule, Networks(), "hub.example.com") == ""


def test_the_login_limit():
    """The free plan refuses a rule that looks at anything but the path."""
    path = 'starts_with(http.request.uri.path, "/admin/login")'
    assert login_limit(Plan.FREE, "hub.example.com") == f"({path})"
    assert login_limit(Plan.PAID, "hub.example.com") == f'(starts_with(lower(http.host), "hub.example.com") and {path})'
    assert login_limit(Plan.PAID, "") == f"({path})"


# --- library check


def pypi(version, status=200):
    return httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(status, json={"info": {"version": version}}))
    )


@pytest.mark.parametrize(
    ("version", "status", "found"),
    [("1.50.0", 200, "1.50.0"), ("2.0a1", 200, None), (5, 200, None), ("<b>", 200, None), ("1.0", 500, None)],
)
def test_pypi(version, status, found):
    assert asyncio.run(fetch_latest_version(pypi(version, status), "telethon")) == found


def test_a_new_version_is_told_once(write_engine, read_engine, monkeypatch):
    monkeypatch.setattr(funcs_updates, "version", lambda _: "1.46.0")
    sent, clock, client = [], Clock(), {}

    class Notifier:
        async def send(self, alert):
            sent.append(alert.message)
            return True

    async def main():
        queue = WriteQueue(write_engine, 10, 5)
        queue.start()
        clock.now = 1_800_010_800.0  # 10:00 in Israel
        for version, hours in (("1.46", 0), ("1.47.0", 1), ("1.47.0", 25), ("1.47.0", 25), ("1.48.0", 25)):
            clock.now += hours * 3600 - (3600 if hours == 25 else 0)
            await UpdateChecker(queue, read_engine, pypi(version), Notifier(), clock).tick()
            client[len(client)] = len(sent)
        await queue.stop()

    asyncio.run(main())
    assert list(client.values()) == [0, 0, 1, 1, 2] and "New: 1.48.0" in sent[1]
    with read_engine.connect() as connection:
        assert read_library(connection).is_outdated


# --- system


def test_sizes_and_compacting(settings, write_engine, read_engine, monkeypatch):
    with write_engine.begin() as connection:
        add_chat(connection, "1@g.us")
        connection.execute(messages.delete())
        rows = [{"chat_id": 1, "external_msg_id": str(n), "from_me": 1, "timestamp": 1, "msg_type": "text", "text": "x" * 2000}
                for n in range(500)]  # fmt: skip
        connection.execute(messages.insert(), rows)
        connection.execute(messages.delete())
    with read_engine.connect() as connection:
        size = read_size(connection, settings.database_path)
    assert size.free_bytes > 500_000 and {"messages", "chats"} <= {table.name for table in size.tables}

    async def main(job):
        queue = WriteQueue(write_engine, 10, 5)
        queue.start()
        try:
            return await queue.execute_exclusive("compact", job)
        finally:
            await queue.stop()

    assert asyncio.run(main(lambda engine: compact(engine, settings.database_path))) >= 0
    with read_engine.connect() as connection:
        assert read_size(connection, settings.database_path).free_bytes == 0
        assert connection.scalar(select(text("count(*)")).select_from(text("chats"))) == 1
    monkeypatch.setattr(funcs_system.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 5}))
    with pytest.raises(NoRoom):
        asyncio.run(main(lambda engine: compact(engine, settings.database_path)))


def test_step_times():
    steps = StepTimes()
    assert steps.medians() == {"auth": None, "db": None, "render": None}
    for value in (1, 2, 9):
        steps.add(f"db;dur={value}.0, render;dur=0.5, auth;dur=3.0, other;dur=1")
    assert steps.medians() == {"auth": 3.0, "db": 2.0, "render": 0.5}


def test_every_format_fits_what_is_stored(db):
    save_setting(db, SettingName.WAF_AGENTS, str(parse_networks("8.8.8.0/24 AS64500 2606:4700::/32")), 1)
    save_setting(db, SettingName.WAF_AGENTS, "", 1)
    assert read_settings(db)[SettingName.WAF_AGENTS] == ""
