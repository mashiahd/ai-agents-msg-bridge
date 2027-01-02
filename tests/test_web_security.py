"""Cross-site protection and security headers."""

import pytest

PREFERENCES = "/admin/preferences"


def post(client, **headers):
    return client.post(PREFERENCES, data={"theme": "dark"}, headers=headers, follow_redirects=False)


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "same-origin"},
    {"Origin": "http://127.0.0.1:8000"},
])  # fmt: skip
def test_own_forms_are_accepted(client, headers):
    assert post(client, **headers).status_code == 303


@pytest.mark.parametrize("headers", [
    {},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "none"},
    {"Sec-Fetch-Site": "cross-site", "Origin": "http://127.0.0.1:8000"},
    {"Origin": "https://evil.test"},
    {"Origin": "http://127.0.0.1:9999"},
    {"Origin": "null"},
])  # fmt: skip
def test_foreign_forms_are_refused(client, headers):
    response = post(client, **headers)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("path", ["/admin/whatsapp/chats", "/healthz", "/nope"])
def test_security_headers_on_every_answer(client, path):
    headers = client.get(path).headers
    policy = headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe" not in policy
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "same-origin"


def test_refusals_carry_the_headers_too(client):
    assert post(client).headers["X-Content-Type-Options"] == "nosniff"


def test_admin_pages_are_never_cached(client):
    assert client.get("/admin/whatsapp/chats").headers["Cache-Control"] == "no-store"


def test_static_files_may_be_cached(client):
    response = client.get("/static/app.css")
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") != "no-store"
