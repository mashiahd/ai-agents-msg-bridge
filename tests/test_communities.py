"""The names of groups: with their community, and the admin's own name on top."""

from html import unescape

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update
from test_admin_ui import Document, build_client
from test_webhook import SECRET, URL, payload, wait_for

from app import create_app
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat, get_chat, list_chats, store_group
from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, save_setting
from models.events import ChatState, GroupInfo, Platform
from models.tables import chat_identities, chats

WA = Platform.WHATSAPP
GROUP, PARENT = "111-222@g.us", "120363000000000009@g.us"
NAME, COMMUNITY, BOTH = "עדכונים", "עדכונים חשובים", "עדכונים (עדכונים חשובים)"
HOSTILE = "<script>alert(1)</script>"


def add_group(engine, title=NAME, community=COMMUNITY, state="pending", group=GROUP, platform=WA):
    with engine.begin() as connection:
        values = {"platform": platform.value, "chat_type": "group", "state": state, "title": title, "community": community, "last_seen_at": 1, "seen_count": 1}
        chat_id = connection.execute(insert(chats).values(**values)).inserted_primary_key[0]
        connection.execute(insert(chat_identities).values(platform=platform.value, external_id=group, chat_id=chat_id))
    return chat_id


# --- asking WasenderAPI


class Wasender:
    """Knows a group of a community. `groups`: id → what it answers (None: 404)."""

    def __init__(self, **group):
        self.asked = []
        self.groups = {GROUP: {"jid": GROUP, "subject": NAME, **group}, PARENT: {"subject": COMMUNITY, "isCommunity": True}}

    def __call__(self, request):
        group = request.url.path.split("/")[-2]
        self.asked.append(group)
        data = self.groups.get(group)
        return httpx2.Response(200, json={"success": True, "data": data}) if data else httpx2.Response(404)


@pytest.fixture
def start(settings, database, write_engine):
    """Run the app with WasenderAPI set up, and return how a message comes in."""
    clients = []

    def run(server):
        with write_engine.begin() as connection:
            box = SecretBox(settings.fernet_key)
            save_secret(connection, box, SecretName.WASENDER_WEBHOOK_SECRET, SECRET, 1)
            save_secret(connection, box, SecretName.WASENDER_API_KEY, "wasender-key-1", 1)
        client = TestClient(create_app(settings, http_transport=httpx2.MockTransport(server)), base_url="http://127.0.0.1:8000")
        client.__enter__()
        clients.append(client)
        return lambda name="m1": client.post(URL, json=payload(name), headers={"X-Webhook-Signature": SECRET})

    yield run
    for client in clients:
        client.__exit__(None, None, None)


def test_a_new_group_gets_its_name_and_its_community(start, read_engine):
    server = Wasender(linkedParent=PARENT)
    start(server)()
    wait_for(read_engine, select(chats.c.community), COMMUNITY)
    with read_engine.connect() as connection:
        assert connection.scalar(select(chats.c.title)) == NAME
    assert server.asked == [GROUP, PARENT]


def test_the_name_of_the_community_can_come_with_the_group(start, read_engine):
    server = Wasender(linkedParent=PARENT, linkedParentSubject=COMMUNITY)
    start(server)()
    wait_for(read_engine, select(chats.c.community), COMMUNITY)
    assert server.asked == [GROUP]


def test_a_known_group_is_asked_about_once(start, read_engine, write_engine):
    add_group(write_engine, community=None)
    server = Wasender(linkedParent=PARENT)
    send = start(server)
    send()
    wait_for(read_engine, select(chats.c.community), COMMUNITY)
    send("m2")
    wait_for(read_engine, select(chats.c.seen_count), 3)
    assert server.asked == [GROUP, PARENT]


def test_a_group_without_a_community_is_settled_too(start, read_engine):
    server = Wasender()
    start(server)()
    wait_for(read_engine, select(func.count()).where(chats.c.community_checked_at.is_not(None)), 1)
    with read_engine.connect() as connection:
        assert connection.scalar(select(chats.c.community)) is None


def test_a_community_that_does_not_answer_is_asked_again_later(start, read_engine):
    server = Wasender(linkedParent=PARENT)
    del server.groups[PARENT]
    start(server)()
    wait_for(read_engine, select(chats.c.title), NAME)
    with read_engine.connect() as connection:
        assert connection.scalar(select(chats.c.community_checked_at)) is None


@pytest.mark.parametrize("odd", [5, "", "  ", ["x"], {"a": 1}])
def test_odd_answers(start, read_engine, odd):
    start(Wasender(linkedParent=odd, linkedParentSubject=odd))()
    wait_for(read_engine, select(chats.c.title), NAME)


# --- storing


def test_an_excluded_group_learns_nothing(write_engine):
    chat_id = add_group(write_engine, title=None, community=None, state="excluded")
    with write_engine.begin() as connection:
        store_group(connection, WA, GROUP, GroupInfo(NAME, COMMUNITY, knows_community=True), 5)
        assert get_chat(connection, WA, chat_id).own_title is None


def test_a_provider_that_never_tells_removes_nothing(write_engine):
    chat_id = add_group(write_engine)
    with write_engine.begin() as connection:
        store_group(connection, WA, GROUP, GroupInfo("New name"), 5)
        assert get_chat(connection, WA, chat_id).own_title == f"New name ({COMMUNITY})"
        store_group(connection, WA, GROUP, GroupInfo("New name", knows_community=True), 6)
        assert get_chat(connection, WA, chat_id).own_title == "New name"


# --- what the admin sees


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


def save(ui, chat_id, platform="whatsapp", **changes):
    form = {"alias": "updates", "category": "city", "description": "", "retention_days": "3"}
    return ui.post(f"/admin/{platform}/chats/{chat_id}/approve", data=form | changes)


def text_of(html, test_id):
    return unescape(html.split(f'data-testid="{test_id}">', 1)[1].split("</dd>", 1)[0])


def test_the_community_is_shown_wherever_a_group_is_chosen(ui, write_engine):
    chat_id = add_group(write_engine)
    for address in ("/admin/whatsapp/chats", "/admin/home", f"/admin/whatsapp/chats/{chat_id}"):
        assert BOTH in unescape(ui.get(address).text), address
    save(ui, chat_id)
    assert BOTH in unescape(ui.get("/admin/playground?agent=all").text)


def test_the_announcements_of_a_community_do_not_repeat_its_name(ui, write_engine):
    add_group(write_engine, title=COMMUNITY)
    html = unescape(ui.get("/admin/whatsapp/chats").text)
    assert COMMUNITY in html and f"({COMMUNITY})" not in html


def test_my_own_name_goes_everywhere_and_the_original_stays_on_the_page(ui, write_engine):
    chat_id = add_group(write_engine)
    assert save(ui, chat_id, custom_title="  The   mayor ").status_code == 303
    page = ui.get(f"/admin/whatsapp/chats/{chat_id}").text
    assert "<h1><bdi dir=\"auto\">The mayor</bdi></h1>" in page
    assert NAME in text_of(page, "own-title") and COMMUNITY in text_of(page, "community")
    [field] = [a for a in Document(page).tags("input") if a.get("name") == "custom_title"]
    assert (field["value"], field["placeholder"]) == ("The mayor", BOTH)
    for address in ("/admin/whatsapp/chats?state=approved", "/admin/playground?agent=all"):
        html = unescape(ui.get(address).text)
        assert "The mayor" in html and BOTH not in html
    save(ui, chat_id, custom_title="")
    assert BOTH in unescape(ui.get("/admin/whatsapp/chats?state=approved").text)


def test_a_telegram_group_can_be_renamed_too(ui, write_engine):
    chat_id = add_group(write_engine, community=None, group="-10", platform=Platform.TELEGRAM)
    save(ui, chat_id, "telegram", custom_title="Friends")
    assert "Friends" in ui.get("/admin/telegram/chats?state=approved").text


@pytest.mark.parametrize(("name", "problem"), [("x" * 101, "too_long"), ("a\u202eb", "bad_name"), ("a\0b", "bad_name")])
def test_a_bad_name_is_refused(ui, write_engine, name, problem):
    chat_id = add_group(write_engine)
    response = save(ui, chat_id, custom_title=name)
    assert response.status_code == 422 and translator(Language.EN)(f"problem.{problem}").format(max=100) in unescape(response.text)


def test_names_are_escaped(ui, write_engine):
    chat_id = add_group(write_engine, title=HOSTILE, community=f"{HOSTILE}2")
    save(ui, chat_id, custom_title=HOSTILE)
    for address in (f"/admin/whatsapp/chats/{chat_id}", "/admin/whatsapp/chats?state=approved", "/admin/playground?agent=all"):
        assert "<script>alert" not in ui.get(address).text


@pytest.mark.parametrize("words", [NAME, "חשובים", "mayor"])
def test_every_name_can_be_searched(write_engine, words):
    chat_id = add_group(write_engine)
    with write_engine.begin() as connection:
        approve_chat(connection, WA, chat_id, ChatForm("updates", "city", custom_title="The Mayor"))
        assert [chat.id for chat in list_chats(connection, WA, ChatState.APPROVED, words).items] == [chat_id]


def test_a_person_has_no_such_field(ui, write_engine):
    chat_id = add_group(write_engine)
    with write_engine.begin() as connection:
        connection.execute(update(chats).values(chat_type="private"))
    save(ui, chat_id, custom_title="Sneaky")
    page = ui.get(f"/admin/whatsapp/chats/{chat_id}").text
    assert "Sneaky" not in page and 'name="custom_title"' not in page and "own-title" not in page


def test_agents_do_not_see_these_names(ui, write_engine):
    """They know the alias and the description. A name can hold what the admin never meant to hand out."""
    from functions.funcs_agents import AgentForm, create_agent, list_agents
    from functions.funcs_transcript import list_agent_chats

    chat_id = add_group(write_engine)
    save(ui, chat_id, custom_title="The mayor")
    with write_engine.begin() as connection:
        create_agent(connection, AgentForm("Helper", "helper", "", ("whatsapp",), ("city",), "400"), 1)
        [found] = list_agent_chats(connection, list_agents(connection)[0], None, None, 5, {"whatsapp": "ok"})
    assert found["alias"] == "updates" and not {"The mayor", NAME, COMMUNITY} & set(map(str, found.values()))


def test_after_excluding_the_name_stays_for_the_admin(write_engine):
    chat_id = add_group(write_engine)
    with write_engine.begin() as connection:
        approve_chat(connection, WA, chat_id, ChatForm("updates", "city", custom_title="The mayor"))
        exclude_chat(connection, WA, chat_id)
        assert get_chat(connection, WA, chat_id).custom_title == "The mayor"


def test_green_api_is_not_asked_for_what_it_never_tells(settings, database, write_engine, read_engine):
    asked = []

    def server(request):
        asked.append(request.url.path)
        return httpx2.Response(200, json={"subject": NAME})

    add_group(write_engine, community=None)
    with write_engine.begin() as connection:
        box = SecretBox(settings.fernet_key)
        save_secret(connection, box, SecretName.WASENDER_WEBHOOK_SECRET, SECRET, 1)
        save_secret(connection, box, SecretName.GREENAPI_TOKEN, "a" * 50, 1)
        for name, value in ((SettingName.WHATSAPP_PROVIDER, "greenapi"), (SettingName.GREENAPI_URL, "https://api.greenapi.com"), (SettingName.GREENAPI_INSTANCE, "1")):
            save_setting(connection, name, value, 1)
    with TestClient(create_app(settings, http_transport=httpx2.MockTransport(server)), base_url="http://127.0.0.1:8000") as client:
        client.post(URL, json=payload(), headers={"X-Webhook-Signature": SECRET})
        wait_for(read_engine, select(chats.c.seen_count), 2)
        client.portal.call(client.app.state.inbox._name_all)
    assert asked == []
