"""The context and rules screen."""

import json
from html import unescape

import pytest
from test_admin_ui import Document, build_client

from functions.funcs_context import agent_context, read_agent_rules
from functions.funcs_settings import MAX_AGENT_RULES, SettingName, save_setting
from functions.funcs_writer import QueueClosed, QueueFull

URL = "/admin/context"
HOSTILE = '</textarea></pre><script>alert("x")</script>'


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


def stored(read_engine):
    with read_engine.connect() as connection:
        return read_agent_rules(connection)


def expected(rules):
    return json.dumps(agent_context(rules), ensure_ascii=False, indent=2)


def block(html):
    """The text inside the JSON preview."""
    return unescape(html.split('id="context-preview"', 1)[1].split(">", 1)[1].split("</pre>", 1)[0])


def test_page_shows_the_saved_version(ui, write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.AGENT_RULES, "Be brief. ענו בקצרה", 0)
    html = ui.get(URL).text
    assert block(html) == expected("Be brief. ענו בקצרה")
    (area,) = Document(html).tags("textarea")
    assert (area["name"], area["hx-post"], area["hx-sync"]) == ("rules", f"{URL}/preview", "this:replace")
    assert "delay:400ms" in area["hx-trigger"] and area["hx-target"] == "#context-preview"


def test_save_normalises_line_breaks(ui, read_engine):
    response = ui.post(URL, data={"rules": "\r\none\r\ntwo"})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
    assert stored(read_engine) == "\none\ntwo"
    html = ui.get(f"{URL}?done=saved").text
    assert 'role="status"' in html and "\n\none\ntwo</textarea>" in html


def test_empty_rules_can_be_saved(ui, read_engine):
    ui.post(URL, data={"rules": "x"})
    assert ui.post(URL, data={"rules": ""}).status_code == 303
    assert stored(read_engine) == ""


def test_the_limit_counts_a_line_break_once(ui, read_engine):
    rules = "a\r\n" * (MAX_AGENT_RULES // 2)
    assert ui.post(URL, data={"rules": rules}).status_code == 303


def test_too_long_is_refused_and_kept(ui, read_engine):
    rules = "z" * (MAX_AGENT_RULES + 1)
    response = ui.post(URL, data={"rules": rules})
    assert response.status_code == 422
    assert rules + "</textarea>" in response.text and "at most 20000 characters" in response.text
    (area,) = Document(response.text).tags("textarea")
    assert area["aria-invalid"] == "true" and "rules-error" in area["aria-describedby"].split()
    assert block(response.text) == expected("")
    assert stored(read_engine) == ""


def test_live_preview(ui, read_engine):
    response = ui.post(f"{URL}/preview", data={"rules": "one\r\ntwo"})
    assert response.status_code == 200 and "<html" not in response.text
    assert block(response.text) == expected("one\ntwo")
    assert stored(read_engine) == ""


def test_hostile_rules_are_escaped(ui):
    for response in (
        ui.post(f"{URL}/preview", data={"rules": HOSTILE}),
        ui.post(URL, data={"rules": HOSTILE + "z" * MAX_AGENT_RULES}),
    ):
        assert "<script>alert" not in response.text and "&lt;script&gt;" in response.text
    ui.post(URL, data={"rules": HOSTILE})
    html = ui.get(URL).text
    assert "<script>alert" not in html and block(html) == expected(HOSTILE)


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_busy_queue_answers_503(ui, monkeypatch, error):
    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    response = ui.post(URL, data={"rules": "typed text"})
    assert response.status_code == 503
    assert "nothing was saved" in response.text and "typed text</textarea>" in response.text


def test_hebrew(ui):
    html = ui.get(URL, headers={"cookie": "lang=he"}).text
    assert '<html lang="he" dir="rtl">' in html and "מידע רקע" in html and 'dir="ltr"' in html
