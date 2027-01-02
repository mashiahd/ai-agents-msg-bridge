"""Cloudflare rules to paste by hand: which addresses may call /api/ and /webhook/, and how often the login may be tried."""

from dataclasses import dataclass
from enum import StrEnum

from functions.funcs_guard import LOGIN_PATH
from functions.funcs_settings import SettingName
from models.networks import Networks

MAX_EXPRESSION = 4096  # Cloudflare's limit


class Rule(StrEnum):
    """The rules with a list of addresses, one per kind of caller."""

    AGENTS = "agents"
    WEBHOOKS = "webhooks"


class Plan(StrEnum):
    """The Cloudflare plans that differ in what a rate limiting rule may do."""

    FREE = "free"
    PAID = "paid"


@dataclass(frozen=True)
class Provider:
    """A company that sends webhooks, and its page about the addresses it sends from."""

    key: str
    name: str
    url: str


SETTINGS = {Rule.AGENTS: SettingName.WAF_AGENTS, Rule.WEBHOOKS: SettingName.WAF_WEBHOOKS}
_PATHS = {Rule.AGENTS: "/api/", Rule.WEBHOOKS: "/webhook/"}
PROVIDERS = (
    Provider("wasender", "WasenderAPI", "https://wasenderapi.com/api-docs/webhooks/webhook-setup"),
    Provider("green", "GREEN-API", "https://green-api.com/en/docs/api/receiving/technology-webhook-endpoint/#ip-1"),
    Provider("meta", "Meta WhatsApp Cloud API", "https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/overview"),
)


def _on_site(host: str, path: str) -> str:
    """Match a path of this site. One Cloudflare domain can hold more sites; without a host the rule covers all.

    The start of the lower-case name: a caller cannot get past it with capitals, a port or a final dot.
    """
    site = f'starts_with(lower(http.host), "{host}") and ' if host else ""
    return f'{site}starts_with(http.request.uri.path, "{path}")'


def build_rule(rule: Rule, networks: Networks, host: str) -> str:
    """Write a Block rule for whoever is not on the list. An empty list gives no rule: it would block everybody."""
    others = []
    if networks.ranges:
        others.append(f"not ip.src in {{{' '.join(networks.ranges)}}}")
    if networks.as_numbers:
        others.append(f"not ip.src.asnum in {{{' '.join(map(str, networks.as_numbers))}}}")
    return f"({' and '.join([_on_site(host, _PATHS[rule]), *others])})" if others else ""


def login_limit(plan: Plan, host: str) -> str:
    """Write what a rate limiting rule counts. The free plan can only look at the path."""
    return f"({_on_site(host if plan is Plan.PAID else '', LOGIN_PATH)})"
