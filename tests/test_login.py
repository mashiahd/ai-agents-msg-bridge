"""The admin login: closed by default, slow for whoever guesses, and a second step that works once."""

import asyncio
import dataclasses
import time

import pytest
from conftest import ADMIN, PROXY
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from starlette.routing import Mount
from waiting import wait_for

from app import create_app
from functions import funcs_account, funcs_login
from functions.funcs_account import (
    AccountError, enable_otp, find_session, hash_password, is_password, matching_step, new_otp_secret, new_password,
    open_session, otp_link, prepare_login, store_login,
)  # fmt: skip
from functions.funcs_crypto import SecretBox
from functions.funcs_login import CODE_TRIES, FREE_TRIES
from functions.funcs_retention import purge_messages, truncate_wal
from models.tables import admin_account, admin_sessions, secrets

PAGE = "/admin/whatsapp/chats"
HOME = "/admin/home"
LOGIN = "/admin/login"
PUBLIC_PATHS = {"/healthz", "/webhook/wasender", "/webhook/greenapi", LOGIN, f"{LOGIN}/code", f"{LOGIN}/language"}  # change on purpose only
OURS = {"Origin": "https://hub.example"}
CALLER = "198.51.100.7"
DAY = 86_400


def set_password(connection, username, password, now):
    store_login(connection, prepare_login(username, password), now)


class Browser:
    """One browser behind the proxy, with its own cookies and address."""

    def __init__(self, app, address=CALLER):
        self.app = app
        self.http = TestClient(
            app, base_url="https://hub.example", follow_redirects=False, client=(PROXY, 1),
            headers={"X-Forwarded-For": address, "User-Agent": "TestBrowser/1"},
        )  # fmt: skip
        self.http.portal = app.state.portal

    def get(self, path=PAGE, **headers):
        return self.http.get(path, headers=headers)

    def post(self, path, data=None, **headers):
        return self.http.post(path, data=data or {}, headers=OURS | headers)

    def password(self, username=ADMIN[0], password=ADMIN[1], **more):
        return self.post(LOGIN, {"username": username, "password": password} | more)

    def code(self, code, **more):
        return self.post(f"{LOGIN}/code", {"code": code} | more)


@pytest.fixture
def app(prod):
    app = create_app(prod)
    with TestClient(app, base_url="https://hub.example", client=(PROXY, 1)) as running:
        app.state.portal = running.portal  # every browser must run in the loop of the app
        yield app


@pytest.fixture
def browser(app):
    return Browser(app)


@pytest.fixture
def clock(app):
    """A clock the test moves."""

    class Clock:
        now = float(int(time.time()) // 30 * 30)

        def __call__(self):
            return self.now

    app.state.login.clock = app.state.login.ticks = clock = Clock()
    return clock


@pytest.fixture
def otp(prod, write_engine):
    """Turn the second step on. Returns a function that gives the code of a moment."""
    box = SecretBox(prod.fernet_key)
    with write_engine.begin() as connection:
        secret = new_otp_secret()
        enable_otp(connection, box, secret, 0, 1)
    return lambda now: funcs_account._code(secret, int(now) // 30)


def all_routes(routes, prefix=""):
    for route in routes:
        if hasattr(route, "original_router"):
            yield from all_routes(route.original_router.routes, prefix + route.include_context.prefix)
        elif isinstance(route, Mount):
            continue  # static files are public
        else:
            yield prefix + route.path, route.methods


def test_the_right_password_opens_the_admin(browser):
    done = browser.password()
    assert (done.status_code, done.headers["location"]) == (303, HOME)
    cookie = done.headers.get_list("set-cookie")[0]
    assert cookie.startswith("__Host-session-8000=")
    assert all(flag in cookie for flag in ("HttpOnly", "Secure", "Path=/", "SameSite=lax")) and "Domain" not in cookie
    assert browser.get().status_code == 200


def test_every_route_is_closed_without_a_login(browser):
    routes = list(all_routes(browser.app.routes))
    assert len(routes) > 60
    for path, methods in routes:
        if path not in PUBLIC_PATHS:
            for method in methods:
                refused = browser.http.request(method, path, headers=OURS)
                if path.startswith("/api/"):  # agents have keys, not logins
                    assert refused.status_code == 401, f"{method} {path} is open"
                else:
                    assert (refused.status_code, refused.headers["location"].partition("?")[0]) == (303, LOGIN), path
    assert browser.get("/no/such/page").headers["location"] == LOGIN


def test_a_part_of_a_page_moves_the_whole_page_to_the_login(browser):
    answer = browser.get("/admin/telegram/connection/status", **{"HX-Request": "true"})
    assert (answer.status_code, answer.headers["HX-Redirect"]) == (401, LOGIN)


def test_after_the_login_the_wanted_page_opens(browser):
    wanted = browser.get("/admin/agents").headers["location"]
    assert wanted == f"{LOGIN}?page=agents" and 'name="page" value="agents"' in browser.get(wanted).text
    assert browser.password(page="agents").headers["location"] == "/admin/agents"


@pytest.mark.parametrize("page", ["https://evil.example", "//evil.example", "/admin/agents", "nope", '"><script>'])
def test_the_login_never_leads_somewhere_else(browser, page):
    assert "evil" not in browser.http.get(LOGIN, params={"page": page}).text
    assert "<script>" not in browser.http.get(LOGIN, params={"page": page}).text
    assert browser.password(page=page).headers["location"] == HOME


WRONG = {
    "password": ("noa", "wrong-password-1"), "username": ("dana", ADMIN[1]), "both": ("dana", "x"), "empty": ("", ""),
    "nul": ("noa\x00", ADMIN[1]), "case": ("noa", ADMIN[1].upper()), "spaces": ("noa", f" {ADMIN[1]} "),
}  # fmt: skip


@pytest.mark.parametrize("given", WRONG.values(), ids=WRONG)
def test_wrong_logins_all_look_the_same(browser, given):
    answer = browser.password(*given)
    assert answer.status_code == 403 and "The username or the password is wrong." in answer.text
    assert "set-cookie" not in answer.headers and browser.get().status_code == 303
    assert ADMIN[1] not in answer.text


def test_the_username_may_be_typed_with_capitals(browser):
    assert browser.password(" Noa ").status_code == 303


def test_guessing_gets_slower_and_slower(browser, clock):
    for _ in range(FREE_TRIES):
        assert browser.password(password="guess-guess-1").status_code == 403
    blocked = browser.password()  # also the right one has to wait, or waiting would tell something
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "61"
    clock.now += 61
    assert browser.password(password="guess-guess-1").status_code == 403
    assert int(browser.password().headers["Retry-After"]) == 121
    clock.now += 121
    assert browser.password().status_code == 303
    assert browser.password(password="guess-guess-1").status_code == 403  # and the count starts again


def test_waiting_has_a_longest_time(browser, clock):
    for _ in range(12):
        browser.password(password="guess-guess-1")
        clock.now += 1000
    browser.password(password="guess-guess-1")
    assert int(browser.password().headers["Retry-After"]) <= 901


def test_one_guesser_does_not_block_the_admin(app):
    guesser, admin = Browser(app, "203.0.113.9"), Browser(app)
    for _ in range(FREE_TRIES + 1):
        guesser.password(password="guess-guess-1")
    assert guesser.password().status_code == 429 and admin.password().status_code == 303


def test_a_guesser_cannot_pretend_to_be_many(app):
    """Everything left of what the proxy wrote is the caller's own invention."""
    for number in range(FREE_TRIES):
        Browser(app, f"10.0.0.{number}, {CALLER}").password(password="guess-guess-1")
    assert Browser(app, CALLER).password().status_code == 429


def test_one_home_with_ipv6_counts_once(app):
    for number in range(FREE_TRIES):
        Browser(app, f"2001:db8:1:2::{number + 1}").password(password="guess-guess-1")
    assert Browser(app, "2001:db8:1:2:ffff::1").password().status_code == 429
    assert Browser(app, "2001:db8:1:3::1").password().status_code == 303


def test_parallel_guesses_count_too(app, clock):
    login = app.state.login

    async def burst():
        tries = [login.give_password("noa", "guess-guess-1", "203.0.113.5", "") for _ in range(30)]
        return [error.reason for error in await asyncio.gather(*tries, return_exceptions=True)]

    reasons = app.state.portal.call(burst)
    assert reasons.count("wrong") <= FREE_TRIES and "wait" in reasons


def test_the_memory_of_guessers_is_limited(app, clock, monkeypatch):
    monkeypatch.setattr(funcs_login, "MAX_ADDRESSES", 20)
    for number in range(40):
        app.state.login._count_try(f"203.0.113.{number}")
    assert len(app.state.login._tries) == 20


def test_many_failures_send_one_alert(app, monkeypatch):
    sent = []

    async def send(alert):
        sent.append(alert)
        return True

    monkeypatch.setattr(app.state.notifier, "send", send)
    for number in range(25):
        Browser(app, f"203.0.113.{number}").password(password="guess-guess-1")
    wait_for(lambda: sent)
    assert [alert.event_type for alert in sent] == ["login_failures"]


@pytest.mark.parametrize("body", [b"x" * 5000, b"username=" + b"a" * 5000])
def test_a_large_body_is_refused(browser, body):
    answer = browser.http.post(LOGIN, content=body, headers=OURS | {"Content-Type": "application/x-www-form-urlencoded"})
    assert answer.status_code == 413


@pytest.mark.parametrize("body", [b"\xff\xfe", b"&".join(b"a=1" for _ in range(50)), b"%ff=%ff", b""])
def test_an_odd_body_never_crashes(browser, body):
    answer = browser.http.post(LOGIN, content=body, headers=OURS | {"Content-Type": "application/x-www-form-urlencoded"})
    assert answer.status_code in (400, 403)


@pytest.mark.parametrize("path", [LOGIN, f"{LOGIN}/code", f"{LOGIN}/language", "/admin/logout"])
def test_other_sites_cannot_use_the_login(browser, path):
    browser.password()
    refused = browser.http.post(path, data={}, headers={"Origin": "https://evil.example"})
    assert refused.status_code == 403 and refused.text == "Access denied"
    assert browser.get().status_code == 200


# --- sessions


def test_logging_out_ends_the_login_on_the_server(browser):
    browser.password()
    cookie = dict(browser.http.cookies)
    out = browser.post("/admin/logout")
    assert out.headers["location"] == LOGIN and browser.get().status_code == 303
    again = Browser(browser.app)
    again.http.cookies.update(cookie)  # a copy of the old cookie is worth nothing
    assert again.get().status_code == 303


def test_a_login_ends_by_itself(write_engine):
    with write_engine.begin() as connection:
        token = open_session(connection, CALLER, "x", 1000)
        assert find_session(connection, token, 1000 + DAY - 1) is not None
        assert find_session(connection, token, 1000 + DAY + 1) is None  # a day without use
        connection.execute(update(admin_sessions).values(last_seen_at=1000 + 14 * DAY))
        assert find_session(connection, token, 1000 + 14 * DAY + 1) is None  # two weeks in any case
        purge_messages(connection, (1000 + 15 * DAY) * 1000)
        assert connection.scalar(select(admin_sessions.c.token_hash)) is None


def test_using_the_pages_keeps_the_login_alive(browser, clock, read_engine):
    browser.password()
    for _ in range(3):
        clock.now += 20 * 3600
        assert browser.get().status_code == 200

        def noted():
            with read_engine.connect() as connection:
                return connection.scalar(select(admin_sessions.c.last_seen_at)) == int(clock.now)

        wait_for(noted)


@pytest.mark.parametrize("cookie", ["", "x", "x" * 5000, "é", "' OR 1=1 --"])
def test_made_up_cookies_open_nothing(browser, cookie):
    browser.password()
    other = Browser(browser.app)
    assert other.http.get(PAGE, headers={"Cookie": f"__Host-session-8000={cookie}".encode()}).status_code == 303


def test_the_database_holds_no_password_and_no_cookie(browser, prod, write_engine):
    browser.password()
    token = browser.http.cookies["__Host-session-8000"]
    truncate_wal(write_engine)
    raw = b"".join(path.read_bytes() for path in prod.database_path.parent.iterdir() if path.is_file())
    assert token.encode() not in raw and ADMIN[1].encode() not in raw


def test_the_log_says_who_and_when_but_never_what_was_typed(browser, prod):
    browser.password("noa", "typed-by-mistake-1")
    browser.password("my-real-password", "x")  # people type it into the wrong field
    browser.password()
    log = "".join(path.read_text() for path in prod.log_dir.iterdir())
    assert f"admin login refused: wrong, from {CALLER}" in log and f"admin logged in, from {CALLER}" in log
    for secret in ("typed-by-mistake", "my-real-password", ADMIN[1], browser.http.cookies["__Host-session-8000"]):
        assert secret not in log


def test_a_new_password_logs_everybody_out(browser, write_engine):
    browser.password()
    with write_engine.begin() as connection:
        set_password(connection, "noa", "another-password-2", 2)
    assert browser.get().status_code == 303
    assert browser.password().status_code == 403 and browser.password(password="another-password-2").status_code == 303


def test_two_instances_on_one_address_keep_their_own_cookies(prod):
    names = {funcs_login.session_cookie(dataclasses.replace(prod, port=port)) for port in (8000, 8001)}
    assert len(names) == 2


# --- the second step


def test_with_otp_the_password_alone_opens_nothing(browser, otp, clock):
    step = browser.password(page="agents")
    assert step.headers["location"] == f"{LOGIN}?page=agents" and browser.get().status_code == 303
    assert 'autocomplete="one-time-code"' in browser.get(step.headers["location"]).text
    done = browser.code(otp(clock.now), page="agents")
    assert (done.status_code, done.headers["location"]) == (303, "/admin/agents")
    assert browser.get().status_code == 200


def test_a_code_works_once(app, otp, clock):
    first, second = Browser(app), Browser(app)
    first.password()
    second.password()
    code = otp(clock.now)
    assert first.code(f"{code[:3]} {code[3:]}").status_code == 303  # as apps show it, with a space
    assert second.code(code).status_code == 403
    clock.now += 30
    assert second.code(otp(clock.now)).status_code == 303


@pytest.mark.parametrize(("seconds", "works"), [(-60, False), (-30, True), (0, True), (30, True), (60, False)])
def test_clocks_may_differ_a_little(browser, otp, clock, seconds, works):
    browser.password()
    assert (browser.code(otp(clock.now + seconds)).status_code == 303) is works


def test_a_code_without_a_password_is_nothing(browser, otp, clock):
    assert browser.code(otp(clock.now)).status_code == 403 and browser.get().status_code == 303


def test_wrong_codes_end_the_login(browser, otp, clock):
    browser.password()
    for _ in range(CODE_TRIES):
        assert browser.code("000000").status_code == 403
    assert browser.code(otp(clock.now)).status_code == 403  # the password is asked again
    assert browser.get().status_code == 303


def test_the_code_step_does_not_wait_forever(browser, otp, clock):
    browser.password()
    clock.now += 301
    assert browser.code(otp(clock.now)).status_code == 403


def test_codes_cannot_be_guessed_from_many_addresses(app, otp, clock, monkeypatch):
    """Somebody has the password. Six digits must still not be enough to try."""
    sent = []

    async def send(alert):
        sent.append(alert.event_type)
        return True

    monkeypatch.setattr(app.state.notifier, "send", send)
    answers = []
    for number in range(8):
        guesser = Browser(app, f"203.0.113.{number}")
        guesser.password()
        answers += [guesser.code("000000").status_code for _ in range(2)]
    assert answers.count(403) == 10 and answers.count(429) == 6
    wait_for(lambda: "login_codes" in sent)
    clock.now += 901
    admin = Browser(app)
    admin.password()
    assert admin.code(otp(clock.now)).status_code == 303


def test_a_password_change_between_the_steps_counts(browser, otp, clock, write_engine):
    browser.password()
    with write_engine.begin() as connection:
        set_password(connection, "noa", "another-password-2", 2)
    assert browser.code(otp(clock.now)).status_code == 403


def test_codes_match_the_standard():
    """The examples of RFC 6238, last 6 digits."""
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    for now, code in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
        assert matching_step(secret, code, now, None) == now // 30
    for bad in ("", "28708", "2870822", "28708a", "٢٨٧٠٨٢"):
        assert matching_step(secret, bad, 59, None) is None


def test_the_qr_link(prod, write_engine):
    link = otp_link("ABC", "noa", "msg-bridge hub.example")
    assert link == (
        "otpauth://totp/msg-bridge%20hub.example:noa?secret=ABC&issuer=msg-bridge%20hub.example&digits=6&period=30"
    )


def test_the_otp_secret_is_stored_encrypted(prod, write_engine, otp):
    with write_engine.connect() as connection:
        stored = connection.scalar(select(secrets.c.ciphertext).where(secrets.c.name == "admin_otp"))
    assert stored.startswith("gAAAA")


# --- accounts


def test_passwords_are_hashed_with_a_salt(monkeypatch):
    monkeypatch.undo()
    first, second = hash_password("a password"), hash_password("a password")
    assert first != second and first.startswith("scrypt$15$8$3$")
    assert is_password("a password", first) and not is_password("a Password", first)


def test_made_passwords_are_long_and_different():
    made = {new_password() for _ in range(50)}
    assert len(made) == 50 and all(len(password) == 29 for password in made)


@pytest.mark.parametrize(
    ("username", "password"),
    [("", "x" * 12), ("a", "x" * 12), ("No a", "x" * 12), ("-noa", "x" * 12), ("noa", "x" * 11), ("noa", "x" * 129)],
)
def test_weak_accounts_are_refused(write_engine, username, password):
    with write_engine.begin() as connection, pytest.raises(AccountError):
        set_password(connection, username, password, 1)


def test_without_an_account_the_page_says_how_to_make_one(browser, write_engine):
    with write_engine.begin() as connection:
        connection.execute(admin_account.delete())
    page = browser.get(LOGIN)
    assert "/deploy/password.sh" in page.text and 'name="password"' not in page.text
    assert browser.password().status_code == 403 and browser.get().status_code == 303


# --- development


def test_dev_mode_is_loud_and_local(settings, client):
    assert client.get(PAGE).status_code == 200
    log = "".join(path.read_text() for path in settings.log_dir.iterdir())
    assert "DEV MODE: the admin login is off" in log
    assert client.get(PAGE, headers={"Host": "evil.test:8000"}).status_code == 403


def test_lan_mode_keeps_the_login(settings, database):
    app = create_app(dataclasses.replace(settings, lan=True, host="0.0.0.0"))
    with TestClient(app, base_url="http://127.0.0.1:8000", follow_redirects=False) as client:
        assert client.get(PAGE).status_code == 303


def test_hebrew(browser):
    assert browser.post(f"{LOGIN}/language", {"lang": "he"}).status_code == 303
    page = browser.get(LOGIN).text
    assert 'dir="rtl"' in page and "שם משתמש" in page


# --- what a review found


def test_a_crowd_of_guessers_does_not_lock_the_admin_out(app, monkeypatch):
    """Guesses from many addresses fill the line. Who logged in from here before does not have to stand in it."""
    admin = Browser(app)
    assert admin.password().status_code == 303
    monkeypatch.setattr(app.state.login, "_waiting", funcs_login.MAX_WAITING)
    stranger = Browser(app, "203.0.113.50")
    for _ in range(FREE_TRIES + 2):
        busy = stranger.password()
        assert busy.status_code == 429 and busy.headers["Retry-After"] == "5"
    assert Browser(app).password().status_code == 303
    monkeypatch.setattr(app.state.login, "_waiting", 0)
    assert stranger.password().status_code == 303  # being busy was not counted as a wrong password


def test_a_corrected_clock_locks_nobody_out(app):
    login, browser = app.state.login, Browser(app)
    for _ in range(FREE_TRIES):
        browser.password(password="guess-guess-1")
    login.clock = lambda: time.time() - DAY
    assert int(browser.password().headers["Retry-After"]) <= 61


def test_a_password_that_changes_during_the_check_does_not_log_in(app, write_engine, monkeypatch):
    real = funcs_login.is_password

    def slow(password, stored):
        right = real(password, stored)
        with write_engine.begin() as connection:
            set_password(connection, "noa", "another-password-2", 5)
        return right

    monkeypatch.setattr(funcs_login, "is_password", slow)
    done = Browser(app).password()
    assert done.status_code == 403 and "set-cookie" not in done.headers


def test_a_page_that_refreshes_itself_does_not_keep_a_login_alive(browser, clock, read_engine):
    def last_seen():
        with read_engine.connect() as connection:
            return connection.scalar(select(admin_sessions.c.last_seen_at))

    browser.password()
    started = last_seen()
    clock.now += 3600
    assert browser.get("/admin/home/live").status_code == 200
    assert browser.get("/admin/telegram/connection/status").status_code == 200
    time.sleep(0.3)
    assert last_seen() == started
    browser.get()
    wait_for(lambda: last_seen() == started + 3600)
    clock.now += DAY + 1
    asked = browser.get("/admin/home/live", **{"HX-Request": "true"})
    assert asked.status_code == 401 and asked.headers["HX-Redirect"].startswith(LOGIN)


def test_the_log_line_matches_the_published_fail2ban_filter():
    """deploy/README.md tells people to ban by this line."""
    import logging
    import re
    from pathlib import Path

    from functions.funcs_logging import DATE_FORMAT, LINE_FORMAT, PrivateFormatter

    guide = (Path(__file__).parents[1] / "deploy" / "README.md").read_text(encoding="utf-8")
    pattern = re.search(r"failregex = (.+)", guide)[1].replace("<HOST>", r"(?P<host>\S+)")
    source = (Path(__file__).parents[1] / "routes" / "routes_login.py").read_text(encoding="utf-8")
    assert '"admin login refused: %s, from %s"' in source
    record = logging.LogRecord("x", logging.WARNING, "x", 1, "admin login refused: %s, from %s", ("wrong", "203.0.113.9"), None)
    record.request_id = "-"
    line = PrivateFormatter(LINE_FORMAT, DATE_FORMAT).format(record)
    assert re.search(pattern, line)["host"] == "203.0.113.9"
    assert re.search(r"\[\d\d/\d\d/\d\d \d\d:\d\d:\d\d\]", line) and DATE_FORMAT == "%d/%m/%y %H:%M:%S"
