"""The Home screen: today in numbers, what waits for a decision, and who reads."""

import time
from datetime import datetime

import pytest
from sqlalchemy import insert
from test_admin_ui import Document, build_client

from functions import funcs_home, funcs_ui
from functions.funcs_agents import AgentForm, create_agent, revoke_key
from functions.funcs_i18n import Language, translator
from functions.funcs_transcript import TIME_ZONE
from functions.funcs_watchdog import ConnectorState, ConnectorView
from models.alerts import Source
from models.events import Platform
from models.tables import agent_ips, chat_identities, chats, messages, sent_messages

HOME = "/admin/home"
TEXT = translator(Language.EN)
NOW = int(datetime(2026, 1, 1, 12, tzinfo=TIME_ZONE).timestamp())
MIDNIGHT = NOW - 12 * 3600


@pytest.fixture
def ui(settings, database, monkeypatch):
    monkeypatch.setattr(funcs_home.time, "time", lambda: NOW)
    with build_client(settings) as client:
        yield client


@pytest.fixture
def add(write_engine):
    """Insert a chat with messages at the given seconds."""

    def add_chat(platform, title, state="pending", seen=NOW, at=()):
        with write_engine.begin() as connection:
            row = {"platform": platform.value, "chat_type": "group", "state": state, "title": title}
            chat_id = connection.execute(insert(chats).values(**row, last_seen_at=seen * 1000, seen_count=4)).inserted_primary_key[0]
            connection.execute(insert(chat_identities).values(platform=platform.value, external_id=f"{chat_id}@g.us", chat_id=chat_id))
            for number, second in enumerate(at):
                values = {"external_msg_id": f"m{number}", "from_me": 0, "timestamp": second * 1000, "msg_type": "text"}
                connection.execute(insert(messages).values(chat_id=chat_id, **values))
        return chat_id

    return add_chat


def test_only_the_messages_since_midnight_count(ui, add):
    add(Platform.WHATSAPP, "Family", "approved", at=(MIDNIGHT - 1, MIDNIGHT, NOW))
    add(Platform.TELEGRAM, "News", "approved", at=(NOW,))
    html = ui.get(HOME).text
    texts = Document(html).texts
    assert TEXT("home.today.many").format(count=3) in texts
    assert TEXT("home.messages.many").format(count=2) in texts and TEXT("home.messages.one") in texts


def test_the_latest_waiting_chats_of_both_platforms(ui, add):
    ids = [add([Platform.WHATSAPP, Platform.TELEGRAM][n % 2], f"Chat {n}", seen=NOW - n) for n in range(7)]
    add(Platform.WHATSAPP, "Approved one", "approved", seen=NOW + 5)
    document = Document(ui.get(HOME).text)
    assert [text for text in document.texts if text.startswith("Chat ")] == [f"Chat {n}" for n in range(5)]
    assert "Approved one" not in document.texts
    links = [a["href"] for a in document.tags("a")]
    assert f"/admin/whatsapp/chats/{ids[0]}" in links and f"/admin/telegram/chats/{ids[1]}" in links
    assert TEXT("home.waiting.many").format(count=7) in document.texts
    assert "/admin/whatsapp/chats?state=pending" in links and "/admin/telegram/chats?state=pending" in links


def test_agents_say_when_they_read_and_what_they_sent(ui, add, write_engine):
    chat = add(Platform.WHATSAPP, "Family", "approved")
    with write_engine.begin() as connection:
        reader, _ = create_agent(connection, AgentForm("Reader", "reader"), NOW)
        revoked, _ = create_agent(connection, AgentForm("Old one", "old"), NOW)
        revoke_key(connection, revoked, NOW)
        connection.execute(insert(agent_ips), [
            {"agent_id": reader, "ip": ip, "first_seen_at": 1, "last_seen_at": seen} for ip, seen in (("192.0.2.1", 5), ("192.0.2.2", NOW - 60))
        ])  # fmt: skip
        connection.execute(insert(sent_messages), [
            {"agent_id": reader, "chat_id": chat, "sent_at": at * 1000, "status": status}
            for at, status in ((MIDNIGHT - 1, "accepted"), (NOW, "accepted"), (NOW, "failed"))
        ])  # fmt: skip
    html = ui.get(HOME).text
    texts = Document(html).texts
    assert f'href="/admin/agents/{reader}"' in html
    assert "11:59 01/01/2026" in texts
    assert texts.count(TEXT("home.sent.one")) == 1
    assert TEXT("home.never_read") in texts and TEXT("agents.state.no_key") in texts


@pytest.mark.parametrize("state", list(ConnectorState))
def test_the_strip_says_how_each_source_is_doing(ui, state):
    ui.app.state.watchdog.views[Platform.TELEGRAM] = ConnectorView(Source.TELEGRAM, state, None, 0)
    assert TEXT(f"notify.state.{state}") in Document(ui.get(HOME).text).texts


def test_an_empty_home_leads_to_the_next_step(ui):
    document = Document(ui.get(HOME).text)
    for key in ("home.today.none", "home.waiting.none", "home.agents.none"):
        assert TEXT(key) in document.texts
    links = [a["href"] for a in document.tags("a")]
    assert "/admin/agents/new" in links


def test_no_hardcoded_text_on_a_full_home(ui, add, write_engine, monkeypatch):
    add(Platform.WHATSAPP, "§chat", at=(NOW,))
    with write_engine.begin() as connection:
        create_agent(connection, AgentForm("§agent", "a"), NOW)
    monkeypatch.setattr(funcs_ui, "translator", lambda language: lambda key: f"§{key}")
    texts = Document(ui.get(HOME).text).texts
    assert [text for text in texts if not text.startswith("§") and not text[0].isdigit()] == []


def test_the_real_clock_works(settings, database):
    with build_client(settings) as client:
        assert client.get(HOME).status_code == 200
    assert time.time() > NOW


def test_home_refreshes_itself(ui, add):
    page = ui.get(HOME).text
    (live,) = [tag for tag in Document(page).having("hx-get") if tag.get("id") == "live"]
    assert (live["hx-get"], live["hx-trigger"], live["hx-swap"]) == (f"{HOME}/live?seen=0", "every 20s", "outerHTML")
    add(Platform.WHATSAPP, "Fresh", at=(NOW,))
    part = ui.get(f"{HOME}/live?seen=0").text
    assert "<html" not in part and "Fresh" in Document(part).texts and "?seen=1" in part
    assert 'class="bridge"' in part  # messages came, so they cross the bridge
    for seen in ("1", "9", "x", ""):
        assert 'class="bridge bridge-still"' in ui.get(f"{HOME}/live?seen={seen}").text
