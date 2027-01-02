"""The chat list and chat details screens, the same code for both platforms."""

import asyncio
from dataclasses import replace
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, insert, select, update
from test_admin_ui import Document, build_client

from functions.funcs_agents import AgentForm, create_agent, set_agent_active
from functions.funcs_chats import PAGE_SIZE, ChatForm, approve_chat, get_chat, is_discovery_locked
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import ChatState, Platform
from models.tables import chat_identities, chats, messages

FORM = {"alias": "kita-b2", "category": "school", "description": "כיתה ב", "retention_days": "7"}
SEEN = 1767225600000  # 01/01/2026 00:00 UTC, 02:00 in Jerusalem


@pytest.fixture(params=list(Platform))
def platform(request):
    return request.param


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


@pytest.fixture
def add(write_engine):
    """Insert a chat and return its id."""

    def add_chat(platform, title="Class B2", state="pending", sender="Dana", external_id=None, seen=SEEN, **values):
        with write_engine.begin() as connection:
            row = {"platform": platform.value, "chat_type": "group", "state": state, "title": title}
            row |= {"last_sender_name": sender, "last_seen_at": seen, "seen_count": 4} | values
            chat_id = connection.execute(insert(chats).values(**row)).inserted_primary_key[0]
            identity = {"platform": platform.value, "external_id": external_id or f"{chat_id}@g.us"}
            connection.execute(insert(chat_identities).values(chat_id=chat_id, **identity))
        return chat_id

    return add_chat


def approve(write_engine, platform, chat_id, **change):
    with write_engine.begin() as connection:
        approve_chat(connection, platform, chat_id, ChatForm(**FORM | change))


def load(read_engine, platform, chat_id):
    with read_engine.connect() as connection:
        return get_chat(connection, platform, chat_id)


def base(platform):
    return f"/admin/{platform}/chats"


def page(ui, url, status=200):
    response = ui.get(url)
    assert response.status_code == status, response.text
    return response.text


def hrefs(html):
    return [a.get("href", "") for a in Document(html).tags("a")]


def test_list_shows_the_pending_chats(ui, add, platform):
    chat_id = add(platform)
    other = Platform.TELEGRAM if platform is Platform.WHATSAPP else Platform.WHATSAPP
    add(other, title="Elsewhere")
    html = page(ui, base(platform))
    assert "Class B2" in html and "Dana" not in html and "Elsewhere" not in html  # a group is not who wrote in it
    assert "02:00 01/01/2026" in html and '<time dir="ltr" datetime="2026-01-01T02:00+02:00">' in html
    assert "Seen 4 times" in html or "4 times" in html
    assert f"{base(platform)}/{chat_id}" in hrefs(html)
    assert 'aria-label="Approve Class B2"' in html
    assert len(Document(html).tags("table")) == 1


def test_tabs_count_and_mark_the_current_state(ui, add, platform, write_engine):
    approve(write_engine, platform, add(platform, title="Approved one"))
    add(platform, title="Gone", state="excluded")
    add(platform, title="Waiting")
    html = page(ui, base(platform) + "?state=approved")
    for text in ("Pending (1)", "Approved (1)", "Excluded (1)"):
        assert text in html
    tabs = [a for a in Document(html).tags("a") if a.get("class") == "tab"]
    assert [a.get("aria-current") for a in tabs] == [None, "page", None]
    assert not Document(html).having("role") or all(a["role"] != "tab" for a in Document(html).having("role"))
    assert "Approved one" in html and "Waiting" not in html
    assert "kita-b2" in html and "school" in html and "7 days" in html
    assert 'aria-label="Edit Approved one"' in html
    assert "Gone" in page(ui, base(platform) + "?state=excluded")


@pytest.mark.parametrize("query", ["?state=nope", "?page=abc", "?page=-3", "?page=99999999999999999999", "?done=nope"])
def test_unknown_query_values_fall_back(ui, add, platform, query):
    add(platform)
    html = page(ui, base(platform) + query)
    assert "Class B2" in html and "nope" not in html
    assert not [a for a in Document(html).having("role") if a["role"] in ("status", "alert")]


def test_search_is_trimmed_cut_and_keeps_the_state(ui, add, platform):
    add(platform, title="Football")
    add(platform, title="x" * 100)
    html = page(ui, base(platform) + "?q=%20foot%20")
    assert "Football" in html and "x" * 100 not in html
    assert 'value="foot"' in html and '<input type="hidden" name="state" value="pending">' in html
    assert 'value="' + "x" * 100 + '"' in page(ui, base(platform) + "?q=" + "x" * 150)


def test_empty_states(ui, platform):
    other_page = "/admin/whatsapp/provider" if platform is Platform.WHATSAPP else "/admin/telegram/connection"
    html = page(ui, base(platform))
    assert "show up here by themselves" in html
    assert hrefs(html).count(other_page) >= 1 and 'data-testid="chats-empty"' in html
    assert "No approved chats" in page(ui, base(platform) + "?state=approved")
    assert "No excluded chats" in page(ui, base(platform) + "?state=excluded")
    searched = page(ui, base(platform) + "?state=approved&q=zzz")
    assert "No chats match" in searched and f"{base(platform)}?state=approved" in hrefs(searched)


def test_pagination(ui, add, platform):
    for number in range(PAGE_SIZE + 1):
        add(platform, title=f"Chat {number:03}", seen=SEEN - number)
    first = page(ui, base(platform))
    assert "Page 1 of 2" in first and "Chat 050" not in first
    assert f"{base(platform)}?state=pending&page=2" in hrefs(first)
    second = page(ui, base(platform) + "?page=2&q=Chat")
    assert "Chat 050" in page(ui, base(platform) + "?page=2")
    assert "Page " not in second or "Page 2 of 2" in second
    assert f"{base(platform)}?state=pending&q=Chat&page=1" in hrefs(second)


def test_names_are_escaped_and_fall_back(ui, add, platform):
    hostile = add(platform, title="<script>x</script>")
    add(platform, title=None, sender="Sender only")
    add(platform, title=None, sender=None, external_id="972500000000@s.whatsapp.net")
    for url in (base(platform), f"{base(platform)}/{hostile}"):
        html = page(ui, url)
        assert "<script>x" not in html and "&lt;script&gt;x&lt;/script&gt;" in html
    html = page(ui, base(platform))
    assert "Sender only" in html and "972500000000" in html and "@s.whatsapp.net" not in html


@pytest.mark.parametrize("language", ["en", "he"])
def test_details_page(ui, add, platform, language, write_engine):
    chat_id = add(platform, external_id="abc@g.us")
    approve(write_engine, platform, add(platform), category="family")
    response = ui.get(f"{base(platform)}/{chat_id}", headers={"cookie": f"lang={language}"})
    assert response.status_code == 200
    html = response.text
    document = Document(html)
    assert len(document.tags("h1")) == 1 and "abc@g.us" in html
    assert '<option value="family">' in html
    inputs = {a.get("name"): a for a in document.tags("input")}
    assert inputs["retention_days"]["value"] == "3"
    for name in ("alias", "category"):
        assert inputs[name]["dir"] == "ltr"
        assert (inputs[name]["autocapitalize"], inputs[name]["spellcheck"]) == ("none", "false")
    assert inputs["alias"]["hx-get"] == f"{base(platform)}/{chat_id}/alias-check"
    assert inputs["alias"]["hx-trigger"] == "input changed delay:400ms"
    assert inputs["alias"]["hx-sync"] == "this:replace"
    assert inputs["alias"]["hx-target"] == "#alias-status"
    current = [a["href"] for a in document.having("aria-current")]
    assert current == [base(platform)] * 2
    ids = {a["id"] for a in document.having("id")}
    for attribute in ("aria-describedby", "for", "list"):
        for element in document.having(attribute):
            assert set(element[attribute].split()) <= ids
    assert '"allowEval":false' in html


def test_unknown_chat_and_other_platform_are_not_found(ui, add, platform):
    other = Platform.TELEGRAM if platform is Platform.WHATSAPP else Platform.WHATSAPP
    elsewhere = add(other, title="Secret title")
    for chat_id in (elsewhere, 9999):
        html = page(ui, f"{base(platform)}/{chat_id}", 404)
        assert "<h1>Chat not found</h1>" in html and "Secret title" not in html
        assert base(platform) in hrefs(html)
        assert ui.post(f"{base(platform)}/{chat_id}/approve", data=FORM).status_code == 404
        assert ui.post(f"{base(platform)}/{chat_id}/exclude").status_code == 404
        assert ui.get(f"{base(platform)}/{chat_id}/alias-check?alias=a").status_code == 404
    assert ui.get(f"{base(platform)}/99999999999999999999").status_code == 422


def test_approve_then_edit(ui, add, platform, read_engine):
    chat_id = add(platform)
    url = f"{base(platform)}/{chat_id}"
    assert ">Approve</button>" in page(ui, url)
    typed = FORM | {"alias": " kita-b2 ", "category": " school ", "description": "  one\r\ntwo  "}
    response = ui.post(f"{url}/approve", data=typed)
    assert (response.status_code, response.headers["location"]) == (303, f"{url}?done=approved")
    chat = load(read_engine, platform, chat_id)
    assert (chat.state, chat.alias, chat.category, chat.description, chat.retention_days) == (
        ChatState.APPROVED, "kita-b2", "school", "  one\ntwo  ", 7,
    )  # fmt: skip
    html = page(ui, f"{url}?done=approved")
    assert 'role="status"' in html and ">Save changes</button>" in html
    response = ui.post(f"{url}/approve", data=FORM | {"retention_days": "9"})
    assert response.headers["location"] == f"{url}?done=saved"


@pytest.mark.parametrize("field, value, message", [
    ("alias", "", "Fill in"),
    ("alias", "Kita B2", "lowercase"),
    ("alias", "a" * 65, "64"),
    ("alias", "taken", "already"),
    ("category", "", "Fill in"),
    ("category", "כיתה", "lowercase"),
    ("description", "d" * 501, "500"),
    ("retention_days", "0", "365"),
    ("retention_days", "abc", "365"),
])  # fmt: skip
def test_form_problems(ui, add, platform, write_engine, read_engine, field, value, message):
    approve(write_engine, platform, add(platform), alias="taken")
    chat_id = add(platform)
    response = ui.post(f"{base(platform)}/{chat_id}/approve", data=FORM | {field: value})
    assert response.status_code == 422
    document = Document(response.text)
    control = next(a for _, a, _ in document.elements if a.get("id") == field)
    assert control["aria-invalid"] == "true" and f"{field}-error" in control["aria-describedby"].split()
    error = response.text.split(f'id="{field}-error"')[1].split("</p>")[0]
    assert message in error
    assert [a for a in document.having("role") if a["role"] == "alert"]
    assert f"#{field}" in hrefs(response.text)
    if value:
        assert value in response.text
    assert "כיתה ב" in response.text or field == "description"
    assert load(read_engine, platform, chat_id).state is ChatState.PENDING


def test_alias_check_is_a_fragment(ui, add, platform, write_engine, read_engine):
    approve(write_engine, platform, add(platform), alias="taken")
    chat_id = add(platform)
    url = f"{base(platform)}/{chat_id}/alias-check"
    for alias, message in (("free", "available"), ("taken", "already"), ("No", "lowercase"), ("", "Fill in")):
        html = page(ui, f"{url}?alias={alias}")
        assert message in html and "<html" not in html
    assert load(read_engine, platform, chat_id).alias is None


@pytest.mark.parametrize("state", ["pending", "approved", "excluded"])
def test_exclude_section(ui, add, platform, state, write_engine):
    chat_id = add(platform)
    if state != "pending":
        with write_engine.begin() as connection:
            connection.execute(update(chats).values(state=state))
    html = page(ui, f"{base(platform)}/{chat_id}")
    document = Document(html)
    forms = [a for a in document.tags("form") if a.get("action", "").endswith("/exclude")]
    assert len(forms) == (state != "excluded")
    assert len([a for a in document.tags("dialog") if a["id"] == "exclude-dialog"]) == (state == "approved")
    assert bool([a for a in document.having("data-dialog-open") if a["data-dialog-open"] == "exclude-dialog"]) == (
        state == "approved"
    )


def test_exclude_deletes_the_messages(ui, add, platform, write_engine, read_engine):
    chat_id = add(platform)
    with write_engine.begin() as connection:
        row = {"chat_id": chat_id, "external_msg_id": "m", "from_me": 0, "timestamp": 1, "msg_type": "text"}
        connection.execute(insert(messages).values(text="hi", **row))
    url = f"{base(platform)}/{chat_id}"
    response = ui.post(f"{url}/exclude")
    assert (response.status_code, response.headers["location"]) == (303, f"{url}?done=excluded")
    with read_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(messages)) == 0
    assert load(read_engine, platform, chat_id).state is ChatState.EXCLUDED


def test_lock_discovery(ui, platform, read_engine):
    def locked():
        with read_engine.connect() as connection:
            return is_discovery_locked(connection, platform)

    assert "Turn on" in page(ui, base(platform))
    for value, done in (("on", "locked"), ("off", "unlocked")):
        response = ui.post(f"{base(platform)}/lock", data={"locked": value})
        assert response.headers["location"] == f"{base(platform)}?done={done}"
        assert locked() is (value == "on")
        html = page(ui, f"{base(platform)}?done={done}")
        assert 'role="status"' in html and ("Turn off" if value == "on" else "Turn on") in html
    for bad in ({"locked": "yes"}, {}):
        assert ui.post(f"{base(platform)}/lock", data=bad).status_code == 422
    assert locked() is False


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_a_busy_writer_answers_503_and_keeps_the_input(ui, add, platform, monkeypatch, error):
    chat_id = add(platform)

    async def refuse(name, job):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    url = f"{base(platform)}/{chat_id}"
    response = ui.post(f"{url}/approve", data=FORM | {"alias": "typed-alias"})
    assert response.status_code == 503
    assert 'value="typed-alias"' in response.text and 'role="alert"' in response.text
    for answer in (ui.post(f"{url}/exclude"), ui.post(f"{base(platform)}/lock", data={"locked": "on"})):
        assert answer.status_code == 503 and 'role="alert"' in answer.text


def test_a_really_full_queue_answers_503(settings, database, add, platform):
    with build_client(replace(settings, queue_max_size=1)) as client:
        queue = client.app.state.write_queue

        def fill():
            queue._queue.put_nowait(object())

        client.portal.call(queue._worker.cancel)
        client.portal.call(asyncio.sleep, 0)
        client.portal.call(fill)
        response = client.post(f"{base(platform)}/lock", data={"locked": "on"})
        assert response.status_code == 503
        client.portal.call(lambda: (queue._queue.get_nowait(), queue._queue.task_done()))


def test_sending_is_a_choice_for_whatsapp_only(ui, add, read_engine, platform):
    chat_id = add(platform)
    url = f"{base(platform)}/{chat_id}"
    has_box = platform is Platform.WHATSAPP
    assert ('id="allow_sending"' in page(ui, url)) is has_box
    ui.post(f"{url}/approve", data=FORM)
    assert load(read_engine, platform, chat_id).allow_sending == 0
    ui.post(f"{url}/approve", data=FORM | {"allow_sending": "on"})
    assert load(read_engine, platform, chat_id).allow_sending == int(has_box)
    if has_box:
        assert 'name="allow_sending" value="on" checked' in page(ui, url)


# --- one click: approve or exclude from a list


def waiting_actions(html, chat_id):
    """The decisions offered for a chat. Deleting it is none."""
    actions = [form.get("action", "") for form in Document(html).tags("form")]
    return [action for action in actions if f"/{chat_id}/" in action and not action.endswith("/forget")]


def test_one_click_starts_listening(ui, add, platform, read_engine):
    chat_id = add(platform, title="Class B2")
    url = f"{base(platform)}/{chat_id}"
    for place in (base(platform), "/admin/home"):
        assert waiting_actions(page(ui, place), chat_id) == [f"{url}/accept", f"{url}/exclude"]
    done = ui.post(f"{url}/accept", data={"back": "list"})
    assert (done.status_code, done.headers["location"]) == (303, f"{base(platform)}?decided={chat_id}")
    chat = load(read_engine, platform, chat_id)
    assert (chat.state, chat.alias, chat.category, chat.retention_days, chat.allow_sending) == (
        ChatState.APPROVED, "class-b2", "general", 3, 0
    )  # fmt: skip
    html = page(ui, done.headers["location"])
    assert "Class B2" in Document(html).texts and url in hrefs(html)
    assert waiting_actions(html, chat_id) == []


def test_one_click_excludes(ui, add, platform, read_engine):
    chat_id = add(platform)
    done = ui.post(f"{base(platform)}/{chat_id}/exclude", data={"back": "home"})
    assert done.headers["location"] == f"/admin/home?decided={chat_id}"
    assert load(read_engine, platform, chat_id).state is ChatState.EXCLUDED
    assert f"{base(platform)}/{chat_id}" in hrefs(page(ui, done.headers["location"]))


@pytest.mark.parametrize("state", ["approved", "excluded"])
def test_an_old_page_cannot_change_a_decision(ui, add, platform, read_engine, state):
    chat_id = add(platform, state=state, alias="mine", category="family")
    ui.post(f"{base(platform)}/{chat_id}/accept", data={"back": "list"})
    chat = load(read_engine, platform, chat_id)
    assert (chat.state, chat.alias, chat.category) == (ChatState(state), "mine", "family")


def test_one_click_on_a_missing_chat(ui, platform):
    assert ui.post(f"{base(platform)}/99/accept").status_code == 404


@pytest.mark.parametrize("back", ["https://evil.example", "", "/admin/x"])
def test_one_click_returns_only_to_our_pages(ui, add, platform, back):
    chat_id = add(platform)
    assert ui.post(f"{base(platform)}/{chat_id}/accept", data={"back": back}).headers["location"] == f"{base(platform)}?decided={chat_id}"


def hidden_fields(html, chat_id, action):
    """The hidden fields of one decision form."""
    for tag, attributes, parents in Document(html).elements:
        form = dict(parents).get("form", {})
        if tag == "input" and form.get("action", "").endswith(f"/{chat_id}/{action}"):
            yield attributes["name"], attributes["value"]


@pytest.mark.parametrize("action", ["accept", "exclude"])
def test_a_decision_keeps_the_search_the_kind_and_the_page(ui, add, platform, action):
    search = 'a&b="c" <d>#'
    for number in range(PAGE_SIZE + 2):
        chat_id = add(platform, title=f"{search} {number:03}", seen=SEEN - number)
    place = base(platform) + "?" + urlencode({"q": search, "kind": "group", "page": 2})
    fields = dict(hidden_fields(page(ui, place), chat_id, action))
    assert fields == {"back": "list", "q": search, "kind": "group", "page": "2"}
    done = ui.post(f"{base(platform)}/{chat_id}/{action}", data=fields)
    assert done.headers["location"] == f"{base(platform)}?" + urlencode(
        {"decided": chat_id, "kind": "group", "q": search, "page": 2}
    )
    assert "Page 2 of 2" in page(ui, done.headers["location"])


@pytest.mark.parametrize("action", ["accept", "exclude"])
def test_a_decision_takes_no_hostile_filter(ui, add, platform, action):
    chat_id = add(platform)
    data = {"back": "list", "q": "  x\r\nLocation: https://evil.example&state=excluded " + "y" * 150, "kind": "nope", "page": "2&x=1"}
    location = ui.post(f"{base(platform)}/{chat_id}/{action}", data=data).headers["location"]
    assert location == f"{base(platform)}?" + urlencode({"decided": chat_id, "q": data["q"].strip()[:100]})


def test_a_decision_from_home_carries_no_filter(ui, add, platform):
    chat_id = add(platform)
    assert dict(hidden_fields(page(ui, "/admin/home"), chat_id, "accept")) == {"back": "home"}
    done = ui.post(f"{base(platform)}/{chat_id}/accept", data={"back": "home", "q": "x", "kind": "group", "page": "2"})
    assert done.headers["location"] == f"/admin/home?decided={chat_id}"


@pytest.mark.parametrize(
    ("title", "alias"),
    [("Class B2", "class-b2"), ("  Python -- Israel! ", "python-israel"), ("הורים כיתה ב", "group-{id}"), (None, "group-{id}"),
     ("+972 50-123-4567", "group-{id}"), ("Dana 0501234567", "group-{id}"), ("x" * 90, "x" * 50), ("taken", "taken-{id}")],
)  # fmt: skip
def test_the_suggested_alias(ui, add, write_engine, platform, title, alias):
    """Agents see the alias, so a phone number must not end up in it."""
    approve(write_engine, platform, add(platform), alias="taken")
    chat_id = add(platform, title=title)
    html = page(ui, f"{base(platform)}/{chat_id}")
    values = {tag["name"]: tag.get("value") for tag in Document(html).tags("input") if "name" in tag}
    assert (values["alias"], values["category"]) == (alias.format(id=chat_id), "general")


def test_who_reads_the_chat_that_was_just_approved(ui, add, write_engine):
    platform, now = Platform.WHATSAPP, 1
    with write_engine.begin() as connection:
        create_agent(connection, AgentForm("Reader", "reader", "", ("whatsapp",), ("general",)), now)
        create_agent(connection, AgentForm("Other", "other", "", ("whatsapp",), ("family",)), now)
        off, _ = create_agent(connection, AgentForm("Switched off", "off", "", ("whatsapp",), ("general",)), now)
        set_agent_active(connection, off, False)
    chat_id = add(platform)
    texts = Document(page(ui, ui.post(f"{base(platform)}/{chat_id}/accept").headers["location"])).texts
    assert "Reader" in texts and "Other" not in texts and "Switched off" not in texts


@pytest.mark.parametrize("value", ["99", "x", "-1", "9" * 30])
def test_an_unknown_decided_chat_shows_nothing(ui, platform, value):
    for place in (base(platform), "/admin/home"):
        assert 'data-testid="decided"' not in page(ui, f"{place}?decided={value}")


def test_an_old_page_cannot_delete_what_an_approved_chat_stored(ui, add, platform, write_engine, read_engine):
    """The list may still offer Exclude while another tab approved the chat, and excluding deletes messages."""
    chat_id = add(platform)
    url = f"{base(platform)}/{chat_id}"
    ui.post(f"{url}/accept")
    with write_engine.begin() as connection:
        values = {"external_msg_id": "1", "from_me": 0, "timestamp": SEEN, "msg_type": "text", "text": "kept"}
        connection.execute(insert(messages).values(chat_id=chat_id, **values))
    for back in ("home", "list"):
        assert ui.post(f"{url}/exclude", data={"back": back}).status_code == 303
    assert load(read_engine, platform, chat_id).state is ChatState.APPROVED
    with read_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(messages)) == 1
    ui.post(f"{url}/exclude")  # on its own page, where a dialog asks first
    assert load(read_engine, platform, chat_id).state is ChatState.EXCLUDED


def test_a_free_alias_is_always_found(ui, add, platform, read_engine):
    first = add(platform, title="Family")
    for title in (f"Family {first + 2}", "Family"):
        add(platform, title=title)
    for chat_id in (first, first + 1, first + 2):
        assert ui.post(f"{base(platform)}/{chat_id}/accept").status_code == 303
    assert load(read_engine, platform, first + 2).state is ChatState.APPROVED
