"""Which channel gets which alert, and that one broken channel never stops the others."""

import asyncio

import pytest

from functions import funcs_notify
from functions.funcs_crypto import SecretBox
from functions.funcs_notify import NEEDS, Notifier
from functions.funcs_whatsapp import WasenderAccount
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, save_setting
from models.alerts import Alert, Channel, SendResult, Severity, Source

VALUES = {
    SettingName.ALERT_WHATSAPP_TO: "+972500000001",
    SettingName.GMAIL_ADDRESS: "a@example.com",
    SettingName.GMAIL_TO: "b@example.com",
}


def alert(source=Source.TELEGRAM, severity=Severity.WARNING):
    return Alert("connector_stale", source, severity, "Title", "Text", 5)


@pytest.fixture
def sent(monkeypatch):
    """What each sender was given. `sent.results` decides what it answers."""

    class Sent(dict):
        results = {}  # noqa: RUF012

    calls = Sent()
    calls.results = {}

    def fake(channel):
        async def send(*values):
            calls[channel] = values
            result = calls.results.get(channel, SendResult.SENT)
            if isinstance(result, Exception):
                raise result
            return result

        return send

    for channel in Channel:
        monkeypatch.setattr(funcs_notify, f"send_{channel}", fake(channel))
    return calls


@pytest.fixture
def notifier(settings, write_engine, read_engine):
    box = SecretBox(settings.fernet_key)

    def make(*channels, **routes):
        with write_engine.begin() as connection:
            for name in {name for channel in channels for name in NEEDS[channel]}:
                if isinstance(name, SecretName):
                    save_secret(connection, box, name, f"secret-{name}", 1)
                else:
                    save_setting(connection, name, VALUES[name], 1)
            for name, value in routes.items():
                save_setting(connection, SettingName(f"notify_{name}"), value, 1)
        return Notifier(read_engine, box, None)

    return make


def run(work):
    return asyncio.run(work)


def test_nothing_set_up_is_fine(notifier, sent):
    assert run(notifier().send(alert())) and not sent


def test_all_channels_get_it(notifier, sent):
    assert run(notifier(*Channel).send(alert())) and set(sent) == set(Channel)
    assert sent[Channel.GMAIL][:3] == ("a@example.com", "secret-gmail_app_password", "b@example.com")
    assert sent[Channel.WHATSAPP][1:] == (WasenderAccount("secret-wasender_api_key"), "+972500000001", "Title\nText")


def test_the_admin_chooses_what_goes_where(notifier, sent):
    maker = notifier(*Channel, pushover="critical", webhook="info,warning", gmail="")
    run(maker.send(alert()))
    assert set(sent) == {Channel.WEBHOOK, Channel.WHATSAPP}
    sent.clear()
    run(maker.send(alert(severity=Severity.CRITICAL)))
    assert set(sent) == {Channel.PUSHOVER, Channel.WHATSAPP}


def test_whatsapp_trouble_is_not_sent_over_whatsapp(notifier, sent):
    run(notifier(*Channel).send(alert(Source.WASENDER)))
    assert set(sent) == set(Channel) - {Channel.WHATSAPP}


@pytest.mark.parametrize("failure", [SendResult.REFUSED, SendResult.UNREACHABLE, RuntimeError("secret text")])
def test_one_broken_channel_does_not_stop_the_others(notifier, sent, failure):
    sent.results[Channel.PUSHOVER] = failure
    maker = notifier(*Channel)
    assert run(maker.send(alert())) and set(sent) == set(Channel)
    assert maker.last[Channel.PUSHOVER].result is not SendResult.SENT
    assert maker.last[Channel.GMAIL].result is SendResult.SENT


def test_when_all_fail_it_is_not_done(notifier, sent):
    sent.results[Channel.PUSHOVER] = SendResult.UNREACHABLE
    assert not run(notifier(Channel.PUSHOVER).send(alert()))


def test_the_test_button_ignores_the_routing(notifier, sent):
    maker = notifier(Channel.PUSHOVER, pushover="")
    assert run(maker.test(Channel.PUSHOVER)) is SendResult.SENT
    assert run(maker.test(Channel.GMAIL)) is SendResult.NOT_SET_UP


def test_half_a_channel_is_not_set_up(notifier, write_engine, settings, sent):
    maker = notifier()
    with write_engine.begin() as connection:
        save_secret(connection, SecretBox(settings.fernet_key), SecretName.PUSHOVER_USER, "x", 1)
    assert run(maker.test(Channel.PUSHOVER)) is SendResult.NOT_SET_UP


def test_plans_never_show_their_secrets(notifier):
    assert "secret-" not in repr(notifier(*Channel)._read_plan())
