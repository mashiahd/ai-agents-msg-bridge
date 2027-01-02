"""The Telegram connection screen: the API key, every connection state, the QR code and the media limit."""

import re
from html import unescape

import pytest
import segno
from test_admin_ui import Document, build_client

from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_secrets import SecretName, read_secret, save_secret, secret_status
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_telegram import LoginProblem, TelegramState
from functions.funcs_writer import QueueClosed, QueueFull

URL = "/admin/telegram/connection"
STATUS = f"{URL}/status"
CHATS = "/admin/telegram/chats"
API_ID = "1234567"
API_HASH = "0123456789abcdef0123456789abcdef"
CODE = "tg://login?token=AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA"
PASSWORD = "  my two step <secret>  "
POLLED = {TelegramState.STARTING, TelegramState.SCAN, TelegramState.RECONNECTING}
LOCKED = [state for state in TelegramState if state.value not in ("no_api_key", "logged_out", "lost")]
HTMX = {"HX-Request": "true"}


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


@pytest.fixture
def telegram(ui):
    return ui.app.state.telegram


def page(ui, path=URL, lang="en", status=200):
    response = ui.get(path, headers={"cookie": f"lang={lang}"})
    assert response.status_code == status, response.text
    return response.text


def log_text(settings):
    return (settings.log_dir / "dev.log").read_text(encoding="utf-8")


def stored(settings, read_engine, name):
    with read_engine.connect() as connection:
        return read_secret(connection, SecretBox(settings.fernet_key), name)


def limit(read_engine):
    with read_engine.connect() as connection:
        return read_settings(connection).get(SettingName.MAX_MEDIA_MB)


def poller(html):
    """The address HTMX asks again, or None when the fragment does not poll."""
    found = [a for a in Document(html).having("hx-trigger") if a["hx-trigger"] == "every 2s"]
    assert len(found) <= 1
    return found[0]["hx-get"] if found else None


def forms(html):
    return {a.get("action") for a in Document(html).tags("form")}


def busy(ui, monkeypatch, error=QueueFull):
    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("state", list(TelegramState))
def test_every_state_renders(ui, telegram, state, language):
    telegram.show(state, code=CODE if state is TelegramState.SCAN else None)
    text = translator(language)
    for path in (URL, STATUS):
        html = unescape(page(ui, path, language))
        assert text(f"telegram.state.{state}") in html
        assert "icons.svg#" in html
    assert Document(page(ui, STATUS)).tags("html") == []


def api_card(html):
    (card,) = [a for a in Document(html).tags("details") if a.get("aria-labelledby") == "api-title"]
    return card


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("state", list(TelegramState))
def test_two_numbered_steps_in_order(ui, telegram, state, language):
    telegram.show(state, code=CODE if state is TelegramState.SCAN else None)
    text = translator(language)
    html = unescape(page(ui, lang=language))
    first, second = text("telegram.api.title"), text("telegram.status.title")
    assert "1" in first and "2" in second
    assert html.index(first) < html.index(second) < html.index(text("telegram.media.title"))
    connected = state in (TelegramState.CONNECTED, TelegramState.RECONNECTING)
    assert (text("telegram.intro") in html) == (not connected)
    assert (text("telegram.scan.why") in html) == (not connected)
    if not connected:
        assert html.index(text("telegram.intro")) < html.index(first)
    done = state is not TelegramState.NO_API_KEY
    assert ("open" in api_card(html)) == (not done)
    assert (text("telegram.step.done") in html) == done
    links = [a.get("href") for a in Document(page(ui, STATUS)).tags("a")]
    assert (CHATS in links) == (state is TelegramState.CONNECTED)
    assert (text("telegram.next.chats") in html) == (state is TelegramState.CONNECTED)


@pytest.mark.parametrize("language", list(Language))
def test_step_two_is_closed_without_a_key(ui, telegram, language):
    telegram.show(TelegramState.NO_API_KEY)
    html = page(ui, STATUS, language)
    assert translator(language)("telegram.state.no_api_key") in unescape(html)
    assert "icons.svg#lock" in html
    assert Document(html).tags("button") == []
    assert Document(html).tags("form") == []


@pytest.mark.parametrize("language", list(Language))
def test_the_key_guide_links_to_telegram(ui, telegram, language):
    telegram.show(TelegramState.NO_API_KEY)
    html = page(ui, lang=language)
    (link,) = [a for a in Document(html).tags("a") if a.get("href") == "https://my.telegram.org"]
    assert (link["target"], link["rel"]) == ("_blank", "noopener noreferrer")
    text = translator(language)
    for key in ("why", "step.site", "step.login", "step.tools", "step.fill", "step.copy"):
        assert text(f"telegram.api.{key}") in unescape(html)


def test_a_refused_key_opens_step_one_again(ui, telegram):
    telegram.show(TelegramState.LOGGED_OUT, LoginProblem.BAD_API_KEY)
    html = unescape(page(ui))
    assert "open" in api_card(html)
    assert translator(Language.EN)("telegram.step.done") not in html


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("problem", list(LoginProblem))
def test_every_problem_is_shown_as_an_error(ui, telegram, problem, language):
    telegram.show(TelegramState.LOGGED_OUT, problem)
    html = unescape(page(ui, lang=language))
    assert translator(language)(f"telegram.problem.{problem}") in html
    assert 'role="alert"' in html


@pytest.mark.parametrize(
    "state, expected",
    [
        ("no_api_key", set()),
        ("logged_out", {f"{URL}/login"}),
        ("starting", {f"{URL}/cancel"}),
        ("scan", {f"{URL}/cancel"}),
        ("password", {f"{URL}/password", f"{URL}/cancel"}),
        ("connected", {f"{URL}/logout"}),
        ("reconnecting", {f"{URL}/logout"}),
        ("lost", {f"{URL}/login", f"{URL}/logout"}),
    ],
)
def test_each_state_offers_its_actions(ui, telegram, state, expected):
    telegram.show(TelegramState(state))
    assert forms(page(ui, STATUS)) - {None} == expected


@pytest.mark.parametrize("state", list(TelegramState))
def test_only_passing_states_poll(ui, telegram, state):
    telegram.show(state, code=CODE if state is TelegramState.SCAN else None)
    html = page(ui, STATUS)
    assert (poller(html) is not None) == (state in POLLED)
    links = [a["href"] for a in Document(html).tags("a")]
    assert (URL in links) == (state in POLLED)


def test_nothing_is_swapped_while_nothing_changes(ui, telegram):
    telegram.show(TelegramState.SCAN, code=CODE)
    address = poller(page(ui))
    response = ui.get(address, headers=HTMX)
    assert (response.status_code, response.text) == (204, "")

    telegram.show(TelegramState.SCAN, code=CODE + "new")
    renewed = ui.get(address, headers=HTMX)
    assert renewed.status_code == 200
    assert poller(renewed.text) not in (None, address)
    # the same state is not announced again
    assert not Document(renewed.text).having("hx-swap-oob")


def test_a_new_login_step_is_swapped_in_and_announced(ui, telegram):
    telegram.show(TelegramState.STARTING)
    address = poller(page(ui))
    telegram.show(TelegramState.PASSWORD)
    response = ui.get(address, headers=HTMX)
    assert response.status_code == 200
    assert poller(response.text) is None
    (announced,) = Document(response.text).having("hx-swap-oob")
    assert announced["id"] == "telegram-announce"
    (live,) = Document(page(ui)).having("aria-live")[-1:]
    assert live["id"] == "telegram-announce"


@pytest.mark.parametrize("state", ["connected", "logged_out", "lost", "reconnecting"])
def test_the_end_of_a_login_reloads_the_page(ui, telegram, state):
    telegram.show(TelegramState.STARTING)
    address = poller(page(ui))
    telegram.show(TelegramState(state))
    response = ui.get(address, headers=HTMX)
    assert response.headers["HX-Redirect"] == URL
    assert response.text == ""


def test_the_qr_code_holds_the_code_and_nothing_prints_it(ui, telegram, settings):
    telegram.show(TelegramState.SCAN, code=CODE)
    for html in (page(ui), page(ui, STATUS)):
        assert CODE not in unescape(html)
        assert "tg://" not in html and CODE.split("=")[1] not in html
        (path,) = Document(html).tags("path")
        dark = {(int(x), int(y)) for x, y in re.findall(r"M(\d+) (\d+)h1v1h-1z", path["d"])}
        matrix = segno.make(CODE, error="m", micro=False).matrix
        assert dark == {(x + 4, y + 4) for y, row in enumerate(matrix) for x, value in enumerate(row) if value}
        (svg,) = [a for a in Document(html).tags("svg") if a.get("role") == "img"]
        assert svg["viewbox"] == f"0 0 {len(matrix) + 8} {len(matrix) + 8}"
        assert svg["aria-label"]
    assert "AQIDBAUG" not in log_text(settings)


def test_login_and_cancel(ui, telegram, settings):
    for action in ("login", "cancel"):
        response = ui.post(f"{URL}/{action}")
        assert (response.status_code, response.headers["location"]) == (303, URL)
    assert telegram.calls == [("begin_login",), ("cancel_login",)]
    assert "telegram login started, from testclient" in log_text(settings)


def test_password_is_handed_over_and_never_shown(ui, telegram, settings):
    telegram.show(TelegramState.PASSWORD, LoginProblem.WRONG_PASSWORD)
    response = ui.post(f"{URL}/password", data={"password": PASSWORD, "extra": "x"})
    assert (response.status_code, response.headers["location"]) == (303, URL)
    assert telegram.calls == [("give_password", PASSWORD)]
    assert "two step" not in page(ui) + response.text + log_text(settings)
    (field,) = [a for a in Document(page(ui)).tags("input") if a.get("name") == "password"]
    assert (field["type"], field["autocomplete"], field["maxlength"]) == ("password", "off", "256")
    assert "value" not in field


@pytest.mark.parametrize("password", ["", "secretive" * 29])
def test_password_of_a_wrong_length_is_refused(ui, telegram, password):
    telegram.show(TelegramState.PASSWORD)
    response = ui.post(f"{URL}/password", data={"password": password})
    assert response.status_code == 422
    assert telegram.calls == []
    assert "secretive" not in response.text
    (field,) = [a for a in Document(response.text).tags("input") if a.get("name") == "password"]
    assert field["aria-invalid"] == "true"


def test_api_key_is_stored_and_the_connection_restarted(ui, telegram, settings, read_engine):
    telegram.show(TelegramState.NO_API_KEY)
    data = {"api_id": f" {API_ID} ", "api_hash": API_HASH.upper(), "session": "planted"}
    response = ui.post(f"{URL}/api-key", data=data)
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=secret_saved#telegram-status")
    assert stored(settings, read_engine, SecretName.TELEGRAM_API_ID) == API_ID
    assert stored(settings, read_engine, SecretName.TELEGRAM_API_HASH) == API_HASH
    assert stored(settings, read_engine, SecretName.TELEGRAM_SESSION) is None
    assert telegram.calls == [("start",)]

    html = page(ui, f"{URL}?done=secret_saved")
    assert API_HASH not in html and API_ID not in html
    assert "cdef" in html
    log = log_text(settings)
    assert "telegram api key saved, from testclient" in log
    assert API_HASH not in log.lower() and API_ID not in log


@pytest.mark.parametrize(
    "api_id, api_hash, invalid",
    [
        ("", API_HASH, ["api_id"]),
        ("12a", API_HASH, ["api_id"]),
        ("1" * 13, API_HASH, ["api_id"]),
        ("١٢٣", API_HASH, ["api_id"]),
        (API_ID, API_HASH[:-1], ["api_hash"]),
        (API_ID, API_HASH + "0", ["api_hash"]),
        (API_ID, "g" * 32, ["api_hash"]),
        ("", "", ["api_id", "api_hash"]),
    ],
)
def test_badly_formed_api_key_is_refused(ui, telegram, read_engine, api_id, api_hash, invalid):
    response = ui.post(f"{URL}/api-key", data={"api_id": api_id, "api_hash": api_hash})
    assert response.status_code == 422
    marked = [a["name"] for a in Document(response.text).tags("input") if a.get("aria-invalid") == "true"]
    assert marked == invalid
    with read_engine.connect() as connection:
        assert not secret_status(connection, SecretName.TELEGRAM_API_ID).is_set
        assert not secret_status(connection, SecretName.TELEGRAM_API_HASH).is_set
    assert telegram.calls == []


@pytest.mark.parametrize("state", LOCKED)
def test_api_key_cannot_change_while_in_use(ui, telegram, read_engine, state):
    telegram.show(state)
    assert f"{URL}/api-key" not in forms(page(ui))
    response = ui.post(f"{URL}/api-key", data={"api_id": API_ID, "api_hash": API_HASH})
    assert response.status_code == 409
    assert translator(Language.EN)("telegram.api.refused") in unescape(response.text)
    with read_engine.connect() as connection:
        assert not secret_status(connection, SecretName.TELEGRAM_API_ID).is_set
    assert telegram.calls == []


@pytest.mark.parametrize("state", ["no_api_key", "logged_out", "lost"])
def test_api_key_form_is_offered_when_free(ui, telegram, state):
    telegram.show(TelegramState(state))
    assert f"{URL}/api-key" in forms(page(ui))


def test_secret_status_shows_no_part_of_the_api_id(ui, settings, write_engine):
    with write_engine.begin() as connection:
        box = SecretBox(settings.fernet_key)
        save_secret(connection, box, SecretName.TELEGRAM_API_ID, "987654321012", now=1767225600)
    html = page(ui)
    assert "1012" not in html
    assert "01/01/2026" in html


@pytest.mark.parametrize("confirms, done", [(True, "logged_out"), (False, "logout_unconfirmed")])
def test_logout(ui, telegram, settings, confirms, done):
    telegram.show(TelegramState.CONNECTED)
    telegram.confirms = confirms
    response = ui.post(f"{URL}/logout")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done={done}")
    assert telegram.calls == [("log_out",)]
    key = "done.telegram_logged_out" if confirms else "telegram.logout_unconfirmed"
    assert translator(Language.EN)(key) in unescape(page(ui, f"{URL}?done={done}"))
    assert "telegram logout, from testclient" in log_text(settings)


def test_unknown_done_value_is_ignored(ui):
    assert "evil" not in page(ui, f"{URL}?done=evil")


def test_media_limit_defaults_and_is_stored(ui, read_engine):
    (field,) = [a for a in Document(page(ui)).tags("input") if a.get("name") == "megabytes"]
    assert (field["value"], field["min"], field["max"]) == ("15", "1", "50")
    for value in ("1", "50"):
        response = ui.post(f"{URL}/media-limit", data={"megabytes": value, "other": "x"})
        assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
        assert limit(read_engine) == value
    (field,) = [a for a in Document(page(ui)).tags("input") if a.get("name") == "megabytes"]
    assert field["value"] == "50"


@pytest.mark.parametrize("value", ["", "0", "51", "-1", "1.5", "05", "ten"])
def test_media_limit_out_of_bounds_is_refused(ui, read_engine, value):
    response = ui.post(f"{URL}/media-limit", data={"megabytes": value})
    assert response.status_code == 422
    assert limit(read_engine) is None
    (field,) = [a for a in Document(response.text).tags("input") if a.get("name") == "megabytes"]
    assert field["aria-invalid"] == "true"


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_busy_queue(ui, telegram, monkeypatch, error):
    busy(ui, monkeypatch, error)
    telegram.error = error()
    posts = [
        ("api-key", {"api_id": API_ID, "api_hash": API_HASH}),
        ("media-limit", {"megabytes": "20"}),
        ("logout", {}),
    ]
    for action, data in posts:
        response = ui.post(f"{URL}/{action}", data=data)
        assert response.status_code == 503, action
        assert translator(Language.EN)("error.busy") in unescape(response.text)
        assert API_HASH not in response.text
    assert telegram.calls == []
