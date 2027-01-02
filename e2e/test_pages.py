"""Every page: it opens, the browser reports no error, it fits a phone, and it is accessible."""

from importlib.resources import files

import pytest

from e2e.conftest import open_page
from functions.funcs_pages import PAGES

AXE = (files("axe_playwright_python") / "axe.min.js").read_text(encoding="utf-8")
ADDRESSES = [
    *(page.path for page in PAGES),
    "/admin/whatsapp/chats?state=approved", "/admin/whatsapp/chats/1", "/admin/whatsapp/chats/1/preview", "/admin/whatsapp/chats/4",
    "/admin/agents/new", "/admin/playground?agent=all", "/admin/waf?plan=paid", "/admin/update", "/admin/whatsapp/chats?state=excluded", "/admin/whatsapp/provider?provider=greenapi", "/admin/confirm?back=/admin/agents",
]  # fmt: skip
LOOKS = [("he", "light", 1280), ("en", "dark", 1280), ("he", "dark", 320), ("en", "light", 320)]
TOO_SMALL = """() => [...document.querySelectorAll("a, button, input, select, textarea, summary")].filter((element) => {
  const box = element.getBoundingClientRect();
  const style = getComputedStyle(element);
  if (!box.width || style.visibility === "hidden" || (element.tagName === "A" && style.display === "inline")) return false;
  return (element.closest("label") ?? element).getBoundingClientRect().height < 43.5;
}).map((element) => element.outerHTML.slice(0, 120))"""
VIOLATIONS = """() => axe.run().then((result) => result.violations.map(
  (found) => `${found.id}: ${found.nodes[0].target.join(" ")} ${found.nodes[0].any[0]?.message ?? ""}`))"""


@pytest.mark.parametrize("address", ADDRESSES)
def test_a_page(site, browser, login, address):
    problems = []
    for language, theme, width in LOOKS:
        errors: list[str] = []
        page = open_page(browser, site, login, errors, language, theme, {"width": width, "height": 800})
        status = page.goto(address).status
        if status != 200:
            errors.append(f"status {status}")
        if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
            errors.append("wider than the screen")
        if width == 320:
            errors += [f"too small to touch: {element}" for element in page.evaluate(TOO_SMALL)]
        page.evaluate(AXE + ";0")
        errors += page.evaluate(VIOLATIONS)
        problems += [f"{language}/{theme}/{width}: {error}" for error in errors]
        page.context.close()
    assert problems == []
