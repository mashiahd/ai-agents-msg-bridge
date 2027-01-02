"""What is set up and what is still missing, for the list on the system page."""

from dataclasses import dataclass

from sqlalchemy import Connection

from functions.funcs_account import read_account
from functions.funcs_agents import list_agents
from functions.funcs_notify import ROUTES, needs, read_severities
from functions.funcs_secrets import SecretName, secret_status
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_whatsapp import WEBHOOK_SECRETS


@dataclass(frozen=True)
class SetupItem:
    """One thing to set up, and where."""

    key: str
    is_done: bool
    path: str
    is_optional: bool = False


def read_setup(connection: Connection) -> list[SetupItem]:
    """Collect the list, in the order of the work."""
    stored, account = read_settings(connection), read_account(connection)

    def has(*names: SecretName) -> bool:
        return any(secret_status(connection, name).is_set for name in names)

    def is_ready(channel) -> bool:
        wanted = needs(channel, stored)
        found = all(need in stored if isinstance(need, SettingName) else has(need) for need in wanted)
        return found and bool(read_severities(stored, channel))

    agents = [agent for agent in list_agents(connection) if agent.is_active and agent.key_last4]
    return [
        SetupItem("address", SettingName.PUBLIC_HOST in stored, "/admin/address"),
        SetupItem("whatsapp", has(*WEBHOOK_SECRETS), "/admin/whatsapp/provider"),
        SetupItem("telegram", has(SecretName.TELEGRAM_SESSION), "/admin/telegram/connection", is_optional=True),
        SetupItem("agent", bool(agents), "/admin/agents"),
        SetupItem("otp", account is not None and account.otp_enabled_at is not None, "/admin/security#otp"),
        SetupItem("backup", has(SecretName.BACKUP_PASSPHRASE) and SettingName.BACKUP_DOWNLOADED_AT in stored, "/admin/backups"),
        SetupItem("alerts", any(is_ready(channel) for channel in ROUTES), "/admin/notifications"),
    ]
