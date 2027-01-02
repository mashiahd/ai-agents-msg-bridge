"""The contacts screen: the list, one person's names and ids, and merging two into one."""

from html import unescape

import pytest
from sqlalchemy import insert, select
from test_admin_ui import TEXT_ATTRIBUTES, Document, build_client

from functions import funcs_ui
from functions.funcs_contacts import MAX_NAME, PAGE_SIZE, get_contact, list_contacts
from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_writer import QueueClosed, QueueFull
from models.events import IdentifierType, Platform
from models.tables import chats, contact_identities, contacts, messages

URL = "/admin/contacts"
EN = translator(Language.EN)
HOSTILE = '<script>alert("x")</script>'
NOA = (Platform.WHATSAPP, IdentifierType.PHONE, "972500000001")
NOA_TG = (Platform.TELEGRAM, IdentifierType.TG_USER_ID, "501")


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


@pytest.fixture
def add(write_engine):
    """Store a contact with its identifiers and some messages, and give its id."""

    def make(*identities, custom=None, push=None, aliases="[]", sent=0):
        with write_engine.begin() as connection:
            values = {"custom_name": custom, "push_name": push, "aliases": aliases}
            contact_id = connection.execute(insert(contacts).values(values)).inserted_primary_key[0]
            for platform, kind, value in identities:
                connection.execute(
                    insert(contact_identities).values(
                        platform=platform.value, identifier_type=kind.value, identifier_value=value,
                        contact_id=contact_id,
                    )
                )  # fmt: skip
            if sent:
                chat = {"platform": "whatsapp", "chat_type": "group", "state": "approved", "last_seen_at": 1}
                chat["seen_count"] = 1
                chat_id = connection.execute(insert(chats).values(chat)).inserted_primary_key[0]
                for number in range(sent):
                    connection.execute(
                        insert(messages).values(
                            chat_id=chat_id, external_msg_id=f"{contact_id}-{number}", contact_id=contact_id,
                            from_me=0, timestamp=1, msg_type="text", text="private words",
                        )
                    )  # fmt: skip
        return contact_id

    return make


def page(ui, path=URL, lang="en", status=200):
    response = ui.get(path, headers={"cookie": f"lang={lang}"})
    assert response.status_code == status, response.text
    return response.text


def stored(read_engine, contact_id):
    with read_engine.connect() as connection:
        return get_contact(connection, contact_id)


def links(html):
    return list(dict.fromkeys([a["href"] for a in Document(html).tags("a") if a.get("href", "").startswith(f"{URL}/")]))


def merge_targets(html):
    return [int(a["value"]) for a in Document(html).tags("input") if a.get("name") == "other"]


@pytest.mark.parametrize("language", list(Language))
def test_no_contacts_at_all(ui, language):
    html = unescape(page(ui, lang=language))
    assert translator(language)("contacts.empty.title") in html
    assert translator(language)("contacts.empty.detail") in html


@pytest.mark.parametrize("language", list(Language))
def test_the_list(ui, add, language):
    custom = add(NOA, NOA_TG, custom="Noa Levi", push="noa", sent=3)
    pushed = add((Platform.WHATSAPP, IdentifierType.LID, "77@lid"), push="Dan")
    bare = add((Platform.TELEGRAM, IdentifierType.TG_USERNAME, "ghost_user"))
    nothing = add()
    html = unescape(page(ui, lang=language))
    text = translator(language)
    for shown in ("Noa Levi", "~Dan", "ghost_user", text("contacts.unknown").format(id=nothing)):
        assert shown in html
    assert "~noa" not in html
    assert f"{text('nav.group.telegram')}, {text('nav.group.whatsapp')}" in html
    assert sorted(links(html)) == sorted(f"{URL}/{i}" for i in (custom, pushed, bare, nothing))
    assert "3" in Document(html).texts


def test_search(ui, add):
    noa = add(NOA, custom="Noa")
    add(NOA_TG, custom="Dan")
    for query in ("noa", "%2B97250"):
        html = page(ui, f"{URL}?q={query}")
        assert links(html) == [f"{URL}/{noa}"]
    html = unescape(page(ui, f"{URL}?q=zzz"))
    assert EN("contacts.empty.search") in html and EN("contacts.empty.title") not in html
    assert links(html) == []


def test_pages(ui, add):
    for number in range(PAGE_SIZE + 1):
        add(custom=f"Person {number:03}")
    first = page(ui, f"{URL}?q=Person")
    assert len(links(first)) == PAGE_SIZE
    assert f'href="{URL}?q=Person&amp;page=2"' in first
    second = page(ui, f"{URL}?q=Person&page=2")
    assert len(links(second)) == 1
    assert f'href="{URL}?q=Person&amp;page=1"' in second
    for wrong in ("x", "-1", "9" * 30):
        assert len(links(page(ui, f"{URL}?page={wrong}"))) == PAGE_SIZE


@pytest.mark.parametrize("language", list(Language))
def test_one_contact(ui, add, language):
    contact = add(NOA, NOA_TG, custom="Noa Levi", push="noa_push", aliases='["Old name"]', sent=2)
    html = unescape(page(ui, f"{URL}/{contact}", language))
    text = translator(language)
    for shown in ("Noa Levi", "noa_push", "Old name", "972500000001", "501", text("contacts.name.hint")):
        assert shown in html
    for kind in ("phone", "tg_user_id"):
        assert text(f"contacts.kind.{kind}") in html
    (field,) = [a for a in Document(html).tags("input") if a.get("id") == "name"]
    assert (field["value"], field["maxlength"]) == ("Noa Levi", str(MAX_NAME))
    assert "2" in Document(html).texts
    assert merge_targets(html) == []


@pytest.mark.parametrize("kind", list(IdentifierType))
def test_every_kind_of_id_has_a_label(ui, add, kind):
    contact = add((Platform.WHATSAPP, kind, "abc"))
    assert EN(f"contacts.kind.{kind}") in unescape(page(ui, f"{URL}/{contact}"))


def test_rename(ui, add, read_engine):
    contact = add(NOA, custom="Noa")
    response = ui.post(f"{URL}/{contact}/name", data={"name": " Noa Levi "})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}/{contact}?done=saved")
    assert (stored(read_engine, contact).custom_name, stored(read_engine, contact).aliases) == ("Noa Levi", ("Noa",))
    assert EN("done.saved") in unescape(page(ui, response.headers["location"]))
    assert ui.post(f"{URL}/{contact}/name", data={"name": ""}).status_code == 303
    assert stored(read_engine, contact).custom_name is None


@pytest.mark.parametrize("name", ["x" * (MAX_NAME + 1), "two\nlines"])
def test_a_refused_name_stays_typed(ui, add, read_engine, name):
    contact = add(NOA, custom="Noa")
    response = ui.post(f"{URL}/{contact}/name", data={"name": name})
    assert response.status_code == 422
    (field,) = [a for a in Document(response.text).tags("input") if a.get("id") == "name"]
    assert (field["aria-invalid"], field["value"]) == ("true", name)
    assert EN("contacts.name.invalid").format(max=MAX_NAME) in unescape(response.text)
    assert stored(read_engine, contact).custom_name == "Noa"


def test_search_for_the_same_person(ui, add):
    noa = add(NOA, custom="Noa")
    twin = add(NOA_TG, custom="Noa")
    html = page(ui, f"{URL}/{noa}?other_q=noa")
    assert merge_targets(html) == [twin]
    (form,) = [a for a in Document(html).tags("form") if a.get("action") == f"{URL}/{noa}/merge"]
    assert form["method"] == "post"
    shown = unescape(html)
    start = shown.index('<dialog class="confirm"')
    dialog = shown[start : shown.index("</dialog>", start)]
    assert "501" in dialog
    nobody = unescape(page(ui, f"{URL}/{noa}?other_q=zzz"))
    assert EN("contacts.merge.none") in nobody and merge_targets(nobody) == []


def test_more_matches_than_one_page(ui, add):
    contact = add(custom="Person")
    assert EN("contacts.merge.more") not in unescape(page(ui, f"{URL}/{contact}?other_q=Person"))
    for _ in range(PAGE_SIZE):
        add(custom="Person")
    html = page(ui, f"{URL}/{contact}?other_q=Person")
    assert EN("contacts.merge.more") in unescape(html)
    assert contact not in merge_targets(html)


def test_merge(ui, add, settings, read_engine):
    keep = add(NOA, custom="Noa", sent=1)
    other = add(NOA_TG, custom="Noa T", sent=2)
    response = ui.post(f"{URL}/{keep}/merge", data={"other": str(other)})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}/{keep}?done=contacts_merged")
    merged = stored(read_engine, keep)
    assert (merged.custom_name, merged.message_count, len(merged.identities)) == ("Noa", 3, 2)
    assert EN("done.contacts_merged") in unescape(page(ui, response.headers["location"]))
    gone = unescape(page(ui, f"{URL}/{other}", status=404))
    assert EN("contacts.missing.title") in gone
    log = (settings.log_dir / "dev.log").read_text(encoding="utf-8")
    assert "Noa" not in log and "972500000001" not in log


@pytest.mark.parametrize("other", ["self", "999", "", "abc", "-1", "9" * 30])
def test_a_wrong_merge_changes_nothing(ui, add, read_engine, other):
    contact = add(NOA, custom="Noa")
    response = ui.post(f"{URL}/{contact}/merge", data={"other": str(contact) if other == "self" else other})
    assert response.status_code == 422
    assert EN("contacts.merge.failed") in unescape(response.text)
    with read_engine.connect() as connection:
        assert list_contacts(connection).total == 1
        assert connection.scalars(select(contact_identities.c.contact_id)).all() == [contact]


@pytest.mark.parametrize("language", list(Language))
def test_unknown_contact(ui, add, language):
    real = add(NOA)
    title = translator(language)("contacts.missing.title")
    assert title in unescape(page(ui, f"{URL}/999", language, status=404))
    ui.cookies.set("lang", language)
    for path, data in (("name", {"name": "a"}), ("name", {"name": "a\nb"}), ("merge", {"other": str(real)})):
        response = ui.post(f"{URL}/999/{path}", data=data)
        assert response.status_code == 404, path
        assert title in unescape(response.text)


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_busy_queue(ui, add, monkeypatch, read_engine, error):
    contact = add(NOA, custom="Noa")
    other = add(NOA_TG)

    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    for path, data in (("name", {"name": "Typed"}), ("merge", {"other": str(other)})):
        response = ui.post(f"{URL}/{contact}/{path}", data=data)
        assert response.status_code == 503, path
        assert EN("error.busy") in unescape(response.text)
        if path == "name":
            assert 'value="Typed"' in response.text
    assert stored(read_engine, other).id == other


def test_names_are_escaped(ui, add):
    contact = add(
        (Platform.WHATSAPP, IdentifierType.JID, HOSTILE), custom=HOSTILE, push=HOSTILE,
        aliases='["<script>alert(2)</script>"]',
    )  # fmt: skip
    other = add(custom=HOSTILE)
    for path in (URL, f"{URL}/{contact}", f"{URL}/{other}?other_q=script", f'{URL}?q="><script>'):
        assert "<script>alert" not in page(ui, path)
        assert '"><script>' not in page(ui, path)


@pytest.mark.parametrize("language", list(Language))
def test_no_hardcoded_text(ui, add, monkeypatch, language):
    contact = add(NOA, NOA_TG, custom="Noa", push="noa", aliases='["Old"]', sent=1)
    add((Platform.WHATSAPP, IdentifierType.LID, "77@lid"), custom="Noa")
    monkeypatch.setattr(funcs_ui, "translator", lambda chosen: lambda key: f"§{key}")
    data = {"Noa · §app.name", "Noa", "noa", "Old", "972500000001", "501", "77@lid", "1", "0"}
    data.add("§nav.group.telegram, §nav.group.whatsapp")
    for path, status in ((URL, 200), (f"{URL}/{contact}?other_q=Noa&done=saved", 200), (f"{URL}/999", 404)):
        document = Document(page(ui, path, language, status))
        texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
        assert [text for text in texts if not text.startswith("§") and text not in data] == []
