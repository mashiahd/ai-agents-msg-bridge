"""The bar and the page about a newer version, and the list of what is set up."""

import asyncio
import json
import time
from html import unescape
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from test_admin_ui import Document, build_client

from app import create_app
from functions import funcs_releases
from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_releases import clean_notes
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, save_setting
from functions.funcs_version import VERSION
from integrations.integration_github import REPOSITORY, fetch_latest_tag, version_parts

ROOT = Path(__file__).parents[1]
HOSTILE = "<script>alert(1)</script>"
NOTES = [
    {"version": "v9.1.0", "he": ["חדש מאוד"], "en": ["Very new", HOSTILE]}, {"version": "v9.0.0", "he": ["חדש"], "en": ["New"]},
    {"version": "v0.1.0", "he": ["ישן"], "en": ["Old"]},
]  # fmt: skip


class GitHub:
    """Answers like GitHub. `tags` and `notes` can be a status, an error or the content."""

    def __init__(self, tags=("v9.0.0", "v9.1.0", "v0.2.0", "nightly"), notes=NOTES):
        self.tags = [{"name": name} for name in tags] if isinstance(tags, tuple) else tags
        self.notes, self.asked = notes, []

    def __call__(self, request):
        self.asked.append((str(request.url), dict(request.headers), request.content))
        answer = self.tags if request.url.host == "api.github.com" else self.notes
        if isinstance(answer, type):
            raise answer("no", request=request)
        return httpx2.Response(answer) if isinstance(answer, int) else httpx2.Response(200, json=answer)


@pytest.fixture
def hub(settings, database):
    """Run the real app against an invented GitHub."""
    clients = []

    def start(github):
        client = TestClient(create_app(settings, http_transport=httpx2.MockTransport(github)), base_url="http://127.0.0.1:8000", follow_redirects=False)
        client.__enter__()
        clients.append(client)
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def check(client):
    return client.post("/admin/update/check", headers={"Sec-Fetch-Site": "same-origin"})


def bar(client, path="/admin/home"):
    return 'data-testid="update-bar"' in client.get(path).text


def test_the_notes_of_this_version_are_written():
    """A release without them would show an empty page to everybody who updates."""
    notes = json.loads((ROOT / "releases.json").read_text(encoding="utf-8"))
    assert notes[0]["version"] == f"v{VERSION}"
    assert [item["version"] for item in notes] == sorted((item["version"] for item in notes), key=version_parts, reverse=True)
    assert all(item[name] and all(len(line) <= funcs_releases.MAX_LINE for line in item[name]) for item in notes for name in ("he", "en"))
    assert f"v{VERSION}" in (ROOT / "README.md").read_text(encoding="utf-8")


def test_a_new_version_is_told_on_every_page_and_explained(hub, settings):
    client = hub(GitHub())
    assert not bar(client)
    assert check(client).headers["location"] == "/admin/update?done=update_checked"
    assert bar(client) and bar(client, "/admin/whatsapp/chats") and not bar(client, "/admin/update")
    html = client.get("/admin/update").text
    assert f"sudo {ROOT}/deploy/deploy.sh v9.1.0</pre>" in html
    assert html.index("v9.1.0</bdi></h3>") < html.index("v9.0.0</bdi></h3>") and "Old" not in html
    assert "<script>alert" not in html and HOSTILE in unescape(html)
    hebrew = unescape(client.get("/admin/update", headers={"cookie": "lang=he"}).text)
    assert "חדש מאוד" in hebrew and "Very new" not in hebrew
    for step in ("backup", "files", "libraries", "database", "restart", "check"):
        assert translator(Language.EN)(f"update.happens.{step}") in html


def test_the_bar_is_there_right_after_a_restart(hub):
    check(hub(GitHub()))
    github = GitHub()
    assert bar(hub(github)) and github.asked == []


def test_hiding_lasts_until_the_next_version(hub):
    github = GitHub()
    client = hub(github)
    check(client)
    client.post("/admin/update/hide", headers={"Sec-Fetch-Site": "same-origin"})
    assert not bar(client) and "v9.1.0" in client.get("/admin/update").text
    github.tags.append({"name": "v9.2.0"})
    check(client)
    assert bar(client)


@pytest.mark.parametrize("tags", [(f"v{VERSION}",), ("v0.0.1",)])
def test_the_newest_version_has_nothing_to_tell(hub, tags):
    client = hub(GitHub(tags))
    check(client)
    assert not bar(client) and 'data-testid="up-to-date"' in client.get("/admin/update").text


@pytest.mark.parametrize("tags", [404, 403, 500, httpx2.ConnectError, [], {}, [{"name": 5}, 5, {"name": "v1.2.3; rm -rf /"}]])
def test_no_answer_changes_nothing(hub, tags):
    client = hub(GitHub(tags))
    response = check(client)
    assert response.status_code == 502 and translator(Language.EN)("update.unreachable") in response.text
    assert not bar(client)


@pytest.mark.parametrize("notes", [404, httpx2.ReadTimeout, {}, "x", [5, {"version": 5}, {"version": "v9.1.0", "he": [], "en": ["x"]}]])
def test_a_version_without_notes_can_still_be_installed(hub, notes):
    client = hub(GitHub(notes=notes))
    check(client)
    html = client.get("/admin/update").text
    assert translator(Language.EN)("update.no_notes") in html and "deploy.sh v9.1.0" in html


def test_notes_from_the_network_are_cut_to_size():
    long = [{"version": f"v8.{n}.0", "he": ["x" * 999] * 50, "en": ["a\n b"] * 50, "url": "https://evil.test"} for n in range(99)]
    kept = clean_notes(long, "v8.50.0")
    assert len(kept) == funcs_releases.MAX_VERSIONS and kept[0]["version"] == "v8.50.0"
    assert set(kept[0]) == {"version", "he", "en"} and len(kept[0]["he"]) == funcs_releases.MAX_LINES and kept[0]["en"][0] == "a b"
    assert len(json.dumps(kept, ensure_ascii=False)) > 60_000  # too much for the setting: see the next test


def test_too_many_notes_do_not_stop_the_news(hub):
    client = hub(GitHub(("v8.50.0",), [{"version": f"v8.{n}.0", "he": ["x" * 300] * 12, "en": ["x" * 300] * 12} for n in range(51)]))
    assert check(client).status_code == 303 and bar(client)


def test_nothing_about_this_server_is_sent(hub):
    github = GitHub()
    check(hub(github))
    assert [url for url, _, _ in github.asked] == [
        f"https://api.github.com/repos/{REPOSITORY}/tags?per_page=100", f"https://raw.githubusercontent.com/{REPOSITORY}/v9.1.0/releases.json",
    ]  # fmt: skip
    for _, headers, content in github.asked:
        assert content == b"" and "authorization" not in headers and VERSION not in str(headers) and "127.0.0.1" not in str(headers)


def test_versions_compare_as_numbers():
    async def newest():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(GitHub(("v1.9.0", "v1.10.0", "v1.2.30")))) as client:
            return await fetch_latest_tag(client)

    assert asyncio.run(newest()) == "v1.10.0"


def test_it_asks_once_a_day(hub):
    github = GitHub()
    client = hub(github)
    checker = client.app.state.releases
    for hours, asked in ((0, 2), (1, 2), (23, 2), (25, 4)):  # two files each time
        checker._clock = lambda hours=hours: time.time() + hours * 3600
        client.portal.call(checker.tick)
        assert len(github.asked) == asked


# --- what is set up


@pytest.fixture
def ui(settings, database):
    with build_client(settings) as client:
        yield client


def setup_of(ui):
    marks = [a["data-testid"] for _, a, _ in Document(ui.get("/admin/system").text).elements if a.get("data-testid", "").startswith("setup-")]
    return {mark.split("-")[1]: mark.split("-")[2] for mark in marks}


def test_an_empty_installation_lists_what_is_missing(ui):
    assert setup_of(ui) == dict.fromkeys(("address", "whatsapp", "telegram", "agent", "otp", "backup", "alerts"), "missing")
    links = {a.get("href") for a in Document(ui.get("/admin/system").text).tags("a")}
    assert {"/admin/address", "/admin/whatsapp/provider", "/admin/agents", "/admin/security#otp", "/admin/backups", "/admin/notifications"} <= links


def test_what_is_set_up_is_marked(ui, write_engine, settings):
    box = SecretBox(settings.fernet_key)
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PUBLIC_HOST, "hub.example.com", 1)
        save_setting(connection, SettingName.BACKUP_DOWNLOADED_AT, "5", 1)
        for name in (SecretName.GREENAPI_WEBHOOK_SECRET, SecretName.BACKUP_PASSPHRASE, SecretName.PUSHOVER_USER, SecretName.PUSHOVER_TOKEN):
            save_secret(connection, box, name, "a-secret-123456", 1)
    found = setup_of(ui)
    assert {name for name, state in found.items() if state == "done"} == {"address", "whatsapp", "backup", "alerts"}
