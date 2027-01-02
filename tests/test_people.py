"""A chat is a person or a group. In an approved group everybody who wrote is known, and can be given a name."""

import re
import sqlite3

import pytest
from sqlalchemy import func, select
from test_admin_ui import Document, build_client

from functions.funcs_chats import ChatForm, approve_chat, exclude_chat, get_chat, list_chats
from functions.funcs_contacts import get_contact, merge_contacts, rename_contact
from functions.funcs_crypto import SecretBox
from functions.funcs_db import downgrade, migrate
from functions.funcs_i18n import Language, translator
from functions.funcs_ingest import apply_event
from functions.funcs_people import list_members
from functions.funcs_secrets import SecretName, save_secret
from models.events import ChatRef, ChatState, ChatType, IdentifierType, MessageType, NormalizedMessage, Person, Platform
from models.tables import chat_members, chats, contacts

WA, TG = Platform.WHATSAPP, Platform.TELEGRAM
NOW = 1_800_000_000_000
TEXT = translator(Language.EN)
GROUP = ChatRef(ChatType.GROUP, ("120363000000000001@g.us",))
DANA, AVI = ("972500000001", "Dana"), ("972500000002", "Avi")


def person(who):
    number, name = who
    return Person(((IdentifierType.JID, f"{number}@s.whatsapp.net"), (IdentifierType.PHONE, number)), name)


def write(db, chat, who, number, at=NOW):
    values = {"platform": WA, "chat": chat, "external_msg_id": f"m{number}", "from_me": who is None, "timestamp_ms": at}
    return apply_event(db, NormalizedMessage(**values, msg_type=MessageType.TEXT, sender=person(who) if who else None, text="private words"), NOW)


def private(who):
    return ChatRef(ChatType.PRIVATE, (f"{who[0]}@s.whatsapp.net",))


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


@pytest.fixture
def group(write_engine):
    """An approved group where Dana wrote twice and Avi once. Returns its address."""
    with write_engine.begin() as db:
        write(db, GROUP, DANA, 0)
        approve_chat(db, WA, 1, ChatForm("class", "school"))
        for number, who in enumerate((DANA, AVI, DANA, None), 1):
            write(db, GROUP, who, number, NOW + number)
    return "/admin/whatsapp/chats/1"


def members(db, chat_id=1):
    return [(member.contact.push_name, member.message_count) for member in list_members(db, chat_id)[0]]


# --- what is known


def test_a_group_is_never_shown_as_the_person_who_wrote(ui, write_engine):
    with write_engine.begin() as db:
        write(db, GROUP, DANA, 1)
        write(db, private(AVI), AVI, 2)
    for path in ("/admin/whatsapp/chats", "/admin/home", "/admin/whatsapp/chats/1"):
        html = ui.get(path).text
        texts = Document(html).texts
        names = re.findall(r'<h1><bdi[^>]*>([^<]+)|class="chat-name"[^>]*><bdi[^>]*>([^<]+)', html)
        assert "120363000000000001" in texts and "Dana" not in {name for pair in names for name in pair}, path
        assert any("Dana" in text for text in texts), path  # only as "wrote last", while the name is not known
    texts = Document(ui.get("/admin/whatsapp/chats").text).texts
    assert "Avi" in texts and texts.count(TEXT("chat.type.private")) and texts.count(TEXT("chat.type.group"))


def test_a_pending_group_keeps_nobody(db):
    write(db, GROUP, DANA, 1)
    write(db, GROUP, AVI, 2)
    assert db.scalar(select(func.count()).select_from(chat_members)) == 0
    assert db.scalar(select(func.count()).select_from(contacts)) == 0


def test_everybody_who_writes_in_an_approved_group_is_listed(db):
    write(db, GROUP, DANA, 0)
    approve_chat(db, WA, 1, ChatForm("class", "school"))
    for number, who in enumerate((DANA, AVI, DANA, None, DANA), 1):
        write(db, GROUP, who, number if number != 5 else 3, NOW + number)  # the last one is a repeat
    assert members(db) == [("Dana", 2), ("Avi", 1)]
    exclude_chat(db, WA, 1)
    assert members(db) == []


def test_a_private_chat_has_no_list(db):
    write(db, private(DANA), DANA, 0)
    approve_chat(db, WA, 1, ChatForm("dana", "family"))
    write(db, private(DANA), DANA, 1)
    assert members(db) == []


def test_two_contacts_that_become_one_are_one_member(write_engine, group):
    with write_engine.begin() as db:
        dana, avi = (member.contact.id for member in list_members(db, 1)[0])
        merge_contacts(db, avi, dana)
        [only] = list_members(db, 1)[0]
    assert (only.contact.id, only.message_count, only.last_seen_at) == (avi, 3, NOW + 3)


def test_an_update_finds_the_people_of_stored_messages(database, write_engine, group):
    downgrade(database, "0011")
    migrate(database)
    with sqlite3.connect(database) as connection:
        assert sorted(connection.execute("SELECT message_count FROM chat_members").fetchall()) == [(1,), (2,)]
    connection.close()


def test_the_name_of_a_person_names_the_private_chat(db):
    write(db, private(DANA), DANA, 0)
    approve_chat(db, WA, 1, ChatForm("dana", "family"))
    write(db, private(DANA), DANA, 1)
    rename_contact(db, 1, "Dana from work")
    assert get_chat(db, WA, 1).person_name == "Dana from work"
    assert [chat.person_name for chat in list_chats(db, WA, ChatState.APPROVED, "from work").items] == ["Dana from work"]


def test_a_named_person_does_not_name_the_group(write_engine, group):
    with write_engine.begin() as db:
        rename_contact(db, 1, "Dana from work")
        assert get_chat(db, WA, 1).person_name is None


@pytest.mark.parametrize(("kind", "count"), [(None, 2), (ChatType.GROUP, 1), (ChatType.PRIVATE, 1)])
def test_people_and_groups_can_be_told_apart(db, kind, count):
    write(db, GROUP, DANA, 1)
    write(db, private(AVI), AVI, 2)
    found = list_chats(db, WA, ChatState.PENDING, kind=kind)
    assert found.total == count and all(kind is None or chat.chat_type == kind for chat in found.items)


# --- the pages


def test_the_filter_stays_in_every_link(ui, write_engine):
    with write_engine.begin() as db:
        write(db, GROUP, DANA, 1)
        write(db, private(AVI), AVI, 2)
    html = ui.get("/admin/whatsapp/chats?kind=group").text
    texts = Document(html).texts
    assert "120363000000000001" in texts and "Avi" not in texts
    assert "/admin/whatsapp/chats?state=approved&kind=group" in [a.get("href") for a in Document(html).tags("a")]
    assert 'name="kind" value="group"' in html
    assert "Avi" in Document(ui.get("/admin/whatsapp/chats?kind=nope").text).texts


def test_the_group_page_shows_its_people_and_names_one(ui, group, read_engine):
    html = ui.get(group).text
    texts = Document(html).texts
    assert "~Dana" in texts and "~Avi" in texts
    way = f"{group}/people/1"
    assert way in [a.get("href") for a in Document(html).tags("a")]
    assert ui.get(way).status_code == 200
    done = ui.post(f"{way}/name", data={"name": " Dana (Noa's mother) "})
    assert (done.status_code, done.headers["location"]) == (303, f"{group}?done=person_saved#people")
    assert "Dana (Noa's mother)" in Document(ui.get(group).text).texts
    refused = ui.post(f"{way}/name", data={"name": "x" * 101})
    assert refused.status_code == 422 and 'aria-invalid="true"' in refused.text


def test_somebody_who_exists_already_can_be_chosen(ui, group, write_engine, read_engine):
    with write_engine.begin() as db:
        write(db, private(("972500000009", "D.")), ("972500000009", "D."), 20)
        approve_chat(db, WA, 2, ChatForm("dana", "family"))
        write(db, private(("972500000009", "D.")), ("972500000009", "D."), 21)
        rename_contact(db, 3, "Dana from work")
    way = f"{group}/people/1"
    html = ui.get(way).text
    assert "Dana from work" in Document(html).texts and 'name="other" value="3"' in html
    assert "Dana from work" not in Document(ui.get(f"{way}?q=zzz").text).texts
    done = ui.post(f"{way}/link", data={"other": "3"})
    assert done.headers["location"] == f"{group}?done=person_linked#people"
    with read_engine.connect() as db:
        found = [member.contact for member in list_members(db, 1)[0]]
        assert {contact.custom_name for contact in found} == {"Dana from work", None}
        assert len(get_contact(db, 3).identities) == 4


def test_people_of_another_chat_cannot_be_changed_here(ui, group, write_engine, read_engine):
    with write_engine.begin() as db:
        write(db, ChatRef(ChatType.GROUP, ("555@g.us",)), AVI, 30)
        approve_chat(db, WA, 2, ChatForm("other", "school"))
    for method, path, data in (("get", "", None), ("post", "/name", {"name": "x"}), ("post", "/link", {"other": "2"})):
        answer = ui.request(method, f"/admin/whatsapp/chats/2/people/1{path}", data=data)
        assert answer.status_code == 404
    for other in ("", "x", "1", "99"):
        assert ui.post(f"{group}/people/1/link", data={"other": other}).status_code == 422


def test_who_is_this_in_a_private_chat(ui, write_engine, read_engine):
    with write_engine.begin() as db:
        write(db, private(DANA), DANA, 0)
    chat = "/admin/whatsapp/chats/1"
    assert ui.post(f"{chat}/people").status_code == 404  # nobody is stored before the approval
    assert 'data-testid="who"' not in ui.get(chat).text
    ui.post(f"{chat}/accept")
    assert 'data-testid="who"' in ui.get(chat).text
    way = ui.post(f"{chat}/people").headers["location"]
    assert way == f"{chat}/people/1"
    ui.post(f"{way}/name", data={"name": "Dana from work"})
    assert "Dana from work" in Document(ui.get("/admin/whatsapp/chats?state=approved").text).texts
    with write_engine.begin() as db:
        write(db, private(DANA), DANA, 5)
        assert db.scalar(select(func.count()).select_from(contacts)) == 1  # the same person
        assert db.scalar(select(chats.c.state)) == "approved"


def test_a_missing_group_name_says_what_to_do(ui, write_engine, settings):
    with write_engine.begin() as db:
        write(db, private(AVI), AVI, 2)
    assert 'data-testid="names-need-key"' not in ui.get("/admin/whatsapp/chats").text
    with write_engine.begin() as db:
        write(db, GROUP, DANA, 1)
    assert 'data-testid="names-need-key"' in ui.get("/admin/whatsapp/chats").text
    with write_engine.begin() as db:
        save_secret(db, SecretBox(settings.fernet_key), SecretName.WASENDER_API_KEY, "a-key-123456", 1)
    assert 'data-testid="names-need-key"' not in ui.get("/admin/whatsapp/chats").text
