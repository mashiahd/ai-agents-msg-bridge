"""The WhatsApp provider page and its write-only secrets."""

import logging

import pytest
from test_admin_ui import Document, build_client

from functions.funcs_crypto import SecretBox
from functions.funcs_secrets import SecretName, read_secret, secret_status
from functions.funcs_writer import QueueFull

URL = "/admin/whatsapp/provider"
SECRET = "sk-very-private-value-9x7q"
NAMES = [SecretName.WASENDER_WEBHOOK_SECRET, SecretName.WASENDER_API_KEY]


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


def save(ui, name, value):
    return ui.post(f"{URL}/secret", data={"name": name, "value": value})


def stored(read_engine, settings, name):
    with read_engine.connect() as connection:
        return read_secret(connection, SecretBox(settings.fernet_key), name)


def test_the_page_when_nothing_is_stored(ui):
    response = ui.get(URL)
    assert response.status_code == 200
    html = response.text
    assert "Receiving is not set up" in html and html.count("<span>Not set</span>") == 2
    assert 'dir="ltr">/webhook/wasender</pre>' in html
    for text in ("messages.upsert", "messages.delete", "messages.update", "groups.upsert",
                 "groups.update"):  # fmt: skip
        assert f'<code dir="ltr">{text}</code>' in html
    fields = [a for a in Document(html).tags("input") if a.get("type") == "password"]
    assert [(a["autocomplete"], "value" in a) for a in fields] == [("off", False)] * 2
    assert not [a for a in Document(html).tags("form") if a.get("action", "").endswith("/remove")]


@pytest.mark.parametrize("name", NAMES)
def test_save_stores_encrypted_and_never_shows_it(ui, settings, read_engine, database, caplog, name):
    caplog.set_level(logging.DEBUG)
    response = save(ui, name, f"  {SECRET}\n")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
    assert stored(read_engine, settings, name) == SECRET
    for path in database.parent.iterdir():
        assert SECRET.encode() not in path.read_bytes()
    html = ui.get(f"{URL}?done=saved").text
    assert SECRET not in html and "ends in 9x7q" in html and 'role="status"' in html
    assert ("Receiving is set up" in html) is (name is SecretName.WASENDER_WEBHOOK_SECRET)
    assert SECRET not in caplog.text


def test_a_short_secret_has_no_hint(ui):
    save(ui, NAMES[0], "12345678")
    html = ui.get(URL).text
    assert "ends in" not in html and "Set, changed " in html


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("value", ["", "short77", "a" * 501, "סוד-סודי-מאוד", "abcd\tefgh-ijkl"])
def test_a_bad_value_is_refused_and_not_echoed(ui, settings, read_engine, name, value):
    response = save(ui, name, value)
    assert response.status_code == 422
    if value:
        assert value not in response.text
    control = next(a for a in Document(response.text).tags("input") if a.get("id") == name)
    assert control["aria-invalid"] == "true" and f"{name}-error" in control["aria-describedby"].split()
    assert "8 to 500" in response.text and response.text.count('aria-invalid="true"') == 1
    assert stored(read_engine, settings, name) is None


@pytest.mark.parametrize("path", ["secret", "secret/remove"])
@pytest.mark.parametrize("name", ["", "other", "fernet_key"])
def test_a_wrong_name_is_refused(ui, path, name):
    response = ui.post(f"{URL}/{path}", data={"name": name, "value": SECRET})
    assert response.status_code == 422
    assert SECRET not in response.text


def test_remove(ui, settings, read_engine):
    for name in NAMES:
        save(ui, name, SECRET)
    html = ui.get(URL).text
    assert "stops receiving at once" in html
    assert len(Document(html).tags("dialog")) == 3  # two confirmations and the menu
    response = ui.post(f"{URL}/secret/remove", data={"name": NAMES[0]})
    assert response.headers["location"] == f"{URL}?done=removed"
    with read_engine.connect() as connection:
        assert not secret_status(connection, NAMES[0]).is_set
        assert secret_status(connection, NAMES[1]).is_set


def test_unknown_done_shows_nothing(ui):
    assert 'role="status"' not in ui.get(f"{URL}?done=nope").text


def test_a_busy_writer_answers_503_without_the_secret(ui, monkeypatch):
    async def refuse(name, job):
        assert SECRET not in name
        raise QueueFull

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    for response in (save(ui, NAMES[0], SECRET), ui.post(f"{URL}/secret/remove", data={"name": NAMES[0]})):
        assert response.status_code == 503
        assert 'role="alert"' in response.text and SECRET not in response.text
