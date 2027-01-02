"""The last message of a chat that waits: one per chat, for the admin only, gone with any decision or deletion."""

import time
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_admin_ui import build_client
from test_communities import COMMUNITY, GROUP, NAME, PARENT, Wasender, start  # noqa: F401
from test_communities import add_group

from functions.funcs_agents import AgentForm, create_agent, list_agents
from functions.funcs_backup import carry_over
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat, set_discovery_lock
from functions.funcs_db import create_write_engine, migrate
from functions.funcs_forget import forget_chat
from functions.funcs_i18n import Language, translator
from functions.funcs_ingest import apply_event
from functions.funcs_retention import truncate_wal
from functions.funcs_transcript import NothingFound, find_agent_chat, list_agent_chats
from functions.funcs_waiting import MAX_TEXT, read_waiting
from models.events import (
    ChatRef, ChatType, IdentifierType, MessageType, NormalizedEdit, NormalizedMessage, NormalizedRevoke, Person, Platform,
)  # fmt: skip
from models.tables import chat_identities, chats, messages, waiting_messages

WA = Platform.WHATSAPP
NOW = time.time_ns() // 10**6
CLASS = ChatRef(ChatType.GROUP, ("111@g.us",), "Class")
DANA = Person(((IdentifierType.LID, "5@lid"),), "Dana")
SECRET = "a private sentence"
HOSTILE = "<script>alert(1)</script>"


def send(db, text=SECRET, name="m1", at=NOW - 5000, chat=CLASS, sender=DANA, **changes):
    values = {"from_me": False, "msg_type": MessageType.TEXT, "sender": sender} | changes
    apply_event(db, NormalizedMessage(WA, chat, name, values["from_me"], at, values["msg_type"], values["sender"], text), NOW)
    return db.scalar(select(chat_identities.c.chat_id).where(chat_identities.c.external_id == chat.external_ids[0]))


def kept(db):
    return list(db.scalars(select(waiting_messages.c.text)))


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


def test_only_the_newest_is_kept(db):
    send(db)
    send(db, "newer", "m2", NOW - 1000)
    send(db, "came late", "m0", NOW - 9000)
    assert kept(db) == ["newer"]


def test_a_long_text_is_cut(db):
    send(db, "word\n" * 500)
    [text] = kept(db)
    assert len(text) == MAX_TEXT + 1 and "\n" not in text


@pytest.mark.parametrize("decide", [
    lambda db, chat: approve_chat(db, WA, chat, ChatForm("class", "school")),
    lambda db, chat: exclude_chat(db, WA, chat),
    lambda db, chat: forget_chat(db, WA, chat, None, 5),
])  # fmt: skip
def test_every_decision_deletes_it(write_engine, database, decide):
    with write_engine.begin() as db:
        decide(db, send(db))
        assert kept(db) == [] and db.scalar(select(func.count()).select_from(messages)) == 0
    truncate_wal(write_engine)
    assert SECRET.encode() not in database.read_bytes()


def test_excluded_and_locked_chats_keep_nothing(db):
    exclude_chat(db, WA, send(db))
    send(db, name="m2")
    other = ChatRef(ChatType.GROUP, ("222@g.us",))
    send(db, "before the lock", chat=other)
    set_discovery_lock(db, WA, True, 1)
    send(db, "after the lock", "m3", NOW, chat=other)
    assert kept(db) == ["before the lock"]


def test_a_message_its_writer_deleted_is_gone_and_does_not_come_back(db):
    send(db)
    apply_event(db, NormalizedRevoke(WA, CLASS, "m1", False), NOW)
    assert kept(db) == []
    send(db)  # a late copy
    assert kept(db) == []


def test_a_deletion_that_comes_before_the_message(db):
    send(db, "first")
    apply_event(db, NormalizedRevoke(WA, CLASS, "m2", False), NOW)
    send(db, SECRET, "m2", NOW - 1000)
    assert kept(db) == ["first"]


def test_a_deletion_in_another_chat_touches_nothing(db):
    send(db)
    apply_event(db, NormalizedRevoke(WA, ChatRef(ChatType.GROUP, ("222@g.us",)), "m1", False), NOW)
    assert kept(db) == [SECRET]


def test_an_edit_shows_the_new_text(db):
    send(db)
    apply_event(db, NormalizedEdit(WA, CLASS, "m1", NOW, "corrected", False, DANA), NOW)
    apply_event(db, NormalizedEdit(WA, CLASS, "m1", NOW, "not mine", True, None), NOW)
    assert kept(db) == ["corrected"]


def test_agents_never_get_it(db):
    chat_id = send(db)
    create_agent(db, AgentForm("Helper", "helper", "", ("whatsapp",), ("school",), "400"), 1)
    [agent] = list_agents(db)
    assert list_agent_chats(db, agent, None, None, NOW, {"whatsapp": "ok"}) == []
    with pytest.raises(NothingFound):
        find_agent_chat(db, agent, "whatsapp", "class")
    approve_chat(db, WA, chat_id, ChatForm("class", "school"))
    assert SECRET not in str(list_agent_chats(db, agent, None, None, NOW, {"whatsapp": "ok"})) and read_waiting(db, [chat_id]) == {}


def test_a_restore_respects_deletions_and_decisions(db, tmp_path):
    path = tmp_path / "old" / "a.db"
    path.parent.mkdir()
    migrate(path)
    engine = create_write_engine(path)
    other = ChatRef(ChatType.GROUP, ("222@g.us",))
    with engine.begin() as restored:
        for connection in (db, restored):
            send(connection)
            send(connection, "of an excluded one", chat=other)
        apply_event(db, NormalizedRevoke(WA, CLASS, "m1", False), NOW)
        exclude_chat(db, WA, db.scalar(select(chat_identities.c.chat_id).where(chat_identities.c.external_id == "222@g.us")))
        carry_over(db, restored)
        assert kept(restored) == []
    engine.dispose()


def test_a_twin_that_is_joined_leaves_nothing(db):
    """A person known under a phone id and a LID: two waiting chats become one."""
    phone, lid = ChatRef(ChatType.PRIVATE, ("972500000001@s.whatsapp.net",)), ChatRef(ChatType.PRIVATE, ("5@lid",))
    send(db, "one", "a", chat=phone)
    send(db, "two", "b", chat=lid)
    send(db, "three", "c", NOW, chat=ChatRef(ChatType.PRIVATE, ("5@lid", "972500000001@s.whatsapp.net")))
    assert kept(db) == ["three"] and db.scalar(select(func.count()).select_from(chats)) == 1


# --- the pages


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


def test_it_is_shown_where_the_decision_is_made(ui, write_engine):
    with write_engine.begin() as db:
        chat_id = send(db, HOSTILE)
    for address in ("/admin/whatsapp/chats", "/admin/home", f"/admin/whatsapp/chats/{chat_id}"):
        html = ui.get(address).text
        assert html.count('data-testid="last-message"') == 1 and HOSTILE in unescape(html) and "<script>alert" not in html, address
    ui.post(f"/admin/whatsapp/chats/{chat_id}/accept", data={"back": "list"})
    for address in ("/admin/whatsapp/chats?state=approved", f"/admin/whatsapp/chats/{chat_id}"):
        assert "last-message" not in ui.get(address).text


@pytest.mark.parametrize("kind", [kind for kind in MessageType if kind not in (MessageType.TEXT, MessageType.REVOKED)])
@pytest.mark.parametrize("language", list(Language))
def test_a_file_says_what_it_is(ui, write_engine, kind, language):
    with write_engine.begin() as db:
        send(db, None, msg_type=kind, from_me=True, sender=None)
    html = unescape(ui.get("/admin/whatsapp/chats", headers={"cookie": f"lang={language}"}).text)
    t = translator(language)
    assert f"[{t(f'waiting.kind.{kind}')}]" in html and f"<b>{t('waiting.me')}</b>" in html


# --- asking for the community


def ask(client, chat_id):
    return client.post(f"/admin/whatsapp/chats/{chat_id}/ask-name", headers={"Sec-Fetch-Site": "same-origin"}, follow_redirects=False)


def client_of(start):
    return start.__closure__ and next(cell.cell_contents for cell in start.__closure__ if isinstance(cell.cell_contents, TestClient))


@pytest.mark.parametrize(
    ("server", "answer"),
    [(Wasender(linkedParent=PARENT), "found"), (Wasender(), "none"), (lambda: None, "no_answer"), ("no parent name", "unnamed")],
)  # fmt: skip
def test_asking_now_says_what_came_out(start, write_engine, server, answer):  # noqa: F811
    import httpx2

    if answer == "no_answer":
        server = lambda _: httpx2.Response(404)  # noqa: E731
    elif answer == "unnamed":
        server = Wasender(linkedParent=PARENT)
        del server.groups[PARENT]
    chat_id = add_group(write_engine, community=None)
    client = client_of(start(server))
    response = ask(client, chat_id)
    assert response.headers["location"] == f"/admin/whatsapp/chats/{chat_id}?done=community_{answer}"
    html = unescape(client.get(response.headers["location"]).text)
    assert translator(Language.EN)(f"done.community_{answer}") in html
    assert (f"{NAME} ({COMMUNITY})" in html) is (answer == "found")


def test_only_a_group_of_whatsapp_can_be_asked_about(ui, write_engine):
    excluded = add_group(write_engine, state="excluded")
    telegram = add_group(write_engine, group="-1", platform=Platform.TELEGRAM)
    assert ask(ui, excluded).status_code == 422 and ask(ui, 999).status_code == 404
    assert ui.post(f"/admin/telegram/chats/{telegram}/ask-name").status_code == 422
    for address in (f"/admin/whatsapp/chats/{excluded}", f"/admin/telegram/chats/{telegram}"):
        assert "ask-name" not in ui.get(address).text
