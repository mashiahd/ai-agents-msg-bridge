"""The AI agents screens: create, edit, keys and usage."""

import logging
import re
import time
from html import unescape

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import insert, select
from test_admin_ui import Document, build_client

from functions.funcs_agents import (
    AgentForm, create_agent, find_agent_by_key, get_agent, list_agents, note_ip, revoke_key, set_agent_active,
)  # fmt: skip
from functions.funcs_context import agent_context
from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_settings import SettingName, save_setting
from functions.funcs_writer import QueueClosed, QueueFull
from models.tables import ai_agents, chats, sent_messages
from routes import routes_api

URL = "/admin/agents"
FORM = {
    "name": "Helper bot",
    "slug": "helper",
    "platforms": ["whatsapp"],
    "categories": ["school"],
    "max_messages": "400",
    "user_agent_regex": "",
}
HOSTILE = '<script>alert("x")</script>'
TEXT = translator(Language.EN)
KEY = re.compile(r"hub_[A-Za-z0-9_-]{43}")


@pytest.fixture
def ui(settings, database, write_engine):
    with write_engine.begin() as connection:
        row = {"platform": "whatsapp", "chat_type": "group", "state": "approved", "category": "school"}
        connection.execute(insert(chats).values(**row, alias="one", last_seen_at=0, seen_count=1))
    with build_client(settings) as client:
        yield client


@pytest.fixture
def agent(ui, write_engine):
    """A stored agent: (id, key)."""
    form = AgentForm("Helper bot", "helper", "", ("whatsapp",), ("school",))
    with write_engine.begin() as connection:
        agent_id, key = create_agent(connection, form, 1767225600)
    return agent_id, key.value


def load(read_engine, agent_id):
    with read_engine.connect() as connection:
        return get_agent(connection, agent_id)


def owner(read_engine, key):
    with read_engine.connect() as connection:
        return find_agent_by_key(connection, key)


def page(ui, url, status=200):
    response = ui.get(url)
    assert response.status_code == status, response.text
    return response.text


def shown_key(ui, response):
    """Follow the way to the message for the agent, which holds its key."""
    assert response.status_code == 303, response.text
    way = response.headers["location"]
    assert re.fullmatch(rf"{URL}/\d+/message\?done=(agent_created|key_made)", way)
    response = ui.get(way)
    (key,) = set(KEY.findall(response.text))
    (control,) = [a for a in Document(response.text).tags("input") if a.get("id") == "new-key"]
    assert "readonly" in control and control["dir"] == "ltr" and control["value"] == key
    assert key not in str(response.headers) and key in message_of(response.text)
    return key


def message_of(html):
    """The text to send, as the browser copies it."""
    return unescape(html.split('id="message"', 1)[1].split(">", 1)[1].split("</pre>", 1)[0])


def log_lines(settings):
    return (settings.log_dir / "dev.log").read_text(encoding="utf-8")


def test_empty_list_offers_to_create(ui):
    html = page(ui, URL)
    assert 'data-testid="agents-empty"' in html
    assert [a["href"] for a in Document(html).tags("a") if "button" in a.get("class", "").split()] == [f"{URL}/new"]


def test_new_form(ui):
    document = Document(page(ui, f"{URL}/new"))
    inputs = {(a.get("name"), a.get("value")): a for a in document.tags("input")}
    assert ("platforms", "telegram") in inputs and ("categories", "school") in inputs
    assert inputs["max_messages", "400"]["inputmode"] == "numeric"
    assert len(document.tags("fieldset")) == 4 + 4  # ours, and theme + language twice
    assert "Categories come from approved chats" not in page(ui, f"{URL}/new")


def test_new_form_without_categories_says_where_they_come_from(settings, database):
    with build_client(settings) as client:
        assert "Categories come from approved chats" in page(client, f"{URL}/new")


def test_create_shows_the_key_once(ui, read_engine, settings):
    setup_logging(settings)
    key = shown_key(ui, ui.post(URL, data=FORM))
    agent = owner(read_engine, key)
    assert (agent.name, agent.platforms, agent.categories) == ("Helper bot", ("whatsapp",), ("school",))
    for later in (page(ui, URL), page(ui, f"{URL}/{agent.id}")):
        assert key not in later and f"hub_…{key[-4:]}" in later
    logged = log_lines(settings)
    assert f"agent key created, agent {agent.id}, from testclient" in logged
    assert key not in logged and "Helper bot" not in logged


@pytest.mark.parametrize(
    ("change", "field", "text"),
    [
        ({"name": "  "}, "name", "Fill in this field."),
        ({"name": "n" * 81}, "name", "at most 80"),
        ({"slug": "Bad Slug"}, "slug", "lowercase English"),
        ({"slug": "helper"}, "slug", "Another agent already uses this slug."),
        ({"max_messages": "0"}, "max_messages", "from 1 to 5000"),
        ({"max_messages": "many"}, "max_messages", "from 1 to 5000"),
        ({"user_agent_regex": "("}, "user_agent_regex", "not a valid pattern"),
        ({"categories": ["Bad One"]}, "categories", "lowercase English"),
    ],
)
def test_a_refused_form_keeps_what_was_typed(ui, agent, read_engine, change, field, text):
    data = FORM | {"slug": "second", "platforms": ["telegram"]} | change
    response = ui.post(URL, data=data)
    assert response.status_code == 422
    html = response.text
    assert text in html and f'href="#{field}"' in html and 'aria-invalid="true"' in html
    document = Document(html)
    values = {a["id"]: a.get("value") for a in document.tags("input") if "id" in a}
    for name in ("name", "slug", "max_messages", "user_agent_regex"):
        assert values[name] == data[name].strip()
    checked = [(a["name"], a["value"]) for a in document.tags("input") if "checked" in a]
    assert ("platforms", "telegram") in checked
    assert [value for name, value in checked if name == "categories"] == data["categories"]
    with read_engine.connect() as connection:
        assert len(list_agents(connection)) == 1


def test_hostile_text_is_escaped(ui):
    data = FORM | {"name": HOSTILE, "user_agent_regex": HOSTILE}
    created = ui.get(ui.post(URL, data=data).headers["location"])
    agent_url = f"{URL}/1"
    pages = {"list": page(ui, URL), "key": created.text, "details": page(ui, agent_url), "refused": ui.post(URL, data=data).text}
    for where, html in pages.items():
        assert "<script>alert" not in html and "&lt;script&gt;" in html, where


def test_list_says_state_and_scope(ui, agent, write_engine):
    agent_id, key = agent
    html = page(ui, URL)
    assert "Helper bot" in html and "Active" in html and "school" in html and "WhatsApp" in html
    with write_engine.begin() as connection:
        set_agent_active(connection, agent_id, False)
        second, _ = create_agent(connection, AgentForm("Second", "second"), 0)
    html = page(ui, URL)
    assert ">Off<" in html and "Nothing yet" in html
    with write_engine.begin() as connection:
        revoke_key(connection, second, 0)
    html = page(ui, URL)
    assert "No key" in html and f"hub_…{key[-4:]}" in html


def test_save_changes(ui, agent, read_engine):
    agent_id, key = agent
    response = ui.post(f"{URL}/{agent_id}", data=FORM | {"name": " Renamed ", "platforms": ["telegram"]})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}/{agent_id}?done=saved")
    changed = load(read_engine, agent_id)
    assert (changed.name, changed.platforms) == ("Renamed", ("telegram",))
    assert owner(read_engine, key).id == agent_id
    assert 'role="status"' in page(ui, f"{URL}/{agent_id}?done=saved")


def test_save_keeps_typed_text_when_refused(ui, agent, read_engine):
    response = ui.post(f"{URL}/{agent[0]}", data=FORM | {"name": "Typed", "max_messages": "9999"})
    assert response.status_code == 422 and 'value="Typed"' in response.text
    assert load(read_engine, agent[0]).name == "Helper bot"


def test_rotate_replaces_the_key(ui, agent, read_engine, settings):
    agent_id, old = agent
    setup_logging(settings)
    response = ui.post(f"{URL}/{agent_id}/rotate")
    key = shown_key(ui, response)
    assert key != old and owner(read_engine, old) is None and owner(read_engine, key).id == agent_id
    logged = log_lines(settings)
    assert f"agent key rotated, agent {agent_id}, from testclient" in logged and key not in logged
    assert key not in page(ui, f"{URL}/{agent_id}")


def test_revoke(ui, agent, read_engine, settings):
    agent_id, key = agent
    setup_logging(settings)
    document = Document(page(ui, f"{URL}/{agent_id}"))
    assert {a.get("data-dialog-open") for a in document.tags("button")} >= {"rotate-dialog", "revoke-dialog"}
    response = ui.post(f"{URL}/{agent_id}/revoke")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}/{agent_id}?done=agent_revoked")
    assert owner(read_engine, key) is None and load(read_engine, agent_id).key_last4 is None
    assert f"agent key revoked, agent {agent_id}, from testclient" in log_lines(settings)
    html = page(ui, f"{URL}/{agent_id}?done=agent_revoked")
    assert "No key" in html and "revoke-dialog" not in html and "rotate-dialog" in html


def test_switch_off_and_on(ui, agent, read_engine, settings):
    agent_id, key = agent
    setup_logging(settings)
    for active, is_on in (("off", False), ("on", True)):
        response = ui.post(f"{URL}/{agent_id}/active", data={"active": active})
        assert response.headers["location"] == f"{URL}/{agent_id}?done=agent_{active}"
        assert load(read_engine, agent_id).is_active is is_on
        assert f"agent {agent_id} switched {active}, from testclient" in log_lines(settings)
        assert 'role="status"' in page(ui, response.headers["location"])
    assert ui.post(f"{URL}/{agent_id}/active", data={"active": "maybe"}).status_code == 422
    assert ui.post(f"{URL}/{agent_id}/active").status_code == 422


def test_usage_empty_then_filled(ui, agent, write_engine):
    agent_id = agent[0]
    html = page(ui, f"{URL}/{agent_id}")
    assert "No calls yet" in html and "No requests since the app started" in html and "proxy" in html
    with write_engine.begin() as connection:
        note_ip(connection, agent_id, "192.0.2.7", 1767225600)
    ui.app.state.agent_gate.add_timing(agent_id, 10.0)
    ui.app.state.agent_gate.add_timing(agent_id, 30.0)
    html = page(ui, f"{URL}/{agent_id}")
    assert "192.0.2.7" in html and "02:00 01/01/2026" in html
    assert "20 ms" in html and "30 ms" in html


@pytest.mark.parametrize(
    ("method", "path"), [("get", ""), ("post", ""), ("post", "/rotate"), ("post", "/revoke"), ("post", "/active")]
)
def test_unknown_agent_is_not_found(ui, method, path):
    data = {"data": FORM | {"active": "on"}} if method == "post" else {}
    response = getattr(ui, method)(f"{URL}/999{path}", **data)
    assert response.status_code == 404 and "Agent not found" in response.text
    assert getattr(ui, method)(f"{URL}/{2**63}{path}", **data).status_code == 422


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
@pytest.mark.parametrize("path", ["", "/1", "/1/rotate", "/1/revoke", "/1/active"])
def test_busy_queue_answers_503(ui, agent, read_engine, monkeypatch, caplog, error, path):
    caplog.set_level(logging.INFO)

    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    before = load(read_engine, agent[0])
    response = ui.post(URL + path, data=FORM | {"slug": "typed-slug", "active": "off"})
    assert response.status_code == 503 and "nothing was saved" in response.text
    if path in ("", "/1"):
        assert 'value="typed-slug"' in response.text
    assert load(read_engine, agent[0]) == before and "agent key" not in caplog.text


@pytest.mark.parametrize("suffix", ["", "/new", "/1"])
def test_hebrew(ui, agent, suffix):
    html = ui.get(URL + suffix, headers={"cookie": "lang=he"}).text
    assert '<html lang="he" dir="rtl">' in html and "סוכ" in html




def test_the_daily_limit_and_what_was_sent(ui, agent, read_engine, write_engine):
    agent_id, _ = agent
    text = translator(Language.EN)
    assert text("agents.sent.off") in page(ui, f"{URL}/{agent_id}")
    done = ui.post(f"{URL}/{agent_id}", data=FORM | {"max_sends_per_day": "20"})
    assert done.status_code == 303 and load(read_engine, agent_id).max_sends_per_day == 20
    now = time.time_ns() // 10**6
    with write_engine.begin() as connection:
        for status, at in (("accepted", now), ("failed", now), ("unknown", now - 2 * 86_400_000)):
            row = {"agent_id": agent_id, "chat_id": 1, "sent_at": at, "status": status}
            connection.execute(insert(sent_messages).values(**row))
    for language in Language:
        ui.cookies.set("lang", language)
        html = unescape(page(ui, f"{URL}/{agent_id}"))
        text = translator(language)
        assert text("agents.sent.used").format(used=1, max=20) in html
        assert all(text(f"agents.sent.status.{status}") in html for status in ("accepted", "failed", "unknown"))


@pytest.mark.parametrize("typed", ["-1", "1001", "x", "1.5"])
def test_a_bad_daily_limit_is_refused(ui, agent, read_engine, typed):
    assert ui.post(f"{URL}/{agent[0]}", data=FORM | {"max_sends_per_day": typed}).status_code == 422
    assert load(read_engine, agent[0]).max_sends_per_day == 0


def test_a_form_without_the_daily_limit_means_no_sending(ui, agent, read_engine):
    ui.post(f"{URL}/{agent[0]}", data=FORM | {"max_sends_per_day": "5"})
    ui.post(f"{URL}/{agent[0]}", data=FORM)
    assert load(read_engine, agent[0]).max_sends_per_day == 0


def test_an_agent_page_draws_the_chats_it_reads(ui, write_engine):
    with write_engine.begin() as connection:
        agent_id, _ = create_agent(connection, AgentForm("Reader", "reader-2", "", ("whatsapp",), ("school",)), 1)
        for number in range(14):
            values = {"platform": "whatsapp", "chat_type": "group", "state": "approved", "title": f"Chat {number}", "alias": f"c{number}"}
            connection.execute(insert(chats).values(**values, category="school", last_seen_at=number, seen_count=1))
        for values in ({"platform": "telegram"}, {"category": "family"}, {"state": "excluded"}):
            row = {"platform": "whatsapp", "chat_type": "group", "state": "approved", "title": "Hidden", "category": "school"} | values
            connection.execute(insert(chats).values(**row, last_seen_at=99, seen_count=1))
    document = Document(ui.get(f"/admin/agents/{agent_id}").text)
    assert [text for text in document.texts if text.startswith("Chat ")] == [f"Chat {number}" for number in range(13, 3, -1)]
    assert "Hidden" not in document.texts
    assert "And 5 more" in document.texts


def brands(html):
    return [use["href"].rpartition("#")[2] for use in Document(html).tags("use") if use["href"].endswith(("#whatsapp", "#telegram"))]


MENU = 4  # the logos of the two groups, in the sidebar and in the drawer


@pytest.mark.parametrize("platforms", [["whatsapp"], ["telegram"], ["telegram", "whatsapp"], []])
def test_every_agent_page_says_which_agent_it_is(ui, platforms):
    way = ui.post(URL, data=FORM | {"platforms": platforms}).headers["location"]
    new_key, details = ui.get(way).text, page(ui, way.partition("/message")[0])
    for html in (new_key, details):
        assert "Helper bot" in Document(html).texts
        shown = brands(html)[MENU // 2 : -MENU // 2]
        assert set(shown) == set(platforms)
        assert (TEXT("agents.no_platform") in html) == (not platforms)


def test_the_way_from_the_form_to_the_list(ui):
    way = ui.post(URL, data=FORM).headers["location"]
    html = ui.get(way).text
    assert TEXT("agents.created").format(name="Helper bot") in Document(html).texts
    (on,) = [a["href"] for a in Document(html).tags("a") if a.get("data-testid") == "key-saved"]
    assert on == f"{URL}?ready=1"
    listed = page(ui, on)
    assert TEXT("agents.ready").format(name="Helper bot") in Document(listed).texts and f"{URL}/1" in listed
    for odd in ("99", "x", "-1", ""):
        assert 'data-testid="agent-ready"' not in page(ui, f"{URL}?ready={odd}")


MESSAGE = {"name": "Muse", "platforms": ["whatsapp", "telegram"]}


def message_page(ui, lang="en", agent_id=1):
    return ui.get(f"{URL}/{agent_id}/message", headers={"cookie": f"lang={lang}"})


@pytest.mark.parametrize("lang", ["en", "he"])
def test_the_message_holds_everything_an_agent_needs(ui, write_engine, lang):
    key = shown_key(ui, ui.post(URL, data=FORM | MESSAGE | {"max_messages": "77", "max_requests_per_minute": "33"}))
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PUBLIC_HOST, "hub.example.com", 1)
        save_setting(connection, SettingName.PROXY_PORT, "8443", 1)
        save_setting(connection, SettingName.AGENT_RULES, "Noa is my daughter <3\n{{ key }}", 1)
    text = message_of(message_page(ui, lang).text)
    base = "https://hub.example.com:8443/api"
    for wanted in (
        "Muse", key, "X-API-Key", "Secure Vault" if lang == "he" else "secure vault", f"{base}/context", f"{base}/chats",
        f"{base}/{{platform}}/chats/{{alias}}/messages?days=1", f"{base}/messages/{{id}}/media", "77", "33", "401", "404", "429",
        "Retry-After", "Noa is my daughter <3\n{{ key }}",
    ):  # fmt: skip
        assert wanted in text, wanted
    assert text.count(key) == 1  # everywhere else the agent is sent to its vault
    assert "POST" not in text and "{%" not in text
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.AGENT_RULES, "", 2)
    assert "Noa" not in message_of(message_page(ui, lang).text)


@pytest.mark.parametrize("lang", ["en", "he"])
def test_only_an_agent_that_may_send_is_told_how(ui, lang):
    ui.post(URL, data=FORM | MESSAGE | {"max_sends_per_day": "12"})
    text = message_of(message_page(ui, lang).text)
    assert "POST https://127.0.0.1:8000/api/whatsapp/chats/{alias}/messages" in text and "request_id" in text and "12" in text
    ui.post(URL, data=FORM | {"slug": "t", "platforms": ["telegram"], "max_sends_per_day": "12"})
    text = message_of(message_page(ui, lang, 2).text)
    assert "POST" not in text and "WhatsApp" not in text  # sending works on WhatsApp only


def test_every_address_in_the_message_exists(ui):
    """A new or renamed route must reach the message too."""
    ui.post(URL, data=FORM | MESSAGE | {"max_sends_per_day": "1"})
    for lang in ("en", "he"):
        text = message_of(message_page(ui, lang).text)
        told = {(method, path.partition("?")[0]) for method, path in re.findall(r"^(GET|POST) https://[^/]+(/\S+)", text, re.M)}
        real = {(method, path) for path, methods in openapi().items() for method in methods}
        assert {(method, re.sub(r"\{\w+\}", "{}", path.replace("/whatsapp/", "/{}/"))) for method, path in told} == real


def openapi():
    found = {}
    for route in routes_api.router.routes:
        found.setdefault(re.sub(r"\{\w+\}", "{}", route.path), set()).update(route.methods)
    return found


def test_an_agent_from_before_has_no_stored_key(ui, agent):
    page_ = message_page(ui)
    assert page_.status_code == 200 and not KEY.search(page_.text) and 'id="message"' not in page_.text
    assert TEXT("agents.message.no_key") in Document(page_.text).texts and "rotate-dialog" in page_.text
    key = shown_key(ui, ui.post(f"{URL}/{agent[0]}/rotate"))
    assert key in message_page(ui).text
    ui.post(f"{URL}/{agent[0]}/revoke")
    assert key not in message_page(ui).text


def test_a_key_of_another_server_cannot_be_shown(ui, read_engine):
    ui.post(URL, data=FORM)
    ui.app.state.secret_box = SecretBox(Fernet.generate_key().decode())
    assert TEXT("agents.message.no_key") in Document(message_page(ui).text).texts


def test_the_key_is_encrypted_in_the_database(ui, read_engine, settings):
    key = shown_key(ui, ui.post(URL, data=FORM))
    with read_engine.connect() as connection:
        row = connection.execute(select(ai_agents)).one()
    assert key not in repr(row) and SecretBox(settings.fernet_key).decrypt(row.key_cipher) == key
    assert row.key_cipher not in repr(load(read_engine, 1))


def test_the_page_says_to_delete_the_message(ui):
    html = ui.get(ui.post(URL, data=FORM).headers["location"]).text
    texts = Document(html).texts
    assert TEXT("agents.message.delete") in texts and TEXT("agents.message.no_host") in html
    assert message_page(ui, agent_id=99).status_code == 404


@pytest.mark.parametrize(("typed", "stored"), [("1", 1), ("300", 300), ("0", None), ("301", None), ("x", None)])
def test_requests_a_minute(ui, read_engine, typed, stored):
    response = ui.post(URL, data=FORM | {"max_requests_per_minute": typed})
    assert response.status_code == (303 if stored else 422)
    if stored:
        assert load(read_engine, 1).max_requests_per_minute == stored
        assert f'value="{stored}"' in page(ui, f"{URL}/1")
    else:
        assert "from 1 to 300" in response.text and 'href="#max_requests_per_minute"' in response.text


def test_only_taking_the_key_away_is_red(ui, agent):
    buttons = {a.get("data-dialog-open"): a["class"] for a in Document(page(ui, f"{URL}/{agent[0]}")).tags("button")}
    assert "button-danger" in buttons["revoke-dialog"] and "button-danger" not in buttons["rotate-dialog"]


@pytest.mark.parametrize(
    ("lang", "wanted"),
    [("he", ["== 4. אישור לפני קריאה ==", "רק הפעם", "תמיד", "לא", "רוטינה", "== 5. איך לקרוא"]),
     ("en", ["== 4. Ask before you read ==", "only this time", "always", "no", "routine", "== 5. How to read"])],
)  # fmt: skip
def test_the_message_says_to_ask_before_reading_a_chat(ui, lang, wanted):
    ui.post(URL, data=FORM | MESSAGE | {"max_sends_per_day": "5"})
    text = message_of(message_page(ui, lang).text)
    section = text[text.index(wanted[0]) : text.index(wanted[-1])].lower()
    for choice in wanted[1:4]:
        assert f'\n- "{choice}": ' in section
    assert wanted[4] in section
    numbers = [int(number) for number in re.findall(r"^== (\d)\.", text, re.M)]
    assert numbers == list(range(1, 8))


def test_the_rule_about_asking_is_also_in_the_context(ui):
    """The message gets deleted from the chat, and the agent reads the context at the start of every task."""
    told = " ".join(agent_context("")["reading"])
    for part in ("only this time", "always", "routine", "GET /api/chats"):
        assert part in told
