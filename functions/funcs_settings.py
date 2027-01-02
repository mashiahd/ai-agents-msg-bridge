"""Non-secret settings that are changed in the UI."""

import re
from enum import StrEnum

from sqlalchemy import Connection, select
from sqlalchemy.dialects.sqlite import insert

from models.tables import settings


class SettingName(StrEnum):
    """Every setting the app can store."""

    LOCK_DISCOVERY_WHATSAPP = "lock_discovery_whatsapp"
    LOCK_DISCOVERY_TELEGRAM = "lock_discovery_telegram"
    MY_DISPLAY_NAME = "my_display_name"
    AGENT_RULES = "agent_rules"
    PUBLIC_HOST = "public_host"
    PROXY_ADDRESSES = "proxy_addresses"
    PROXY_PORT = "proxy_port"  # the port visitors use, at the proxy
    PROXY_VERIFY = "proxy_verify"  # the proxy checks the certificate of the app
    PROXY_CLOUDFLARE = "proxy_cloudflare"
    CLOUDFLARE_RANGES = "cloudflare_ranges"
    CLOUDFLARE_RANGES_AT = "cloudflare_ranges_at"
    WASENDER_TESTED_AT = "wasender_tested_at"
    WHATSAPP_PROVIDER = "whatsapp_provider"
    GREENAPI_URL = "greenapi_url"
    GREENAPI_INSTANCE = "greenapi_instance"
    GREENAPI_STATE = "greenapi_state"
    GREENAPI_STATE_AT = "greenapi_state_at"
    GREENAPI_SET_UP_AT = "greenapi_set_up_at"
    BACKUP_DOWNLOADED_AT = "backup_downloaded_at"
    RESTORED_AT = "restored_at"
    MAX_MEDIA_MB = "max_media_mb"
    NOTIFY_PUSHOVER = "notify_pushover"
    NOTIFY_WEBHOOK = "notify_webhook"
    NOTIFY_WHATSAPP = "notify_whatsapp"
    NOTIFY_GMAIL = "notify_gmail"
    PUSHOVER_SOUND = "pushover_sound"
    ALERT_WEBHOOK_PRIVATE = "alert_webhook_private"
    ALERT_WHATSAPP_TO = "alert_whatsapp_to"
    GMAIL_ADDRESS = "gmail_address"
    GMAIL_TO = "gmail_to"
    QUIET_FROM = "quiet_from"
    QUIET_TO = "quiet_to"
    STALE_HOURS_WASENDER = "stale_hours_wasender"
    STALE_HOURS_TELEGRAM = "stale_hours_telegram"
    OUTLOOK_CLIENT_ID = "outlook_client_id"
    WAF_AGENTS = "waf_agents"
    WAF_WEBHOOKS = "waf_webhooks"
    OTP_REMINDER = "otp_reminder"
    RELEASE_LATEST = "release_latest"
    RELEASE_NOTES = "release_notes"
    RELEASE_CHECKED_AT = "release_checked_at"
    RELEASE_HIDDEN = "release_hidden"
    TELETHON_LATEST = "telethon_latest"
    TELETHON_CHECKED_AT = "telethon_checked_at"
    TELETHON_TOLD = "telethon_told"


MAX_AGENT_RULES = 20_000
_ON_OFF = re.compile(r"on|off")
DEFAULT_MAX_MEDIA_MB = 15
_EPOCH = re.compile(r"[0-9]{1,12}")
_SEVERITIES = re.compile(r"(info)?(,?\bwarning)?(,?\bcritical)?")  # empty: nothing is sent there
_EMAIL = re.compile(r"(?=.{3,254}\Z)[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
_STALE_HOURS = re.compile(r"[1-9][0-9]?|1[0-5][0-9]|16[0-8]")  # up to a week
_TAG = re.compile(r"v[0-9]{1,4}(\.[0-9]{1,4}){2}")
_VERSION = re.compile(r"[0-9.]{1,40}")
_NETWORKS = re.compile(r"[0-9a-fA-FS:./\n]{0,12000}")  # checked by models.networks.parse_networks
_FORMATS = {
    SettingName.LOCK_DISCOVERY_WHATSAPP: _ON_OFF,
    SettingName.LOCK_DISCOVERY_TELEGRAM: _ON_OFF,
    SettingName.MY_DISPLAY_NAME: re.compile(r"\S(.{0,58}\S)?"),
    SettingName.AGENT_RULES: re.compile(rf"(?s).{{0,{MAX_AGENT_RULES}}}"),
    SettingName.PUBLIC_HOST: re.compile(r"(?=.{4,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}"),
    SettingName.PROXY_ADDRESSES: re.compile(r"[0-9a-f.:]+(,[0-9a-f.:]+)*"),  # see funcs_proxy.parse_addresses
    SettingName.PROXY_PORT: re.compile(r"[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]"),
    SettingName.PROXY_VERIFY: _ON_OFF,
    SettingName.PROXY_CLOUDFLARE: _ON_OFF,
    SettingName.CLOUDFLARE_RANGES: re.compile(r"[0-9./]{9,18}(,[0-9./]{9,18}){0,199}"),  # see integration_cloudflare
    SettingName.CLOUDFLARE_RANGES_AT: _EPOCH,
    SettingName.WASENDER_TESTED_AT: _EPOCH,
    SettingName.WHATSAPP_PROVIDER: re.compile(r"wasender|greenapi"),
    SettingName.GREENAPI_URL: re.compile(r"https://([a-z0-9-]+\.)*(greenapi|green-api)\.com"),  # the key travels there
    SettingName.GREENAPI_INSTANCE: re.compile(r"[0-9]{1,12}"),
    SettingName.GREENAPI_STATE: re.compile(r"[a-zA-Z]{1,30}"),
    SettingName.GREENAPI_STATE_AT: _EPOCH,
    SettingName.GREENAPI_SET_UP_AT: _EPOCH,
    SettingName.BACKUP_DOWNLOADED_AT: _EPOCH,
    SettingName.RESTORED_AT: _EPOCH,
    SettingName.NOTIFY_PUSHOVER: _SEVERITIES,
    SettingName.NOTIFY_WEBHOOK: _SEVERITIES,
    SettingName.NOTIFY_WHATSAPP: _SEVERITIES,
    SettingName.NOTIFY_GMAIL: _SEVERITIES,
    SettingName.PUSHOVER_SOUND: re.compile(r"[a-z0-9_]{0,30}"),  # empty: the phone's own choice
    SettingName.ALERT_WEBHOOK_PRIVATE: _ON_OFF,
    SettingName.ALERT_WHATSAPP_TO: re.compile(r"\+[1-9][0-9]{7,14}"),
    SettingName.GMAIL_ADDRESS: _EMAIL,
    SettingName.GMAIL_TO: _EMAIL,
    SettingName.QUIET_FROM: _CLOCK,
    SettingName.QUIET_TO: _CLOCK,
    SettingName.STALE_HOURS_WASENDER: _STALE_HOURS,
    SettingName.STALE_HOURS_TELEGRAM: _STALE_HOURS,
    SettingName.OUTLOOK_CLIENT_ID: re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
    SettingName.WAF_AGENTS: _NETWORKS,
    SettingName.WAF_WEBHOOKS: _NETWORKS,
    SettingName.OTP_REMINDER: _ON_OFF,
    SettingName.RELEASE_LATEST: _TAG,
    SettingName.RELEASE_NOTES: re.compile(r"(?s)\[.{0,60000}\]"),  # see funcs_releases.clean_notes
    SettingName.RELEASE_CHECKED_AT: _EPOCH,
    SettingName.RELEASE_HIDDEN: _TAG,
    SettingName.TELETHON_LATEST: _VERSION,
    SettingName.TELETHON_CHECKED_AT: _EPOCH,
    SettingName.TELETHON_TOLD: _VERSION,
    SettingName.MAX_MEDIA_MB: re.compile(r"[1-9]|[1-4][0-9]|50"),
}


def is_valid_setting(name: SettingName, value: str) -> bool:
    """Say whether save_setting would take this value."""
    return bool(_FORMATS[name].fullmatch(value))


def save_setting(connection: Connection, name: SettingName, value: str, now: int) -> None:
    """Check and store a setting, replacing the old value."""
    if not is_valid_setting(name, value):
        raise ValueError(f"not a valid {name.value}")
    row = {"value": value, "updated_at": now}
    statement = insert(settings).values(name=name.value, **row)
    connection.execute(statement.on_conflict_do_update(index_elements=[settings.c.name], set_=row))


def read_settings(connection: Connection) -> dict[SettingName, str]:
    """Return every stored setting. Names from a newer version are skipped, so a rollback keeps working."""
    rows = connection.execute(select(settings.c.name, settings.c.value))
    return {SettingName(row.name): row.value for row in rows if row.name in SettingName}
