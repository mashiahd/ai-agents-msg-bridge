"""The playground: what an agent would get for the chosen chats, the same text as the real API."""

import json
from html import unescape

import pytest
from sqlalchemy import select, update
from test_admin_ui import Document, build_client
from test_api import api, world  # noqa: F401

from functions.funcs_agents import set_agent_active
from functions.funcs_i18n import Language, translator
from models.tables import agent_ips, chats, contacts

URL = "/admin/playground"
LIVE = {"HX-Request": "true"}
HOSTILE = "<script>alert(1)</script>"


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


@pytest.fixture
def ids(world, read_engine):
    """The id of every chat, by alias."""
    with read_engine.connect() as connection:
        return {alias: number for alias, number in connection.execute(select(chats.c.alias, chats.c.id)) if alias}


def run(ui, picked, agent="1", headers=LIVE, **fields):
    data = {"agent": agent, "chat": [str(number) for number in picked]}
    for number in picked:
        data |= {f"days-{number}": "3"}
    return ui.post(URL, data=data | {name.replace("_", "-"): value for name, value in fields.items()}, headers=headers)


def block(html, name):
    return unescape(html.split(f'id="out-{name}"', 1)[1].split(">", 1)[1].split("</pre>", 1)[0])


def boxes(html):
    return [a["value"] for a in Document(html).tags("input") if a.get("name") == "chat"]


def test_only_the_chats_of_the_agent_can_be_chosen(ui, ids):
    assert boxes(ui.get(URL).text) == [str(ids["kita"])]
    assert boxes(ui.get(f"{URL}?agent=1").text) == [str(ids["kita"])]
    everything = boxes(ui.get(f"{URL}?agent=all").text)
    assert sorted(everything) == sorted(str(ids[alias]) for alias in ("kita", "work", "tele"))


def test_the_output_is_what_the_api_answers(ui, ids, api, world):
    key = {"X-API-Key": world[1]}
    ui.app.state.watchdog = api.app.state.watchdog  # the same warning on top
    html = run(ui, [ids["kita"]]).text
    assert "<html" not in html
    assert block(html, ids["kita"]) == api.get("/api/whatsapp/chats/kita/messages?days=3", headers=key).text
    assert "SYSTEM WARNING" in block(html, ids["kita"])
    assert json.loads(block(html, "chats")) == api.get("/api/chats", headers=key).json()
    assert json.loads(block(html, "context")) == api.get("/api/context", headers=key).json()
    assert "GET /api/whatsapp/chats/kita/messages?days=3<" in html


def test_each_chat_has_its_own_range(ui, ids):
    kita, tele = ids["kita"], ids["tele"]
    html = run(ui, [kita, tele], "all", **{f"limit_{kita}": "1", f"from_{tele}": "2026-12-01"}).text
    assert "Messages: 1/2" in block(html, kita) and "Range: 3d" in block(html, kita)
    assert "Range: from 01/12/2026" in block(html, tele) and "Messages: 2/2" in block(html, tele)
    assert "days=3&limit=1<" in unescape(html) and "?from_date=2026-12-01<" in html
    assert translator(Language.EN)("playground.summary").split("{")[0] in html


def test_a_chat_outside_the_scope_is_not_read(ui, ids):
    response = run(ui, [ids["work"], ids["gone"], 999])
    assert "in work" not in response.text and "in gone" not in response.text
    assert translator(Language.EN)("playground.nothing") in response.text
    assert "in gone" not in run(ui, [ids["gone"]], "all").text


@pytest.mark.parametrize(
    ("field", "value", "says"),
    [
        ("days", "0", "from 1 to 365"), ("days", "", "from 1 to 365"), ("days", HOSTILE, "from 1 to 365"),
        ("from", "2026-02-31", "real date"), ("limit", "401", "at most 400"), ("limit", "x", "at most 400"),
    ],
)  # fmt: skip
def test_a_wrong_request_shows_the_refusal(ui, ids, field, value, says):
    response = run(ui, [ids["kita"]], **{f"{field}_{ids['kita']}": value})
    assert response.status_code == 200 and says in response.text
    assert "in kita" not in response.text and "<script>alert" not in response.text


def test_without_javascript_the_page_keeps_the_choices(ui, ids):
    kita = ids["kita"]
    html = run(ui, [kita], headers={}, **{f"days_{kita}": "2"}).text
    inputs = Document(html).tags("input")
    assert [a["value"] for a in inputs if a.get("name") == "chat" and "checked" in a] == [str(kita)]
    assert next(a for a in inputs if a.get("name") == f"days-{kita}")["value"] == "2"
    assert "in kita" in block(html, kita)


def test_nothing_is_recorded_as_a_call_of_the_agent(ui, ids, read_engine):
    run(ui, [ids["kita"]])
    with read_engine.connect() as connection:
        assert connection.execute(select(agent_ips)).all() == []


def test_a_switched_off_agent_cannot_be_played(ui, ids, write_engine):
    with write_engine.begin() as connection:
        set_agent_active(connection, 1, False)
    html = ui.get(f"{URL}?agent=1").text
    assert "Helper" not in html and len(boxes(html)) == 3


def test_no_chats_at_all(ui):
    assert translator(Language.EN)("playground.empty") in ui.get(URL).text
    assert translator(Language.EN)("playground.nothing") in run(ui, []).text


def test_names_are_escaped(ui, ids, write_engine):
    with write_engine.begin() as connection:
        connection.execute(update(chats).values(title=HOSTILE))
        connection.execute(update(contacts).values(custom_name=HOSTILE))
    for html in (ui.get(URL).text, run(ui, [ids["kita"]]).text):
        assert "<script>alert" not in html and HOSTILE in unescape(html)
