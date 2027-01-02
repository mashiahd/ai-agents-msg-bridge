import pytest
from sqlalchemy import insert, select

from functions.funcs_chats import (
    PAGE_SIZE, ChatForm, ChatFormError, ChatNotFound, Problem, alias_problem, approve_chat, count_chats,
    exclude_chat, get_chat, is_discovery_locked, list_categories, list_chats, set_discovery_lock,
)  # fmt: skip
from models.events import ChatState, Platform
from models.tables import chat_identities, chats, messages

WA, TG = Platform.WHATSAPP, Platform.TELEGRAM
FORM = ChatForm(alias="kita-b2", category="school", description="כיתה ב", retention_days="7")


@pytest.fixture
def db(write_engine):
    with write_engine.begin() as connection:
        yield connection


def add_chat(db, platform=WA, title="Class B2", seen=1000, external_id=None):
    chat_id = db.execute(
        insert(chats).values(
            platform=platform, chat_type="group", state="pending", title=title, last_seen_at=seen, seen_count=1
        )
    ).inserted_primary_key[0]
    db.execute(
        insert(chat_identities).values(platform=platform, external_id=external_id or f"{chat_id}@g.us", chat_id=chat_id)
    )
    return chat_id


def add_message(db, chat_id, external="m1"):
    db.execute(
        insert(messages).values(
            chat_id=chat_id, external_msg_id=external, from_me=0, timestamp=1, msg_type="text", text="hi"
        )
    )


def test_approve_stores_the_details(db):
    chat_id = add_chat(db)
    approve_chat(db, WA, chat_id, FORM)
    chat = get_chat(db, WA, chat_id)
    assert (chat.state, chat.alias, chat.category, chat.description, chat.retention_days) == (
        ChatState.APPROVED, "kita-b2", "school", "כיתה ב", 7,
    )  # fmt: skip


@pytest.mark.parametrize("change, problem", [
    ({"alias": ""}, {"alias": Problem.REQUIRED}),
    ({"alias": "Kita B2"}, {"alias": Problem.BAD_SLUG}),
    ({"alias": "../x"}, {"alias": Problem.BAD_SLUG}),
    ({"alias": "a" * 65}, {"alias": Problem.TOO_LONG}),
    ({"category": ""}, {"category": Problem.REQUIRED}),
    ({"category": "כיתה"}, {"category": Problem.BAD_SLUG}),
    ({"description": "x" * 501}, {"description": Problem.TOO_LONG}),
    ({"retention_days": "0"}, {"retention_days": Problem.BAD_DAYS}),
    ({"retention_days": "366"}, {"retention_days": Problem.BAD_DAYS}),
    ({"retention_days": "-1"}, {"retention_days": Problem.BAD_DAYS}),
    ({"retention_days": "²"}, {"retention_days": Problem.BAD_DAYS}),
])  # fmt: skip
def test_bad_details_are_refused_and_nothing_changes(db, change, problem):
    chat_id = add_chat(db)
    with pytest.raises(ChatFormError) as error:
        approve_chat(db, WA, chat_id, ChatForm(**vars(FORM) | change))
    assert error.value.problems == problem
    assert get_chat(db, WA, chat_id).state is ChatState.PENDING


def test_alias_is_unique_per_platform(db):
    first, second, telegram = add_chat(db), add_chat(db), add_chat(db, TG)
    approve_chat(db, WA, first, FORM)
    assert alias_problem(db, WA, second, "kita-b2") is Problem.TAKEN
    assert alias_problem(db, WA, first, "kita-b2") is None
    assert alias_problem(db, TG, telegram, "kita-b2") is None


def test_exclude_deletes_messages_and_frees_the_alias(db):
    first, second = add_chat(db), add_chat(db)
    approve_chat(db, WA, first, FORM)
    add_message(db, first)
    add_message(db, second)
    assert exclude_chat(db, WA, first) == 1
    assert list(db.scalars(select(messages.c.chat_id))) == [second]
    assert get_chat(db, WA, first).state is ChatState.EXCLUDED
    approve_chat(db, WA, second, FORM)


def test_a_chat_is_only_found_on_its_own_platform(db):
    chat_id = add_chat(db)
    for action in (get_chat, exclude_chat):
        with pytest.raises(ChatNotFound):
            action(db, TG, chat_id)
    with pytest.raises(ChatNotFound):
        approve_chat(db, TG, chat_id, FORM)


def test_list_is_newest_first_and_split_in_pages(db):
    for n in range(PAGE_SIZE + 1):
        add_chat(db, title=f"chat {n}", seen=n)
    first = list_chats(db, WA, ChatState.PENDING)
    assert (len(first.items), first.total, first.pages) == (PAGE_SIZE, PAGE_SIZE + 1, 2)
    assert first.items[0].title == f"chat {PAGE_SIZE}"
    assert [chat.title for chat in list_chats(db, WA, ChatState.PENDING, page=99).items] == ["chat 0"]


def test_search_takes_wildcards_literally(db):
    add_chat(db, title="50% off")
    add_chat(db, title="כיתה ב")
    assert [chat.title for chat in list_chats(db, WA, ChatState.PENDING, "%").items] == ["50% off"]
    assert [chat.title for chat in list_chats(db, WA, ChatState.PENDING, "כיתה").items] == ["כיתה ב"]


def test_counts_and_categories(db):
    chat_id = add_chat(db)
    add_chat(db)
    add_chat(db, TG)
    approve_chat(db, WA, chat_id, FORM)
    assert count_chats(db, WA) == {ChatState.PENDING: 1, ChatState.APPROVED: 1, ChatState.EXCLUDED: 0}
    assert list_categories(db) == ["school"]


def test_lock_discovery_is_per_platform(db):
    assert not is_discovery_locked(db, WA)
    set_discovery_lock(db, WA, True, now=1)
    assert is_discovery_locked(db, WA) and not is_discovery_locked(db, TG)
    set_discovery_lock(db, WA, False, now=2)
    assert not is_discovery_locked(db, WA)
