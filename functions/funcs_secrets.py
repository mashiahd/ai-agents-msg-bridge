"""Connector secrets, encrypted in the database."""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import Connection, delete, select
from sqlalchemy.dialects.sqlite import insert

from functions.funcs_crypto import SecretBox
from models.tables import secrets

SHORTEST_WITH_HINT = 12  # below this, 4 characters would give away too much


class SecretName(StrEnum):
    """Every secret the app can store."""

    WASENDER_API_KEY = "wasender_api_key"
    WASENDER_WEBHOOK_SECRET = "wasender_webhook_secret"
    GREENAPI_TOKEN = "greenapi_token"
    GREENAPI_WEBHOOK_SECRET = "greenapi_webhook_secret"  # made by us
    BACKUP_PASSPHRASE = "backup_passphrase"
    TELEGRAM_API_ID = "telegram_api_id"
    TELEGRAM_API_HASH = "telegram_api_hash"
    TELEGRAM_SESSION = "telegram_session"  # opens the whole account
    TELEGRAM_PLACE = "telegram_place"  # where to continue receiving, not shown anywhere
    PUSHOVER_USER = "pushover_user"
    PUSHOVER_TOKEN = "pushover_token"
    ALERT_WEBHOOK_URL = "alert_webhook_url"  # often holds a token
    ALERT_WEBHOOK_SECRET = "alert_webhook_secret"
    GMAIL_APP_PASSWORD = "gmail_app_password"
    OUTLOOK_CLIENT_SECRET = "outlook_client_secret"  # stored for later: nothing sends with Outlook yet
    OUTLOOK_REFRESH_TOKEN = "outlook_refresh_token"
    ADMIN_OTP = "admin_otp"  # makes the login codes
    ADMIN_RECOVERY = "admin_recovery"  # codes for a lost phone, each works once


NO_HINT = frozenset({
    SecretName.TELEGRAM_API_ID, SecretName.TELEGRAM_SESSION, SecretName.TELEGRAM_PLACE, SecretName.ADMIN_OTP, SecretName.ADMIN_RECOVERY,
    SecretName.GREENAPI_WEBHOOK_SECRET,
})  # fmt: skip


@dataclass(frozen=True)
class SecretStatus:
    """What the UI may show about a secret."""

    is_set: bool
    last4: str = ""
    updated_at: int | None = None


def save_secret(connection: Connection, box: SecretBox, name: SecretName, value: str, now: int) -> None:
    """Store a secret, replacing the old value."""
    if not value:
        raise ValueError("a secret cannot be empty")
    row = {
        "ciphertext": box.encrypt(value),
        "last4": value[-4:] if len(value) >= SHORTEST_WITH_HINT and name not in NO_HINT else "",
        "updated_at": now,
    }
    statement = insert(secrets).values(name=name.value, **row)
    connection.execute(statement.on_conflict_do_update(index_elements=[secrets.c.name], set_=row))


def read_secret(connection: Connection, box: SecretBox, name: SecretName) -> str | None:
    """Return a secret in clear text, for outbound calls only."""
    token = connection.scalar(select(secrets.c.ciphertext).where(secrets.c.name == name.value))
    return None if token is None else box.decrypt(token)


def secret_status(connection: Connection, name: SecretName) -> SecretStatus:
    """Return what the UI may show about a secret."""
    query = select(secrets.c.last4, secrets.c.updated_at).where(secrets.c.name == name.value)
    row = connection.execute(query).one_or_none()
    return SecretStatus(is_set=False) if row is None else SecretStatus(True, row.last4, row.updated_at)


def delete_secret(connection: Connection, name: SecretName) -> None:
    """Remove a secret."""
    connection.execute(delete(secrets).where(secrets.c.name == name.value))
