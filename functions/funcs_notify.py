"""Sends an alert to every channel the admin chose for its severity."""

import asyncio
import logging
import time
from dataclasses import dataclass, field

import httpx2
from sqlalchemy import Connection, Engine

from functions.funcs_crypto import SecretBox, SecretUnreadable
from functions.funcs_secrets import SecretName, read_secret
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_whatsapp import KEYS, WasenderAccount, provider_in_use, send_whatsapp
from integrations.integration_gmail import send_gmail
from integrations.integration_pushover import send_pushover
from integrations.integration_webhook import send_webhook
from integrations.integration_greenapi import GreenAccount
from models.alerts import Alert, Channel, SendResult, Severity, Source
from models.providers import Provider

logger = logging.getLogger(__name__)

ALL_SEVERITIES = ",".join(Severity)
ROUTES = {
    Channel.PUSHOVER: SettingName.NOTIFY_PUSHOVER,
    Channel.WEBHOOK: SettingName.NOTIFY_WEBHOOK,
    Channel.WHATSAPP: SettingName.NOTIFY_WHATSAPP,
    Channel.GMAIL: SettingName.NOTIFY_GMAIL,
}
# what a channel cannot work without
NEEDS = {
    Channel.PUSHOVER: (SecretName.PUSHOVER_USER, SecretName.PUSHOVER_TOKEN),
    Channel.WEBHOOK: (SecretName.ALERT_WEBHOOK_URL,),
    Channel.WHATSAPP: (SecretName.WASENDER_API_KEY, SettingName.ALERT_WHATSAPP_TO),
    Channel.GMAIL: (SettingName.GMAIL_ADDRESS, SettingName.GMAIL_TO, SecretName.GMAIL_APP_PASSWORD),
}
_GREEN_NEEDS = (SecretName.GREENAPI_TOKEN, SettingName.GREENAPI_URL, SettingName.GREENAPI_INSTANCE, SettingName.ALERT_WHATSAPP_TO)
_OPTIONAL = {
    Channel.PUSHOVER: (SettingName.PUSHOVER_SOUND,),
    Channel.WEBHOOK: (SecretName.ALERT_WEBHOOK_SECRET, SettingName.ALERT_WEBHOOK_PRIVATE),
}


def needs(channel: Channel, stored: dict[SettingName, str]) -> tuple[SecretName | SettingName, ...]:
    """Return what a channel cannot work without. WhatsApp: the values of the provider in use."""
    if channel is Channel.WHATSAPP and provider_in_use(stored) is Provider.GREENAPI:
        return _GREEN_NEEDS
    return NEEDS[channel]


@dataclass(frozen=True)
class LastSend:
    """How the last alert to a channel went, since the app started."""

    result: SendResult
    at_ms: int


@dataclass(frozen=True)
class _Plan:
    """The channels that are set up, and what each needs to send."""

    values: dict[Channel, dict[str, str]] = field(repr=False)
    severities: dict[Channel, frozenset[str]]


def read_severities(stored: dict[SettingName, str], channel: Channel) -> frozenset[str]:
    """Return which severities go to a channel. Until the admin chooses: all."""
    return frozenset(stored.get(ROUTES[channel], ALL_SEVERITIES).split(",")) - {""}


class Notifier:
    """The one way out for alerts."""

    def __init__(self, engine: Engine, box: SecretBox, client: httpx2.AsyncClient) -> None:
        self._engine = engine
        self._box = box
        self._client = client
        self.last: dict[Channel, LastSend] = {}

    async def send(self, alert: Alert) -> bool:
        """Send to all chosen channels at once. False: every one failed, so it is worth trying again."""
        plan = await asyncio.to_thread(self._read_plan)
        chosen = [channel for channel in plan.values if alert.severity in plan.severities[channel]]
        if alert.source is Source.WASENDER and Channel.WHATSAPP in chosen:
            chosen.remove(Channel.WHATSAPP)  # it would travel over the very thing that is broken
        results = await asyncio.gather(*(self._send(channel, plan, alert) for channel in chosen))
        logger.info("alert %s %s, %d channels", alert.event_type, alert.source, len(chosen))
        return not chosen or SendResult.SENT in results

    async def test(self, channel: Channel) -> SendResult:
        """Send a test alert to one channel, whatever its severities."""
        alert = Alert(
            "test", Source.TEST, Severity.INFO, "Test alert", "Alerts from ai-agents-msg-bridge arrive here.",
            time.time_ns() // 10**6,
        )  # fmt: skip
        return await self._send(channel, await asyncio.to_thread(self._read_plan), alert)

    async def _send(self, channel: Channel, plan: _Plan, alert: Alert) -> SendResult:
        """Send to one channel. Never raises: one broken channel must not stop the others."""
        values = plan.values.get(channel)
        if values is None:
            return SendResult.NOT_SET_UP
        try:
            result = await self._call(channel, values, alert)
        except Exception:
            logger.exception("alert to %s failed", channel)
            result = SendResult.UNREACHABLE
        if result is not SendResult.SENT:
            logger.error("alert %s not sent to %s: %s", alert.event_type, channel, result)
        self.last[channel] = LastSend(result, alert.at_ms)
        return result

    async def _call(self, channel: Channel, values: dict[str, str], alert: Alert) -> SendResult:
        """Hand the alert to the right service."""
        match channel:
            case Channel.PUSHOVER:
                return await send_pushover(
                    self._client, values[SecretName.PUSHOVER_USER], values[SecretName.PUSHOVER_TOKEN],
                    values.get(SettingName.PUSHOVER_SOUND, ""), alert,
                )  # fmt: skip
            case Channel.WEBHOOK:
                secret = values.get(SecretName.ALERT_WEBHOOK_SECRET)
                private = values.get(SettingName.ALERT_WEBHOOK_PRIVATE) == "on"
                return await send_webhook(self._client, values[SecretName.ALERT_WEBHOOK_URL], secret, private, alert)
            case Channel.WHATSAPP:
                if token := values.get(SecretName.GREENAPI_TOKEN):
                    account = GreenAccount(values[SettingName.GREENAPI_URL], values[SettingName.GREENAPI_INSTANCE], token)
                else:
                    account = WasenderAccount(values[KEYS[Provider.WASENDER]])
                return await send_whatsapp(self._client, account, values[SettingName.ALERT_WHATSAPP_TO], f"{alert.title}\n{alert.message}")
            case Channel.GMAIL:
                return await send_gmail(
                    values[SettingName.GMAIL_ADDRESS], values[SecretName.GMAIL_APP_PASSWORD],
                    values[SettingName.GMAIL_TO], alert,
                )  # fmt: skip

    def _read_plan(self) -> _Plan:
        """Read which channels are complete."""
        with self._engine.connect() as connection:
            stored = read_settings(connection)
            values = {}
            for channel in NEEDS:
                needed = needs(channel, stored)
                found = {name: self._read(connection, stored, name) for name in (*needed, *_OPTIONAL.get(channel, ()))}
                if all(found[name] for name in needed):
                    values[channel] = {name: value for name, value in found.items() if value}
        return _Plan(values, {channel: read_severities(stored, channel) for channel in values})

    def _read(self, connection: Connection, stored: dict[SettingName, str], name: SecretName | SettingName) -> str | None:
        """Read one value. A secret that cannot be decrypted counts as missing."""
        if isinstance(name, SettingName):
            return stored.get(name)
        try:
            return read_secret(connection, self._box, name)
        except SecretUnreadable:
            logger.error("%s cannot be read with this FERNET_KEY", name)
            return None
