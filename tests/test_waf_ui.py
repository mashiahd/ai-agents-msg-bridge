"""The Cloudflare rules screen: the allowed addresses, the rules written from them, and the login protection."""

from html import unescape

import pytest
from sqlalchemy import insert
from test_admin_ui import Document, build_client

from functions.funcs_i18n import Language, translator
from functions.funcs_logging import setup_logging
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_waf import MAX_EXPRESSION, PROVIDERS, SETTINGS, Plan, Rule, build_rule, login_limit
from functions.funcs_writer import QueueClosed, QueueFull
from models.networks import MAX_NETWORKS, parse_networks
from models.tables import agent_ips, ai_agents

URL = "/admin/waf"
HOSTILE = "<script>alert(1)</script>"
LIVE = {"HX-Request": "true"}
HOST = "work-hub.example.com"


@pytest.fixture
def ui(settings, database):
    setup_logging(settings)
    with build_client(settings) as client:
        yield client


@pytest.fixture
def host(write_engine):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PUBLIC_HOST, HOST, 1)


def page(ui, lang="en", query=""):
    response = ui.get(URL + query, headers={"cookie": f"lang={lang}"})
    assert response.status_code == 200, response.text
    return response.text


def stored(read_engine):
    with read_engine.connect() as connection:
        return read_settings(connection)


def code(html, name):
    """The text of one rule to paste."""
    start = html.index(">", html.index(f'id="{name}-expression" ')) + 1
    return unescape(html[start : html.index("</pre>", start)])


def copy_targets(html):
    return [a["data-copy"] for a in Document(html).tags("button") if "data-copy" in a]


def add_agent(write_engine, agent_id, name, active, addresses):
    with write_engine.begin() as connection:
        connection.execute(
            insert(ai_agents).values(id=agent_id, name=name, slug=f"a{agent_id}", is_active=active, key_changed_at=0)
        )
        for ip, seen in addresses:
            connection.execute(
                insert(agent_ips).values(agent_id=agent_id, ip=ip, first_seen_at=seen, last_seen_at=seen)
            )


def states(html):
    """Each listed address with the key of its mark."""
    document = Document(html)
    return [a["data-testid"] for _, a, _ in document.elements if a.get("data-testid", "").startswith("seen-")]


@pytest.mark.parametrize("language", list(Language))
def test_the_empty_page_has_no_rule_that_blocks_everybody(ui, language):
    html, text = page(ui, language), translator(language)
    for rule in Rule:
        assert f'data-testid="{rule}-no-rule"' in html and f'id="{rule}-expression" ' not in html
    assert copy_targets(html) == ["limit-expression"]
    assert text("waf.open") in unescape(html)
    assert "gemini" not in html.lower()


@pytest.mark.parametrize("rule", list(Rule))
def test_a_save_answers_with_the_card_and_its_new_rule(ui, host, read_engine, rule):
    response = ui.post(f"{URL}/{rule}", data={"networks": "8.8.8.0/24, as64500\r\n1.1.1.1"}, headers=LIVE)
    assert response.status_code == 200 and "location" not in response.headers
    assert "<html" not in response.text and f'id="rule-{rule}"' in response.text and " open>" in response.text
    other = Rule.WEBHOOKS if rule is Rule.AGENTS else Rule.AGENTS
    assert f'id="rule-{other}"' not in response.text
    assert code(response.text, rule) == build_rule(rule, parse_networks("8.8.8.0/24 1.1.1.1 AS64500"), HOST)
    assert code(response.text, rule).count(HOST) == 1
    assert ">\n8.8.8.0/24\n1.1.1.1\nAS64500</textarea>" in response.text
    assert translator(Language.EN)("waf.saved") in unescape(response.text)
    assert 'id="waf-announce" hx-swap-oob' in response.text
    assert stored(read_engine)[SETTINGS[rule]] == "8.8.8.0/24\n1.1.1.1\nAS64500"
    assert code(page(ui), rule) == code(response.text, rule)


def test_a_save_without_javascript_goes_back_to_its_card(ui):
    response = ui.post(f"{URL}/webhooks", data={"networks": "1.1.1.1"})
    assert (response.status_code, response.headers["location"]) == (303, f"{URL}?saved=webhooks#rule-webhooks")
    html = unescape(page(ui, query="?saved=webhooks"))
    assert translator(Language.EN)("waf.saved") in html
    assert translator(Language.EN)("waf.saved") not in unescape(page(ui, query="?saved=nope"))


def test_the_host_is_shown_or_asked_for(ui, write_engine):
    text = translator(Language.EN)
    assert text("waf.no_host") in unescape(page(ui))
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PUBLIC_HOST, HOST, 1)
    html = page(ui)
    assert text("waf.no_host") not in unescape(html) and f'<bdi dir="ltr">{HOST}</bdi>' in html


def test_an_emptied_list_removes_the_rule(ui, read_engine):
    ui.post(f"{URL}/agents", data={"networks": "8.8.8.8"}, headers=LIVE)
    response = ui.post(f"{URL}/agents", data={"networks": ""}, headers=LIVE)
    assert "agents-expression\" " not in response.text
    assert translator(Language.EN)("waf.saved_empty") in unescape(response.text)
    assert stored(read_engine)[SettingName.WAF_AGENTS] == ""


@pytest.mark.parametrize(("headers", "status"), [({}, 422), (LIVE, 200)])
@pytest.mark.parametrize("entry", ["10.0.0.0/8", "nonsense", HOSTILE])
def test_a_refused_entry_is_shown_and_the_text_kept(ui, read_engine, entry, headers, status):
    typed = f"8.8.8.8\n{entry}"
    response = ui.post(f"{URL}/agents", data={"networks": typed}, headers=headers)
    assert response.status_code == status
    assert entry in unescape(response.text) and typed in unescape(response.text)
    assert "<script>alert" not in response.text
    assert translator(Language.EN)("waf.saved") not in unescape(response.text)
    areas = {a["id"]: a for a in Document(response.text).tags("textarea")}
    assert areas["agents-networks"]["aria-invalid"] == "true"
    assert "aria-invalid" not in areas.get("webhooks-networks", {})
    assert SettingName.WAF_AGENTS not in stored(read_engine)


def test_too_many_entries(ui):
    typed = " ".join(f"8.8.{n // 250}.{n % 250}" for n in range(MAX_NETWORKS + 1))
    response = ui.post(f"{URL}/agents", data={"networks": typed})
    assert response.status_code == 422
    assert translator(Language.EN)("waf.too_many").format(max=MAX_NETWORKS) in unescape(response.text)


def test_a_too_long_rule_cannot_be_copied(ui):
    typed = " ".join(f"2600:{n:x}:aaaa:bbbb:cccc:dddd:eeee:ffff" for n in range(1, MAX_NETWORKS + 1))
    html = ui.post(f"{URL}/agents", data={"networks": typed}, headers=LIVE).text
    assert len(code(html, "agents")) > MAX_EXPRESSION and copy_targets(html) == []
    assert translator(Language.EN)("waf.too_long").format(max=MAX_EXPRESSION) in unescape(html)


def test_seen_addresses_of_active_agents(ui, write_engine):
    add_agent(write_engine, 1, HOSTILE, 1, [("8.8.8.8", 100), ("9.9.9.9", 200)])
    add_agent(write_engine, 2, "off", 0, [("1.2.3.4", 300)])
    html = page(ui)
    assert states(html) == ["seen-open", "seen-open"]
    assert html.index("9.9.9.9") < html.index("8.8.8.8")
    assert "1.2.3.4" not in html and "<script>alert" not in html

    html = ui.post(f"{URL}/agents", data={"networks": "8.8.8.0/24"}, headers=LIVE).text
    assert states(html) == ["seen-blocked", "seen-covered"]
    assert translator(Language.EN)("waf.seen.blocked") in unescape(html)
    html = ui.post(f"{URL}/agents", data={"networks": "8.8.8.0/24 AS64500"}, headers=LIVE).text
    assert translator(Language.EN)("waf.seen.blocked_as") in unescape(html)


def test_only_the_latest_fifty_addresses(ui, write_engine):
    add_agent(write_engine, 1, "bot", 1, [(f"8.8.8.{n}", n) for n in range(1, 61)])
    html = page(ui)
    assert len(states(html)) == 50
    assert "8.8.8.60<" in html and "8.8.8.10<" not in html


def test_an_unknown_rule(ui):
    assert ui.post(f"{URL}/nope", data={"networks": "8.8.8.8"}).status_code == 404


def test_every_provider_opens_its_own_page_in_a_new_tab(ui):
    links = {a["href"]: a for a in Document(page(ui)).tags("a") if a.get("target") == "_blank"}
    assert list(links) == [provider.url for provider in PROVIDERS]
    assert all(link["rel"] == "noopener noreferrer" for link in links.values())
    assert all(url.startswith("https://") for url in links)


@pytest.mark.parametrize("error", [QueueFull, QueueClosed])
@pytest.mark.parametrize(("headers", "status"), [({}, 503), (LIVE, 200)])
def test_a_busy_app_saves_nothing(ui, monkeypatch, error, headers, status):
    async def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(ui.app.state.write_queue, "execute", refuse)
    response = ui.post(f"{URL}/agents", data={"networks": "8.8.4.4"}, headers=headers)
    assert response.status_code == status
    assert translator(Language.EN)("error.busy") in unescape(response.text)
    assert ">\n8.8.4.4</textarea>" in response.text and 'id="agents-expression" ' not in response.text


@pytest.mark.parametrize("plan", list(Plan))
def test_the_login_limit_follows_the_chosen_plan(ui, host, plan):
    text = translator(Language.EN)
    part = ui.get(f"{URL}?plan={plan}", headers=LIVE).text
    assert "<html" not in part and " open>" in part
    for html in (part, page(ui, query=f"?plan={plan}")):
        assert code(html, "limit") == login_limit(plan, HOST)
        assert text(f"waf.limit.{plan}.means") in unescape(html)
        (chosen,) = [a["id"] for a in Document(html).tags("a") if a.get("id", "").startswith("plan-") and "aria-current" in a]
        assert chosen == f"plan-{plan}"
    assert code(page(ui, query="?plan=nope"), "limit") == login_limit(Plan.FREE, HOST)
