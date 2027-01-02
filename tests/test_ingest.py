"""What happens to an event, by chat state. The privacy rules live here."""

import asyncio
import sqlite3
import time

import pytest
from sqlalchemy import func, select, update

from functions.funcs_chats import ChatForm, approve_chat, exclude_chat, set_discovery_lock
from functions.funcs_ingest import apply_event
from functions.funcs_retention import Purger, purge_messages, truncate_wal
from functions.funcs_writer import WriteQueue
from models.events import (
    ChatRef, ChatType, IdentifierType, MessageType, NormalizedChatTitle, NormalizedEdit, NormalizedMessage,
    NormalizedRevoke, Person, Platform, Quote,
)  # fmt: skip
from models.tables import waiting_messages
from models.tables import chat_identities, chats, contact_identities, contacts, messages, revocations

WA = Platform.WHATSAPP
DAY = 86_400_000
NOW = 1_000 * DAY
GROUP = ChatRef(ChatType.GROUP, ("111@g.us",))
PN, LID = "972500000001@s.whatsapp.net", "555@lid"
RONIT = Person(((IdentifierType.JID, PN), (IdentifierType.PHONE, "972500000001")), "Ronit")
SECRET = "private words"


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


def message(external="m1", chat=GROUP, text=SECRET, **changes):
    values = {
        "platform": WA, "chat": chat, "external_msg_id": external, "from_me": False, "timestamp_ms": NOW,
        "msg_type": MessageType.TEXT, "sender": RONIT, "text": text,
    }  # fmt: skip
    return NormalizedMessage(**values | changes)


def edit(*values, from_me=False, sender=RONIT):
    return NormalizedEdit(*values, from_me=from_me, sender=sender)


def approved(db, chat=GROUP, alias="kita", days="3"):
    apply_event(db, message("first", chat, text="hello"), NOW)
    chat_id = db.scalar(select(chat_identities.c.chat_id).where(chat_identities.c.external_id == chat.external_ids[0]))
    approve_chat(db, WA, chat_id, ChatForm(alias, "school", "", days))
    return chat_id


def stored(db, external="m1"):
    return db.execute(select(messages).where(messages.c.external_msg_id == external)).one_or_none()


def count(db, table):
    return db.scalar(select(func.count()).select_from(table))


def files_contain(path, text):
    return any(text.encode() in file.read_bytes() for file in path.parent.iterdir())


def test_a_waiting_chat_keeps_its_last_message_and_nothing_else(write_engine, database):
    with write_engine.begin() as db:
        first = apply_event(db, message(), NOW)
        quote = Quote("m0", MessageType.TEXT, RONIT, "quoted words")
        second = apply_event(db, message("m2", timestamp_ms=NOW + 5, text="newest", quote=quote, media_meta={"url": "u"}), NOW + 5)
        chat = db.execute(select(chats)).one()
        assert (chat.state, chat.seen_count, chat.last_seen_at, chat.last_sender_name) == ("pending", 2, NOW + 5, "Ronit")
        assert (count(db, messages), count(db, contacts)) == (0, 0)
        [last] = db.execute(select(waiting_messages)).all()
        assert (last.external_msg_id, last.sender_name, last.text) == ("m2", "Ronit", "newest")
        assert (first.new_group, second.new_group) == ("111@g.us", None)
    assert not files_contain(database, "quoted words")


def test_an_excluded_chat_stores_nothing(write_engine, database):
    with write_engine.begin() as db:
        exclude_chat(db, WA, approved(db))
        before = db.execute(select(chats)).one()
        for event in (message(), edit(WA, GROUP, "m1", NOW, SECRET), NormalizedRevoke(WA, GROUP, "m1")):
            apply_event(db, event, NOW)
        assert db.execute(select(chats)).one() == before
        assert count(db, messages) == 0
    assert not files_contain(database, SECRET)


def test_lock_discovery_drops_unknown_and_pending_chats(db):
    apply_event(db, message(), NOW)
    approved(db, ChatRef(ChatType.GROUP, ("222@g.us",)))
    set_discovery_lock(db, WA, True, now=1)
    before = db.execute(select(chats)).all()
    apply_event(db, message("m2"), NOW + 5)
    assert apply_event(db, message("m3", ChatRef(ChatType.GROUP, ("333@g.us",))), NOW + 5).new_group is None
    apply_event(db, NormalizedChatTitle(WA, GROUP, "Title"), NOW)
    assert db.execute(select(chats)).all() == before
    apply_event(db, message("m4", ChatRef(ChatType.GROUP, ("222@g.us",))), NOW + 5)
    assert stored(db, "m4")


def test_an_approved_chat_stores_the_message(db):
    chat_id = approved(db)
    apply_event(db, message(media_meta={"url": "u", "fileName": "קובץ"}), NOW)
    row = stored(db)
    assert (row.chat_id, row.text, row.timestamp, row.from_me, row.media_meta) == (
        chat_id, SECRET, NOW, 0, '{"url": "u", "fileName": "קובץ"}',
    )  # fmt: skip
    assert db.scalar(select(contacts.c.push_name).where(contacts.c.id == row.contact_id)) == "Ronit"


def test_the_same_message_twice_is_stored_once(db):
    approved(db)
    apply_event(db, message(), NOW)
    seen = db.scalar(select(chats.c.seen_count))
    apply_event(db, message(text="other"), NOW)
    assert (count(db, messages), stored(db).text, db.scalar(select(chats.c.seen_count))) == (1, SECRET, seen)


def test_my_own_message_has_no_contact(db):
    approved(db)
    apply_event(db, message(from_me=True, sender=None), NOW)
    assert (stored(db).from_me, stored(db).contact_id) == (1, None)


def test_edit_keeps_the_time_and_only_the_last_text(db):
    approved(db)
    apply_event(db, message(), NOW)
    apply_event(db, edit(WA, GROUP, "m1", NOW + 9, "newest"), NOW)
    apply_event(db, edit(WA, GROUP, "m1", NOW + 5, "late old edit"), NOW)
    row = stored(db)
    assert (row.text, row.timestamp, row.is_edited, row.edited_at) == ("newest", NOW, 1, NOW + 9)


def test_revoke_wipes_the_message_and_every_quote_of_it(write_engine, database):
    with write_engine.begin() as db:
        approved(db)
        apply_event(db, message(media_meta={"mediaKey": SECRET}, quote=Quote("first", MessageType.TEXT, RONIT, "hello")), NOW)
        apply_event(db, message("m2", text="ok", quote=Quote("m1", MessageType.TEXT, RONIT, SECRET)), NOW)
        apply_event(db, NormalizedRevoke(WA, GROUP, "m1"), NOW)
        row, reply = stored(db), stored(db, "m2")
        assert (row.is_deleted, row.msg_type, row.text, row.media_meta) == (1, "revoked", None, None)
        assert (row.quoted_preview, row.reply_to_msg_id) == (None, None)
        assert (reply.text, reply.quoted_type, reply.quoted_preview) == ("ok", "revoked", None)
    truncate_wal(write_engine)
    assert not files_contain(database, SECRET)


def test_a_revoked_message_never_comes_back(db):
    approved(db)
    apply_event(db, message(), NOW)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m1"), NOW)
    apply_event(db, message(), NOW)
    apply_event(db, edit(WA, GROUP, "m1", NOW + 9, SECRET), NOW)
    apply_event(db, message("late reply", text="x", quote=Quote("m1", MessageType.TEXT, RONIT, SECRET)), NOW)
    assert stored(db).text is None
    assert (stored(db, "late reply").quoted_type, stored(db, "late reply").quoted_preview) == ("revoked", None)


def test_a_copy_or_quote_that_comes_after_the_deletion_has_no_text(db):
    approved(db)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m1"), NOW)
    apply_event(db, message(), NOW)
    apply_event(db, message("reply", text="x", quote=Quote("m1", MessageType.TEXT, RONIT, SECRET)), NOW)
    assert db.scalar(select(func.count()).select_from(messages).where(messages.c.external_msg_id == "m1")) == 0
    assert (stored(db, "reply").quoted_type, stored(db, "reply").quoted_preview) == ("revoked", None)


def test_a_new_message_may_reuse_the_id_of_an_old_deletion(db):
    approved(db)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m1"), NOW - 3_600_000)
    apply_event(db, message(), NOW)  # another account on Telegram counts from one again
    assert stored(db).text


def test_a_deletion_is_only_remembered_for_chats_that_may_store(db):
    chat_id = approved(db)
    exclude_chat(db, WA, chat_id)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m1"), NOW)
    assert db.scalar(select(func.count()).select_from(revocations)) == 0
    other = ChatRef(ChatType.GROUP, ("222@g.us",))
    apply_event(db, message(chat=other), NOW)  # it waits, and keeps its last message
    apply_event(db, NormalizedRevoke(WA, other, "m1"), NOW)
    assert db.scalar(select(func.count()).select_from(revocations)) == 1


def test_edits_and_revokes_stay_in_their_own_chat(db):
    approved(db)
    other = ChatRef(ChatType.GROUP, ("222@g.us",))
    approved(db, other, "other")
    apply_event(db, message(), NOW)
    apply_event(db, NormalizedRevoke(WA, other, "m1"), NOW)
    apply_event(db, edit(WA, other, "m1", NOW, "x"), NOW)
    assert stored(db).text == SECRET


def test_edit_and_revoke_of_unknown_things_do_nothing(db):
    for event in (edit(WA, GROUP, "m9", NOW, "x"), NormalizedRevoke(WA, GROUP, "m9")):
        apply_event(db, event, NOW)
    assert count(db, chats) == 0
    approved(db)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m9"), NOW)
    assert count(db, messages) == 0


def test_quote_of_my_own_message(db):
    approved(db)
    apply_event(db, message("mine", from_me=True, sender=None), NOW)
    me = Person(((IdentifierType.JID, "972500000099@s.whatsapp.net"),))
    apply_event(db, message("m2", quote=Quote("mine", MessageType.TEXT, me, "hi")), NOW)
    assert (stored(db, "m2").quoted_from_me, stored(db, "m2").quoted_contact_id) == (1, None)


def test_quote_of_a_message_we_do_not_have_uses_its_sender(db):
    approved(db)
    apply_event(db, message("m2", quote=Quote("gone", MessageType.IMAGE, RONIT, None)), NOW)
    row = stored(db, "m2")
    assert (row.quoted_type, row.quoted_contact_id, row.contact_id) == ("image", row.contact_id, row.quoted_contact_id)


def test_private_chat_is_one_chat_under_both_ids(db):
    by_lid = ChatRef(ChatType.PRIVATE, (LID,))
    chat_id = approved(db, by_lid)
    apply_event(db, message("m1", ChatRef(ChatType.PRIVATE, (LID, PN))), NOW)
    apply_event(db, message("m2", ChatRef(ChatType.PRIVATE, (PN,))), NOW)
    assert (stored(db, "m1").chat_id, stored(db, "m2").chat_id) == (chat_id, chat_id)
    assert count(db, chats) == 1


def test_a_pending_twin_joins_the_known_chat(db):
    apply_event(db, message("a", ChatRef(ChatType.PRIVATE, (PN,))), NOW)
    chat_id = approved(db, ChatRef(ChatType.PRIVATE, (LID,)))
    apply_event(db, message("m1", ChatRef(ChatType.PRIVATE, (PN, LID))), NOW)
    assert (count(db, chats), stored(db).chat_id) == (1, chat_id)


def test_an_excluded_twin_is_never_joined(db):
    apply_event(db, message("a", ChatRef(ChatType.PRIVATE, (PN,))), NOW)
    exclude_chat(db, WA, db.scalar(select(chats.c.id)))
    approved(db, ChatRef(ChatType.PRIVATE, (LID,)))
    apply_event(db, message("m1", ChatRef(ChatType.PRIVATE, (PN, LID))), NOW)
    assert count(db, chats) == 2 and stored(db) is None


def test_contact_seen_under_two_ids_becomes_one(db):
    approved(db)
    lid_only = Person(((IdentifierType.LID, LID),), None)
    apply_event(db, message("m1", sender=lid_only), NOW)
    apply_event(db, message("m2"), NOW)
    first = stored(db, "m1").contact_id
    db.execute(update(contacts).where(contacts.c.id == first).values(custom_name="Ronit (teacher)"))
    both = Person((*RONIT.identifiers, *lid_only.identifiers), "Ronit new")
    apply_event(db, message("m3", sender=both), NOW)
    ids = {stored(db, name).contact_id for name in ("m1", "m2", "m3")}
    assert len(ids) == 1
    row = db.execute(select(contacts).where(contacts.c.id == ids.pop())).one()
    assert (row.custom_name, row.push_name) == ("Ronit (teacher)", "Ronit new")
    assert (count(db, contacts), count(db, contact_identities)) == (1, 3)


def test_group_title_is_stored_for_known_chats_only(db):
    apply_event(db, NormalizedChatTitle(WA, GROUP, "Class"), NOW)
    assert count(db, chats) == 0
    apply_event(db, message(), NOW)
    apply_event(db, NormalizedChatTitle(WA, GROUP, "כיתה ב"), NOW)
    assert db.scalar(select(chats.c.title)) == "כיתה ב"


def test_purge_follows_each_chat(db):
    approved(db, days="3")
    other = ChatRef(ChatType.GROUP, ("222@g.us",))
    approved(db, other, "other", days="10")
    for chat, name in ((GROUP, "a"), (other, "b")):
        apply_event(db, message(name, chat), NOW)
    assert purge_messages(db, NOW + 3 * DAY) == 0
    assert purge_messages(db, NOW + 3 * DAY + 1) == 1
    assert stored(db, "a") is None and stored(db, "b")


def test_a_message_older_than_the_retention_is_not_stored(db):
    approved(db, days="3")
    apply_event(db, message(timestamp_ms=NOW - 4 * DAY), NOW)
    assert stored(db) is None


def test_message_ids_are_never_reused(db):
    approved(db)
    apply_event(db, message("a"), NOW)
    old = stored(db, "a").id
    purge_messages(db, NOW + 9 * DAY)
    apply_event(db, message("b", timestamp_ms=NOW + 9 * DAY), NOW + 9 * DAY)
    assert stored(db, "b").id > old


def test_secure_delete_is_on(write_engine):
    with write_engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA secure_delete").scalar() == 1
    assert sqlite3.sqlite_version_info > (3, 35)


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("phone_chat_is_pending", [False, True])
def test_private_revoke_works_under_an_id_we_did_not_know_but_an_edit_does_not(db, locked, phone_chat_is_pending):
    if phone_chat_is_pending:
        apply_event(db, message("x", ChatRef(ChatType.PRIVATE, (PN,))), NOW)
    approved(db, ChatRef(ChatType.PRIVATE, (LID,)))
    apply_event(db, message("m1", ChatRef(ChatType.PRIVATE, (LID,))), NOW)
    set_discovery_lock(db, WA, locked, now=1)
    by_phone = ChatRef(ChatType.PRIVATE, (PN,))
    apply_event(db, edit(WA, by_phone, "m1", NOW, "edited"), NOW)
    assert stored(db).text == SECRET
    apply_event(db, NormalizedRevoke(WA, by_phone, "m1"), NOW)
    assert (stored(db).is_deleted, stored(db).text) == (1, None)


def test_a_private_revoke_never_reaches_a_group(db):
    approved(db)
    apply_event(db, message(), NOW)
    apply_event(db, NormalizedRevoke(WA, ChatRef(ChatType.PRIVATE, (PN,)), "m1"), NOW)
    assert stored(db).text == SECRET


MALLORY = Person(((IdentifierType.LID, "666@lid"),), "Mallory")
PRIVATE = ChatRef(ChatType.PRIVATE, (PN,))


@pytest.mark.parametrize(("from_me", "sender"), [(False, MALLORY), (False, None), (True, None)])
def test_only_the_author_can_edit_in_a_group(db, from_me, sender):
    approved(db)
    apply_event(db, message("m0", sender=MALLORY), NOW)
    apply_event(db, message(), NOW)
    apply_event(db, edit(WA, GROUP, "m1", NOW + 9, "forged", from_me=from_me, sender=sender), NOW)
    assert (stored(db).text, stored(db).is_edited) == (SECRET, 0)


def test_the_author_can_edit_under_another_of_their_ids(db):
    approved(db)
    apply_event(db, message(sender=Person((*RONIT.identifiers, (IdentifierType.LID, LID)), None)), NOW)
    by_lid = Person(((IdentifierType.LID, LID),), None)
    apply_event(db, edit(WA, GROUP, "m1", NOW, "new", sender=by_lid), NOW)
    assert stored(db).text == "new"


@pytest.mark.parametrize("mine", [False, True])
@pytest.mark.parametrize("chat", [PRIVATE, GROUP])
def test_nobody_can_edit_my_messages_and_i_can_edit_only_mine(db, chat, mine):
    approved(db, chat)
    apply_event(db, message(chat=chat, from_me=mine, sender=None if mine else RONIT), NOW)
    apply_event(db, edit(WA, chat, "m1", NOW, "x", from_me=not mine, sender=RONIT if mine else None), NOW)
    assert stored(db).text == SECRET
    apply_event(db, edit(WA, chat, "m1", NOW, "x", from_me=mine, sender=None if mine else RONIT), NOW)
    assert stored(db).text == "x"


@pytest.mark.parametrize("mine", [False, True])
def test_in_a_private_chat_only_the_author_can_delete(db, mine):
    approved(db, PRIVATE)
    apply_event(db, message(chat=PRIVATE, from_me=mine, sender=None if mine else RONIT), NOW)
    apply_event(db, NormalizedRevoke(WA, PRIVATE, "m1", from_me=not mine), NOW)
    assert stored(db).text == SECRET
    apply_event(db, NormalizedRevoke(WA, PRIVATE, "m1", from_me=mine), NOW)
    assert stored(db).text is None


def test_in_a_group_an_admin_can_delete_the_message_of_another(db):
    approved(db)
    apply_event(db, message(from_me=True, sender=None), NOW)
    apply_event(db, NormalizedRevoke(WA, GROUP, "m1", from_me=False), NOW)
    assert stored(db).text is None


def test_a_made_up_quote_never_replaces_what_was_really_said(db):
    approved(db)
    apply_event(db, message(text="a  real\n" + "x" * 80), NOW)
    fake = Quote("m1", MessageType.IMAGE, MALLORY, "forged")
    apply_event(db, message("m2", sender=MALLORY, quote=fake), NOW)
    reply = stored(db, "m2")
    assert (reply.quoted_type, reply.quoted_preview) == ("text", "a real " + "x" * 53 + "…")
    assert reply.quoted_contact_id == stored(db).contact_id


@pytest.mark.parametrize("state", ["unknown", "pending", "approved", "excluded"])
def test_an_edit_from_one_private_chat_never_reaches_another(db, state):
    approved(db, PRIVATE)
    apply_event(db, message(chat=PRIVATE), NOW)
    other = ChatRef(ChatType.PRIVATE, ("666@lid",))
    if state == "pending":
        apply_event(db, message("p", other, sender=MALLORY), NOW)
    elif state != "unknown":
        chat_id = approved(db, other, alias="other")
        if state == "excluded":
            exclude_chat(db, WA, chat_id)
    apply_event(db, edit(WA, other, "m1", NOW, "forged", sender=MALLORY), NOW)
    assert stored(db).text == SECRET


def test_stopping_waits_for_a_running_cleanup(write_engine, monkeypatch):
    steps = []

    def slow_truncate(_):
        time.sleep(0.2)
        steps.append("cleaned")

    async def run():
        queue = WriteQueue(write_engine, 10, 5)
        queue.start()
        task = asyncio.create_task(Purger(queue, write_engine).run())
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        steps.append("stopped")
        await queue.stop()

    monkeypatch.setattr("functions.funcs_retention.truncate_wal", slow_truncate)
    asyncio.run(run())
    assert steps == ["cleaned", "stopped"]
