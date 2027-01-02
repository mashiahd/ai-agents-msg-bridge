"""The admin UI shell: pages, preferences, translations and static files."""

import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from functions import funcs_backup, funcs_ui
from functions.funcs_agent_gate import AgentGate
from functions.funcs_backup import BackupStore
from functions.funcs_capture import RawCapture
from functions.funcs_context import agent_context
from functions.funcs_crypto import SecretBox
from functions.funcs_db import create_read_engine, create_write_engine
from functions.funcs_i18n import Language, Theme, read_texts, translator
from functions.funcs_login import Login
from functions.funcs_notify import LastSend
from functions.funcs_pages import PAGES, page_by_key
from functions.funcs_retention import Purger
from functions.funcs_telegram import LoginProblem, TelegramState, TelegramStatus
from functions.funcs_version import VERSION
from functions.funcs_waf import PROVIDERS, Plan, login_limit
from functions.funcs_watchdog import ConnectorState, ConnectorView
from functions.funcs_writer import WriteQueue
from models.alerts import Channel, SendResult, Source
from models.events import Platform
from models.tables import metadata
from routes import (
    routes_address, routes_admin, routes_agents, routes_backups, routes_chats, routes_contacts, routes_context, routes_greenapi, routes_home, routes_notifications,
    routes_people, routes_playground, routes_preview, routes_provider, routes_security, routes_system, routes_telegram, routes_waf,
)  # fmt: skip

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
DEFAULT_PATH = "/admin/home"
TECHNICAL_TEXTS = {
    "/webhook/wasender", "messages.upsert", "messages.delete", "messages.update", "groups.upsert", "groups.update",
}  # fmt: skip
TECHNICAL_TEXTS |= {*(login_limit(plan, "") for plan in Plan), *(provider.name for provider in PROVIDERS), "↗", "Nginx", "console.green-api.com", f"v{VERSION}"}
TECHNICAL_TEXTS |= {"203.0.113.7\n198.51.100.0/24"}
# pages a person may open from here, each in a new tab
OUTSIDE_LINKS = {*(provider.url for provider in PROVIDERS), "https://my.telegram.org", "https://console.green-api.com"}
# commands to copy
TECHNICAL_TEXTS |= {f"sudo {ROOT}/deploy/password.sh"}
TECHNICAL_TEXTS |= {"https://127.0.0.1:8000", "ssh -L 8000:127.0.0.1:8000 <user>@<server>"}
# table names on the system page
TECHNICAL_TEXTS |= {*metadata.tables, "alembic_version", "sqlite_sequence"}
# data, not UI text: the answer agents get, shown as it is
TECHNICAL_TEXTS |= {json.dumps(agent_context(""), ensure_ascii=False, indent=2)}
VOID = {"br", "hr", "img", "input", "link", "meta", "source"}
TEXT_ATTRIBUTES = ("alt", "aria-label", "placeholder", "title")
DATE_TEXT = re.compile(r"\d\d:\d\d \d\d/\d\d/\d{4}")  # see partials/time.html


class Document(HTMLParser):
    """Every element with its attributes and ancestors, and every visible text."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict, tuple]] = []
        self.texts: list[str] = []
        self._open: list[tuple[str, dict]] = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attributes = {name: value or "" for name, value in attrs}
        self.elements.append((tag, attributes, tuple(self._open)))
        if tag not in VOID:
            self._open.append((tag, attributes))

    def handle_endtag(self, tag):
        if tag not in VOID:
            assert self._open.pop()[0] == tag, f"badly nested </{tag}>"

    def handle_data(self, data):
        if data.strip():
            self.texts.append(data.strip())

    def tags(self, name):
        return [attributes for tag, attributes, _ in self.elements if tag == name]

    def having(self, attribute):
        return [attributes for _, attributes, _ in self.elements if attribute in attributes]


class FakeConnector:
    """Stands in for the Telegram connection: a test sets what it shows and reads what was asked of it."""

    def __init__(self) -> None:
        """Start logged out, with nothing asked yet."""
        self.status = TelegramStatus(TelegramState.LOGGED_OUT)
        self.calls: list[tuple] = []
        self.confirms = True
        self.error: Exception | None = None

    def show(self, state: TelegramState, problem: LoginProblem | None = None, code: str | None = None) -> None:
        """Choose what the page shows."""
        self.status = TelegramStatus(state, problem, code)

    async def start(self) -> None:
        """Note a restart."""
        self.calls.append(("start",))

    async def begin_login(self) -> None:
        """Note a new login."""
        self.calls.append(("begin_login",))

    async def cancel_login(self) -> None:
        """Note a cancel."""
        self.calls.append(("cancel_login",))

    def give_password(self, password: str) -> None:
        """Note the password that was handed over."""
        self.calls.append(("give_password", password))

    async def log_out(self) -> bool:
        """Note a logout, or fail the way a test chose."""
        if self.error:
            raise self.error
        self.calls.append(("log_out",))
        return self.confirms


class FakeNotifier:
    """Stands in for the alert sender: a test sets the answer and reads what was asked of it."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        self.last: dict[Channel, LastSend] = {}
        self.result = SendResult.SENT
        self.tested: list[Channel] = []

    async def test(self, channel: Channel) -> SendResult:
        """Note the test and give the chosen answer."""
        self.tested.append(channel)
        return self.result


class FakeWatchdog:
    """Stands in for the watchdog: a test sets how each source is doing."""

    def __init__(self) -> None:
        """Start with both sources fine."""
        self.views = {
            Platform.WHATSAPP: ConnectorView(Source.WASENDER, ConnectorState.OK, None, 0),
            Platform.TELEGRAM: ConnectorView(Source.TELEGRAM, ConnectorState.OK, None, 0),
        }

    def look(self, connection) -> dict[Platform, ConnectorView]:
        """Return the chosen views."""
        return self.views


class FakeUpdates:
    """Stands in for the library check: a test sets whether PyPI answers."""

    def __init__(self) -> None:
        """Start with an answer."""
        self.answers = True
        self.checks = 0

    async def check(self) -> bool:
        """Count the check and say whether there was an answer."""
        self.checks += 1
        return self.answers


def build_client(settings) -> TestClient:
    """The admin UI alone, on the migrated database of `settings`."""

    @asynccontextmanager
    async def lifespan(app):
        write_engine = create_write_engine(settings.database_path)
        app.state.read_engine = create_read_engine(settings.database_path)
        app.state.write_queue = WriteQueue(write_engine, settings.queue_max_size, settings.drain_timeout_seconds)
        app.state.write_queue.start()
        app.state.agent_gate = AgentGate(app.state.read_engine, app.state.write_queue)
        app.state.purger = Purger(app.state.write_queue, write_engine)
        app.state.capture = RawCapture(app.state.read_engine)
        app.state.login = Login(app.state.write_queue, app.state.read_engine, app.state.secret_box, app.state.notifier)
        yield
        await app.state.write_queue.stop()
        app.state.read_engine.dispose()
        write_engine.dispose()

    app = FastAPI(lifespan=lifespan)
    app.state.settings = settings
    app.state.folder, app.state.proxies, app.state.unknown_proxy = ROOT, (), None
    app.state.secret_box = SecretBox(settings.fernet_key)
    app.state.backups = BackupStore(settings.backup_dir, settings.database_path, app.state.secret_box)
    app.state.telegram = FakeConnector()
    app.state.notifier = FakeNotifier()
    app.state.watchdog = FakeWatchdog()
    app.state.updates = FakeUpdates()
    app.state.http_client = None  # a test that needs the network gives its own
    screens = (
        routes_address, routes_agents, routes_backups, routes_contacts, routes_context, routes_home, routes_notifications, routes_playground, routes_preview,
        routes_security, routes_system, routes_telegram, routes_waf,
    )  # fmt: skip
    for routes in (*screens, routes_admin, routes_chats, routes_people, routes_provider, routes_greenapi):
        app.include_router(routes.router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


def get_page(client, path, language=Language.EN, theme=None) -> str:
    cookie = f"lang={language}" + (f"; theme={theme}" if theme else "")
    response = client.get(path, headers={"cookie": cookie})
    assert response.status_code == 200
    return response.text


def test_the_real_app_serves_every_page(client):
    """The other tests register the screens themselves, so a page missing in the app would pass them."""
    for page in PAGES:
        assert client.get(page.path).status_code == 200, page.path


def test_pages_are_in_navigation_order():
    assert [page.path for page in PAGES] == [
        "/admin/home",
        "/admin/whatsapp/chats",
        "/admin/whatsapp/provider",
        "/admin/telegram/chats",
        "/admin/telegram/connection",
        "/admin/contacts",
        "/admin/agents",
        "/admin/context",
        "/admin/playground",
        "/admin/notifications",
        "/admin/waf",
        "/admin/address",
        "/admin/security",
        "/admin/backups",
        "/admin/system",
    ]
    assert all(page_by_key(page.key) is page for page in PAGES)
    assert page_by_key("nope") is None


@pytest.mark.parametrize("path", ["/", "/admin"])
def test_start_redirects_to_the_first_page(ui, path):
    response = ui.get(path)
    assert (response.status_code, response.headers["location"]) == (303, DEFAULT_PATH)


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.key)
def test_page_structure(ui, page, language):
    html = get_page(ui, page.path, language)
    document = Document(html)

    (root,) = document.tags("html")
    assert (root["lang"], root["dir"]) == (language.value, "rtl" if language is Language.HE else "ltr")
    assert len(document.tags("h1")) == 1
    assert len(document.tags("main")) == 1
    assert document.tags("header") and document.tags("nav")
    assert document.tags("a")[0]["href"] == "#main"

    current = [a for a in document.having("aria-current") if a.get("class") == "nav-link"]
    assert [(a["href"], a["aria-current"]) for a in current] == [(page.path, "page")] * 2
    assert len([a for a in document.tags("nav") if a.get("class") == "nav"]) == 2

    ids = Counter(a["id"] for a in document.having("id"))
    assert [name for name, count in ids.items() if count > 1] == []
    for attribute in ("aria-labelledby", "aria-describedby", "aria-controls", "for", "data-dialog-open", "list"):
        for element in document.having(attribute):
            assert set(element[attribute].split()) <= set(ids)

    assert not document.tags("style")
    for script in document.tags("script"):
        assert script["src"].startswith("/static/") and "defer" in script
    for _, attributes, _ in document.elements:
        assert not [name for name in attributes if name == "style" or name.startswith("on")]
    without_links = html.replace('href="https://127.0.0.1:8000', "")  # our own address
    for url in OUTSIDE_LINKS:
        without_links = without_links.replace(f'href="{url}" target="_blank" rel="noopener noreferrer"', "")
    assert not re.search(r"""(src|href|action)=["']?(https?:)?//""", without_links)  # nothing is loaded from outside

    for test_id in ("app-sidebar", "app-drawer", "menu-open", "menu-close"):
        assert html.count(f'data-testid="{test_id}"') == 1
    for test_id in ("pref-theme", "pref-lang"):
        assert html.count(f'data-testid="{test_id}"') == 2


@pytest.mark.parametrize("language", list(Language))
def test_chat_pages_name_their_platform(ui, language):
    text = translator(language)
    for key, platform in (("whatsapp_chats", "WhatsApp"), ("telegram_chats", "Telegram")):
        title = text(f"pages.{key}.title")
        assert platform in title
        html = unescape(get_page(ui, page_by_key(key).path, language))
        assert f"<h1>{title}</h1>" in html
        assert f"<title>{title} · " in html


def test_preferences_show_the_current_choice(ui):
    document = Document(get_page(ui, DEFAULT_PATH, Language.HE, Theme.DARK))
    assert document.tags("html")[0]["data-theme"] == "dark"
    pressed = [(b["name"], b["value"]) for b in document.tags("button") if b.get("aria-pressed") == "true"]
    assert pressed == [("theme", "dark"), ("lang", "he")] * 2

    forms = [f for f in document.tags("form") if f.get("action") == "/admin/preferences"]
    assert [f["method"] for f in forms] == ["post", "post"]
    buttons = document.tags("button")
    assert {b["lang"] for b in buttons if b.get("name") == "lang"} == {"en", "he"}
    assert all(b["type"] == "submit" for b in buttons if "name" in b)


def test_system_theme_sets_no_attribute(ui):
    assert "data-theme" not in get_page(ui, DEFAULT_PATH, theme=Theme.SYSTEM)


def test_hostile_cookie_never_reaches_the_page(ui):
    response = ui.get(DEFAULT_PATH, headers={"cookie": 'theme="><b>evil; lang=<i>evil'})
    assert response.status_code == 200
    assert "evil" not in response.text
    assert "data-theme" not in response.text
    assert '<html lang="en" dir="ltr">' in response.text


@pytest.mark.parametrize("secure", [False, True])
def test_preferences_set_cookies(settings, database, secure):
    with build_client(replace(settings, cookie_secure=secure)) as client:
        response = client.post("/admin/preferences", data={"theme": "system", "lang": "he", "page": "contacts"})
    assert (response.status_code, response.headers["location"]) == (303, "/admin/contacts")
    cookies = response.headers.get_list("set-cookie")
    assert [cookie.split(";")[0] for cookie in cookies] == ["theme=system", "lang=he"]
    for cookie in cookies:
        flags = {flag.strip().lower() for flag in cookie.split(";")[1:]}
        expected = {"max-age=31536000", "path=/", "samesite=lax", "httponly"}
        assert flags == expected | ({"secure"} if secure else set())


def test_unknown_preference_values_are_ignored(ui):
    response = ui.post("/admin/preferences", data={"theme": "neon", "lang": "fr"})
    assert response.status_code == 303
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("page", ["https://evil.test", "//evil.test", "/admin/../x", "unknown", ""])
def test_preferences_never_redirect_where_the_client_says(ui, page):
    response = ui.post("/admin/preferences", data={"theme": "dark", "page": page})
    assert response.headers["location"] == DEFAULT_PATH


def test_missing_translation_raises():
    with pytest.raises(KeyError):
        translator(Language.EN)("no.such.key")


def test_locales_have_the_same_keys_and_no_empty_values():
    english, hebrew = (
        read_texts(language) for language in Language
    )
    assert english.keys() == hebrew.keys()
    assert all(value.strip() for value in [*english.values(), *hebrew.values()])


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.key)
def test_no_hardcoded_text(ui, monkeypatch, page):
    technical = TECHNICAL_TEXTS
    monkeypatch.setattr(funcs_ui, "translator", lambda language: lambda key: f"§{key}")
    document = Document(get_page(ui, page.path))
    texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
    assert texts
    assert [text for text in texts if not text.startswith("§") and text not in technical] == []


def test_no_hardcoded_text_on_the_agent_form(ui, monkeypatch):
    monkeypatch.setattr(funcs_ui, "translator", lambda language: lambda key: f"§{key}")
    document = Document(get_page(ui, "/admin/agents/new"))
    texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
    assert [text for text in texts if not text.startswith("§")] == []


def test_no_hardcoded_text_on_the_backup_screens(ui, monkeypatch):
    real = funcs_backup.Scrypt
    monkeypatch.setattr(funcs_backup, "Scrypt", lambda **values: real(**values | {"n": 2}))
    monkeypatch.setattr(funcs_ui, "translator", lambda language: lambda key: f"§{key}")
    shown = ui.post("/admin/backups/passphrase").text
    assert ui.post("/admin/backups/create").status_code == 303
    listed = get_page(ui, "/admin/backups")
    refused = ui.post("/admin/backups/restore").text
    for html in (shown, listed, refused):
        document = Document(html)
        texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
        assert [text for text in texts if not text.startswith("§") and not DATE_TEXT.fullmatch(text) and text not in TECHNICAL_TEXTS] == []


@pytest.mark.parametrize("problem", [None, *LoginProblem])
@pytest.mark.parametrize("state", list(TelegramState))
def test_no_hardcoded_text_on_the_telegram_states(ui, monkeypatch, state, problem):
    monkeypatch.setattr(funcs_ui, "translator", lambda language: lambda key: f"§{key}")
    ui.app.state.telegram.show(state, problem, "tg://login?token=abc" if state is TelegramState.SCAN else None)
    for path in ("/admin/telegram/connection", "/admin/telegram/connection/status"):
        document = Document(get_page(ui, path))
        texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
        assert texts
        assert [text for text in texts if not text.startswith("§")] == []


def test_referenced_static_files_and_icons_exist(ui):
    sprite = (STATIC / "icons.svg").read_text(encoding="utf-8")
    symbols = set(re.findall(r'<symbol id="([^"]+)"', sprite))
    used = set()

    def screens():
        yield from (get_page(ui, page.path) for page in PAGES)
        # the other state of the lock and of the provider status
        assert ui.post("/admin/whatsapp/chats/lock", data={"locked": "on"}).status_code == 303
        saved = {"name": "wasender_webhook_secret", "value": "12345678"}
        assert ui.post("/admin/whatsapp/provider/secret", data=saved).status_code == 303
        yield get_page(ui, "/admin/whatsapp/chats")
        yield get_page(ui, "/admin/whatsapp/provider")
        for state in TelegramState:
            ui.app.state.telegram.show(state)
            yield get_page(ui, "/admin/telegram/connection")

    for html in screens():
        document = Document(html)
        for _, attributes, _ in document.elements:
            reference = attributes.get("href") or attributes.get("src") or ""
            if reference.startswith("/static/"):
                name, _, fragment = reference.removeprefix("/static/").partition("#")
                assert (STATIC / name).is_file(), reference
                assert ui.get(f"/static/{name}").status_code == 200
                if name == "icons.svg":
                    used.add(fragment)
    used |= {"person", "group"}  # beside each chat, see tests/test_people.py
    assert used == symbols
    assert {page.icon for page in PAGES} <= symbols


def css(name):
    return (STATIC / name).read_text(encoding="utf-8")


def test_colours_live_only_in_tokens():
    raw = r"#[0-9a-fA-F]{3,8}\b|\b(rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(|(?<![-\w])(white|black|gr[ae]y|red|blue|green)(?![-\w])"
    assert re.search(raw, css("app.css")) is None


@pytest.mark.parametrize("name", ["app.css", "tokens.css"])
def test_no_physical_directions(name):
    assert re.search(r"(?<![A-Za-z])(left|right)(?![A-Za-z])", css(name)) is None


def test_button_labels_never_break():
    rule = re.search(r"^\.button \{(.*?)\}", css("app.css"), re.S | re.M).group(1)
    assert "white-space: nowrap" in rule and "flex: none" in rule


def test_nothing_is_loaded_from_another_host():
    for name in ("app.css", "tokens.css", "app.js"):
        assert not re.search(r"https?://|@import", css(name))


def luminance(colour):
    channels = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    red, green, blue = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def ratio(first, second):
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


PAIRS = [
    *(
        (fg, bg, 4.5)
        for fg in ("text", "text-muted", "primary", "success", "warning", "danger", "info")
        for bg in ("bg", "surface")
    ),
    ("on-primary", "primary", 4.5),
    ("on-danger", "danger", 4.5),
    ("text", "primary-soft", 4.5),
    ("primary", "primary-soft", 4.5),
    *((fg, bg, 3) for fg in ("focus", "border-control", "whatsapp", "telegram") for bg in ("bg", "surface")),
]


@pytest.mark.parametrize("mode", [0, 1], ids=["light", "dark"])
def test_contrast(mode):
    found = re.findall(r"--color-([\w-]+): light-dark\((#[0-9a-f]{6}), (#[0-9a-f]{6})\);", css("tokens.css"))
    tokens = {name: values[mode] for name, *values in found}
    assert len(tokens) == len(found)
    failures = [
        f"{fg} on {bg}: {ratio(tokens[fg], tokens[bg]):.2f}"
        for fg, bg, minimum in PAIRS
        if ratio(tokens[fg], tokens[bg]) < minimum
    ]
    assert failures == []


def test_a_link_that_looks_like_a_button_has_its_colours():
    """`a.button` is stronger than `.button-primary`, so the filled one needs its own rule after it."""
    styles = css("app.css")
    assert styles.index("\na.button {") < styles.index("\na.button-primary {")
