"""The Outlook card on the notifications page: the app's id and secret, stored for later."""

from html import unescape

import pytest
from test_admin_ui import Document, build_client

from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_secrets import SecretName, read_secret
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_writer import QueueClosed, QueueFull

URL = "/admin/notifications"
CLIENT_ID = "0a1b2c3d-1111-2222-3333-444455556666"
SECRET = "Out~lo0k.Secret_value-9x7q"


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


def page(ui, path=URL, lang="en"):
    response = ui.get(path, headers={"cookie": f"lang={lang}"})
    assert response.status_code == 200, response.text
    return response.text


def save(ui, client_id=CLIENT_ID, secret=SECRET):
    return ui.post(f"{URL}/outlook", data={"client_id": client_id, "client_secret": secret})


def stored(settings, read_engine):
    with read_engine.connect() as connection:
        secret = read_secret(connection, SecretBox(settings.fernet_key), SecretName.OUTLOOK_CLIENT_SECRET)
        return read_settings(connection).get(SettingName.OUTLOOK_CLIENT_ID), secret


def inputs(html):
    return {a["id"]: a for a in Document(html).tags("input") if "id" in a}


def marked(html):
    return [key for key, a in inputs(html).items() if a.get("aria-invalid") == "true"]


def log_text(settings):
    return (settings.log_dir / "dev.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("language", list(Language))
def test_the_empty_card(ui, language):
    html = page(ui, lang=language)
    text = translator(language)
    assert text("outlook.about") in unescape(html)
    assert text("outlook.connect_reason") in unescape(html)
    (button,) = [a for a in Document(html).tags("button") if a.get("aria-describedby") == "outlook-connect-reason"]
    assert "disabled" in button and button["type"] == "button"
    assert "value" not in inputs(html)["outlook-client-secret"]
    assert not [a for a in Document(html).tags("form") if a.get("action") == f"{URL}/outlook/remove"]


def test_save_and_keep_the_secret(ui, settings, read_engine):
    response = save(ui, f" {CLIENT_ID} ", f" {SECRET}\n")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
    assert stored(settings, read_engine) == (CLIENT_ID, SECRET)
    html = page(ui, f"{URL}?done=saved")
    assert SECRET not in html and "9x7q" in html
    assert inputs(html)["outlook-client-id"]["value"] == CLIENT_ID

    other = CLIENT_ID.replace("0a", "ff")
    assert save(ui, other, "").status_code == 303
    assert stored(settings, read_engine) == (other, SECRET)
    log = log_text(settings)
    assert "outlook app saved, from testclient" in log
    assert SECRET not in log and CLIENT_ID not in log


@pytest.mark.parametrize(
    "client_id, secret, field",
    [
        ("", SECRET, "outlook-client-id"),
        ("not-an-id", SECRET, "outlook-client-id"),
        ('"><script>x</script>', SECRET, "outlook-client-id"),
        (CLIENT_ID, "", "outlook-client-secret"),
        (CLIENT_ID, "short77", "outlook-client-secret"),
        (CLIENT_ID, "x" * 201, "outlook-client-secret"),
        (CLIENT_ID, "has a space in it", "outlook-client-secret"),
        (CLIENT_ID, "סודסודסודסוד", "outlook-client-secret"),
    ],
)
def test_a_wrong_field_stores_nothing(ui, settings, read_engine, client_id, secret, field):
    response = save(ui, client_id, secret)
    assert response.status_code == 422
    assert marked(response.text) == [field]
    assert stored(settings, read_engine) == (None, None)
    assert inputs(response.text)["outlook-client-id"].get("value", "") == client_id
    assert "<script>x" not in response.text
    if secret:
        assert secret not in response.text


def test_remove(ui, settings, read_engine):
    save(ui)
    html = page(ui)
    assert [a for a in Document(html).tags("dialog") if a["id"] == "outlook-remove"]
    response = ui.post(f"{URL}/outlook/remove")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=outlook_removed")
    assert stored(settings, read_engine) == (None, None)
    assert translator(Language.EN)("done.outlook_removed") in unescape(page(ui, response.headers["location"]))
    assert "outlook app removed, from testclient" in log_text(settings)


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_busy_queue(ui, settings, monkeypatch, error):
    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    for response in (save(ui), ui.post(f"{URL}/outlook/remove")):
        assert response.status_code == 503
        assert translator(Language.EN)("error.busy") in unescape(response.text)
        assert SECRET not in response.text
    assert inputs(save(ui).text)["outlook-client-id"]["value"] == CLIENT_ID
    assert "outlook app" not in log_text(settings)
