"""Watching the sources: when an alert goes out, when it waits, and what agents see. The clock is fake."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qsl

import httpx2
import pytest
from fastapi.testclient import TestClient

from app import create_app
from functions import funcs_watchdog
from functions.funcs_crypto import SecretBox
from functions.funcs_inbox import Inbox
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, save_setting
from functions.funcs_telegram import TelegramState
from functions.funcs_transcript import TIME_ZONE
from functions.funcs_watchdog import ConnectorState, Watchdog, health_warning, is_quiet
from functions.funcs_writer import WriteQueue
from integrations.integration_telegram import LoggedOut
from models.alerts import Severity, Source
from models.events import ChatRef, ChatType, MessageType, NormalizedMessage, Platform
from waiting import wait_for

HOUR = 3_600_000
MINUTE = 60_000


def at(clock, day=30):
    hour, minute = map(int, clock.split(":"))
    return int(datetime(2026, 12, day, hour, minute, tzinfo=TIME_ZONE).timestamp() * 1000)


class World:
    """A watchdog with a real database and queue, a fake clock, and alerts that are only collected."""

    def __init__(self, settings, write_engine, read_engine):
        self.now, self.sent, self.delivers = at("12:00"), [], True
        self.engine, self.read_engine, self.box = write_engine, read_engine, SecretBox(settings.fernet_key)
        self.telegram = SimpleNamespace(status=SimpleNamespace(state=TelegramState.CONNECTED))
        self.backups, self.certificate = [], None

    def set_up(self, *names, **settings):
        with self.engine.begin() as connection:
            for name in names:
                save_secret(connection, self.box, name, "x" * 32, self.now // 1000)
            for name, value in settings.items():
                save_setting(connection, SettingName(name), value, 1)

    async def send(self, alert):
        self.sent.append(alert)
        return self.delivers

    def make(self):
        backups = SimpleNamespace(latest=lambda now: self.backups[0].made_at if self.backups else None)
        self.dog = Watchdog(
            self.queue, self.read_engine, lambda: self.telegram, self, backups, self.certificate, lambda: self.now
        )
        return self.dog

    async def after(self, milliseconds):
        """Let time pass, check once, and return the kinds of alert that went out."""
        self.now += milliseconds
        self.sent.clear()
        await self.dog.check()
        return [alert.event_type for alert in self.sent]

    def run(self, scenario):
        async def main():
            self.queue = WriteQueue(self.engine, 100, 5)
            self.queue.start()
            self.make()
            try:
                await scenario()
            finally:
                await self.queue.stop()

        asyncio.run(main())

    def look(self, platform):
        with self.read_engine.connect() as connection:
            return self.dog.look(connection)[platform]


@pytest.fixture
def world(settings, write_engine, read_engine):
    return World(settings, write_engine, read_engine)


def test_nothing_set_up_means_no_alerts(world):
    async def scenario():
        assert await world.after(100 * HOUR) == []
        assert world.look(Platform.WHATSAPP).state is ConnectorState.NOT_SET_UP

    world.run(scenario)


def test_silence_is_told_once_and_so_is_the_recovery(world):
    world.set_up(SecretName.WASENDER_WEBHOOK_SECRET)

    async def scenario():
        world.dog.heard(Platform.WHATSAPP)
        assert await world.after(11 * HOUR) == []  # 23:00
        world.dog.heard(Platform.WHATSAPP)
        assert await world.after(12 * HOUR) == ["connector_stale"]  # 11:00
        [alert] = world.sent
        assert (alert.source, alert.severity) == (Source.WASENDER, Severity.WARNING)
        assert "12.0 hours" in alert.message
        assert await world.after(HOUR) == []
        world.make()  # a restart does not tell it again
        assert await world.after(HOUR) == []
        world.dog.heard(Platform.WHATSAPP)
        assert await world.after(MINUTE) == ["connector_recovered"]
        assert world.sent[0].severity is Severity.INFO
        assert await world.after(MINUTE) == []

    world.run(scenario)


def test_a_restart_remembers_the_last_message(world):
    world.set_up(SecretName.WASENDER_WEBHOOK_SECRET)

    async def scenario():
        world.now += 5 * HOUR
        heard_at = world.now
        world.dog.heard(Platform.WHATSAPP)
        await world.dog.save()
        world.make()
        assert world.look(Platform.WHATSAPP).last_event_at_ms == heard_at

    world.run(scenario)


def test_missed_messages_get_time_to_arrive_after_a_start(world):
    world.set_up(SecretName.WASENDER_WEBHOOK_SECRET)

    async def scenario():
        world.now += 20 * HOUR
        world.make()
        assert await world.after(MINUTE) == []
        assert await world.after(10 * MINUTE) == ["connector_stale"]

    world.run(scenario)


def test_a_warning_waits_for_the_morning(world):
    world.set_up(SecretName.WASENDER_WEBHOOK_SECRET)

    async def scenario():
        assert await world.after(12 * HOUR) == []  # midnight
        assert await world.after(6 * HOUR) == []  # 06:00
        assert await world.after(HOUR) == ["connector_stale"]  # 07:00

    world.run(scenario)


def test_a_night_problem_that_ends_at_night_is_never_told(world):
    world.set_up(SecretName.WASENDER_WEBHOOK_SECRET)

    async def scenario():
        assert await world.after(12 * HOUR) == []
        world.dog.heard(Platform.WHATSAPP)
        assert await world.after(8 * HOUR) == []

    world.run(scenario)


def test_a_disconnect_is_told_after_five_minutes_even_at_night(world):
    world.set_up(SecretName.TELEGRAM_SESSION, stale_hours_telegram="168")

    async def scenario():
        assert await world.after(14 * HOUR) == []  # 02:00
        world.telegram.status.state = TelegramState.RECONNECTING
        assert await world.after(MINUTE) == []
        assert await world.after(4 * MINUTE) == []
        assert await world.after(MINUTE) == ["connector_disconnected"]
        assert world.sent[0].severity is Severity.CRITICAL
        world.telegram.status.state = TelegramState.CONNECTED
        assert await world.after(MINUTE) == ["connector_recovered"]  # also at night: it closes a night alert

    world.run(scenario)


def test_a_short_break_is_not_told(world):
    world.set_up(SecretName.TELEGRAM_SESSION)

    async def scenario():
        for state in (TelegramState.RECONNECTING, TelegramState.CONNECTED) * 5:
            world.telegram.status.state = state
            assert await world.after(3 * MINUTE) == []

    world.run(scenario)


def test_a_lost_session_is_told_at_once(world):
    world.set_up(SecretName.TELEGRAM_SESSION)
    world.telegram.status.state = TelegramState.LOST

    async def scenario():
        assert await world.after(MINUTE) == ["connector_disconnected"]

    world.run(scenario)


def test_after_a_long_outage_silence_counts_from_the_return(world):
    world.set_up(SecretName.TELEGRAM_SESSION)

    async def scenario():
        world.telegram.status.state = TelegramState.RECONNECTING
        await world.after(MINUTE)
        assert await world.after(47 * HOUR) == ["connector_disconnected"]
        world.telegram.status.state = TelegramState.CONNECTED
        assert await world.after(MINUTE) == ["connector_recovered"]
        assert await world.after(20 * HOUR) == []

    world.run(scenario)


def test_an_alert_nobody_got_is_tried_again(world):
    world.set_up(SecretName.TELEGRAM_SESSION)
    world.telegram.status.state = TelegramState.LOST
    world.delivers = False

    async def scenario():
        assert await world.after(MINUTE) == ["connector_disconnected"]
        assert await world.after(MINUTE) == []  # not every minute
        world.delivers = True
        assert await world.after(5 * MINUTE) == ["connector_disconnected"]
        assert await world.after(5 * MINUTE) == []

    world.run(scenario)


def test_a_late_backup(world):
    world.set_up(SecretName.BACKUP_PASSPHRASE)

    async def scenario():
        assert await world.after(25 * HOUR) == []
        assert await world.after(12 * HOUR) == []  # 01:00
        assert await world.after(8 * HOUR) == ["backup_late"]
        world.backups = [SimpleNamespace(made_at=world.now // 1000)]
        assert await world.after(MINUTE) == ["backup_recovered"]

    world.run(scenario)


def test_a_certificate_that_ends(world, monkeypatch):
    days = iter([15, 14, 13, -1, 365])
    monkeypatch.setattr(funcs_watchdog, "days_left", lambda _: next(days))
    world.certificate = "cert.pem"

    async def scenario():
        assert [await world.after(MINUTE) for _ in range(5)] == [
            [], ["certificate_ending"], [], [], ["certificate_recovered"],
        ]  # fmt: skip

    world.run(scenario)


def test_a_broken_certificate_file_does_not_stop_the_other_checks(world):
    world.set_up(SecretName.TELEGRAM_SESSION)
    world.telegram.status.state = TelegramState.LOST
    world.certificate = funcs_watchdog.Path("/nowhere/cert.pem")

    async def scenario():
        assert await world.after(MINUTE) == ["connector_disconnected", "certificate_unreadable"]

    world.run(scenario)


@pytest.mark.parametrize(
    ("clock", "start", "end", "quiet"),
    [
        ("22:59", "23:00", "07:00", False), ("23:00", "23:00", "07:00", True), ("06:59", "23:00", "07:00", True),
        ("07:00", "23:00", "07:00", False), ("14:00", "13:00", "15:00", True), ("15:00", "13:00", "15:00", False),
        ("13:00", "13:00", "13:00", False),
    ],
)  # fmt: skip
def test_quiet_hours(clock, start, end, quiet):
    assert is_quiet(at(clock), start, end) is quiet


def test_every_event_counts_even_of_a_chat_that_is_not_stored(settings, write_engine, read_engine):
    heard = []

    async def main():
        queue = WriteQueue(write_engine, 10, 5)
        queue.start()
        inbox = Inbox(queue, read_engine, SecretBox(settings.fernet_key), None, heard.append)
        chat = ChatRef(ChatType.PRIVATE, ("1@s.whatsapp.net",))
        inbox.accept([NormalizedMessage(Platform.WHATSAPP, chat, "1", True, 1, MessageType.TEXT, None, "x")])
        await queue.stop()
        await inbox.stop()

    asyncio.run(main())
    assert heard == [Platform.WHATSAPP]


def test_the_warning_an_agent_sees(world):
    world.set_up(SecretName.WASENDER_WEBHOOK_SECRET)

    async def scenario():
        world.dog.heard(Platform.WHATSAPP)
        assert health_warning(world.look(Platform.WHATSAPP)) is None
        world.now += 14 * HOUR + HOUR // 2
        assert health_warning(world.look(Platform.WHATSAPP)) == (
            "[⚠️ SYSTEM WARNING: Connector 'wasender' (WhatsApp) is currently STALE — no messages received for "
            "14.5 hours (last: 30/12/2026 12:00). Data may be incomplete. Inform the user to check the connection.]"
        )

    world.run(scenario)


def test_a_lost_session_reaches_the_phone(settings, write_engine, monkeypatch):
    """The whole app: Telegram ends the session, the watchdog notices, Pushover is called."""
    monkeypatch.setattr(Watchdog, "run", lambda _: asyncio.sleep(0))  # one check, at a known moment
    calls = []

    def answer(request):
        calls.append((str(request.url), dict(parse_qsl(request.content.decode()))))
        return httpx2.Response(200)

    class EndedLink:
        def __init__(self, *_):
            self.is_connected = False

        async def connect(self):
            raise LoggedOut

        async def close(self):
            pass

    box = SecretBox(settings.fernet_key)
    with write_engine.begin() as connection:
        for name, value in {
            SecretName.TELEGRAM_API_ID: "1", SecretName.TELEGRAM_API_HASH: "a" * 32, SecretName.TELEGRAM_SESSION: "s",
            SecretName.PUSHOVER_USER: "u" * 30, SecretName.PUSHOVER_TOKEN: "t" * 30,
        }.items():  # fmt: skip
            save_secret(connection, box, name, value, int(time.time()))
    app = create_app(settings, httpx2.MockTransport(answer), EndedLink)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        wait_for(lambda: app.state.telegram.status.state is TelegramState.LOST)
        client.portal.call(app.state.watchdog.check)
        [telegram] = [one for one in client.get("/health").json()["connectors"] if one["name"] == "telegram"]
    assert telegram["status"] == "disconnected"
    [(url, form)] = calls
    assert url == "https://api.pushover.net/1/messages.json"
    assert (form["title"], form["priority"]) == ("Telegram is disconnected", "1")
