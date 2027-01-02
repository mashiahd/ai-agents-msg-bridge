"""Only our own proxy is believed about who is calling."""

import ssl

import pytest
from fastapi.testclient import TestClient

from app import create_app
from functions.funcs_proxy import BadAddresses, parse_addresses, trusted_proxies
from functions.funcs_tls import TLS_NAME, create_certificate, days_left

PROXY, OWN = "192.0.2.10", "192.0.2.1"


@pytest.fixture
def call(prod):
    app = create_app(prod)
    with TestClient(app, base_url="https://hub.example") as running:

        def send(peer, path, **headers):
            client = TestClient(app, base_url="https://hub.example", client=(peer, 1), follow_redirects=False)
            return client.get(path, headers=headers)

        send.app = running.app
        yield send


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", OWN])
def test_this_machine_may_check_the_health(call, peer):
    assert [call(peer, path, Host="127.0.0.1:8000").status_code for path in ("/healthz", "/health")] == [200, 200]
    for name in ("X-Forwarded-For", "X-Real-IP", "Via", "Forwarded"):  # it only passes on what others ask
        assert call(peer, "/health", Host="127.0.0.1:8000", **{name: "203.0.113.5"}).status_code == 303
    assert call(peer, "/admin/agents").status_code == 303


@pytest.mark.parametrize("peer", [PROXY, "203.0.113.5", "not-an-ip", "::1%eth0"])
def test_everybody_else_needs_the_login_for_the_health(call, peer):
    assert call(peer, "/healthz").status_code == 200
    assert call(peer, "/health", **{"X-Forwarded-For": "127.0.0.1"}).status_code == 303
    assert call(peer, "/health").status_code == 303


@pytest.mark.parametrize(
    ("peer", "forwarded", "caller"),
    [
        (PROXY, "198.51.100.7", "198.51.100.7"),
        (f"::ffff:{PROXY}", "198.51.100.7", "198.51.100.7"),
        (PROXY, "1.1.1.1, 198.51.100.7", "198.51.100.7"),  # the left part is the caller's own invention
        (PROXY, f"198.51.100.7, {PROXY}", "198.51.100.7"),
        (PROXY, None, PROXY),
        (PROXY, "::1%fake", PROXY),
        (PROXY, "", PROXY),
        ("203.0.113.5", "198.51.100.7", "203.0.113.5"),  # not our proxy: not believed
    ],
)
def test_who_is_really_calling(call, prod, peer, forwarded, caller):
    call(peer, "/api/chats", **({} if forwarded is None else {"X-Forwarded-For": forwarded}))
    log = "".join(path.read_text() for path in prod.log_dir.iterdir())
    assert f"agent refused: no valid key, from {caller}\n" in log and "fake" not in log


@pytest.mark.parametrize("host", ["hub.example", "192.0.2.99", "127.0.0.1.evil.example"])
def test_a_plain_tunnel_on_this_machine_does_not_open_the_health(call, host):
    """HAProxy and TCP tunnels add no header. The name that was asked for still tells."""
    assert call("127.0.0.1", "/health", Host=host).status_code == 303
    assert call("127.0.0.1", "/health", Host=f"{TLS_NAME}:8000").status_code == 200


def test_which_proxies_are_believed():
    assert trusted_proxies("", OWN) == () and trusted_proxies(PROXY, OWN) == (PROXY,)
    assert trusted_proxies("", "127.0.0.1") == ("127.0.0.1", "::1")  # only our own machine can connect
    assert trusted_proxies("", "server.local") == ()


def test_health_tells_what_matters(client):
    answer = client.get("/health").json()
    assert answer == {
        "status": "ok",
        "queue_size": 0,
        "connectors": [
            {"name": "wasender", "status": "not_set_up", "is_connected": None, "last_event_at_ms": None,
             "hours_since_last": None},
            {"name": "telegram", "status": "not_set_up", "is_connected": False, "last_event_at_ms": None,
             "hours_since_last": None},
        ],
        "last_backup_at": None,
        "certificate_days_left": None,
    }


def test_health_fails_when_the_database_does(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "read_engine", None)
    answer = client.get("/health")
    assert (answer.status_code, answer.json()["status"]) == (503, "error")


def test_addresses():
    assert parse_addresses("::ffff:192.0.2.1") == ("192.0.2.1",)
    assert parse_addresses(" 10.0.0.1, 10.0.0.1 2001:DB8::1 ") == ("10.0.0.1", "2001:db8::1")
    for bad in ("", " , ", "10.0.0.0/8", "nginx.local", "10.0.0.1;x", "::1%x"):
        with pytest.raises(BadAddresses):
            parse_addresses(bad)


def test_certificate_is_accepted_only_under_its_name(tmp_path):
    cert, key = tmp_path / "tls" / "app.crt", tmp_path / "tls" / "app.key"
    public = create_certificate(cert, key, "10.0.0.5")
    assert public == cert.read_text() and "PRIVATE" not in public
    assert (key.stat().st_mode & 0o777, key.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert 1820 <= days_left(cert) <= 1826
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    trust = ssl.create_default_context(cafile=cert)
    for name, works in ((TLS_NAME, True), ("10.0.0.5", True), ("other.internal", False)):
        a_in, a_out, b_in, b_out = (ssl.MemoryBIO() for _ in range(4))
        ours = server.wrap_bio(a_in, a_out, server_side=True)
        theirs = trust.wrap_bio(b_in, b_out, server_hostname=name)
        assert _handshake(ours, theirs, (a_in, a_out, b_in, b_out)) is works


def _handshake(ours, theirs, bios):
    a_in, a_out, b_in, b_out = bios
    done = set()
    for _ in range(10):
        for side in (theirs, ours):
            try:
                side.do_handshake()
                done.add(side)
            except ssl.SSLWantReadError:
                pass
            except ssl.SSLCertVerificationError:
                return False
            a_in.write(b_out.read())
            b_in.write(a_out.read())
    return len(done) == 2


def test_the_log_names_the_route_behind_the_proxy(call, prod):
    call(PROXY, "/healthz")
    call(OWN, "/health", Host=TLS_NAME)
    log = "".join(path.read_text() for path in prod.log_dir.iterdir())
    assert "GET /healthz 200" in log and "GET /health 200" in log and "(no route)" not in log


@pytest.mark.parametrize("host", ["[", "[::1", "a]b"])
def test_a_broken_host_name_is_refused_not_an_error(call, host):
    for path in ("/healthz", "/admin/home"):
        assert call("192.0.2.10", path, Host=host).status_code == 400
