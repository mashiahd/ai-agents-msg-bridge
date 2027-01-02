"""The Login & security and Address screens, and the account command."""

import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from urllib.parse import quote

import httpx2
import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from test_admin_ui import Document
from test_login import OURS, Browser, set_password
from waiting import wait_for

from functions import funcs_account, funcs_account_cli
from functions.funcs_account import is_password, login_lock, open_session, read_account, read_login
from functions.funcs_crypto import SecretBox
from functions.funcs_i18n import Language, translator
from functions.funcs_secrets import SecretName, read_secret
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_writer import QueueFull
from integrations.integration_cloudflare import SHIPPED_RANGES
from models.tables import admin_account, admin_addresses, admin_sessions

pytest_plugins = ["test_login"]
SECURITY, ADDRESS = "/admin/security", "/admin/address"
TEXT = translator(Language.EN)


@pytest.fixture
def admin(browser):
    assert browser.password().status_code == 303
    return browser


def key_on(page):
    return Document(page).texts[Document(page).texts.index(TEXT("security.otp.by_hand")) + 1]


def turn_on(admin):
    page = admin.post(f"{SECURITY}/otp/start", {"password": ADMIN[1]}).text
    secret = key_on(page)
    code = funcs_account._code(secret, int(time.time()) // 30)
    return page, secret, admin.post(f"{SECURITY}/otp/confirm", {"code": code})


def codes_on(html):
    return re.findall(r"^\d{4} \d{4} \d{4}$", html, re.M)


def test_turning_the_second_step_on_and_off(app, admin, read_engine):
    other = Browser(app, "203.0.113.8")
    other.password()
    page, secret, done = turn_on(admin)
    assert '<svg class="qr"' in page and len(secret) == 32
    assert done.status_code == 200 and len(codes_on(done.text)) == 8
    shown = admin.get(SECURITY).text
    assert TEXT("security.otp.on") in shown and secret not in shown and '<svg class="qr"' not in shown
    assert other.get().status_code == 303  # everybody else has to come back with a code
    assert other.password().headers["location"].startswith("/admin/login")
    assert admin.post(f"{SECURITY}/otp/stop", {"password": "wrong-password-1"}).status_code == 422
    assert TEXT("security.otp.on") in admin.get(SECURITY).text
    assert admin.post(f"{SECURITY}/otp/stop", {"password": ADMIN[1]}).headers["location"].endswith("otp_off")
    with read_engine.connect() as connection:
        assert read_account(connection).otp_enabled_at is None


def test_a_wrong_first_code_turns_nothing_on(admin, read_engine):
    page = admin.post(f"{SECURITY}/otp/start", {"password": ADMIN[1]}).text
    again = admin.post(f"{SECURITY}/otp/confirm", {"code": "12345"})
    assert again.status_code == 422 and key_on(again.text) == key_on(page)  # the same QR code, no new scan
    with read_engine.connect() as connection:
        assert read_account(connection).otp_enabled_at is None


def test_the_second_step_needs_the_password(admin, read_engine):
    """Somebody at an open browser must not lock the owner out."""
    refused = admin.post(f"{SECURITY}/otp/start", {"password": "wrong-password-1"})
    assert refused.status_code == 422 and '<svg class="qr"' not in refused.text
    with read_engine.connect() as connection:
        assert read_account(connection).otp_enabled_at is None


def test_only_the_browser_that_started_sees_the_secret(app, admin, read_engine):
    """An abandoned setup must not hand the secret to somebody else who is logged in."""
    secret = key_on(admin.post(f"{SECURITY}/otp/start", {"password": ADMIN[1]}).text)
    thief = Browser(app, "203.0.113.8")
    thief.password()
    for code in ("000000", funcs_account._code(secret, int(time.time()) // 30)):
        answer = thief.post(f"{SECURITY}/otp/confirm", {"code": code})
        assert answer.status_code == 303 and secret not in answer.text and "otp_on" not in answer.headers["location"]
    with read_engine.connect() as connection:
        assert read_account(connection).otp_enabled_at is None
    app.state.login.ticks = lambda: time.monotonic() + 601  # and it does not wait forever
    late = admin.post(f"{SECURITY}/otp/confirm", {"code": funcs_account._code(secret, int(time.time()) // 30)})
    assert late.headers["location"] == SECURITY


def test_an_active_second_step_is_not_replaced(admin, prod, read_engine):
    _, secret, _ = turn_on(admin)
    assert admin.post(f"{SECURITY}/otp/start", {"password": ADMIN[1]}).status_code == 303
    with read_engine.connect() as connection:
        assert read_secret(connection, SecretBox(prod.fernet_key), SecretName.ADMIN_OTP) == secret
        assert read_account(connection).otp_enabled_at is not None


def test_who_is_logged_in(app, admin):
    other = Browser(app, "203.0.113.8")
    other.password()
    page = admin.get(SECURITY).text
    assert "203.0.113.8" in page and "198.51.100.7" in page and "TestBrowser/1" in page
    assert page.count(TEXT("security.sessions.this")) == 1
    assert admin.post(f"{SECURITY}/others").status_code == 303
    assert other.get().status_code == 303 and admin.get().status_code == 200
    assert "203.0.113.8" not in admin.get(SECURITY).text


def test_a_hostile_browser_name_is_only_text(admin, write_engine):
    with write_engine.begin() as connection:
        open_session(connection, "203.0.113.8", "<script>alert(1)</script>" + "x" * 500, int(time.time()))
        assert max(map(len, connection.scalars(select(admin_sessions.c.user_agent)))) == 200
    assert "<script>alert" not in admin.get(SECURITY).text


NGINX = {"port": "443", "verify": "on", "cloudflare": "off"}


def test_the_address_works_at_once(app, admin, read_engine, prod):
    page = admin.get(ADDRESS).text
    assert "https://192.0.2.1:8000" in page and "proxy_pass" not in page  # the questions come first
    form = {"public_host": " Hub.Example.com ", "proxy_addresses": "192.0.2.10, 10.0.0.9"}
    assert admin.post(ADDRESS, form).headers["location"] == f"{ADDRESS}?done=saved"
    assert app.state.proxies == ("192.0.2.10", "10.0.0.9")
    page = admin.get(ADDRESS).text
    texts = Document(page).texts
    assert "https://hub.example.com" in texts and "192.0.2.10, 10.0.0.9" in texts  # what is in use, as text
    assert "proxy_pass" not in page
    assert admin.post(f"{ADDRESS}/nginx", NGINX).headers["location"] == f"{ADDRESS}?done=nginx_ready#nginx-title"
    page = unescape(admin.get(ADDRESS).text)
    assert "server_name hub.example.com;" in page and "proxy_pass https://192.0.2.1:8000;" in page
    zone = re.search(r"zone=(hub_example_com_\w+_login):1m", page)[1]
    assert f"limit_req zone={zone} burst" in page
    admin.post(ADDRESS, {"public_host": "", "proxy_addresses": "192.0.2.10"})
    with read_engine.connect() as connection:
        assert SettingName.PUBLIC_HOST not in read_settings(connection)
    page = unescape(admin.get(ADDRESS).text)
    assert "return 421" not in page and "<public host name>" not in page


@pytest.mark.parametrize(
    ("change", "status"),
    [({"port": "8443", "cloudflare": "on"}, 303), ({"port": "9443", "cloudflare": "on"}, 422), ({"port": "9443"}, 303),
     ({"port": "0"}, 422), ({"port": "65536"}, 422), ({"port": "443;"}, 422), ({"verify": "off"}, 303)],
)  # fmt: skip
def test_the_answers_make_the_file(admin, change, status):
    admin.post(ADDRESS, {"public_host": "hub.example.com", "proxy_addresses": "192.0.2.10"})
    answer = admin.post(f"{ADDRESS}/nginx", NGINX | change)
    assert answer.status_code == status
    raw = admin.get(ADDRESS).text
    page = unescape(raw)
    if status == 422:
        assert 'id="port-error"' in answer.text and "proxy_pass" not in page
        return
    chosen = NGINX | change
    assert f"listen {chosen['port']} ssl;" in page
    assert ("proxy_ssl_name" in page) == (chosen["verify"] == "on")
    assert ("set_real_ip_from 173.245.48.0/20;" in page) == (chosen["cloudflare"] == "on")
    checked = {tag["id"] for tag in Document(raw).tags("input") if "checked" in tag}
    assert checked == {f"verify-{chosen['verify']}", f"cloudflare-{chosen['cloudflare']}"}


def test_the_list_of_cloudflare_is_fetched_when_asked(app, admin, monkeypatch):
    answers = ["\n".join(SHIPPED_RANGES), "\n".join((*SHIPPED_RANGES, "198.18.0.0/15")), "broken", "\n".join((*SHIPPED_RANGES[1:], "8.8.8.0/24"))]
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx2.Response(200, text=answers[len(asked) - 1])

    monkeypatch.setattr(app.state, "http_client", httpx2.AsyncClient(transport=httpx2.MockTransport(answer)))
    admin.post(f"{ADDRESS}/nginx", NGINX | {"cloudflare": "on"})
    assert asked == []  # never by itself
    for result in ("ranges_same", "ranges_failed", "ranges_failed", "ranges_new"):
        assert admin.post(f"{ADDRESS}/cloudflare").headers["location"] == f"{ADDRESS}?done={result}#nginx-title"
    page = admin.get(ADDRESS).text
    assert "set_real_ip_from 8.8.8.0/24;" in page and "173.245.48.0/20" not in page
    assert set(asked) == {"https://www.cloudflare.com/ips-v4/"}


def test_a_restore_is_better_from_inside(admin):
    page = admin.get("/admin/backups").text
    assert 'data-testid="restore-inside"' in page and 'href="https://192.0.2.1:8000/admin/backups#restore"' in page
    assert f'data-max-bytes="{99 * 1024**2}"' in page


@pytest.mark.parametrize(
    ("field", "value"),
    [("public_host", "https://hub.example.com"), ("public_host", "hub;return 200"), ("public_host", "a.b\nevil"),
     ("proxy_addresses", "10.0.0.0/8"), ("proxy_addresses", "nginx.local")],
)  # fmt: skip
def test_a_wrong_address_saves_nothing(app, admin, read_engine, field, value):
    good = {"public_host": "hub.example.com", "proxy_addresses": "10.0.0.9"}
    answer = admin.post(ADDRESS, good | {field: value})
    assert answer.status_code == 422 and f'id="{field}-error"' in answer.text
    with read_engine.connect() as connection:
        assert SettingName.PUBLIC_HOST not in read_settings(connection)
    assert app.state.proxies == ("192.0.2.10",)


def test_an_unknown_proxy_is_offered(app, admin):
    app.state.unknown_proxy = "10.0.0.77"
    assert "10.0.0.77" in admin.get(ADDRESS).text
    admin.post(ADDRESS, {"proxy_addresses": "192.0.2.10 10.0.0.77"})
    assert TEXT("address.unknown_proxy").partition("{")[0] not in admin.get(ADDRESS).text


def test_a_stranger_cannot_suggest_himself_as_a_proxy(app, admin):
    stranger = TestClient(app, base_url="https://hub.example", client=("203.0.113.66", 1), follow_redirects=False)
    stranger.portal = app.state.portal
    for path in ("/healthz", SECURITY, "/admin/login"):
        stranger.get(path, headers={"X-Forwarded-For": "198.51.100.7"})
    assert app.state.unknown_proxy is None
    stranger.cookies.update(dict(admin.http.cookies))  # the admin, through a proxy that is not listed yet
    stranger.get(ADDRESS, headers={"X-Forwarded-For": "198.51.100.7"})
    assert app.state.unknown_proxy == "203.0.113.66"


def test_other_sites_cannot_change_anything(admin):
    for path in (f"{SECURITY}/otp/start", f"{SECURITY}/otp/stop", f"{SECURITY}/others", ADDRESS, f"{ADDRESS}/certificate"):
        assert admin.http.post(path, data={}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert OURS["Origin"] == "https://hub.example"


# --- the command on the server


@pytest.fixture
def command(prod, monkeypatch, capsys):
    """Run the account command on the test database."""
    monkeypatch.setattr(funcs_account_cli, "load_dotenv", lambda _: None)
    values = (prod.backup_dir, prod.database_path, prod.fernet_key)
    monkeypatch.setattr(funcs_account_cli, "load_backup_settings", lambda *_: values)
    monkeypatch.setattr(funcs_account_cli, "_terminal", lambda _: sys.stdout)

    def run(*args, typed=None):
        monkeypatch.setattr(sys, "argv", ["cli", *args])
        if typed is not None:
            answers = iter(typed)
            monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
            monkeypatch.setattr(funcs_account_cli.getpass, "getpass", lambda _: next(answers))
        try:
            funcs_account_cli.main()
            status = 0
        except SystemExit as end:
            status = end.code
        return status, capsys.readouterr().out

    return run


def login_of(engine):
    with engine.connect() as connection:
        return read_login(connection)


def test_the_first_account(command, write_engine, prod):
    with write_engine.begin() as connection:
        connection.execute(admin_account.delete())
    assert command("exists")[0] == 1
    status, shown = command("create", "--username", "Dana")
    password = next(line.split()[1] for line in shown.splitlines() if "Password" in line)
    name, hashed, _ = login_of(write_engine)
    assert status == 0 and name == "dana" and is_password(password, hashed)
    with write_engine.connect() as connection:
        passphrase = read_secret(connection, SecretBox(prod.fernet_key), SecretName.BACKUP_PASSPHRASE)
    assert passphrase in shown and command("exists")[0] == 0
    again = command("create", "--username", "eve")[1]
    assert password not in again and login_of(write_engine)[:2] == (name, hashed)


def test_changing_the_password_on_the_server(command, browser, write_engine):
    browser.password()
    status, shown = command("password", typed=["my-own-new-password", "my-own-new-password"])
    assert status == 0 and "my-own-new-password" not in shown
    assert browser.get().status_code == 303  # the running app knows at once
    assert browser.password(password="my-own-new-password").status_code == 303


def test_messages_are_stored_while_the_admin_is_typing(command, write_engine, monkeypatch):
    """The database must not be locked while a person thinks about a password."""
    typed = iter(["my-own-new-password", "my-own-new-password"])

    def ask(_):
        with write_engine.begin() as connection:  # what the running app does with a new message
            open_session(connection, "10.0.0.1", "somebody", 1)
        return next(typed)

    command("exists")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr(funcs_account_cli.getpass, "getpass", ask)
    monkeypatch.setattr(sys, "argv", ["cli", "password"])
    funcs_account_cli.main()
    assert is_password("my-own-new-password", login_of(write_engine)[1])


def test_the_change_waits_for_a_restore(command, prod, write_engine):
    """A restore writes the login back. A change in the middle would be lost without a word."""
    before = login_of(write_engine)
    with login_lock(prod.database_path):
        waits = threading.Thread(target=command, args=("password",), kwargs={"typed": ["a-new-password-3"] * 2})
        waits.start()
        time.sleep(0.4)
        assert login_of(write_engine) == before
    waits.join(10)
    assert is_password("a-new-password-3", login_of(write_engine)[1])


def test_without_a_terminal_nothing_is_made(command, monkeypatch, write_engine):
    monkeypatch.undo()
    monkeypatch.setattr(funcs_account_cli, "open", lambda *_, **__: (_ for _ in ()).throw(OSError()), raising=False)
    with pytest.raises(funcs_account_cli.AccountError, match="terminal"):
        funcs_account_cli._terminal(may_print=False)
    assert funcs_account_cli._terminal(may_print=True) is sys.stdout


def test_an_empty_answer_makes_a_strong_password(command, write_engine):
    shown = command("password", "--username", "dana", typed=[""])[1]
    password = next(line.split()[1] for line in shown.splitlines() if "Password" in line)
    name, hashed, _ = login_of(write_engine)
    assert name == "dana" and is_password(password, hashed)


@pytest.mark.parametrize("typed", [["short", "short"], ["long-enough-one", "long-enough-two"]])
def test_a_bad_answer_changes_nothing(command, write_engine, typed):
    before = login_of(write_engine)
    status, _ = command("password", typed=typed)
    assert "Nothing was changed" in str(status) and login_of(write_engine) == before


def test_a_lost_phone(command, admin, read_engine):
    turn_on(admin)
    assert command("otp-off")[0] == 0
    with read_engine.connect() as connection:
        assert read_account(connection).otp_enabled_at is None


def test_a_password_is_never_a_command_line_option():
    """It would be in the shell history, and everybody on the server could see it."""
    help_text = subprocess.run(
        [sys.executable, "-m", "functions.funcs_account_cli", "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "--username" in help_text and "--password" not in help_text


def test_the_password_change_beats_a_second_account(write_engine):
    with write_engine.begin() as connection:
        set_password(connection, "someone-else", "x" * 12, 3)
        assert len(connection.execute(select(admin_account)).all()) == 1


# --- the password again, the reminder, and logins from new addresses

SENSITIVE = [
    ("/admin/agents", {"name": "My agent <b>", "slug": "mine", "platforms": ["whatsapp", "telegram"], "max_messages": "9"}),
    ("/admin/agents/7/rotate", {}), ("/admin/backups/passphrase", {}), (f"{SECURITY}/otp/codes", {}),
    ("/admin/address", {"public_host": "hub.example.org", "proxy_addresses": "10.0.0.2"}), ("/admin/address/certificate", {}),
]  # fmt: skip


def late(app):
    """The password was given, but too long ago."""
    app.state.login.ticks = lambda: time.monotonic() + 601


def asked_form(html):
    """Return where the password page sends, and everything it carries along."""
    document = Document(html)
    (form,) = [tag for tag in document.tags("form") if tag.get("data-testid") == "confirm"]
    fields = {}
    for tag in document.tags("input"):
        if tag.get("data-carried") is not None:
            fields.setdefault(tag["name"], []).append(tag["value"])
    return form["action"], fields


@pytest.mark.parametrize(("path", "typed"), SENSITIVE)
def test_an_open_browser_is_not_enough_and_nothing_typed_is_lost(app, admin, path, typed):
    late(app)
    asked = admin.post(path, typed)
    action, carried = asked_form(asked.text)
    assert (asked.status_code, action) == (403, path)
    assert carried == {name: value if isinstance(value, list) else [value] for name, value in typed.items()}
    wrong = admin.post(action, carried | {"confirm_password": "wrong-password-1"})
    assert wrong.status_code == 422 and asked_form(wrong.text) == (action, carried)
    assert "wrong-password-1" not in wrong.text
    done = admin.post(action, carried | {"confirm_password": ADMIN[1]})
    assert done.status_code not in (403, 422) and ADMIN[1] not in done.text
    assert 'data-testid="confirm"' not in admin.post(path, typed).text  # and not asked again for a while


def test_an_address_is_stored_after_the_password(app, admin, read_engine):
    late(app)
    typed = {"public_host": "hub.example.org", "proxy_addresses": "10.0.0.2"}
    action, carried = asked_form(admin.post(ADDRESS, typed).text)
    with read_engine.connect() as connection:
        assert SettingName.PUBLIC_HOST not in read_settings(connection)
    done = admin.post(action, carried | {"confirm_password": ADMIN[1]})
    assert done.headers["location"] == f"{ADDRESS}?done=saved"
    with read_engine.connect() as connection:
        assert read_settings(connection)[SettingName.PUBLIC_HOST] == "hub.example.org"


def test_a_restore_asks_inside_its_own_form(app, admin):
    """A browser cannot carry a chosen file to another page, and the backup passphrase must not be in one."""
    late(app)
    assert 'name="confirm_password"' in admin.get("/admin/backups").text
    typed = {"backup": "x", "passphrase": "the-secret-words", "understood": "on"}
    for password, status in ((None, 403), ("wrong-password-1", 422)):
        answer = admin.post("/admin/backups/restore", typed | ({"confirm_password": password} if password else {}))
        assert answer.status_code == status and 'id="confirm_password-error"' in answer.text
        assert "the-secret-words" not in answer.text
    answer = admin.post("/admin/backups/restore", typed | {"confirm_password": ADMIN[1]})
    assert "no longer in the list" in answer.text
    assert 'name="confirm_password"' in admin.get("/admin/backups").text  # always: the 10 minutes can end while it is filled in


def test_a_download_goes_on_after_the_password(app, admin, prod):
    admin.post("/admin/backups/passphrase")
    assert admin.post("/admin/backups/create").status_code == 303
    name = re.search(r"backups/([^/\"]+)/download", admin.get("/admin/backups").text).group(1)
    late(app)
    asked = admin.get(f"/admin/backups/{name}/download").headers["location"]
    back = f"/admin/backups/{name}/download"
    assert asked == f"/admin/confirm?back={quote(back, safe='')}"
    done = admin.post("/admin/confirm", {"password": ADMIN[1], "back": back}).headers["location"]
    assert done == f"/admin/backups?download={name}"
    assert f'content="0;url={back}"' in admin.get(done).text
    assert admin.get(back).status_code == 200
    for wrong in ("x", "../../etc", "https://evil.example"):
        assert "http-equiv" not in admin.http.get("/admin/backups", params={"download": wrong}).text


def test_a_page_to_open_asks_before_it_shows(app, admin):
    late(app)
    assert admin.get("/admin/agents/new").headers["location"] == "/admin/confirm?back=%2Fadmin%2Fagents%2Fnew"
    done = admin.post("/admin/confirm", {"password": ADMIN[1], "back": "/admin/agents/new"})
    assert done.headers["location"] == "/admin/agents/new" and admin.get("/admin/agents/new").status_code == 200


def test_the_password_counts_for_one_browser_only(app, admin):
    other = Browser(app, "203.0.113.8")
    other.password()
    app.state.login.ticks = lambda: time.monotonic() + 601
    admin.post("/admin/confirm", {"password": ADMIN[1], "back": "/admin/agents"})
    assert admin.get("/admin/agents/new").status_code == 200
    assert "confirm" in other.get("/admin/agents/new").headers["location"]


@pytest.mark.parametrize("back", ["https://evil.example", "//evil.example", "/admin/agents/../../x", "/login", "", "/admin/x?a=b"])
def test_the_password_page_leads_only_to_our_own_pages(admin, back):
    assert admin.post("/admin/confirm", {"password": ADMIN[1], "back": back}).headers["location"] == "/admin/home"
    assert "evil" not in admin.http.get("/admin/confirm", params={"back": back}).text


def test_the_reminder_goes_away_with_the_second_step(admin):
    assert 'data-testid="otp-missing"' in admin.get("/admin/agents").text
    assert 'data-testid="otp-missing"' not in admin.get(SECURITY).text
    turn_on(admin)
    assert 'data-testid="otp-missing"' not in admin.get("/admin/agents").text


def test_a_login_from_a_new_address_is_told_once(app, monkeypatch):
    sent = []

    async def send(alert):
        sent.append((alert.event_type, alert.message.partition("from ")[2].partition(",")[0]))
        return True

    monkeypatch.setattr(app.state.notifier, "send", send)
    Browser(app, "198.51.100.7").password()  # the first login ever is the admin's own
    Browser(app, "198.51.100.7").password()
    Browser(app, "203.0.113.8").password(password="wrong-password-1")
    Browser(app, "203.0.113.8").password()
    Browser(app, "203.0.113.8").password()
    Browser(app, "203.0.113.9").password()
    wait_for(lambda: len(sent) == 2)
    assert sent == [("login_new_address", "203.0.113.8"), ("login_new_address", "203.0.113.9")]


@pytest.mark.parametrize(("path", "form"), [("/admin/confirm", {"back": "/admin/agents"}), (f"{SECURITY}/otp/start", {}), (f"{SECURITY}/otp/stop", {})])
def test_guessing_inside_an_open_browser_ends_its_login(app, admin, path, form):
    """Also when every guess seems to come from another address."""
    other = Browser(app, "203.0.113.8")
    other.password()
    for number in range(4):
        answer = admin.post(path, form | {"password": "wrong-password-1"}, **{"X-Forwarded-For": f"198.51.100.{number + 20}"})
        assert answer.status_code == 422
    last = admin.post(path, form | {"password": "wrong-password-1"}, **{"X-Forwarded-For": "198.51.100.90"})
    assert (last.status_code, last.headers["location"]) == (303, "/admin/login?ended=1")
    assert TEXT("login.problem.ended") in unescape(admin.get(last.headers["location"]).text)
    assert admin.get().headers["location"].startswith("/admin/login")
    assert other.get().status_code == 200


def test_the_right_password_forgives_the_wrong_ones(admin):
    for password in ("wrong-password-1",) * 3 + (ADMIN[1],) + ("wrong-password-1",) * 3:
        admin.post("/admin/confirm", {"password": password, "back": "/admin/agents"})
    assert admin.get().status_code == 200


# --- recovery codes, for a lost phone


def test_a_recovery_code_works_once(app, admin, monkeypatch):
    sent = []

    async def send(alert):
        sent.append((alert.event_type, alert.message))
        return True

    monkeypatch.setattr(app.state.notifier, "send", send)
    codes = codes_on(turn_on(admin)[2].text)
    assert len(set(codes)) == 8
    other = Browser(app, "198.51.100.7")
    other.password()
    assert other.code(codes[0].replace(" ", "-")).headers["location"] == "/admin/home"
    assert other.get().status_code == 200
    again = Browser(app, "198.51.100.7")
    again.password()
    assert again.code(codes[0]).status_code == 403
    assert again.code(codes[1]).status_code == 303
    wait_for(lambda: len(sent) == 2)
    assert [event for event, _ in sent] == ["login_recovery_code"] * 2
    assert "7" in sent[0][1] and not any(code.replace(" ", "") in text.replace(" ", "") for code in codes for _, text in sent)
    page = admin.get(SECURITY).text
    assert TEXT("security.recovery.left").format(count=6) in page and not codes_on(page)


def test_new_recovery_codes_replace_the_old_ones(app, admin):
    old = codes_on(turn_on(admin)[2].text)
    late(app)
    assert not codes_on(admin.post(f"{SECURITY}/otp/codes").text)
    new = codes_on(admin.post(f"{SECURITY}/otp/codes", {"confirm_password": ADMIN[1]}).text)
    assert len(new) == 8 and not set(old) & set(new)
    other = Browser(app, "198.51.100.7")
    other.password()
    assert other.code(old[0]).status_code == 403
    assert other.code(new[0]).status_code == 303


def test_recovery_codes_need_an_active_second_step(admin, read_engine, prod):
    assert admin.post(f"{SECURITY}/otp/codes").headers["location"] == SECURITY
    turn_on(admin)
    admin.post(f"{SECURITY}/otp/stop", {"password": ADMIN[1]})
    with read_engine.connect() as connection:
        assert read_secret(connection, SecretBox(prod.fernet_key), SecretName.ADMIN_RECOVERY) is None


def test_the_last_recovery_code(admin, write_engine, prod):
    codes = codes_on(turn_on(admin)[2].text)
    box = SecretBox(prod.fernet_key)
    with write_engine.begin() as connection:
        assert all(funcs_account.check_otp(connection, box, code.replace(" ", ""), 1) for code in codes)
        assert funcs_account.count_recovery_codes(connection, box) == 0
        assert not funcs_account.check_otp(connection, box, codes[0].replace(" ", ""), 1)
    assert TEXT("security.recovery.none") in admin.get(SECURITY).text


def test_one_browser_can_be_logged_out(app, admin):
    first, second = Browser(app, "203.0.113.8"), Browser(app, "203.0.113.9")
    first.password()
    second.password()
    page = Document(admin.get(SECURITY).text)
    ends = [tag["value"] for tag in page.tags("input") if tag.get("name") == "session"]
    assert len(ends) == 2  # not for the browser that is looking
    with_address = admin.get(SECURITY).text
    target = re.search(r"203\.0\.113\.8.*?name=\"session\" value=\"([0-9a-f]{64})\"", with_address, re.S).group(1)
    assert admin.post(f"{SECURITY}/end", {"session": target}).headers["location"] == f"{SECURITY}?done=one_out"
    assert first.get().status_code == 303 and second.get().status_code == 200 and admin.get().status_code == 200
    for wrong in ("", "x", "0" * 64):
        assert admin.post(f"{SECURITY}/end", {"session": wrong}).status_code == 303


def test_wrong_passwords_at_the_same_moment(app, admin):
    with ThreadPoolExecutor(7) as pool:
        answers = list(pool.map(lambda _: admin.post("/admin/confirm", {"password": "wrong-password-1"}).status_code, range(7)))
    assert set(answers) <= {303, 422, 429} and admin.get().status_code == 303


def test_a_full_queue_does_not_forgive_wrong_passwords(app, admin, monkeypatch):
    async def full(*_):
        raise QueueFull

    for _ in range(4):
        admin.post("/admin/confirm", {"password": "wrong-password-1"})
    with monkeypatch.context() as patch:
        patch.setattr(app.state.write_queue, "execute", full)
        assert admin.post("/admin/confirm", {"password": "wrong-password-1"}).status_code == 429
    app.state.login._tries.clear()
    assert admin.post("/admin/confirm", {"password": "wrong-password-1"}).headers["location"] == "/admin/login?ended=1"


def test_a_restart_remembers_who_may_pass_a_crowd(app, write_engine):
    with write_engine.begin() as connection:
        connection.execute(insert(admin_addresses).values(address="198.51.100.7", last_login_at=1))
    app.state.login._waiting = 99
    assert Browser(app, "198.51.100.7").password().status_code == 303
    assert Browser(app, "203.0.113.8").password().status_code == 429


def test_the_message_of_an_agent_needs_the_password(app, admin):
    """It holds the key, so an open browser is not enough."""
    made = admin.post("/admin/agents", {"name": "Muse", "slug": "muse", "platforms": ["whatsapp"], "max_messages": "9"})
    way = made.headers["location"]
    assert "hub_" in admin.get(way).text
    late(app)
    asked = admin.get("/admin/agents/1/message")
    assert asked.headers["location"] == "/admin/confirm?back=%2Fadmin%2Fagents%2F1%2Fmessage"
    done = admin.post("/admin/confirm", {"password": ADMIN[1], "back": "/admin/agents/1/message"})
    shown = admin.get(done.headers["location"])
    assert "hub_" in shown.text and shown.headers["Cache-Control"] == "no-store"


# --- "do not remind me"

REMINDER = f"{SECURITY}/otp/reminder"
BANNER = 'data-testid="otp-missing"'


def reminder_choice(read_engine):
    with read_engine.connect() as connection:
        return read_settings(connection).get(SettingName.OTP_REMINDER)


def test_the_reminder_can_be_dismissed(admin, read_engine):
    page = Document(admin.get("/admin/agents").text)
    assert [form for form in page.tags("form") if form.get("action") == REMINDER and form["method"] == "post"]
    assert TEXT("shell.otp_dismiss") in page.texts
    done = admin.post(REMINDER, {"page": "agents"})
    assert (done.status_code, done.headers["location"]) == (303, "/admin/agents")
    assert reminder_choice(read_engine) == "off"
    assert BANNER not in admin.get("/admin/agents").text and BANNER not in admin.get("/admin/home").text
    assert TEXT("security.otp.off") in Document(admin.get(SECURITY).text).texts


@pytest.mark.parametrize("key", ["https://evil.example", "//evil.example", "/admin/agents", "nope", "", "agents\r\nX-Bad: 1"])
def test_dismissing_leads_only_to_our_own_pages(admin, key):
    assert admin.post(REMINDER, {"page": key}).headers["location"] == "/admin/home"


def test_a_full_queue_does_not_dismiss_the_reminder(app, admin, read_engine, monkeypatch):
    async def full(*_):
        raise QueueFull

    with monkeypatch.context() as patch:
        patch.setattr(app.state.write_queue, "execute", full)
        assert admin.post(REMINDER, {"page": "agents"}).status_code == 503
    assert reminder_choice(read_engine) is None


def test_the_reminder_returns_when_the_second_step_is_turned_off_again(admin, read_engine):
    admin.post(REMINDER, {"page": "agents"})
    turn_on(admin)
    assert reminder_choice(read_engine) is None
    admin.post(REMINDER, {"page": "agents"})  # an old page, still open
    admin.post(f"{SECURITY}/otp/stop", {"password": ADMIN[1]})
    assert reminder_choice(read_engine) is None and BANNER in admin.get("/admin/agents").text


def test_the_security_page_says_off_also_during_the_setup(admin):
    page = admin.post(f"{SECURITY}/otp/start", {"password": ADMIN[1]}).text
    assert TEXT("security.otp.off") in Document(page).texts
