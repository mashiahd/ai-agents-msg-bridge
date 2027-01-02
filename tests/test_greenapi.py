"""GREEN-API through the real app: set up with one button, receive, read, send, switch and remove. Its servers are invented."""

import asyncio
import json
import logging
import time
from html import unescape

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_adapter_greenapi import GROUP, LINK, SECRET_TEXT, file, payload, reply, text
from test_webhook import COUNT_CHATS, COUNT_MESSAGES, wait_for

from app import create_app
from functions.funcs_agents import AgentForm, create_agent
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat
from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_secrets import SecretName, read_secret, save_secret
from functions.funcs_settings import SettingName, read_settings, save_setting
from integrations import integration_greenapi as green
from integrations.integration_greenapi import GreenAccount, chat_address
from integrations.integration_greenapi import send as send_text
from models.alerts import Alert, Channel, SendResult, Severity, Source
from models.delivery import Delivery, DeliveryResult
from models.events import Platform
from models.tables import chats, messages

PAGE = "/admin/whatsapp/provider"
TOKEN = "d75b3a66374942c5b3c019c698abc2067e151558acbd451234"
ACCOUNT = {"api_url": "https://7103.api.greenapi.com", "instance": "7103000001", "token": TOKEN}
BASE = "https://7103.api.greenapi.com/waInstance7103000001"
FRESH = "https://sw-media.storage.yandexcloud.net/1101000001/fresh.pdf"
SAME = {"Sec-Fetch-Site": "same-origin"}


class FakeGreen:
    """Their server. `answers`: what a method gives instead of success."""

    def __init__(self):
        self.calls, self.answers = [], {}

    def __call__(self, request):
        method, token = request.url.path.split("/")[2:4]
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, body))
        assert str(request.url) == f"{BASE}/{method}/{TOKEN}" and token == TOKEN
        good = {
            "setSettings": {"saveSettings": True}, "getStateInstance": {"stateInstance": "authorized"},
            "getGroupData": {"subject": "Parents"}, "sendMessage": {"idMessage": "3EB0"}, "downloadFile": {"downloadUrl": FRESH},
        }  # fmt: skip
        answer = self.answers.get(method, good[method])
        if isinstance(answer, type):
            raise answer(f"failed for {request.url}", request=request)
        return httpx2.Response(answer) if isinstance(answer, int) else httpx2.Response(200, json=answer)

    def of(self, method):
        return [body for name, body in self.calls if name == method]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(green, "RETRY_PAUSES", (0, 0))
    return FakeGreen()


@pytest.fixture
def hub(settings, database, server, write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PUBLIC_HOST, "hub.example.com", 1)
    app = create_app(settings, http_transport=httpx2.MockTransport(server))
    with TestClient(app, base_url="http://127.0.0.1:8000", follow_redirects=False) as client:
        yield client


@pytest.fixture
def stored(read_engine, settings):
    def read(name):
        with read_engine.connect() as connection:
            if isinstance(name, SecretName):
                return read_secret(connection, SecretBox(settings.fernet_key), name)
            return read_settings(connection).get(name)

    return read


def post(hub, path, **data):
    return hub.post(f"{PAGE}{path}", data=data, headers=SAME)


def save(hub, **changes):
    return post(hub, "/greenapi", **ACCOUNT | changes)


def page(hub, lang="en", query="?provider=greenapi"):
    response = hub.get(PAGE + query, headers={"cookie": f"lang={lang}"})
    assert response.status_code == 200
    return unescape(response.text)


@pytest.fixture
def connected(hub, stored):
    """Set up through the page. Returns how GREEN-API delivers."""
    assert save(hub).status_code == 303
    assert post(hub, "/greenapi/connect").headers["location"].endswith("done=green_set_up")
    secret = stored(SecretName.GREENAPI_WEBHOOK_SECRET)

    def deliver(body, authorization=f"Bearer {secret}"):
        headers = {b"Authorization": authorization} if authorization is not None else {}
        return hub.post("/webhook/greenapi", content=json.dumps(body), headers={"Content-Type": "application/json", **headers})

    return deliver


def approve(write_engine, name="class"):
    with write_engine.begin() as connection:
        chat_id = connection.scalar(select(func.max(chats.c.id)))
        approve_chat(connection, Platform.WHATSAPP, chat_id, ChatForm(name, "school", "", "3", True))
    return chat_id


# --- setting up


def test_one_button_sets_up_their_side(hub, server, stored):
    save(hub)
    post(hub, "/greenapi/connect")
    [body] = server.of("setSettings")
    secret = stored(SecretName.GREENAPI_WEBHOOK_SECRET)
    assert len(secret) >= 40 and body.pop("webhookUrlToken") == f"Bearer {secret}"
    assert body.pop("webhookUrl") == "https://hub.example.com/webhook/greenapi"
    assert set(body.values()) == {"yes"} and {"incomingWebhook", "outgoingMessageWebhook", "editedMessageWebhook", "deletedMessageWebhook", "stateWebhook"} <= body.keys()
    assert stored(SettingName.WHATSAPP_PROVIDER) == "greenapi"  # nothing else could send
    post(hub, "/greenapi/connect")
    assert stored(SecretName.GREENAPI_WEBHOOK_SECRET) == secret  # what they have stays valid


def test_the_key_is_never_shown_or_logged(hub, server, connected, caplog, settings):
    caplog.set_level(logging.DEBUG)
    server.answers = {"getStateInstance": httpx2.ConnectError, "setSettings": 401}
    shown = [page(hub), post(hub, "/greenapi/check").text, post(hub, "/greenapi/connect").text, save(hub, instance="x").text]
    logs = caplog.text + "".join(path.read_text(encoding="utf-8") for path in settings.log_dir.iterdir())
    assert all(TOKEN not in html for html in shown) and TOKEN not in logs
    assert "ends in 1234" in shown[0]


@pytest.mark.parametrize(
    ("field", "value"),
    [("api_url", "https://evil.example.com"), ("api_url", "http://7103.api.greenapi.com"), ("api_url", "https://greenapi.com.evil.test"),
     ("api_url", "https://evilgreenapi.com"), ("api_url", "https://x@api.greenapi.com"), ("api_url", ""), ("instance", "12a"), ("instance", ""),
     ("token", "short"), ("token", "a/../b" * 5), ("token", "")],
)  # fmt: skip
def test_a_wrong_value_is_refused(hub, stored, field, value):
    response = save(hub, **{field: value})
    assert response.status_code == 422 and translator(Language.EN)(f"green.account.{field}_bad") in unescape(response.text)
    assert stored(SecretName.GREENAPI_TOKEN) is None and stored(SettingName.GREENAPI_URL) is None


def test_an_empty_key_keeps_the_stored_one_but_not_for_another_account(hub, stored):
    save(hub)
    assert save(hub, token="", api_url="https://api.green-api.com/").status_code == 303
    assert stored(SecretName.GREENAPI_TOKEN) == TOKEN and stored(SettingName.GREENAPI_URL) == "https://api.green-api.com"
    assert save(hub, token="", instance="7103000002").status_code == 422
    assert stored(SettingName.GREENAPI_INSTANCE) == "7103000001"


@pytest.mark.parametrize(("answer", "problem"), [(401, "refused"), (400, "not_ready"), (429, "busy"), (502, "unreachable"),
                                                 (httpx2.ConnectError, "unreachable"), ({"saveSettings": False}, "refused")])  # fmt: skip
def test_a_failed_connect_leaves_nothing_half_done(hub, server, stored, answer, problem):
    save(hub)
    server.answers["setSettings"] = answer
    response = post(hub, "/greenapi/connect")
    assert response.status_code == 502 and translator(Language.EN)(f"green.problem.{problem}") in unescape(response.text)
    assert stored(SecretName.GREENAPI_WEBHOOK_SECRET) is None and stored(SettingName.WHATSAPP_PROVIDER) is None


@pytest.mark.parametrize("language", list(Language))
def test_the_page_says_the_order(hub, language):
    html, t = page(hub, language), translator(language)
    assert html.index(t("green.account.title")) < html.index(t("green.connect.title"))
    assert t("telegram.state.no_api_key") in html and "greenapi/connect" not in html
    save(hub)
    assert "greenapi/connect" in page(hub, language)


def test_without_a_public_name_it_says_so(hub, write_engine):
    from functions.funcs_settings import settings as table

    save(hub)
    with write_engine.begin() as connection:
        connection.execute(table.delete().where(table.c.name == "public_host"))
    assert translator(Language.EN)("green.problem.no_address") in page(hub)
    assert post(hub, "/greenapi/connect").status_code == 422


# --- receiving


@pytest.mark.parametrize("authorization", [None, "", "Bearer ", "Bearer wrong", "Basic x", "Bearer סוד".encode()])
def test_a_wrong_secret_is_refused(hub, connected, read_engine, authorization):
    assert connected(payload(text()), authorization).status_code == 401
    with read_engine.connect() as connection:
        assert connection.scalar(COUNT_CHATS) == 0


def test_before_the_setup_nobody_gets_in(hub):
    for header in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer None"}):
        assert hub.post("/webhook/greenapi", json=payload(text()), headers=header).status_code == 401


def test_a_pending_chat_keeps_no_content_and_an_approved_one_does(hub, connected, read_engine, write_engine):
    assert connected(payload(text("before"), chat=GROUP)).status_code == 200
    wait_for(read_engine, COUNT_CHATS, 1)
    with read_engine.connect() as connection:
        assert connection.scalar(COUNT_MESSAGES) == 0
        assert connection.scalar(select(chats.c.title)) == "Class B"
    chat_id = approve(write_engine)
    connected(payload(text("after"), chat=GROUP))
    wait_for(read_engine, select(messages.c.text), "after")
    with write_engine.begin() as connection:
        exclude_chat(connection, Platform.WHATSAPP, chat_id)
    connected(payload(text("later"), chat=GROUP) | {"idMessage": "ABC2"})
    time.sleep(0.1)
    with read_engine.connect() as connection:
        assert connection.scalar(COUNT_MESSAGES) == 0


def test_the_same_message_from_both_providers_is_stored_once(hub, connected, read_engine, write_engine, settings):
    from test_webhook import payload as of_wasender

    with write_engine.begin() as connection:
        save_secret(connection, SecretBox(settings.fernet_key), SecretName.WASENDER_WEBHOOK_SECRET, "wasender-secret", 1)
    connected(payload(text("x"), chat=GROUP))
    wait_for(read_engine, COUNT_CHATS, 1)
    approve(write_engine)
    connected(payload(text("once"), chat=GROUP))
    wait_for(read_engine, COUNT_MESSAGES, 1)
    body = of_wasender("ABC1", "once", GROUP)
    assert hub.post("/webhook/wasender", json=body, headers={"X-Webhook-Signature": "wasender-secret"}).status_code == 200
    connected(payload(text("second"), chat=GROUP) | {"idMessage": "ABC2"})
    wait_for(read_engine, select(func.count()).where(messages.c.text == "second"), 1)
    with read_engine.connect() as connection:
        assert (connection.scalar(COUNT_CHATS), connection.scalar(COUNT_MESSAGES)) == (1, 2)


def test_a_quote_from_another_chat_leaves_no_text_anywhere(hub, connected, read_engine, write_engine, database):
    connected(payload(text("x")))
    wait_for(read_engine, COUNT_CHATS, 1)
    approve(write_engine)
    post(hub, "/capture/start")
    connected(payload(reply()))
    wait_for(read_engine, select(messages.c.text), "my answer")
    assert all(SECRET_TEXT.encode() not in path.read_bytes() for path in database.parent.iterdir())
    assert SECRET_TEXT not in page(hub)


def test_raw_capture_shows_an_approved_chat(hub, connected, read_engine, write_engine):
    connected(payload(text("x"), chat=GROUP))
    wait_for(read_engine, COUNT_CHATS, 1)
    post(hub, "/capture/start")
    connected(payload(text("pending words"), chat=GROUP))
    assert "pending words" not in page(hub)
    approve(write_engine)
    connected(payload(text("approved words"), chat=GROUP))
    assert "approved words" in page(hub)


def test_a_deletion_wipes_the_message(hub, connected, read_engine, write_engine):
    connected(payload(text("x"), chat=GROUP))
    wait_for(read_engine, COUNT_CHATS, 1)
    approve(write_engine)
    connected(payload(file("imageMessage", caption="private"), chat=GROUP))
    wait_for(read_engine, select(messages.c.text), "private")
    connected(payload({"typeMessage": "deletedMessage", "deletedMessageData": {"stanzaId": "ABC1"}}, chat=GROUP) | {"idMessage": "DEL"})
    wait_for(read_engine, select(messages.c.is_deleted), 1)
    with read_engine.connect() as connection:
        assert connection.execute(select(messages.c.text, messages.c.media_meta)).one() == (None, None)


# --- state


def state_change(state, at=None):
    return {"typeWebhook": "stateInstanceChanged", "timestamp": at or int(time.time()), "stateInstance": state}


def test_a_logged_out_phone_is_known_at_once(hub, connected, stored, read_engine):
    connected(state_change("notAuthorized"))
    wait_for(read_engine, select(func.count()).select_from(chats), 0)
    for _ in range(50):
        if stored(SettingName.GREENAPI_STATE):
            break
        time.sleep(0.02)
    html = page(hub)
    assert translator(Language.EN)("green.state.notAuthorized") in html
    with read_engine.connect() as connection:
        view = hub.app.state.watchdog.look(connection)[Platform.WHATSAPP]
    assert (view.state, view.name) == ("disconnected", "greenapi")
    connected(state_change("authorized", int(time.time()) - 500))  # late news
    connected(payload(text()))  # a message: the phone is connected
    for _ in range(50):
        if stored(SettingName.GREENAPI_STATE) == "authorized":
            break
        time.sleep(0.02)
    assert stored(SettingName.GREENAPI_STATE) == "authorized" and int(stored(SettingName.GREENAPI_STATE_AT)) > time.time() - 60


def test_an_unknown_state_changes_nothing(hub, connected, stored):
    assert connected(state_change("<b>new</b>")).status_code == 200
    assert post(hub, "/greenapi/check").headers["location"].endswith("green_checked")
    assert stored(SettingName.GREENAPI_STATE) == "authorized"


# --- what agents get, and sending


@pytest.fixture
def agent(hub, connected, read_engine, write_engine):
    """An agent with one approved group. Returns its headers."""
    connected(payload(text("x"), chat=GROUP))
    wait_for(read_engine, COUNT_CHATS, 1)
    approve(write_engine)
    with write_engine.begin() as connection:
        _, key = create_agent(connection, AgentForm("Helper", "helper", "", ("whatsapp",), ("school",), "400", "10"), 1)
    return {"X-API-Key": key.value}


@pytest.mark.parametrize(("renewed", "link"), [(None, FRESH), (500, LINK), (400, LINK), ({"downloadUrl": "http://evil.test/x"}, LINK), ({}, LINK), (httpx2.ReadTimeout, LINK)])
def test_an_agent_gets_a_fresh_link_to_the_file(hub, server, connected, agent, read_engine, renewed, link):
    if renewed is not None:
        server.answers["downloadFile"] = renewed
    connected(payload(file("documentMessage", fileName="list.pdf", mimeType="application/pdf"), chat=GROUP))
    wait_for(read_engine, COUNT_MESSAGES, 1)
    assert "[document #1 | list.pdf]" in hub.get("/api/whatsapp/chats/class/messages?days=1", headers=agent).text
    answer = hub.get("/api/messages/1/media", headers=agent).json()
    assert answer == {"id": 1, "type": "document", "download": {"url": link, "mimetype": "application/pdf", "fileName": "list.pdf"}}
    assert server.of("downloadFile") == [{"chatId": GROUP, "idMessage": "ABC1"}]


def sending(hub, agent, monkeypatch, delivery=None):
    """Send as the agent, and return the answer and what left."""
    left = []

    async def deliver(account, to, words):
        left.append((account, to, words))
        return delivery or Delivery(DeliveryResult.ACCEPTED, "3EB0")

    monkeypatch.setattr(hub.app.state.sender, "_deliver", deliver)
    return hub.post("/api/whatsapp/chats/class/messages", json={"text": "see you"}, headers=agent), left


def test_an_agent_sends_through_the_provider_in_use(hub, connected, agent, monkeypatch, write_engine, settings):
    response, left = sending(hub, agent, monkeypatch)
    assert response.status_code == 202
    assert left == [(GreenAccount(ACCOUNT["api_url"], ACCOUNT["instance"], TOKEN), GROUP, "see you")]
    with write_engine.begin() as connection:
        save_secret(connection, SecretBox(settings.fernet_key), SecretName.WASENDER_API_KEY, "wasender-key-1", 1)
    assert post(hub, "/use", provider="wasender").status_code == 303
    assert sending(hub, agent, monkeypatch)[1][0][0].api_key == "wasender-key-1"


def test_nothing_is_sent_while_the_phone_is_logged_out(hub, connected, agent, monkeypatch, stored):
    """They would keep the message and send it hours later."""
    connected(state_change("notAuthorized", int(time.time()) + 1))
    for _ in range(50):
        if stored(SettingName.GREENAPI_STATE) == "notAuthorized":
            break
        time.sleep(0.02)
    response, left = sending(hub, agent, monkeypatch)
    assert response.status_code == 503 and left == []


@pytest.mark.parametrize(
    ("status", "body", "result"),
    [(200, {"idMessage": "3EB0"}, "accepted"), (200, {}, "unknown"), (400, {}, "refused"), (401, {}, "refused"), (466, {}, "refused"),
     (429, {}, "busy"), (499, {}, "unknown"), (500, {}, "unknown"), (502, {}, "unknown"), (302, {}, "refused")],
)  # fmt: skip
def test_every_answer_is_understood_and_nothing_is_tried_twice(status, body, result):
    asked = []

    def answer(request):
        asked.append((str(request.url), json.loads(request.content)))
        return httpx2.Response(status, json=body, headers={"Location": "https://elsewhere.test"})

    account = GreenAccount(ACCOUNT["api_url"], ACCOUNT["instance"], TOKEN)
    delivery = asyncio.run(send_text(account, "+972500000001", "hi", httpx2.MockTransport(answer)))
    assert delivery.result == result
    assert asked == [(f"{BASE}/sendMessage/{TOKEN}", {"chatId": "972500000001@c.us", "message": "hi"})]


@pytest.mark.parametrize(("error", "result"), [(httpx2.ConnectError, "unreachable"), (httpx2.ConnectTimeout, "unreachable"),
                                               (httpx2.ReadTimeout, "unknown"), (httpx2.RemoteProtocolError, "unknown")])  # fmt: skip
def test_a_broken_line_while_sending(error, result, caplog):
    caplog.set_level(logging.DEBUG)

    def fail(request):
        raise error(f"failed for {request.url}", request=request)

    account = GreenAccount(ACCOUNT["api_url"], ACCOUNT["instance"], TOKEN)
    assert asyncio.run(send_text(account, GROUP, "hi", httpx2.MockTransport(fail))).result == result
    assert TOKEN not in caplog.text and TOKEN not in repr(account)


def test_addresses():
    assert [chat_address(to) for to in ("+972500000001", "972500000001@s.whatsapp.net", GROUP, "155@lid")] == [
        "972500000001@c.us", "972500000001@c.us", GROUP, "155@lid",
    ]  # fmt: skip


def test_alerts_go_through_it_too(hub, server, connected, write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.ALERT_WHATSAPP_TO, "+972500000005", 1)
    assert hub.portal.call(hub.app.state.notifier.test, Channel.WHATSAPP) is SendResult.SENT
    assert server.of("sendMessage")[0]["chatId"] == "972500000005@c.us"
    alert = Alert("x", Source.WASENDER, Severity.CRITICAL, "T", "M", 1)
    hub.portal.call(hub.app.state.notifier.send, alert)
    assert len(server.of("sendMessage")) == 1  # not over the thing that is broken


# --- switching and removing


def test_an_existing_provider_stays_in_use_until_the_admin_switches(hub, stored, write_engine, settings):
    with write_engine.begin() as connection:
        save_secret(connection, SecretBox(settings.fernet_key), SecretName.WASENDER_API_KEY, "wasender-key-1", 1)
    save(hub)
    post(hub, "/greenapi/connect")
    assert stored(SettingName.WHATSAPP_PROVIDER) is None
    assert translator(Language.EN)("green.use.switch.greenapi") in page(hub)
    post(hub, "/use", provider="greenapi")
    assert stored(SettingName.WHATSAPP_PROVIDER) == "greenapi"


@pytest.mark.parametrize("provider", ["", "waha", "nope", "greenapi", "wasender"])
def test_only_a_provider_with_a_key_can_be_used(hub, stored, provider):
    assert post(hub, "/use", provider=provider).status_code == 422
    assert stored(SettingName.WHATSAPP_PROVIDER) is None


@pytest.mark.parametrize("answer", [{"saveSettings": True}, 500])
def test_removing_tells_them_and_forgets_everything(hub, server, connected, stored, answer):
    server.answers["setSettings"] = answer
    assert post(hub, "/greenapi/remove").headers["location"].endswith("green_removed")
    assert server.of("setSettings")[-1] == {"webhookUrl": "", "webhookUrlToken": ""}
    names = [SecretName.GREENAPI_TOKEN, SecretName.GREENAPI_WEBHOOK_SECRET, SettingName.GREENAPI_URL, SettingName.GREENAPI_INSTANCE, SettingName.WHATSAPP_PROVIDER]
    assert [stored(name) for name in names] == [None] * 5
    assert connected(payload(text())).status_code == 401


# --- asking from time to time


def test_a_lost_phone_is_noticed_without_their_news(hub, server, connected, stored):
    server.answers["getStateInstance"] = {"stateInstance": "notAuthorized"}
    hub.portal.call(hub.app.state.phone_checker.check)
    assert stored(SettingName.GREENAPI_STATE) == "notAuthorized"


def test_nobody_is_asked_before_the_setup(hub, server):
    save(hub)
    hub.portal.call(hub.app.state.phone_checker.check)
    assert server.calls == []


def test_no_answer_says_nothing_about_the_phone(hub, server, connected, stored):
    server.answers["getStateInstance"] = 502
    with pytest.raises(green.GreenError):
        hub.portal.call(hub.app.state.phone_checker.check)
    assert stored(SettingName.GREENAPI_STATE) is None
