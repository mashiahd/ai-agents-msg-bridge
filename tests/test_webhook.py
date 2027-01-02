"""The WhatsApp webhook from the outside, through the real app."""

import json
import time

import httpx2
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import create_app
from functions.funcs_chats import ChatForm, approve_chat
from functions.funcs_crypto import SecretBox
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, save_setting
from functions.funcs_writer import QueueFull
from models.events import Platform
from models.tables import chats, messages

URL = "/webhook/wasender"
SECRET = "webhook-secret-123456"
GROUP = "111-222@g.us"


def payload(message_id="m1", text="private words", chat=GROUP, **key):
    return {
        "event": "messages.upsert",
        "timestamp": int(time.time()),
        "data": {
            "messages": {
                "key": {"id": message_id, "fromMe": False, "remoteJid": chat, "participant": "555@lid", **key},
                "pushName": "Ronit",
                "messageBody": text,
                "message": {"conversation": text},
            }
        },
    }


class FakeWasender:
    """Answers group lookups."""

    def __init__(self):
        self.calls = []
        self.answers = [httpx2.Response(200, json={"success": True, "data": {"jid": GROUP, "subject": "כיתה ב"}})]

    def __call__(self, request):
        self.calls.append((str(request.url), request.headers.get("Authorization")))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture
def wasender(monkeypatch):
    monkeypatch.setattr("integrations.integration_wasender.RETRY_PAUSES", (0, 0))
    return FakeWasender()


@pytest.fixture
def secrets(settings, write_engine):
    box = SecretBox(settings.fernet_key)

    def save(name, value):
        with write_engine.begin() as connection:
            save_secret(connection, box, name, value, now=1)

    save(SecretName.WASENDER_WEBHOOK_SECRET, SECRET)
    return save


@pytest.fixture
def hub(settings, database, wasender):
    app = create_app(settings, http_transport=httpx2.MockTransport(wasender))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client


def send(client, body, signature=SECRET):
    headers = {} if signature is None else {"X-Webhook-Signature": signature}
    content = body if isinstance(body, bytes) else json.dumps(body)
    return client.post(URL, content=content, headers={"Content-Type": "application/json", **headers})


def wait_for(engine, query, expected):
    for _ in range(100):
        with engine.connect() as connection:
            value = connection.scalar(query)
        if value == expected:
            return
        time.sleep(0.02)
    pytest.fail(f"expected {expected!r}, got {value!r}")


COUNT_CHATS = select(func.count()).select_from(chats)
COUNT_MESSAGES = select(func.count()).select_from(messages)


def test_message_from_an_approved_chat_is_stored(hub, secrets, read_engine, write_engine):
    assert send(hub, payload()).status_code == 200
    wait_for(read_engine, COUNT_CHATS, 1)
    with write_engine.begin() as connection:
        approve_chat(connection, Platform.WHATSAPP, connection.scalar(select(chats.c.id)), ChatForm("kita", "school"))
    assert send(hub, payload("m2")).status_code == 200
    wait_for(read_engine, select(messages.c.text), "private words")


@pytest.mark.parametrize("signature", [None, "", "wrong", SECRET + "x", "סוד"])
def test_bad_signature_is_refused_and_nothing_is_queued(hub, secrets, read_engine, signature, monkeypatch):
    monkeypatch.setattr(hub.app.state.write_queue, "enqueue", lambda *_: pytest.fail("queued"))
    header = signature.encode() if signature else signature
    assert send(hub, payload(), header).status_code == 401


def test_without_a_stored_secret_everything_is_refused(hub):
    assert send(hub, payload(), "").status_code == 401
    assert send(hub, payload(), None).status_code == 401


def test_unreadable_secret_asks_the_sender_to_retry(hub, write_engine):
    other_key = SecretBox(Fernet.generate_key().decode())
    with write_engine.begin() as connection:
        save_secret(connection, other_key, SecretName.WASENDER_WEBHOOK_SECRET, SECRET, now=1)
    assert send(hub, payload()).status_code == 503


def test_unknown_provider_is_not_public(hub):
    assert hub.post("/webhook/other").status_code in (403, 404)


def test_broken_json_is_refused(hub, secrets):
    assert send(hub, b"{nope").status_code == 400


def test_odd_but_valid_json_is_accepted_and_ignored(hub, secrets):
    for body in ([], None, {"event": "session.status"}, {"event": "messages.upsert", "data": 5}):
        assert send(hub, body).status_code == 200


def test_oversized_body_is_refused(hub, secrets):
    assert send(hub, b'"' + b"x" * (5 * 1024 * 1024) + b'"').status_code == 413


def test_full_queue_asks_the_sender_to_retry(hub, secrets, monkeypatch):
    def full(*_):
        raise QueueFull

    monkeypatch.setattr(hub.app.state.write_queue, "enqueue", full)
    assert send(hub, payload()).status_code == 503


def test_group_name_is_looked_up_once(hub, secrets, read_engine, wasender):
    secrets(SecretName.WASENDER_API_KEY, "api-key-1234567890")
    send(hub, payload())
    wait_for(read_engine, select(chats.c.title), "כיתה ב")
    send(hub, payload("m2"))
    wait_for(read_engine, select(chats.c.seen_count), 2)
    assert wasender.calls == [
        (f"https://www.wasenderapi.com/api/groups/{GROUP}/metadata", "Bearer api-key-1234567890")
    ]


def test_group_lookup_retries_and_then_gives_up_quietly(hub, secrets, read_engine, wasender):
    secrets(SecretName.WASENDER_API_KEY, "api-key-1234567890")
    wasender.answers = [httpx2.Response(500)]
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    for _ in range(100):
        if len(wasender.calls) == 3:
            break
        time.sleep(0.02)
    assert len(wasender.calls) == 3
    assert send(hub, payload("m2")).status_code == 200


def test_no_api_key_means_no_outbound_call(hub, secrets, read_engine, wasender):
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    assert wasender.calls == []


def test_log_holds_no_content_names_or_numbers(hub, secrets, settings, read_engine, wasender):
    secrets(SecretName.WASENDER_API_KEY, "api-key-1234567890")
    send(hub, payload(participantPn="972500000001@s.whatsapp.net"))
    send(hub, payload(), "wrong")
    wait_for(read_engine, select(chats.c.title), "כיתה ב")
    log = "".join(path.read_text() for path in settings.log_dir.iterdir())
    for private in ("private words", "Ronit", "972500000001", GROUP, "כיתה", SECRET, "api-key"):
        assert private not in log
    assert "bad webhook signature" in log


# --- the test button of the provider

TEST_EVENT = {"event": "webhook.test", "timestamp": 1, "sessionId": "session-key-to-hide", "data": {"message": "private words", "test": True}}


def both_pages(hub):
    return [" ".join(hub.get(path).text.split()) for path in ("/admin/home", "/admin/whatsapp/provider")]


def test_the_test_of_the_provider_is_shown(hub, secrets, read_engine, caplog):
    for html in both_pages(hub):
        assert 'data-testid="webhook-tested"' not in html
    assert send(hub, TEST_EVENT).status_code == 200
    for _ in range(100):
        if 'data-testid="webhook-tested"' in both_pages(hub)[0]:
            break
        time.sleep(0.02)
    for html in both_pages(hub):
        assert 'data-testid="webhook-tested"' in html and "private words" not in html and "session-key-to-hide" not in html
    assert 'data-testid="webhook-tested"' in hub.get("/admin/home/live").text
    wait_for(read_engine, COUNT_CHATS, 0)
    assert "session-key-to-hide" not in caplog.text and "private words" not in caplog.text


def test_a_real_message_makes_the_test_old_news_on_home(hub, secrets, write_engine, read_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.WASENDER_TESTED_AT, str(int(time.time()) - 60), 1)
    assert 'data-testid="webhook-tested"' in both_pages(hub)[0]
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    home, provider = both_pages(hub)
    assert 'data-testid="webhook-tested"' not in home and 'data-testid="webhook-tested"' in provider


def test_a_wrong_secret_is_shown_without_writing_anything(hub, secrets, monkeypatch):
    monkeypatch.setattr(hub.app.state.write_queue, "enqueue", lambda *_: pytest.fail("queued"))
    assert send(hub, TEST_EVENT, "wrong-secret-value").status_code == 401
    for html in both_pages(hub):
        assert 'data-testid="webhook-refused"' in html and "wrong-secret-value" not in html


def test_strangers_do_not_worry_an_admin_whose_messages_arrive(hub, secrets, read_engine):
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    send(hub, TEST_EVENT, "wrong-secret-value")
    home, provider = both_pages(hub)
    assert 'data-testid="webhook-refused"' not in home and 'data-testid="webhook-refused"' in provider


def test_nothing_arrived_yet_says_what_to_do(hub, secrets, write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PUBLIC_HOST, "hub.example.com", 1)
    provider = both_pages(hub)[1]
    assert 'data-testid="webhook-waiting"' in provider and "https://hub.example.com/webhook/wasender" in provider


@pytest.mark.parametrize("path", ["secret", "secret/remove"])
def test_another_secret_makes_the_old_test_worthless(hub, secrets, write_engine, path):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.WASENDER_TESTED_AT, str(int(time.time()) - 60), 1)
    form = {"name": "wasender_webhook_secret", "value": "another-secret-456"}
    headers = {"Origin": "http://127.0.0.1:8000"}
    assert hub.post(f"/admin/whatsapp/provider/{path}", data=form, headers=headers, follow_redirects=False).status_code == 303
    for html in both_pages(hub):
        assert 'data-testid="webhook-tested"' not in html
    send(hub, TEST_EVENT, "webhook-secret-123456")
    assert 'data-testid="webhook-refused"' in both_pages(hub)[0]


def test_a_secret_that_stopped_working_is_shown_although_messages_came_before(hub, secrets, read_engine):
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    time.sleep(1.1)  # the secret is changed after the last message
    secrets(SecretName.WASENDER_API_KEY, "only the webhook secret counts")
    form = {"name": "wasender_webhook_secret", "value": "another-secret-456"}
    hub.post("/admin/whatsapp/provider/secret", data=form, headers={"Origin": "http://127.0.0.1:8000"})
    send(hub, payload())
    assert 'data-testid="webhook-refused"' in both_pages(hub)[0]


def test_a_group_without_a_name_gets_one_when_the_key_is_saved(hub, secrets, read_engine, wasender):
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    assert wasender.calls == []
    form = {"name": "wasender_api_key", "value": "api-key-1234567890"}
    hub.post("/admin/whatsapp/provider/secret", data=form, headers={"Origin": "http://127.0.0.1:8000"})
    wait_for(read_engine, select(chats.c.title), "כיתה ב")


def test_a_missing_group_name_is_asked_for_again_but_not_all_the_time(hub, secrets, read_engine, wasender):
    send(hub, payload())
    wait_for(read_engine, COUNT_CHATS, 1)
    secrets(SecretName.WASENDER_API_KEY, "api-key-1234567890")
    wasender.answers = [httpx2.Response(404)]
    hub.app.state.inbox._asked.clear()  # an hour later
    for number in range(2, 6):
        send(hub, payload(f"m{number}"))
    wait_for(read_engine, select(chats.c.seen_count), 5)
    time.sleep(0.2)
    assert len(wasender.calls) == 1
