"""A real server for every file of tests, and a browser that is logged in."""

import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

from e2e.server import LATER, PASSWORD, USERNAME

ROOT = Path(__file__).resolve().parents[1]
ANY_CERTIFICATE = ssl._create_unverified_context()  # our own, made a moment ago
WIDE = {"width": 1280, "height": 900}


@dataclass(frozen=True)
class Site:
    """The running app."""

    url: str
    folder: Path

    def call(self, path: str, data: bytes | None = None, **headers: str) -> tuple[int, str]:
        """Call it like a program does."""
        names = {name.replace("_", "-"): value for name, value in headers.items()}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, data, names), context=ANY_CERTIFICATE) as answer:
                return answer.status, answer.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, ""

    def pass_time(self, seconds: int) -> None:
        """Move the clock of the login."""
        (self.folder / LATER).write_text(str(seconds))


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    folder = tmp_path_factory.mktemp("site")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with (folder / "output.txt").open("w") as output:
        server = subprocess.Popen([sys.executable, "-m", "e2e.server", str(folder), str(port)], cwd=ROOT, stdout=output, stderr=output)
    found = Site(f"https://127.0.0.1:{port}", folder)
    try:
        for _ in range(150):
            try:
                if found.call("/health")[0]:
                    break
            except OSError:
                assert server.poll() is None, (folder / "output.txt").read_text()[-2000:]
                time.sleep(0.2)
        yield found
    finally:
        server.terminate()
        server.wait(20)


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel=os.environ.get("E2E_CHANNEL", "chrome") or None)
        yield chrome
        chrome.close()


def log_in(browser: Browser, site: Site) -> dict:
    """Log in and return the cookies."""
    context = browser.new_context(ignore_https_errors=True, base_url=site.url)
    page = context.new_page()
    page.goto("/admin")
    page.fill("#username", USERNAME)
    page.fill("#password", PASSWORD)
    page.keyboard.press("Enter")
    page.wait_for_url("**/admin/home")
    state = context.storage_state()
    context.close()
    return state


@pytest.fixture(scope="module")
def login(site, browser) -> dict:
    """One login that every test shares. A test that logs out needs its own: log_in()."""
    return log_in(browser, site)


def open_page(browser: Browser, site: Site, login: dict, errors: list[str], language="he", theme="light", size=None) -> Page:
    """Open a tab that notes every error the browser reports."""
    context = browser.new_context(ignore_https_errors=True, base_url=site.url, storage_state=login, viewport=size or WIDE)
    context.set_default_timeout(10_000)
    context.grant_permissions(["clipboard-read", "clipboard-write"])
    context.add_cookies([{"name": name, "value": value, "url": site.url} for name, value in (("lang", language), ("theme", theme))])
    page = context.new_page()
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    return page


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """Remember on the test that it failed, so that its tab can leave a picture."""
    report = yield
    item.has_failed = report.when == "call" and report.failed
    return report


@pytest.fixture
def page(request, site, browser, login):
    """A tab in Hebrew. The test fails when the browser reported an error."""
    errors: list[str] = []
    tab = open_page(browser, site, login, errors)
    yield tab
    if getattr(request.node, "has_failed", False):
        picture = ROOT / "logs" / f"{request.node.name}.png"
        tab.screenshot(path=picture, full_page=True)
        print(f"the tab was at {tab.url}, picture: {picture}")
    tab.context.close()
    assert [error for error in errors if "status of 422" not in error] == []  # 422: a form that was refused on purpose
