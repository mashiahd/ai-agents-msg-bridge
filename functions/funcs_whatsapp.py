"""The WhatsApp provider in use. Every provider with a secret may bring messages; only this one carries ours out."""

import time
from dataclasses import dataclass, field

import httpx2
from sqlalchemy import Connection, delete

from functions.funcs_crypto import SecretBox
from functions.funcs_secrets import SecretName, delete_secret, read_secret, secret_status
from functions.funcs_settings import SettingName, read_settings, save_setting
from integrations import integration_greenapi, integration_wasender
from integrations.integration_greenapi import GreenAccount, GreenState
from models.alerts import SendResult
from models.delivery import Content, Delivery, DeliveryResult
from models.events import GroupInfo
from models.providers import Provider
from models.tables import settings

WEBHOOK_SECRETS = (SecretName.WASENDER_WEBHOOK_SECRET, SecretName.GREENAPI_WEBHOOK_SECRET)
KEYS = {Provider.WASENDER: SecretName.WASENDER_API_KEY, Provider.GREENAPI: SecretName.GREENAPI_TOKEN}
# nothing comes in and nothing goes out
LOGGED_OUT = frozenset({GreenState.NOT_AUTHORIZED, GreenState.BLOCKED})
_GREEN_SETTINGS = (SettingName.GREENAPI_URL, SettingName.GREENAPI_INSTANCE, SettingName.GREENAPI_STATE, SettingName.GREENAPI_STATE_AT,
                   SettingName.GREENAPI_SET_UP_AT)  # fmt: skip


@dataclass(frozen=True)
class WasenderAccount:
    """What is needed to call WasenderAPI."""

    api_key: str = field(repr=False)


Account = WasenderAccount | GreenAccount


def provider_in_use(stored: dict[SettingName, str]) -> Provider:
    """Return the provider that carries messages out."""
    return Provider(stored.get(SettingName.WHATSAPP_PROVIDER, Provider.WASENDER))


def is_logged_out(stored: dict[SettingName, str]) -> bool:
    """Say whether the provider in use told us that the phone is not connected."""
    return provider_in_use(stored) is Provider.GREENAPI and stored.get(SettingName.GREENAPI_STATE) in LOGGED_OUT


def read_green(connection: Connection, box: SecretBox) -> GreenAccount | None:
    """Return the GREEN-API account, when all three values are stored."""
    stored = read_settings(connection)
    url, instance = stored.get(SettingName.GREENAPI_URL), stored.get(SettingName.GREENAPI_INSTANCE)
    token = read_secret(connection, box, SecretName.GREENAPI_TOKEN)
    return GreenAccount(url, instance, token) if url and instance and token else None


def read_account(connection: Connection, box: SecretBox) -> Account | None:
    """Return the account of the provider in use. Raises SecretUnreadable."""
    if provider_in_use(read_settings(connection)) is Provider.GREENAPI:
        return read_green(connection, box)
    key = read_secret(connection, box, SecretName.WASENDER_API_KEY)
    return WasenderAccount(key) if key else None


def note_state(connection: Connection, state: str, at: int) -> None:
    """Remember how the GREEN-API account is doing. Webhooks can come late and mixed up, so only news counts."""
    known_at = int(read_settings(connection).get(SettingName.GREENAPI_STATE_AT, 0))
    if state in GreenState and known_at <= at <= int(time.time()) + 300:
        save_setting(connection, SettingName.GREENAPI_STATE, state, at)
        save_setting(connection, SettingName.GREENAPI_STATE_AT, str(at), at)


def forget_green(connection: Connection) -> None:
    """Remove everything about GREEN-API, and go back to the other provider."""
    for name in (SecretName.GREENAPI_TOKEN, SecretName.GREENAPI_WEBHOOK_SECRET):
        delete_secret(connection, name)
    connection.execute(delete(settings).where(settings.c.name.in_([name.value for name in _GREEN_SETTINGS])))
    if provider_in_use(read_settings(connection)) is Provider.GREENAPI:
        connection.execute(delete(settings).where(settings.c.name == SettingName.WHATSAPP_PROVIDER.value))


def has_key(connection: Connection, provider: Provider) -> bool:
    """Say whether a provider can carry messages out."""
    return provider in KEYS and secret_status(connection, KEYS[provider]).is_set


async def send(account: Account, to: str, content: Content) -> Delivery:
    """Send one text or file of an agent. Tried once."""
    if isinstance(account, GreenAccount):
        return await integration_greenapi.send(account, to, content)
    return await integration_wasender.send(account.api_key, to, content)


async def send_whatsapp(client: httpx2.AsyncClient, account: Account, to: str, text: str) -> SendResult:
    """Send one alert."""
    if isinstance(account, GreenAccount):
        return await integration_greenapi.send_whatsapp(client, account, to, text)
    return await integration_wasender.send_whatsapp(client, account.api_key, to, text)


async def fetch_group(client: httpx2.AsyncClient, account: Account, group_id: str) -> GroupInfo | None:
    """Ask for the name of a group and of its community. GREEN-API knows only the first."""
    if isinstance(account, GreenAccount):
        title = await integration_greenapi.fetch_group_title(client, account, group_id)
        return GroupInfo(title) if title else None
    return await integration_wasender.fetch_group(client, account.api_key, group_id)


NOT_CONNECTED = Delivery(DeliveryResult.UNREACHABLE)  # they would keep the message and send it hours later
