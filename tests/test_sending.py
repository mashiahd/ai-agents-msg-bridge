"""Agents that write to people: only where allowed, only to the chat behind the alias, never twice."""

import asyncio
import dataclasses
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update
from test_api import FORM, add_chat, now_ms
from waiting import wait_for

from app import create_app
from functions import funcs_sending
from functions.funcs_agents import create_agent, get_agent, rotate_key, set_agent_active, update_agent
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat
from functions.funcs_crypto import SecretBox
from functions.funcs_retention import purge_messages
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_sending import MAX_TEXT, SENDS_PER_MINUTE, SendRefused, SendStatus, reserve
from functions.funcs_whatsapp import WasenderAccount
from integrations import integration_wasender
from integrations.integration_wasender import send as send_text
from models.delivery import Delivery, DeliveryResult
from models.events import Platform
from models.tables import ai_agents, chat_identities, chats, sent_messages

WA = Platform.WHATSAPP
TEXT = "Invented: see you at five"
SENDER_FORM = dataclasses.replace(FORM, max_sends_per_day="10")
API_KEY = "wasender-k3y-abcd"


def allow(connection, alias, allowed=True, category="school"):
    chat_id = connection.scalar(select(chats.c.id).where(chats.c.alias == alias))
    approve_chat(connection, WA, chat_id, ChatForm(alias, category, "", "3", allowed))
    return chat_id


def set_ids(connection, chat_id, chat_type, ids):
    """Give a chat these platform ids and no others."""
    connection.execute(chat_identities.delete().where(chat_identities.c.chat_id == chat_id))
    connection.execute(update(chats).where(chats.c.id == chat_id).values(chat_type=chat_type))
    for value in ids:
        connection.execute(insert(chat_identities).values(platform="whatsapp", external_id=value, chat_id=chat_id))


class World:
    """The real app with a provider that only writes down what it was asked."""

    def __init__(self, client, engine, key, agent_id):
        self.client, self.engine, self.key, self.agent_id = client, engine, key, agent_id
        self.sent, self.answer = [], Delivery(DeliveryResult.ACCEPTED, "100")
        client.app.state.sender._deliver = self.deliver

    async def deliver(self, account, to, text):
        assert account == WasenderAccount(API_KEY)
        self.sent.append((to, text))
        return self.answer

    def post(self, alias="kita", platform="whatsapp", key=None, **body):
        body = {"text": TEXT} | body
        url = f"/api/{platform}/chats/{alias}/messages"
        return self.client.post(url, json=body, headers={"X-API-Key": key or self.key})

    def change(self, job):
        with self.engine.begin() as connection:
            return job(connection)

    def rows(self):
        with self.engine.connect() as connection:
            return connection.execute(select(sent_messages).order_by(sent_messages.c.id)).all()


@pytest.fixture
def world(prod, write_engine):
    with write_engine.begin() as connection:
        for alias, category, platform in (("kita", "school", WA), ("quiet", "school", WA), ("work", "office", WA),
                                          ("gone", "school", WA), ("tele", "school", Platform.TELEGRAM)):  # fmt: skip
            add_chat(connection, alias, category, platform)
        set_ids(connection, allow(connection, "kita"), "group", ["120363000000000001@g.us"])
        allow(connection, "work", category="office")
        exclude_chat(connection, WA, allow(connection, "gone"))
        agent_id, key = create_agent(connection, SENDER_FORM, 1)
        save_secret(connection, SecretBox(prod.fernet_key), SecretName.WASENDER_API_KEY, API_KEY, 1)
    app = create_app(prod)
    with TestClient(app, base_url="https://hub.example", raise_server_exceptions=False, client=("192.0.2.10", 1)) as client:
        yield World(client, write_engine, key.value, agent_id)


def test_a_message_goes_to_the_chat_behind_the_alias(world):
    done = world.post(request_id="r-1")
    assert (done.status_code, done.json()) == (202, {"id": 1, "status": "accepted", "repeated": False})
    assert world.sent == [("120363000000000001@g.us", TEXT)]
    [row] = world.rows()
    assert (row.status, row.provider_msg_id, row.agent_id) == ("accepted", "100", world.agent_id)


@pytest.mark.parametrize("alias", ["work", "gone", "nope", "120363000000000001@g.us", "%2B972500000001"])
def test_a_chat_out_of_scope_looks_like_not_there(world, alias):
    answers = {world.post(alias).text, world.post("nope").text}
    assert world.post(alias).status_code == 404 and len(answers) == 1
    assert world.sent == [] and world.rows() == []


def test_both_switches_must_be_on(world):
    assert world.post("quiet").status_code == 403  # the chat was never opened for sending
    world.change(lambda c: update_agent(c, world.agent_id, FORM))
    assert world.post().status_code == 403  # a new agent may only read
    assert world.sent == [] and world.rows() == []


def test_nobody_may_send_until_the_admin_says_so(world):
    def new(connection):
        agent, key = create_agent(connection, dataclasses.replace(FORM, slug="fresh"), 1)
        return connection.execute(select(ai_agents).where(ai_agents.c.id == agent)).one(), key.value

    row, key = world.change(new)
    assert row.max_sends_per_day == 0 and world.post(key=key).status_code == 403
    assert world.change(lambda c: c.scalar(select(chats.c.allow_sending).where(chats.c.alias == "quiet"))) == 0


def test_closing_a_chat_or_an_agent_works_at_once(world):
    assert world.post().status_code == 202
    world.change(lambda c: allow(c, "kita", False))
    assert world.post().status_code == 403
    world.change(lambda c: allow(c, "kita"))
    world.change(lambda c: set_agent_active(c, world.agent_id, False))
    assert world.post().status_code == 401
    assert len(world.sent) == 1


def test_excluding_a_chat_closes_sending_for_good(world):
    chat_id = world.change(lambda c: allow(c, "kita"))
    world.change(lambda c: exclude_chat(c, WA, chat_id))
    assert world.change(lambda c: c.scalar(select(chats.c.allow_sending).where(chats.c.id == chat_id))) == 0


def test_telegram_is_refused_and_can_never_be_opened(world):
    assert world.post("tele", "telegram").status_code == 422

    def open_it(connection):
        chat_id = connection.scalar(select(chats.c.id).where(chats.c.alias == "tele"))
        approve_chat(connection, Platform.TELEGRAM, chat_id, ChatForm("tele", "school", "", "3", True))
        return connection.scalar(select(chats.c.allow_sending).where(chats.c.id == chat_id))

    assert world.change(open_it) == 0


@pytest.mark.parametrize(
    "body",
    [{"text": ""}, {"text": " \n"}, {"text": "x" * (MAX_TEXT + 1)}, {"text": "a\x00b"}, {"text": None}, {"text": 5},
     {"request_id": ""}, {"request_id": "a b"}, {"request_id": "x" * 65}, {"requestId": "a"}, {"to": "+972500000009"}],
)  # fmt: skip
def test_bad_input_is_refused_and_never_repaired(world, body):
    assert world.post(**body).status_code == 422
    assert world.sent == []


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"text": "a\\ud800"}', 422), (b'{"txt": "private \\ud800"}', 422), (b'{"\\ud800": 1}', 422),
        (b'{"text": NaN}', 422), (b'{"text": ["private"]}', 422), (b'{"message": "private"}', 422),
        (b"[" * 5000 + b"]" * 5000, 422), (b"private", 422), (b"", 422), (b'"private"', 422), (b"\xff", 422),
        (b'{"x": [' + b"1," * 100_000 + b"1]}", 413),
    ],
)  # fmt: skip
def test_odd_json_gets_a_short_answer_without_what_was_sent(world, body, status):
    headers = {"X-API-Key": world.key, "Content-Type": "application/json"}
    done = world.client.post("/api/whatsapp/chats/kita/messages", content=body, headers=headers)
    assert done.status_code == status and world.sent == []
    assert "private" not in done.text and len(done.text) < 300 and isinstance(done.json()["detail"], str)


def test_the_text_travels_as_written(world):
    text = "שלום  \"דנה\" 👋\n\n*bold* <b>&"
    world.post(text=text)
    assert world.sent[0][1] == text


def test_the_same_request_is_sent_once(world):
    first, again = world.post(request_id="same"), world.post(request_id="same")
    assert first.json() == {"id": 1, "status": "accepted", "repeated": False}
    assert again.json() == {"id": 1, "status": "accepted", "repeated": True} and again.status_code == 202
    assert len(world.sent) == 1
    world.change(lambda c: allow(c, "quiet"))
    assert world.post("quiet", request_id="same").status_code == 422


@pytest.mark.parametrize(
    ("result", "status", "stored"),
    [
        (DeliveryResult.REFUSED, 502, "failed"),
        (DeliveryResult.UNREACHABLE, 503, "failed"),
        (DeliveryResult.BUSY, 429, "failed"),
        (DeliveryResult.UNKNOWN, 504, "unknown"),
    ],
)
def test_what_a_failure_means(world, result, status, stored):
    world.answer = Delivery(result, retry_after=7 if result is DeliveryResult.BUSY else None)
    failed = world.post(request_id="r")
    assert failed.status_code == status and world.rows()[0].status == stored
    assert failed.headers.get("Retry-After") == ("7" if status == 429 else None)
    world.answer = Delivery(DeliveryResult.ACCEPTED)
    again = world.post(request_id="r")
    # only what surely did not go out may be tried again
    assert (again.status_code, len(world.sent)) == ((409, 1) if stored == "unknown" else (202, 2))


def test_a_crash_while_sending_counts_as_maybe_sent(world):
    world.post(request_id="r")
    world.change(lambda c: c.execute(update(sent_messages).values(status=SendStatus.SENDING.value)))
    assert world.post(request_id="r").status_code == 409 and len(world.sent) == 1


def test_the_minute_limit(world):
    for _ in range(SENDS_PER_MINUTE):
        assert world.post().status_code == 202
    refused = world.post()
    assert refused.status_code == 429 and 1 <= int(refused.headers["Retry-After"]) <= 61
    assert len(world.sent) == SENDS_PER_MINUTE


def test_the_daily_limit_counts_what_may_have_been_sent(world):
    world.change(lambda c: update_agent(c, world.agent_id, dataclasses.replace(FORM, max_sends_per_day="3")))
    for result in (DeliveryResult.ACCEPTED, DeliveryResult.UNKNOWN, DeliveryResult.REFUSED, DeliveryResult.ACCEPTED):
        world.answer = Delivery(result)
        world.post()
    world.change(lambda c: c.execute(update(sent_messages).values(sent_at=sent_messages.c.sent_at - 3_600_000)))
    refused = world.post()
    assert refused.status_code == 429 and 80_000 < int(refused.headers["Retry-After"]) <= 86_400
    world.change(lambda c: c.execute(update(sent_messages).values(sent_at=sent_messages.c.sent_at - 86_400_000)))
    assert world.post().status_code == 202


def test_without_an_api_key_nothing_is_sent(world):
    world.change(lambda c: c.exec_driver_sql("DELETE FROM secrets"))
    assert world.post().status_code == 503 and world.sent == []


@pytest.mark.parametrize(
    ("kind", "ids", "to"),
    [
        ("private", ["972500000001@s.whatsapp.net", "111@lid"], "+972500000001"),
        ("private", ["111@lid"], "111@lid"),
        ("private", ["972500000001@s.whatsapp.net", "972500000002@s.whatsapp.net", "111@lid"], "111@lid"),
        ("private", ["972500000001@s.whatsapp.net", "972500000002@s.whatsapp.net"], None),
        ("private", ["972500000001@s.whatsapp.net", "111@lid", "222@lid"], None),  # the number moved to somebody else
        ("private", ["x@s.whatsapp.net"], None),
        ("group", ["120363000000000009@g.us"], "120363000000000009@g.us"),
        ("group", ["972500000001@s.whatsapp.net"], None),
    ],
)
def test_the_address_is_clear_or_nothing_is_sent(world, kind, ids, to):
    world.change(lambda c: set_ids(c, allow(c, "kita"), kind, ids))
    assert world.post().status_code == (202 if to else 409)
    assert world.sent == ([(to, TEXT)] if to else [])


def test_the_log_and_the_table_hold_no_text_and_no_number(world, prod):
    world.change(lambda c: set_ids(c, allow(c, "kita"), "private", ["972500000001@s.whatsapp.net"]))
    world.post()
    log = "".join(path.read_text() for path in prod.log_dir.iterdir())
    assert "of agent" in log
    for secret in (TEXT, "972500000001", API_KEY):
        assert secret not in log and secret not in repr(world.rows())


def test_an_agent_learns_what_it_may_do(world):
    headers = {"X-API-Key": world.key}
    listed = {c["alias"]: c["can_send"] for c in world.client.get("/api/chats", headers=headers).json()["chats"]}
    assert listed == {"kita": True, "quiet": False}
    assert "sending" in world.client.get("/api/context", headers=headers).json()
    world.change(lambda c: update_agent(c, world.agent_id, FORM))
    assert "sending" not in world.client.get("/api/context", headers=headers).json()
    assert not any(c["can_send"] for c in world.client.get("/api/chats", headers=headers).json()["chats"])


def test_old_entries_are_deleted(world):
    world.post()
    world.change(lambda c: purge_messages(c, now_ms() + 29 * 86_400_000))
    assert len(world.rows()) == 1
    world.change(lambda c: purge_messages(c, now_ms() + 31 * 86_400_000))
    assert world.rows() == []


def test_waiting_ends_and_one_agent_cannot_fill_the_line(world, monkeypatch):
    monkeypatch.setattr(funcs_sending, "MAX_WAIT_SECONDS", 0.3)
    free = threading.Event()

    async def slow(api_key, to, text):
        await asyncio.to_thread(free.wait, 5)
        return Delivery(DeliveryResult.ACCEPTED)

    world.client.app.state.sender._deliver = slow
    with ThreadPoolExecutor() as pool:
        first = pool.submit(world.post)
        wait_for(lambda: world.rows())
        waiting = [pool.submit(world.post) for _ in range(5)]
        answers = sorted(done.result().status_code for done in waiting)
        free.set()
        assert first.result().status_code == 202
    assert answers == [429] * 3 + [503] * 2
    assert len(world.rows()) == 1  # nothing goes out after its sender gave up


def test_a_waiting_message_does_not_go_out_after_the_key_was_changed(world):
    agent = world.change(lambda c: get_agent(c, world.agent_id))
    world.change(lambda c: rotate_key(c, world.agent_id, 2))
    with pytest.raises(SendRefused):
        world.change(lambda c: reserve(c, agent, "kita", None, now_ms()))
    assert world.rows() == []


# --- the provider's library


def test_a_slow_answer_has_a_total_limit(monkeypatch):
    monkeypatch.setattr(integration_wasender, "SEND_TIMEOUT", 0.2)

    class Drip(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.05)
                yield b" "

    started = time.monotonic()
    delivery, _ = call(httpx.Response(200, stream=Drip()))
    assert delivery.result is DeliveryResult.UNKNOWN and time.monotonic() - started < 2


async def _call(answer):
    asked = []

    def handle(request):
        asked.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return await send_text(API_KEY, "+972500000001", TEXT, httpx.MockTransport(handle)), asked


def call(answer):
    return asyncio.run(_call(answer))


def test_what_the_library_sends():
    body = {"success": True, "data": {"msgId": 100000, "jid": "+972500000001", "status": "in_progress"}}
    delivery, [request] = call(httpx.Response(200, json=body))
    assert delivery == Delivery(DeliveryResult.ACCEPTED, "100000")
    assert (request.method, str(request.url)) == ("POST", "https://www.wasenderapi.com/api/send-message")
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    sent = json.loads(request.content)
    assert (sent["to"], sent["text"]) == ("+972500000001", TEXT)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(200, json={"success": True, "data": {"msgId": 7, "jid": "x", "status": "new-word"}}),
         Delivery(DeliveryResult.ACCEPTED, "7")),
        (httpx.Response(200, json={"success": False, "message": "no"}), Delivery(DeliveryResult.REFUSED)),
        (httpx.Response(200, text="<html>"), Delivery(DeliveryResult.UNKNOWN)),
        (httpx.Response(200, json=["odd"]), Delivery(DeliveryResult.UNKNOWN)),
        (httpx.Response(401, json={"message": "bad key"}), Delivery(DeliveryResult.REFUSED)),
        (httpx.Response(302, headers={"Location": "https://evil.example/"}), Delivery(DeliveryResult.REFUSED)),
        (httpx.Response(429, json={"message": "slow", "retry_after": 60}), Delivery(DeliveryResult.BUSY, None, 60)),
        (httpx.Response(429, json={"message": "slow", "retry_after": "soon"}), Delivery(DeliveryResult.BUSY)),
        (httpx.Response(408, json={"message": "late"}), Delivery(DeliveryResult.UNKNOWN)),
        (httpx.Response(500, json={"message": "oops"}), Delivery(DeliveryResult.UNKNOWN)),
        (httpx.ConnectError("no route"), Delivery(DeliveryResult.UNREACHABLE)),
        (httpx.ReadTimeout("slow"), Delivery(DeliveryResult.UNKNOWN)),
        (httpx.RemoteProtocolError("cut"), Delivery(DeliveryResult.UNKNOWN)),
    ],
)  # fmt: skip
def test_every_answer_is_understood_and_nothing_is_tried_twice(answer, expected):
    delivery, asked = call(answer)
    assert delivery == expected and len(asked) == 1
