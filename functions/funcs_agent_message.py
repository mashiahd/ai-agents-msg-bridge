"""One message that tells an AI agent everything it needs: the key, the addresses, the rules and the background."""

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from functions.funcs_agents import Agent
from functions.funcs_i18n import LOCALES, Language

_NAMES = {"whatsapp": "WhatsApp", "telegram": "Telegram"}
# plain text, not a web page: the page that shows it escapes all of it
_TEXTS = Environment(
    loader=FileSystemLoader(LOCALES),
    autoescape=False,  # noqa: S701
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def agent_message(agent: Agent, key: str, base: str, rules: str, language: Language) -> str:
    """Write the message for one agent. `base`: the address it calls. `rules`: the background the admin wrote."""
    platforms = agent.platforms or tuple(_NAMES)
    return _TEXTS.get_template(f"{language.value}/agent_message.txt.j2").render(
        name=agent.name,
        key=key,
        base=base,
        platforms=[_NAMES[platform] for platform in platforms],
        platform_ids=list(platforms),
        user_agent=agent.user_agent_regex,
        requests=agent.max_requests_per_minute,
        messages=agent.max_messages,
        sends=agent.max_sends_per_day,
        can_send=agent.max_sends_per_day > 0 and "whatsapp" in platforms,
        rules=rules,
    )
