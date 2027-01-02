"""The Cloudflare rules screen: who may call, and the rules to paste. A save writes the rule again in its place."""

import logging
import time
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Connection, select

from functions.funcs_pages import page_by_key
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_ui import known, read_database, render_fragment, render_page
from functions.funcs_waf import MAX_EXPRESSION, PROVIDERS, SETTINGS, Plan, Rule, build_rule, login_limit
from functions.funcs_writer import QueueClosed, QueueFull
from models.networks import MAX_NETWORKS, BadNetwork, parse_networks
from models.tables import agent_ips, ai_agents

PAGE = page_by_key("waf")
SEEN_SHOWN = 50

logger = logging.getLogger(__name__)
router = APIRouter()


@dataclass(frozen=True)
class _Shown:
    """What one save adds to the card of its rule."""

    rule: Rule
    saved: bool = False
    busy: bool = False
    typed: str | None = None  # the list as typed, when it was not saved
    refused: str | None = None  # the entry that may not be allowed


def _seen_addresses(connection: Connection) -> list:
    """The latest addresses active agents really called from."""
    query = (
        select(ai_agents.c.name, agent_ips.c.ip, agent_ips.c.last_seen_at)
        .join_from(agent_ips, ai_agents)
        .where(ai_agents.c.is_active == 1)
        .order_by(agent_ips.c.last_seen_at.desc(), ai_agents.c.name, agent_ips.c.ip)
        .limit(SEEN_SHOWN)
    )
    return list(connection.execute(query))


def _card(rule: Rule, stored: dict[SettingName, str], seen: list, shown: _Shown) -> dict:
    """Collect what one rule shows. The expression and the marks always follow the stored list."""
    text = stored.get(SETTINGS[rule], "")
    networks = parse_networks(text)
    expression = build_rule(rule, networks, stored.get(SettingName.PUBLIC_HOST, ""))
    blocked = "blocked_as" if networks.as_numbers else "blocked"
    addresses = []
    for row in seen if rule is Rule.AGENTS else []:
        state = "open" if not expression else "covered" if networks.covers(row.ip) else blocked
        addresses.append({"name": row.name, "ip": row.ip, "at": row.last_seen_at, "state": state})
    return {
        "rule": rule,
        "text": text if shown.typed is None else shown.typed,
        "expression": expression,
        "too_long": len(expression) > MAX_EXPRESSION,
        "addresses": addresses,
        "saved": shown.saved,
        "busy": shown.busy,
        "refused": shown.refused,
        "too_many": shown.refused == f"> {MAX_NETWORKS}",
    }


def _limit(plan: Plan, stored: dict[SettingName, str]) -> dict:
    """Collect what the login protection shows for one plan."""
    return {"plan": plan, "plans": list(Plan), "expression": login_limit(plan, stored.get(SettingName.PUBLIC_HOST, ""))}


async def _answer(request: Request, status_code: int = 200, shown: _Shown | None = None, plan: Plan | None = None) -> HTMLResponse:
    """Render the page, or only the changed card when the page asked for that."""
    stored, seen = await read_database(request, lambda connection: (read_settings(connection), _seen_addresses(connection)))
    texts = {"page": PAGE, "longest": MAX_EXPRESSION, "most": MAX_NETWORKS, "providers": PROVIDERS}
    if "HX-Request" in request.headers:  # always 200: htmx shows nothing of an error answer
        if shown:
            card = _card(shown.rule, stored, seen, shown)
            return render_fragment(request, "partials/waf_rule.html", card=card, is_part=True, **texts)
        return render_fragment(request, "partials/waf_limit.html", limit=_limit(plan or Plan.FREE, stored), is_part=True, **texts)
    del texts["page"]
    cards = [_card(rule, stored, seen, shown if shown and shown.rule is rule else _Shown(rule)) for rule in Rule]
    return render_page(
        request, PAGE, "waf.html", status_code, cards=cards, host=stored.get(SettingName.PUBLIC_HOST, ""),
        limit=_limit(plan or Plan.FREE, stored), is_part=False, open_limit=plan is not None, **texts,
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_waf(request: Request, saved: str = "", plan: str = "") -> HTMLResponse:
    """Show the steps, the two lists with their rules, and the login protection."""
    rule = known(Rule, saved)
    return await _answer(request, shown=_Shown(rule, saved=True) if rule else None, plan=known(Plan, plan))


@router.post(PAGE.path + "/{rule}", include_in_schema=False)
async def save_networks(request: Request, rule: str, networks: Annotated[str, Form()] = "") -> Response:
    """Store the list of one rule, all or nothing."""
    chosen = known(Rule, rule)
    if chosen is None:
        raise HTTPException(404)
    try:
        value = str(parse_networks(networks))
    except BadNetwork as error:
        return await _answer(request, 422, _Shown(chosen, typed=networks, refused=str(error)))
    try:
        await request.app.state.write_queue.execute(
            "save waf networks",
            lambda connection: save_setting(connection, SETTINGS[chosen], value, int(time.time())),
        )
    except (QueueFull, QueueClosed):
        return await _answer(request, 503, _Shown(chosen, typed=networks, busy=True))
    logger.info("WAF list %s changed", chosen)
    if "HX-Request" in request.headers:
        return await _answer(request, shown=_Shown(chosen, saved=True))
    return RedirectResponse(f"{PAGE.path}?saved={chosen}#rule-{chosen}", status_code=303)
