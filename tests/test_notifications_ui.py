"""The notifications screen: the sources, quiet hours and every alert channel."""

from html import unescape

import pytest
from test_admin_ui import DATE_TEXT, TEXT_ATTRIBUTES, Document, build_client

from functions import funcs_ui
from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_notify import LastSend
from functions.funcs_secrets import SecretName, read_secret
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_watchdog import ConnectorState, ConnectorView
from functions.funcs_writer import QueueClosed, QueueFull
from models.alerts import Channel, SendResult, Source
from models.events import Platform

URL = "/admin/notifications"
USER, TOKEN = "u" * 26 + "Us3r", "a" * 26 + "T0kn"
HOOK = "https://hooks.example.com/alerts/h00ktoken"
HOOK_SECRET = "s3cret-header-value"
APP_PASSWORD = "abcd efgh ijkl mnop"
SECRETS = (USER, TOKEN, HOOK, "h00ktoken", HOOK_SECRET, APP_PASSWORD, APP_PASSWORD.replace(" ", ""))

GOOD = {
    "pushover": {"user": f" {USER} ", "token": TOKEN, "sound": "siren"},
    "webhook": {"url": HOOK, "secret": HOOK_SECRET},
    "whatsapp": {"to": " +972 50-123-4567 "},
    "gmail": {"address": "me@example.com", "password": APP_PASSWORD, "to": "you@example.com"},
}
SAVED_SECRETS = {
    "pushover": {SecretName.PUSHOVER_USER: USER, SecretName.PUSHOVER_TOKEN: TOKEN},
    "webhook": {SecretName.ALERT_WEBHOOK_URL: HOOK, SecretName.ALERT_WEBHOOK_SECRET: HOOK_SECRET},
    "whatsapp": {},
    "gmail": {SecretName.GMAIL_APP_PASSWORD: "abcdefghijklmnop"},
}
SAVED_SETTINGS = {
    "pushover": {SettingName.PUSHOVER_SOUND: "siren"},
    "webhook": {SettingName.ALERT_WEBHOOK_PRIVATE: "off"},
    "whatsapp": {SettingName.ALERT_WHATSAPP_TO: "+972501234567"},
    "gmail": {SettingName.GMAIL_ADDRESS: "me@example.com", SettingName.GMAIL_TO: "you@example.com"},
}


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


def page(ui, path=URL, lang="en"):
    response = ui.get(path, headers={"cookie": f"lang={lang}"})
    assert response.status_code == 200, response.text
    return response.text


def log_text(settings):
    return (settings.log_dir / "dev.log").read_text(encoding="utf-8")


def settings_in(read_engine):
    with read_engine.connect() as connection:
        return read_settings(connection)


def secrets_in(settings, read_engine):
    box = SecretBox(settings.fernet_key)
    with read_engine.connect() as connection:
        found = {name: read_secret(connection, box, name) for name in SecretName}
    return {name: value for name, value in found.items() if value is not None}


def save(ui, channel, data=None, severity=("info", "warning", "critical")):
    return ui.post(f"{URL}/{channel}", data=(GOOD[channel] if data is None else data) | {"severity": list(severity)})


def inputs(html):
    return {a["id"]: a for a in Document(html).tags("input") if "id" in a}


def marked(html):
    return [key for key, a in inputs(html).items() if a.get("aria-invalid") == "true"]


def buttons_to_test(html):
    """The test button of each channel."""
    found = {}
    for tag, attributes, parents in Document(html).elements:
        action = parents[-1][1].get("action", "") if parents else ""
        if tag == "button" and action.endswith("/test"):
            found[action.split("/")[-2]] = attributes
    return found


def assert_no_secret(text):
    assert [secret for secret in SECRETS if secret in text] == []


@pytest.mark.parametrize("language", list(Language))
def test_the_empty_page(ui, language):
    html = unescape(page(ui, lang=language))
    text = translator(language)
    for key in ("notify.privacy", "notify.sources.never", "notify.last.none", "notify.severity.hint"):
        assert text(key) in html
    fields = inputs(html)
    assert (fields["stale_hours_wasender"]["value"], fields["stale_hours_telegram"]["value"]) == ("12", "24")
    assert (fields["quiet_from"]["value"], fields["quiet_to"]["value"]) == ("23:00", "07:00")
    assert "checked" not in fields["webhook-private"]
    for channel in Channel:
        for severity in ("info", "warning", "critical"):
            assert "checked" in fields[f"{channel}-severity-{severity}"]
    buttons = buttons_to_test(html)
    assert set(buttons) == set(Channel)
    assert all("disabled" in button for button in buttons.values())
    assert translator(language)("notify.provider_link") in html


@pytest.mark.parametrize("state", list(ConnectorState))
def test_source_states_and_last_message(ui, state):
    ui.app.state.watchdog.views[Platform.WHATSAPP] = ConnectorView(Source.WASENDER, state, 1767225600000, 0)
    html = unescape(page(ui))
    assert translator(Language.EN)(f"notify.state.{state}") in html
    assert 'datetime="2026-01-01T02:00+02:00"' in html


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("result", list(SendResult))
def test_no_hardcoded_text_with_values(ui, monkeypatch, language, result):
    for channel in Channel:
        assert save(ui, channel).status_code == 303
    ui.app.state.notifier.last = {channel: LastSend(result, 1767225600000) for channel in Channel}
    ui.app.state.watchdog.views[Platform.TELEGRAM] = ConnectorView(Source.TELEGRAM, ConnectorState.OK, 1000, 0)
    monkeypatch.setattr(funcs_ui, "translator", lambda chosen: lambda key: f"§{key}")
    shown = page(ui, f"{URL}?done=gmail.{result}", language)
    refused = save(ui, "gmail", {"address": "x", "to": "y"}).text
    for html in (shown, refused):
        document = Document(html)
        texts = document.texts + [a[name] for _, a, _ in document.elements for name in TEXT_ATTRIBUTES if name in a]
        assert [text for text in texts if not text.startswith("§") and not DATE_TEXT.fullmatch(text)] == []


@pytest.mark.parametrize("channel", list(Channel))
def test_each_channel_saves_and_never_shows_a_secret(ui, settings, read_engine, channel):
    response = save(ui, channel)
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
    assert secrets_in(settings, read_engine) == SAVED_SECRETS[channel]
    expected = SAVED_SETTINGS[channel] | {SettingName(f"notify_{channel}"): "info,warning,critical"}
    assert settings_in(read_engine) == expected

    html = page(ui, f"{URL}?done=saved")
    assert translator(Language.EN)("done.saved") in unescape(html)
    assert_no_secret(html)
    log = log_text(settings)
    assert f"alert channel {channel} changed, from testclient" in log
    assert_no_secret(log)
    assert "972501234567" not in log


@pytest.mark.parametrize("channel", ["pushover", "webhook", "gmail"])
def test_an_empty_secret_keeps_the_stored_one(ui, settings, read_engine, channel):
    save(ui, channel)
    secret_fields = {"user", "token", "url", "secret", "password"}
    data = {name: "" if name in secret_fields else value for name, value in GOOD[channel].items()}
    assert save(ui, channel, data).status_code == 303
    assert secrets_in(settings, read_engine) == SAVED_SECRETS[channel]


def test_the_status_of_a_secret(ui):
    save(ui, "pushover")
    html = page(ui)
    assert "Us3r" in html and "T0kn" in html
    assert "disabled" not in buttons_to_test(html)["pushover"]
    assert "disabled" in buttons_to_test(html)["webhook"]
    assert "value" not in inputs(html)["pushover-user"]


def test_whatsapp_is_ready_only_with_the_wasender_key(ui):
    save(ui, "whatsapp")
    assert "disabled" in buttons_to_test(page(ui))["whatsapp"]
    ui.post("/admin/whatsapp/provider/secret", data={"name": "wasender_api_key", "value": "12345678"})
    html = page(ui)
    assert "disabled" not in buttons_to_test(html)["whatsapp"]
    assert translator(Language.EN)("notify.provider_link") not in unescape(html)


def test_the_webhook_secret_is_optional_and_removable(ui, settings, read_engine):
    assert save(ui, "webhook", {"url": HOOK}).status_code == 303
    assert "webhook-secret-remove" not in inputs(page(ui))
    save(ui, "webhook")
    assert "webhook-secret-remove" in inputs(page(ui))

    refused = save(ui, "webhook", {"secret": "another-secret", "remove_secret": "on"})
    assert refused.status_code == 422
    assert marked(refused.text) == ["webhook-secret"]
    assert "another-secret" not in refused.text
    assert secrets_in(settings, read_engine) == SAVED_SECRETS["webhook"]

    assert save(ui, "webhook", {"remove_secret": "on"}).status_code == 303
    assert secrets_in(settings, read_engine) == {SecretName.ALERT_WEBHOOK_URL: HOOK}


def test_the_private_address_box(ui, read_engine):
    for sent, stored in (({"private": "on"}, "on"), ({}, "off"), ({"private": "yes"}, "off")):
        assert save(ui, "webhook", GOOD["webhook"] | sent).status_code == 303
        assert settings_in(read_engine)[SettingName.ALERT_WEBHOOK_PRIVATE] == stored
        assert ("checked" in inputs(page(ui))["webhook-private"]) == (stored == "on")


def test_the_private_address_box_stays_ticked_after_a_refusal(ui, read_engine):
    response = save(ui, "webhook", {"url": "nope", "private": "on"})
    assert response.status_code == 422
    assert "checked" in inputs(response.text)["webhook-private"]
    assert settings_in(read_engine) == {}


@pytest.mark.parametrize("language", list(Language))
def test_a_private_address_result_says_what_to_do(ui, language):
    result = SendResult.PRIVATE_ADDRESS
    ui.app.state.notifier.last = {Channel.WEBHOOK: LastSend(result, 1767225600000)}
    html = unescape(page(ui, f"{URL}?done=webhook.{result}", language))
    text = translator(language)
    assert text("notify.last.private_address") in html
    assert text("notify.test.private_address").format(channel=text("notify.channel.webhook")) in html


@pytest.mark.parametrize(
    "channel, name, value",
    [
        ("pushover", "user", ""),
        ("pushover", "user", "u" * 29),
        ("pushover", "token", "a" * 29 + "-"),
        ("pushover", "token", "a" * 31),
        ("pushover", "sound", "Loud Siren"),
        ("webhook", "url", ""),
        ("webhook", "url", "ftp://example.com/x"),
        ("webhook", "url", "http://example.com/x"),
        ("webhook", "secret", "short"),
        ("webhook", "secret", "has a space in it"),
        ("webhook", "secret", "x" * 201),
        ("webhook", "secret", "סודסודסודסוד"),
        ("whatsapp", "to", ""),
        ("whatsapp", "to", "0501234567"),
        ("whatsapp", "to", "+97250abc4567"),
        ("gmail", "address", "nobody"),
        ("gmail", "password", ""),
        ("gmail", "password", "abcd efgh ijkl mno1"),
        ("gmail", "password", "abcd"),
        ("gmail", "to", ""),
    ],
)
def test_a_wrong_field_stores_nothing(ui, settings, read_engine, channel, name, value):
    response = save(ui, channel, GOOD[channel] | {name: value}, severity=["critical"])
    assert response.status_code == 422
    assert marked(response.text) == [f"{channel}-{name}"]
    assert secrets_in(settings, read_engine) == {}
    assert settings_in(read_engine) == {}
    assert_no_secret(response.text)
    fields = inputs(response.text)
    assert "checked" in fields[f"{channel}-severity-critical"]
    assert "checked" not in fields[f"{channel}-severity-info"]
    assert f"alert channel {channel}" not in log_text(settings)


def test_typed_values_stay_after_a_refusal(ui):
    response = save(ui, "gmail", GOOD["gmail"] | {"address": "not-an-address"})
    fields = inputs(response.text)
    assert (fields["gmail-address"]["value"], fields["gmail-to"]["value"]) == ("not-an-address", "you@example.com")
    assert "value" not in fields["gmail-password"]


@pytest.mark.parametrize(
    "ticked, stored",
    [
        ([], ""),
        (["critical"], "critical"),
        (["critical", "info", "nonsense"], "info,critical"),
        (["critical", "warning", "info"], "info,warning,critical"),
    ],
)
def test_severities(ui, read_engine, ticked, stored):
    assert save(ui, "whatsapp", severity=ticked).status_code == 303
    assert settings_in(read_engine)[SettingName.NOTIFY_WHATSAPP] == stored
    fields = inputs(page(ui))
    for severity in ("info", "warning", "critical"):
        assert ("checked" in fields[f"whatsapp-severity-{severity}"]) == (severity in stored)


@pytest.mark.parametrize("result", list(SendResult))
@pytest.mark.parametrize("channel", list(Channel))
def test_send_test(ui, settings, channel, result):
    ui.app.state.notifier.result = result
    response = ui.post(f"{URL}/{channel}/test")
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done={channel}.{result}")
    assert ui.app.state.notifier.tested == [channel]
    assert f"alert test {channel}, from testclient" in log_text(settings)

    text = translator(Language.EN)
    expected = text(f"notify.test.{result}").format(channel=text(f"notify.channel.{channel}"))
    html = page(ui, response.headers["location"])
    (message,) = [a for a in Document(html).having("data-testid") if a["data-testid"] == "test-result"]
    assert message["role"] == ("status" if result is SendResult.SENT else "alert")
    assert expected in unescape(html)


def test_unknown_done_value_is_ignored(ui):
    html = page(ui, f"{URL}?done=evil.sent")
    assert "evil" not in html and "test-result" not in html


@pytest.mark.parametrize("path", ["nope", "nope/test"])
def test_unknown_channel(ui, read_engine, path):
    assert ui.post(f"{URL}/{path}", data={"severity": "info"}).status_code == 404
    assert settings_in(read_engine) == {}
    assert ui.app.state.notifier.tested == []


@pytest.mark.parametrize("hours", ["1", "168"])
def test_stale_hours_are_stored(ui, read_engine, hours):
    response = ui.post(f"{URL}/stale-hours", data={"stale_hours_wasender": hours, "stale_hours_telegram": "36"})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?done=saved")
    assert settings_in(read_engine) == {
        SettingName.STALE_HOURS_WASENDER: hours,
        SettingName.STALE_HOURS_TELEGRAM: "36",
    }
    assert inputs(page(ui))["stale_hours_wasender"]["value"] == hours


@pytest.mark.parametrize("hours", ["", "0", "169", "-1", "1.5", "05", "ten"])
def test_stale_hours_out_of_bounds_are_refused(ui, read_engine, hours):
    response = ui.post(f"{URL}/stale-hours", data={"stale_hours_wasender": "5", "stale_hours_telegram": hours})
    assert response.status_code == 422
    assert marked(response.text) == ["stale_hours_telegram"]
    assert inputs(response.text)["stale_hours_wasender"]["value"] == "5"
    assert settings_in(read_engine) == {}


@pytest.mark.parametrize("start, end", [("00:00", "23:59"), ("08:00", "08:00")])
def test_quiet_hours_are_stored(ui, read_engine, start, end):
    response = ui.post(f"{URL}/quiet-hours", data={"quiet_from": start, "quiet_to": end})
    assert response.status_code == 303
    assert settings_in(read_engine) == {SettingName.QUIET_FROM: start, SettingName.QUIET_TO: end}
    fields = inputs(page(ui))
    assert (fields["quiet_from"]["value"], fields["quiet_to"]["value"]) == (start, end)


@pytest.mark.parametrize("value", ["", "24:00", "7:00", "12:60", "noon", "12:00:00"])
def test_wrong_quiet_hours_are_refused(ui, read_engine, value):
    response = ui.post(f"{URL}/quiet-hours", data={"quiet_from": "22:00", "quiet_to": value})
    assert response.status_code == 422
    assert marked(response.text) == ["quiet_to"]
    assert settings_in(read_engine) == {}


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
def test_busy_queue(ui, settings, monkeypatch, error):
    async def refuse(*args):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    posts = [(channel, GOOD[channel]) for channel in GOOD]
    posts.append(("stale-hours", {"stale_hours_wasender": "5", "stale_hours_telegram": "6"}))
    posts.append(("quiet-hours", {"quiet_from": "22:00", "quiet_to": "06:00"}))
    for action, data in posts:
        response = ui.post(f"{URL}/{action}", data=data)
        assert response.status_code == 503, action
        assert translator(Language.EN)("error.busy") in unescape(response.text)
        assert_no_secret(response.text)
    assert "alert channel" not in log_text(settings)
