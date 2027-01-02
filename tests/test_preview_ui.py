"""Preview for AI: one approved chat as agents would read it."""

import time
from html import unescape

import pytest
from sqlalchemy import insert
from test_admin_ui import Document, build_client

from functions.funcs_transcript import DAY_MS
from models.events import Platform
from models.tables import chat_identities, chats, messages

HOSTILE = "<script>alert(1)</script>"


@pytest.fixture(params=list(Platform))
def platform(request):
    return request.param


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


@pytest.fixture
def add(write_engine):
    """Insert a chat with messages (age in days, text) and return its id."""

    def add_chat(platform, state="approved", texts=((0, "hello"),), retention_days=7):
        with write_engine.begin() as connection:
            row = {"platform": platform.value, "chat_type": "group", "state": state, "title": "Sample group"}
            row |= {"alias": f"sample-{state}", "category": "school", "retention_days": retention_days}
            row |= {"last_seen_at": 0, "seen_count": 1}
            chat_id = connection.execute(insert(chats).values(**row)).inserted_primary_key[0]
            identity = {"platform": platform.value, "external_id": f"{chat_id}@g.us", "chat_id": chat_id}
            connection.execute(insert(chat_identities).values(**identity))
            now = time.time_ns() // 10**6
            for number, (age, text) in enumerate(texts):
                message = {"chat_id": chat_id, "external_msg_id": f"m{number}", "from_me": 1, "msg_type": "text"}
                message |= {"timestamp": now - int(age * DAY_MS) - 1000, "text": text}
                connection.execute(insert(messages).values(**message))
        return chat_id

    return add_chat


def url(platform, chat_id):
    return f"/admin/{platform}/chats/{chat_id}/preview"


def transcript(html):
    return unescape(html.split('id="transcript"', 1)[1].split(">", 1)[1].split("</pre>", 1)[0])


def test_the_details_page_links_to_the_preview_only_when_approved(ui, add, platform):
    for state in ("approved", "pending", "excluded"):
        chat_id = add(platform, state)
        links = [a.get("href") for a in Document(ui.get(f"/admin/{platform}/chats/{chat_id}").text).tags("a")]
        assert (url(platform, chat_id) in links) is (state == "approved")


def test_preview_shows_the_transcript(ui, add, platform):
    chat_id = add(platform, texts=((0, "hello"), (3, "older")))
    response = ui.get(url(platform, chat_id))
    assert response.status_code == 200
    text = transcript(response.text)
    assert text.startswith(f"=== Chat: {platform}/sample-approved | Range: 7d | Messages: 2/2 ===\n")
    assert "hello" in text and "older" in text
    document = Document(response.text)
    (block,) = document.tags("pre")
    assert (block["dir"], block["tabindex"]) == ("ltr", "0") and block["aria-labelledby"]
    button = next(a for a in document.tags("button") if "data-copy" in a)
    assert button["data-copy"] == "transcript"
    assert "Estimate" in response.text and "% smaller" in response.text
    (days,) = [a for a in document.tags("input") if a.get("name") == "days"]
    assert days["value"] == "7"
    assert f"/admin/{platform}/chats/{chat_id}" in [a.get("href") for a in document.tags("a")]


def test_days_narrows_the_range(ui, add, platform):
    chat_id = add(platform, texts=((0, "hello"), (3, "older")))
    text = transcript(ui.get(url(platform, chat_id) + "?days=1").text)
    assert "hello" in text and "older" not in text and "Range: 1d" in text


def test_an_empty_range_is_the_header_and_a_sentence(ui, add, platform):
    html = ui.get(url(platform, add(platform, texts=()))).text
    assert transcript(html).count("\n") == 1
    assert "No messages in this range." in html and "% smaller" not in html


@pytest.mark.parametrize("days", ["", "0", "366", "abc", "-1", "1.5", HOSTILE])
def test_a_bad_range_is_refused(ui, add, platform, days):
    response = ui.get(url(platform, add(platform)), params={"days": days})
    assert response.status_code == 422
    assert "from 1 to 365" in response.text and 'aria-invalid="true"' in response.text
    assert "<pre" not in response.text and "<script>alert" not in response.text
    (control,) = [a for a in Document(response.text).tags("input") if a.get("name") == "days"]
    assert control["value"] == days


@pytest.mark.parametrize("state", ["pending", "excluded"])
def test_only_approved_chats(ui, add, platform, state):
    response = ui.get(url(platform, add(platform, state)))
    assert response.status_code == 404 and "Chat not found" in response.text and "hello" not in response.text


def test_the_other_platform_and_unknown_ids_are_not_found(ui, add, platform):
    other = Platform.TELEGRAM if platform is Platform.WHATSAPP else Platform.WHATSAPP
    chat_id = add(platform)
    assert ui.get(url(other, chat_id)).status_code == 404
    assert ui.get(url(platform, 999)).status_code == 404
    assert ui.get(url(platform, 2**63)).status_code == 422


def test_hostile_messages_are_escaped(ui, add, platform):
    html = ui.get(url(platform, add(platform, texts=((0, HOSTILE),)))).text
    assert "<script>alert" not in html and HOSTILE in transcript(html)


def test_hebrew(ui, add, platform):
    html = ui.get(url(platform, add(platform)), headers={"cookie": "lang=he"}).text
    assert '<html lang="he" dir="rtl">' in html and "תצוגה" in html
