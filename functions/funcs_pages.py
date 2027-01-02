"""The admin pages, in navigation order."""

from dataclasses import dataclass
from enum import StrEnum


class PageGroup(StrEnum):
    HOME = "home"
    WHATSAPP = "whatsapp"
    TELEGRAM = "telegram"
    CORE = "core"


@dataclass(frozen=True)
class Page:
    """One admin page. Its texts are in the locale files under pages.<key>."""

    key: str
    group: PageGroup
    path: str
    icon: str


PAGES = (
    Page("home", PageGroup.HOME, "/admin/home", "home"),
    Page("whatsapp_chats", PageGroup.WHATSAPP, "/admin/whatsapp/chats", "whatsapp-chats"),
    Page("whatsapp_provider", PageGroup.WHATSAPP, "/admin/whatsapp/provider", "provider"),
    Page("telegram_chats", PageGroup.TELEGRAM, "/admin/telegram/chats", "telegram-chats"),
    Page("telegram_connection", PageGroup.TELEGRAM, "/admin/telegram/connection", "connection"),
    Page("contacts", PageGroup.CORE, "/admin/contacts", "contacts"),
    Page("agents", PageGroup.CORE, "/admin/agents", "agents"),
    Page("context", PageGroup.CORE, "/admin/context", "context"),
    Page("playground", PageGroup.CORE, "/admin/playground", "playground"),
    Page("notifications", PageGroup.CORE, "/admin/notifications", "notifications"),
    Page("waf", PageGroup.CORE, "/admin/waf", "waf"),
    Page("address", PageGroup.CORE, "/admin/address", "address"),
    Page("security", PageGroup.CORE, "/admin/security", "lock"),
    Page("backups", PageGroup.CORE, "/admin/backups", "backups"),
    Page("system", PageGroup.CORE, "/admin/system", "system"),
)

_BY_KEY = {page.key: page for page in PAGES}


def page_by_key(key: str) -> Page | None:
    """Return the page with this key, if there is one."""
    return _BY_KEY.get(key)
