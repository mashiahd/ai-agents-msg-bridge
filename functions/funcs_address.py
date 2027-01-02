"""The address of this instance: its public name, the proxy in front, and a ready Nginx configuration."""

import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import Connection, delete

from functions.funcs_proxy import BadAddresses, parse_addresses
from functions.funcs_settings import SettingName, is_valid_setting, read_settings, save_setting
from functions.funcs_transcript import TIME_ZONE
from integrations.integration_cloudflare import HTTPS_PORTS, SHIPPED_DATE, SHIPPED_RANGES, BadList, parse_ranges
from models.tables import settings as settings_table

SERVICE = "ai-agents-msg-bridge"
FIELDS = {"public_host": SettingName.PUBLIC_HOST, "proxy_addresses": SettingName.PROXY_ADDRESSES}


class AddressFormError(Exception):
    """Some fields were refused. `fields` holds their names."""

    def __init__(self, fields: set[str]) -> None:
        super().__init__(", ".join(sorted(fields)))
        self.fields = fields


def save_address(connection: Connection, values: dict[str, str]) -> None:
    """Check and store everything, or nothing. An empty field removes the setting: both are optional."""
    refused = set()
    for name, setting in FIELDS.items():
        value = values.get(name, "").strip().lower()
        try:
            if not value:
                connection.execute(delete(settings_table).where(settings_table.c.name == setting.value))
                continue
            if name == "proxy_addresses":
                value = ",".join(parse_addresses(value))
            save_setting(connection, setting, value, int(time.time()))
        except (BadAddresses, ValueError):
            refused.add(name)
    if refused:
        raise AddressFormError(refused)


def service_name(folder: Path) -> str:
    """Return the systemd service of this instance. The installer names it after the folder."""
    return folder.name if folder.name.startswith(f"{SERVICE}-") else SERVICE


def public_url(stored: dict[SettingName, str]) -> str | None:
    """Return the address of the app on the internet, when a public name is saved."""
    host, port = stored.get(SettingName.PUBLIC_HOST), stored.get(SettingName.PROXY_PORT, "443")
    return None if not host else f"https://{host}" + ("" if port == "443" else f":{port}")


def url_host(address: str) -> str:
    """Write an address the way a URL needs it."""
    return f"[{address}]" if ":" in address else address


@dataclass(frozen=True)
class ProxyForm:
    """The three questions about the proxy, as they were answered."""

    port: str = "443"
    verify: bool = True
    cloudflare: bool = False


def check_proxy_form(form: ProxyForm) -> str | None:
    """Return what is wrong with the port, or None."""
    if not is_valid_setting(SettingName.PROXY_PORT, form.port):
        return "port"
    return "cloudflare_port" if form.cloudflare and int(form.port) not in HTTPS_PORTS else None


def save_proxy_form(connection: Connection, form: ProxyForm) -> None:
    """Store the answers."""
    now = int(time.time())
    save_setting(connection, SettingName.PROXY_PORT, form.port, now)
    save_setting(connection, SettingName.PROXY_VERIFY, "on" if form.verify else "off", now)
    save_setting(connection, SettingName.PROXY_CLOUDFLARE, "on" if form.cloudflare else "off", now)


def read_proxy_form(stored: dict[SettingName, str]) -> ProxyForm | None:
    """Return the stored answers, or None when the questions were never answered."""
    if SettingName.PROXY_PORT not in stored:
        return None
    return ProxyForm(
        stored[SettingName.PROXY_PORT],
        stored.get(SettingName.PROXY_VERIFY, "on") == "on",
        stored.get(SettingName.PROXY_CLOUDFLARE) == "on",
    )


def read_ranges(stored: dict[SettingName, str]) -> tuple[tuple[str, ...], str]:
    """Return the addresses of Cloudflare and the day they are from: the fetched ones, else those of this version."""
    try:
        ranges = parse_ranges(stored[SettingName.CLOUDFLARE_RANGES].replace(",", "\n"))
        day = datetime.fromtimestamp(int(stored[SettingName.CLOUDFLARE_RANGES_AT]), TIME_ZONE)
    except (KeyError, BadList):
        return SHIPPED_RANGES, SHIPPED_DATE
    return ranges, day.strftime("%Y-%m-%d")


def save_ranges(connection: Connection, ranges: tuple[str, ...]) -> bool:
    """Store a fetched list. Returns whether it differs from the one in use."""
    in_use, _ = read_ranges(read_settings(connection))
    now = int(time.time())
    save_setting(connection, SettingName.CLOUDFLARE_RANGES, ",".join(ranges), now)
    save_setting(connection, SettingName.CLOUDFLARE_RANGES_AT, str(now), now)
    return set(in_use) != set(ranges)
