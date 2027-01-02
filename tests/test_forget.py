"""Deleting a chat from the list: everything goes, and the next message brings it back as a new chat."""

import time
from html import unescape

import pytest
from sqlalchemy import func, insert, select
from test_admin_ui import Document, build_client

from functions.funcs_agents import AgentForm, create_agent
from functions.funcs_backup import carry_over
from functions.funcs_chats import ChatForm, ChatNotFound, approve_chat, exclude_chat, get_chat, set_discovery_lock
from functions.funcs_contacts import rename_contact
from functions.funcs_db import create_write_engine, migrate
from functions.funcs_forget import forget_all, forget_chat
from functions.funcs_i18n import Language, translator
from functions.funcs_ingest import apply_event
from functions.funcs_writer import QueueFull
from models.events import (
    ChatRef, ChatState, ChatType, IdentifierType, MessageType, NormalizedMessage, NormalizedRevoke, Person, Platform, Quote,
)  # fmt: skip
from models.tables import chat_identities, chat_members, chats, contacts, forgotten_chats, messages, sent_messages

WA = Platform.WHATSAPP
NOW = int(time.time())
GROUP, OTHER = ChatRef(ChatType.GROUP, ("1@g.us",), "Updates"), ChatRef(ChatType.GROUP, ("2@g.us",), "Family")
PHONE = "972500000001"
DANA = Person(((IdentifierType.JID, f"{PHONE}@s.whatsapp.net"), (IdentifierType.PHONE, PHONE)), "Dana")
AVI = Person(((IdentifierType.LID, "55@lid"),), "Avi")
PRIVATE = ChatRef(ChatType.PRIVATE, (f"{PHONE}@s.whatsapp.net",))


def write(db, chat=GROUP, sender=DANA, name="m1", at=NOW - 100, text="private words", quote=None):
    apply_event(db, NormalizedMessage(WA, chat, name, False, at * 1000, MessageType.TEXT, sender, text, quote=quote), at * 1000)
    return db.scalar(select(chat_identities.c.chat_id).where(chat_identities.c.external_id == chat.external_ids[0]))


def add(db, state="approved", chat=GROUP, alias="updates", **message):
    chat_id = write(db, chat, **message)
    if state != "pending":
        approve_chat(db, WA, chat_id, ChatForm(alias, "city"))
        write(db, chat, **message)
    if state == "excluded":
        exclude_chat(db, WA, chat_id)
    return chat_id


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


def count(db, table):
    return db.scalar(select(func.count()).select_from(table))


@pytest.mark.parametrize("state", list(ChatState))
def test_a_deleted_chat_comes_back_as_a_new_one(db, state):
    chat_id = add(db, state.value, quote=Quote("old", MessageType.TEXT, AVI, "x"))
    forget_chat(db, WA, chat_id, state, NOW)
    for table in (chats, chat_identities, messages, chat_members, contacts):
        assert count(db, table) == 0, table.name
    new = write(db, name="m2", at=NOW + 5)
    found = get_chat(db, WA, new)
    assert (found.state, found.seen_count, found.alias, found.category) == (ChatState.PENDING, 1, None, None)
    assert count(db, messages) == 0


def test_only_a_hash_stays(db, database):
    forget_chat(db, WA, add(db, chat=PRIVATE), None, NOW)
    [row] = db.execute(select(forgotten_chats)).all()
    assert len(row.id_hash) == 64 and PHONE not in row.id_hash and row.forgotten_at == NOW


def test_people_somebody_still_needs_stay(db):
    chat_id = add(db)
    write(db, sender=AVI, name="m2")
    add(db, chat=OTHER, alias="family")  # Dana writes there too
    rename_contact(db, db.scalar(select(contacts.c.id).where(contacts.c.push_name == "Avi")), "My brother")
    forget_chat(db, WA, chat_id, None, NOW)
    assert set(db.scalars(select(contacts.c.push_name))) == {"Dana", "Avi"}
    assert count(db, messages) == 1


def test_somebody_with_a_private_chat_of_their_own_stays(db):
    write(db, PRIVATE)
    chat_id = add(db)
    forget_chat(db, WA, chat_id, None, NOW)
    assert list(db.scalars(select(contacts.c.push_name))) == ["Dana"]


def test_an_old_list_deletes_nothing_that_changed(db):
    chat_id = add(db)
    with pytest.raises(ChatNotFound):
        forget_chat(db, WA, chat_id, ChatState.PENDING, NOW)
    with pytest.raises(ChatNotFound):
        forget_chat(db, Platform.TELEGRAM, chat_id, None, NOW)
    assert count(db, messages) == 1


def test_what_was_deleted_by_its_writer_stays_deleted(db):
    chat_id = add(db)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m1", False), NOW * 1000)
    forget_chat(db, WA, chat_id, None, NOW)
    add(db)
    assert db.scalar(select(messages.c.text)) is None


def test_all_of_a_state(db):
    add(db, "pending")
    add(db, "excluded", OTHER, "family")
    add(db, "approved", PRIVATE, "dana")
    assert forget_all(db, WA, ChatState.PENDING, NOW) == 1 and forget_all(db, WA, ChatState.EXCLUDED, NOW) == 1
    assert list(db.scalars(select(chats.c.alias))) == ["dana"]
    with pytest.raises(ValueError, match="one by one"):
        forget_all(db, WA, ChatState.APPROVED, NOW)


# --- restoring an older backup


@pytest.fixture
def restored(tmp_path):
    """A backup from before, with two approved groups."""
    path = tmp_path / "old" / "a.db"
    path.parent.mkdir()
    migrate(path)
    engine = create_write_engine(path)
    with engine.begin() as connection:
        add(connection)
        add(connection, chat=OTHER, alias="family", text="stays")
        yield connection
    engine.dispose()


def test_a_restore_does_not_bring_it_back(db, restored):
    forget_chat(db, WA, add(db), None, NOW)
    add(db, chat=OTHER, alias="family")
    carry_over(db, restored)
    assert list(restored.scalars(select(messages.c.text))) == ["stays"] and count(restored, chats) == 1
    assert count(restored, forgotten_chats) == 1  # also for the restore after this one


def test_after_it_came_back_only_the_old_messages_stay_away(db, restored):
    forget_chat(db, WA, add(db), None, NOW - 50)
    add(db, name="m9", at=NOW - 10)
    write(restored, name="m9", at=NOW - 10, text="after")
    carry_over(db, restored)
    assert set(restored.scalars(select(messages.c.text))) == {"after", "stays"}


def test_a_new_server_takes_everything(db, restored):
    carry_over(db, restored)
    assert count(restored, messages) == 2


# --- the pages


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


@pytest.fixture
def group(write_engine):
    def make(state):
        with write_engine.begin() as connection:
            return add(connection, state)

    return make


@pytest.mark.parametrize("state", list(ChatState))
def test_deleting_from_the_list_keeps_the_place(ui, group, read_engine, state):
    chat_id = group(state.value)
    html = ui.get(f"/admin/whatsapp/chats?state={state}").text
    action = f"/admin/whatsapp/chats/{chat_id}/forget"
    assert [a.get("action") for a in Document(html).tags("form")].count(action) == 1
    assert ("<dialog class=\"confirm\" id=\"forget-" + str(chat_id) in html) is (state is ChatState.APPROVED)  # only this one loses messages
    response = ui.post(action, data={"state": state.value, "q": "a & b", "kind": "group", "page": "2"})
    assert response.headers["location"] == f"/admin/whatsapp/chats?state={state}&done=forgotten&kind=group&q=a+%26+b&page=2"
    with read_engine.connect() as connection:
        assert count(connection, chats) == 0
    assert translator(Language.EN)("done.forgotten") in unescape(ui.get(response.headers["location"]).text)


@pytest.mark.parametrize("state", list(ChatState))
def test_the_page_of_a_chat_can_delete_it(ui, group, state):
    html = ui.get(f"/admin/whatsapp/chats/{group(state.value)}").text
    wanted = "forget.approved" if state is ChatState.APPROVED else "forget.explain"
    assert translator(Language.EN)(wanted) in unescape(html) and "/forget" in html


def test_refused_deletions(ui, group, read_engine, monkeypatch):
    chat_id = group("approved")
    url = f"/admin/whatsapp/chats/{chat_id}/forget"
    assert [ui.post(url, data=data).status_code for data in ({}, {"state": "x"}, {"state": "pending"})] == [422, 422, 404]
    assert ui.post("/admin/telegram/chats/1/forget", data={"state": "approved"}).status_code == 404
    assert ui.post("/admin/whatsapp/chats/forget-all", data={"state": "approved"}).status_code == 422

    async def refuse(*_):
        raise QueueFull

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    assert ui.post(url, data={"state": "approved"}).status_code == 503
    with read_engine.connect() as connection:
        assert count(connection, messages) == 1


def test_everything_that_waits_goes_in_one_click(ui, write_engine):
    with write_engine.begin() as connection:
        add(connection, "pending")
        add(connection, "pending", OTHER)
    assert "Delete 2 waiting chats?" in ui.get("/admin/whatsapp/chats").text
    response = ui.post("/admin/whatsapp/chats/forget-all", data={"state": "pending"})
    html = ui.get(response.headers["location"]).text
    assert 'data-testid="chats-empty"' in html and 'data-testid="forget-all"' not in html


def test_a_locked_list_says_that_nothing_comes_back(ui, group, write_engine):
    group("pending")
    with write_engine.begin() as connection:
        set_discovery_lock(connection, WA, True, 1)
    assert translator(Language.EN)("forget.locked") in unescape(ui.get("/admin/whatsapp/chats?done=forgotten").text)


def test_the_list_of_sent_messages_goes_too(db):
    chat_id = add(db)
    agent_id, _ = create_agent(db, AgentForm("Helper", "helper", "", ("whatsapp",), ("city",), "400"), 1)
    db.execute(insert(sent_messages).values(agent_id=agent_id, chat_id=chat_id, sent_at=1, status="accepted"))
    forget_chat(db, WA, chat_id, None, NOW)
    assert count(db, sent_messages) == 0
