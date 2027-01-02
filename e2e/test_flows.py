"""What the admin really does, by clicking, until the result is there."""

import json
import re
import time

from e2e.conftest import log_in, open_page
from e2e.server import HOST, PASSWORD, WEBHOOK_SECRET

SUBMIT = 'main form:not([action*="reminder"]) button[type=submit]'  # not the one of the OTP reminder


def clipboard(page) -> str:
    return page.evaluate("navigator.clipboard.readText()")


def copy(page, target: str) -> str:
    page.click(f'[data-copy="{target}"]')
    page.wait_for_selector(f"#{target}-copied:not(:empty)")
    return clipboard(page)


def note_loads(page) -> list[str]:
    """Collect every page load from now on."""
    loads: list[str] = []
    page.on("framenavigated", lambda frame: loads.append(frame.url))
    return loads


def send(site, text: str, number: int, group: str = "777@g.us") -> None:
    """Send a message the way the provider does."""
    message = {
        "key": {"id": f"real-{number}", "fromMe": False, "remoteJid": group, "participant": "555@lid"},
        "pushName": "Ronit", "messageBody": text, "message": {"conversation": text}, "messageTimestamp": int(time.time()),
    }  # fmt: skip
    body = {"event": "messages.upsert", "timestamp": int(time.time()), "data": {"messages": message}}
    status, _ = site.call(
        "/webhook/wasender", json.dumps(body).encode(), Content_Type="application/json", X_Webhook_Signature=WEBHOOK_SECRET
    )
    assert status == 200


def test_from_a_message_to_the_answer_of_an_agent(site, page):
    """A message comes in, the chat is approved, an agent is connected, and it reads the next message."""
    send(site, "before the approval", 1)
    for _ in range(50):
        page.goto("/admin/whatsapp/chats?kind=group")
        if page.locator("table.chats .button-primary").count():
            break
    page.locator("table.chats .button-primary").first.click()
    page.wait_for_selector("[data-testid=decided]")
    category = page.locator("[data-testid=decided]").inner_text()
    send(site, "after the approval", 2)

    page.goto("/admin/agents/new")
    page.fill("#name", "Helper")
    page.fill("#slug", "helper")
    page.check("#platforms-whatsapp")
    for box in page.locator("input[name=categories]").all():
        box.check()
    page.click(SUBMIT)
    page.wait_for_url("**/message?done=agent_created")
    message = copy(page, "message")
    key = re.search(r"hub_[\w-]+", message)[0]
    chats = json.loads(site.call("/api/chats", X_API_Key=key)[1])["chats"]
    assert category and len(chats) == 3
    texts = [site.call(f"/api/whatsapp/chats/{chat['alias']}/messages?days=1", X_API_Key=key)[1] for chat in chats]
    assert sum("after the approval" in text for text in texts) == 1
    assert not any("before the approval" in text for text in texts)

    # the key is shown again only after the password
    site.pass_time(601)
    page.goto("/admin/agents/1/message")
    assert "/admin/confirm" in page.url and key not in page.content()
    page.fill("#password", PASSWORD)
    page.keyboard.press("Enter")
    page.wait_for_url("**/agents/1/message")
    assert key in page.inner_text("#message")


def test_the_playground_shows_what_an_agent_gets(page):
    page.goto("/admin/playground?agent=all")
    loads = note_loads(page)
    assert not page.locator(".pick-range").first.is_visible()
    page.click("#run")
    page.wait_for_selector("#output .message")
    page.locator("[data-check-all]").first.click()
    assert page.locator(".pick-range").first.is_visible()
    page.locator("input[name^=limit]").first.fill("1")
    page.click("#run")
    page.wait_for_selector("[data-testid=answer]")
    first = page.locator("[data-testid=answer] [data-copy]").first
    first.click()
    page.wait_for_selector(".copied:not(:empty)")
    assert "Messages: 1/" in clipboard(page)
    assert loads == []


def test_firewall_rules_are_written_in_their_place(page):
    page.goto("/admin/waf")
    loads = note_loads(page)
    for rule, path in (("agents", "/api/"), ("webhooks", "/webhook/")):
        page.click(f"#{rule}-title")
        page.fill(f"#{rule}-networks", "8.8.8.8\n1.1.1.0/24")
        page.click(f"#{rule}-save")
        page.wait_for_selector(f"#{rule}-expression")
        assert copy(page, f"{rule}-expression") == (
            f'(starts_with(lower(http.host), "{HOST}") and starts_with(http.request.uri.path, "{path}") '
            "and not ip.src in {8.8.8.8 1.1.1.0/24})"
        )
    page.fill("#agents-networks", "10.0.0.1")
    page.click("#agents-save")
    page.wait_for_selector("#agents-networks-error")
    assert page.input_value("#agents-networks") == "10.0.0.1"
    page.click("#limit-title")
    page.click("#plan-paid")
    page.wait_for_selector("#plan-paid[aria-current]")
    assert HOST in page.inner_text("#limit-expression")
    assert loads == []


def test_the_otp_reminder_goes_away_everywhere(page):
    page.goto("/admin/telegram/connection")
    page.click("[data-testid=otp-missing] button")
    page.wait_for_selector("[data-testid=otp-missing]", state="detached")
    assert page.url.endswith("/admin/telegram/connection")
    page.goto("/admin/home")
    assert page.locator("[data-testid=otp-missing]").count() == 0


def test_the_list_keeps_its_search_after_a_decision(page):
    page.goto("/admin/whatsapp/chats?kind=private&q=Dana+%26")
    page.locator("table.chats .button-primary").first.click()
    page.wait_for_url("**decided=**")
    assert page.input_value("#q") == "Dana &"
    assert page.locator('.kinds [aria-current="true"]').inner_text() == "שיחות אישיות"


def test_the_background_is_kept(page):
    page.goto("/admin/context")
    page.fill("#rules", "ענה תמיד בעברית")
    page.click(SUBMIT)
    page.wait_for_url("**done=saved")
    page.goto("/admin/context")
    assert page.input_value("#rules") == "ענה תמיד בעברית"


def test_the_menu_of_a_phone(page):
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto("/admin/home")
    page.click("[data-testid=menu-open]")
    page.click("#drawer a[href='/admin/backups']")
    page.wait_for_url("**/admin/backups")


def test_logging_out_closes_everything(site, browser):
    page = open_page(browser, site, log_in(browser, site), [])
    page.goto("/admin/home")
    page.locator('form[action$="/logout"] button').first.click()
    page.wait_for_url("**/admin/login**")
    page.goto("/admin/agents")
    assert "/admin/login" in page.url
    page.context.close()


def test_setting_up_green_api_says_what_is_wrong(page):
    """Their server cannot be reached from a test, so this ends where the real call would begin."""
    page.goto("/admin/whatsapp/provider")
    page.click('a[href$="provider=greenapi"]')
    page.fill("#green-api_url", "https://evil.example.com")
    page.fill("#green-instance", "7103000001")
    page.fill("#green-token", "d75b3a66374942c5b3c019c698abc206")
    page.click('form[action$="/greenapi"] button')
    page.wait_for_selector("#green-api_url-error")
    assert page.input_value("#green-instance") == "7103000001" and page.input_value("#green-token") == ""
    page.fill("#green-api_url", "https://7103.api.greenapi.com")
    page.fill("#green-token", "d75b3a66374942c5b3c019c698abc206")
    page.click('form[action$="/greenapi"] button')
    page.wait_for_url("**done=green_saved")
    assert page.locator('form[action$="/greenapi/connect"] button').is_visible()
    assert "d75b3a66" not in page.content()


def test_a_group_gets_a_name_of_mine(page):
    page.goto("/admin/whatsapp/chats/2")
    page.fill("#custom_title", "המשפחה המורחבת")
    page.click('form[action$="/approve"] button[type=submit]')
    page.wait_for_url("**done=saved")
    assert page.inner_text("h1") == "המשפחה המורחבת"
    assert page.inner_text("[data-testid=own-title]") == "משפחה"
    page.goto("/admin/whatsapp/chats?state=approved")
    assert "המשפחה המורחבת" in page.inner_text("table.chats")


def test_chats_are_deleted_from_the_list(page):
    """A waiting one at once, an approved one after a question, and the rest together."""
    page.goto("/admin/telegram/chats?state=approved")
    page.click('[data-dialog-open^="forget-"]')
    page.click('dialog[open] form[action$="/forget"] button')
    page.wait_for_url("**done=forgotten")
    assert page.locator("[data-testid=chats-empty]").count() == 1

    page.goto("/admin/whatsapp/chats?kind=private&q=Dana")
    before = page.locator("table.chats tbody tr").count()
    page.locator('table.chats form[action$="/forget"] button').first.click()
    page.wait_for_url("**done=forgotten**")
    assert page.locator("table.chats tbody tr").count() == before - 1 and page.input_value("#q") == "Dana"
    page.click('[data-dialog-open="forget-all"]')
    page.click('dialog[open] form[action$="/forget-all"] button')
    page.wait_for_url("**done=forgotten_all")
    assert page.locator("[data-testid=chats-empty]").count() == 1


def test_the_bar_leads_to_the_way_to_update(page):
    page.goto("/admin/home")
    page.click("[data-testid=update-bar]")
    page.wait_for_url("**/admin/update")
    assert copy(page, "update-command").endswith("/deploy/deploy.sh v99.0.0")
    page.click('form[action$="/hide"] button')
    page.wait_for_url("**done=update_hidden")
    page.goto("/admin/home")
    assert page.locator("[data-testid=update-bar]").count() == 0


def test_a_waiting_group_shows_what_it_is_about(site, page):
    send(site, "the trip is on Monday", 50, group="888@g.us")
    for _ in range(50):
        page.goto("/admin/whatsapp/chats?kind=group")
        if page.locator("[data-testid=last-message]").count():
            break
    assert "the trip is on Monday" in page.inner_text("table.chats")
    page.locator('table.chats form[action$="/exclude"] button').first.click()
    page.wait_for_url("**decided=**")
    page.goto("/admin/whatsapp/chats?state=excluded")
    assert "the trip is on Monday" not in page.content()
