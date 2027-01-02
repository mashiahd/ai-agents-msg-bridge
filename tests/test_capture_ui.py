"""The provider list and Raw Capture on the WhatsApp provider page."""

import logging
import time
from html import unescape

import pytest
from test_admin_ui import DATE_TEXT, TEXT_ATTRIBUTES, Document, build_client

from functions import funcs_ui
from functions.funcs_capture import MAX_ITEMS
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat
from functions.funcs_i18n import Language, translator
from functions.funcs_ingest import apply_event
from models.events import ChatRef, ChatType, MessageType, NormalizedMessage, Platform
from models.providers import READY, Provider

URL = "/admin/whatsapp/provider"
WORDS = "private words <script>alert(1)</script>"


@pytest.fixture
def ui(settings, database, write_engine):
    with write_engine.begin() as connection:
        ref = ChatRef(ChatType.GROUP, ("1@g.us",))
        first = NormalizedMessage(Platform.WHATSAPP, ref, "first", True, 1, MessageType.TEXT, None, "x")
        apply_event(connection, first, time.time_ns() // 10**6)
        approve_chat(connection, Platform.WHATSAPP, 1, ChatForm("chat-1", "school"))
    with build_client(settings) as client:
        yield client


def offer(ui, words=WORDS):
    key = {"remoteJid": "1@g.us", "id": "M1"}
    ui.app.state.capture.offer({"data": {"key": key, "message": {"conversation": words}}}, [])


def page(ui, path=URL, lang="en"):
    response = ui.get(path, headers={"cookie": f"lang={lang}"})
    assert response.status_code == 200, response.text
    return response.text


def actions(html):
    found = [a.get("action", "") for a in Document(html).tags("form")]
    return [action.removeprefix(URL) for action in found if action.startswith(f"{URL}/capture")]


@pytest.mark.parametrize("language", list(Language))
def test_the_providers_and_the_card_when_off(ui, language):
    html = unescape(page(ui, lang=language))
    text = translator(language)
    for provider in Provider:
        assert text(f"capture.provider.name.{provider}") in html
    assert html.count(text("capture.provider.available")) == len(READY)
    assert html.count(text("capture.provider.unavailable")) == len(Provider) - len(READY)
    assert text("capture.about").format(max=MAX_ITEMS) in html
    assert text("capture.off") in html
    assert text("capture.kept").format(count=0, max=MAX_ITEMS) in html
    assert actions(html) == ["/capture/start"]
    assert [tag["id"] for tag in Document(html).tags("pre")] == ["webhook-address"]


def test_start_keep_and_clear(ui, caplog):
    caplog.set_level(logging.INFO)
    response = ui.post(f"{URL}/capture/start")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=capture_on")
    html = page(ui, response.headers["location"])
    assert translator(Language.EN)("done.capture_on") in unescape(html)
    assert actions(html) == ["/capture/clear"]
    assert [a for a in Document(html).tags("dialog") if a["id"] == "capture-clear"] == []

    offer(ui)
    html = page(ui)
    assert "<script>alert" not in html and "&lt;script&gt;alert(1)" in html
    (pre,) = [tag for tag in Document(html).tags("pre") if tag["id"] != "webhook-address"]
    assert (pre["dir"], pre["tabindex"], pre["class"]) == ("ltr", "0", "code-block")
    assert pre["aria-label"]
    assert len([tag for tag in Document(html).tags("details") if "fold" not in tag.get("class", "")]) == 1
    assert [a["data-copy"] for a in Document(html).having("data-copy")] == [pre["id"]]
    assert translator(Language.EN)("capture.kept").format(count=1, max=MAX_ITEMS) in unescape(html)
    assert [a for a in Document(html).tags("dialog") if a["id"] == "capture-clear"]

    response = ui.post(f"{URL}/capture/clear")
    assert response.headers["location"] == f"{URL}?done=capture_off"
    assert not ui.app.state.capture.is_on
    html = page(ui, response.headers["location"])
    assert "private words" not in html and translator(Language.EN)("done.capture_off") in unescape(html)
    assert "raw capture started, from testclient" in caplog.text
    assert "raw capture cleared, from testclient" in caplog.text
    assert "private words" not in caplog.text


def test_a_full_capture_is_off_and_can_only_be_removed(ui):
    ui.post(f"{URL}/capture/start")
    for number in range(MAX_ITEMS + 1):
        offer(ui, f"words {number}")
    html = unescape(page(ui))
    assert translator(Language.EN)("capture.off") in html
    assert len([tag for tag in Document(html).tags("details") if "fold" not in tag.get("class", "")]) == MAX_ITEMS
    assert actions(html) == ["/capture/clear"]


def test_an_excluded_chat_is_not_shown(ui, write_engine):
    ui.post(f"{URL}/capture/start")
    offer(ui)
    with write_engine.begin() as connection:
        exclude_chat(connection, Platform.WHATSAPP, 1)
    assert "private words" not in page(ui)


@pytest.mark.parametrize("language", list(Language))
def test_no_hardcoded_text_with_kept_items(ui, monkeypatch, language):
    ui.post(f"{URL}/capture/start")
    offer(ui)
    (kept,) = ui.app.state.capture._items
    monkeypatch.setattr(funcs_ui, "translator", lambda chosen: lambda key: f"§{key}")
    document = Document(page(ui, lang=language))
    texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
    technical = ("/webhook/wasender", "messages.", "groups.", kept.text)
    assert [
        text for text in texts
        if not text.startswith(("§", *technical)) and not DATE_TEXT.fullmatch(text)
    ] == []  # fmt: skip
