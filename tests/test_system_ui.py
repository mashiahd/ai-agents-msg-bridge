"""The system screen, and the library line it shares with the Telegram connection page."""

from html import unescape
from importlib.metadata import version

import pytest
from test_admin_ui import Document, build_client

from functions import funcs_system
from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_system import DatabaseSize
from functions.funcs_writer import QueueClosed, QueueFull
from routes import routes_system

URL = "/admin/system"
TELEGRAM = "/admin/telegram/connection"
NAME = "my_display_name"
STEPS = ("source", "check", "queue", "approval", "database", "ask", "scope", "transcript")
INSTALLED = version("telethon")


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


def page(ui, path=URL, lang="en"):
    response = ui.get(path, headers={"cookie": f"lang={lang}"})
    assert response.status_code == 200, response.text
    return unescape(response.text)


def stored_name(read_engine):
    with read_engine.connect() as connection:
        return read_settings(connection).get(SettingName.MY_DISPLAY_NAME)


def store(write_engine, name, value):
    with write_engine.begin() as connection:
        save_setting(connection, name, value, now=1)


def name_field(html):
    (field,) = [a for a in Document(html).tags("input") if a.get("name") == NAME]
    return field


@pytest.mark.parametrize("language", list(Language))
def test_the_new_page(ui, language):
    html = page(ui, lang=language)
    text = translator(language)
    for key in ("system.name.hint", "system.speed.none", "system.purge.never", "system.library.unchecked"):
        assert text(key) in html
    for step in STEPS:
        assert text(f"system.path.{step}.title") in html
        assert text(f"system.path.{step}.detail") in html
    assert len([tag for tag in Document(html).tags("details") if "fold" not in tag.get("class", "")]) == len(STEPS)
    assert text("system.path.queue.waiting").format(count=0) in html
    assert name_field(html)["value"] == "Me"
    assert name_field(html)["maxlength"] == "60"


def test_the_done_messages(ui):
    text = translator(Language.EN)
    for done in ("saved", "compacted", "purged", "library_checked"):
        assert text(f"done.{done}") in page(ui, f"{URL}?done={done}")
    assert 'role="status"' not in page(ui, f"{URL}?done=nonsense")


def test_the_name_is_saved_and_escaped(ui, read_engine):
    response = ui.post(f"{URL}/name", data={NAME: "  <script>x</script>  "})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
    assert stored_name(read_engine) == "<script>x</script>"
    raw = ui.get(URL).text
    assert "<script>x" not in raw and "&lt;script&gt;x" in raw


@pytest.mark.parametrize("value", ["", "   ", "a" * 61, "two\nlines"])
def test_a_bad_name_is_refused(ui, read_engine, value):
    response = ui.post(f"{URL}/name", data={NAME: value})
    assert response.status_code == 422
    assert stored_name(read_engine) is None
    assert name_field(response.text)["aria-invalid"] == "true"
    assert translator(Language.EN)("system.name.invalid") in unescape(response.text)


def test_speed_shows_the_medians(ui):
    ui.app.state.agent_gate.steps.add("auth;dur=1.5, db;dur=2.0, render;dur=3.25")
    html = page(ui)
    text = translator(Language.EN)
    for ms in ("1.5", "2.0", "3.2"):
        assert text("agents.usage.ms").format(ms=ms) in html
    assert text("system.speed.none") not in html


def test_database_size_lists_the_tables(ui):
    html = page(ui)
    names = [a for a in Document(html).tags("bdi") if a.get("class") == "code"]
    assert names and all(a["dir"] == "ltr" for a in names)
    assert ">messages</bdi>" in html
    assert translator(Language.EN)("system.size.no_tables") not in html


def test_database_size_without_table_sizes(ui, monkeypatch):
    monkeypatch.setattr(routes_system, "read_size", lambda *_: DatabaseSize(2048, 0, 0, ()))
    html = page(ui)
    assert translator(Language.EN)("system.size.no_tables") in html
    assert "2.0 KB" in html


def test_compacting(ui):
    html = page(ui)
    assert translator(Language.EN)("system.size.compact.explain") in html
    assert f'action="{URL}/compact"' in html
    response = ui.post(f"{URL}/compact")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=compacted")


def test_compacting_without_room(ui, monkeypatch):
    usage = funcs_system.shutil.disk_usage(".")._replace(free=0)
    monkeypatch.setattr(funcs_system.shutil, "disk_usage", lambda _: usage)
    response = ui.post(f"{URL}/compact")
    assert response.status_code == 507
    assert translator(Language.EN)("system.size.no_room") in unescape(response.text)


def test_cleaning_up_now(ui):
    response = ui.post(f"{URL}/purge")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=purged")
    html = page(ui)
    text = translator(Language.EN)
    assert text("system.purge.deleted").format(count=0) in html
    assert text("system.purge.never") not in html


def test_checking_the_library(ui):
    response = ui.post(f"{URL}/library")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=library_checked")
    assert ui.app.state.updates.checks == 1


def test_a_check_without_an_answer(ui):
    ui.app.state.updates.answers = False
    response = ui.post(f"{URL}/library")
    assert response.status_code == 502
    assert translator(Language.EN)("system.library.no_answer") in unescape(response.text)


@pytest.mark.parametrize("path", [URL, TELEGRAM])
@pytest.mark.parametrize("latest, badge", [("9999.0", "outdated"), (INSTALLED, "current")])
def test_the_library_badge(ui, write_engine, path, latest, badge):
    store(write_engine, SettingName.TELETHON_LATEST, latest)
    store(write_engine, SettingName.TELETHON_CHECKED_AT, "1700000000")
    html = page(ui, path)
    text = translator(Language.EN)
    assert text(f"system.library.{badge}") in html
    assert INSTALLED in html and latest in html
    assert "<time " in html


def test_the_telegram_page_links_here_and_has_no_button(ui):
    html = page(ui, TELEGRAM)
    assert translator(Language.EN)("system.library.title") in html
    assert f'href="{URL}"' in html.split('id="library-title"')[1]
    assert f'action="{URL}/library"' not in html
    assert "library-title" not in page(ui, f"{TELEGRAM}/status")


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
@pytest.mark.parametrize("action", ["name", "compact", "purge", "library"])
def test_a_busy_queue(ui, monkeypatch, action, error):
    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    monkeypatch.setattr(ui.app.state.write_queue, "execute_exclusive", refuse)
    monkeypatch.setattr(ui.app.state.updates, "check", refuse)
    response = ui.post(f"{URL}/{action}", data={NAME: "Dana"} if action == "name" else {})
    assert response.status_code == 503
    assert translator(Language.EN)("error.busy") in unescape(response.text)
    if action == "name":
        assert name_field(response.text)["value"] == "Dana"
