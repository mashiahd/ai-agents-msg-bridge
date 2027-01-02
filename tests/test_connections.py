"""Slow and greedy callers. A real server and real sockets: this is about connections, not about requests."""

import contextlib
import socket
import ssl
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from waiting import wait_for

from functions import funcs_connections
from functions.funcs_connections import PatientProtocol
from functions.funcs_proxy import caller_group
from functions.funcs_tls import create_certificate


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(funcs_connections, "HEAD_SECONDS", 0.5)
    monkeypatch.setattr(funcs_connections, "BODY_SECONDS", 0.5)
    monkeypatch.setattr(funcs_connections, "PER_ADDRESS", 5)
    app = FastAPI()
    app.state.proxies = ()

    @app.get("/")
    async def hello():
        return "hello"

    @app.post("/{path:path}")
    async def take(request: Request):
        if request.url.query == "refuse":
            return PlainTextResponse("no", 403)
        return len(await request.body())

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    running = uvicorn.Server(uvicorn.Config(app, port=port, http=PatientProtocol, log_config=None))
    thread = threading.Thread(target=running.run)
    thread.start()
    wait_for(lambda: running.started)
    running.app, running.port = app, port
    yield running
    running.should_exit = True
    thread.join(10)


@contextlib.contextmanager
def connect(server):
    with socket.create_connection(("127.0.0.1", server.port), timeout=4) as caller:
        yield caller


def ends(caller):
    """Wait until the server closes. Returns what it said before."""
    said = b""
    with contextlib.suppress(ConnectionError):
        while part := caller.recv(4096):
            said += part
    return said


@pytest.mark.parametrize(
    "start",
    [b"", b"GET / HT", b"GET / HTTP/1.1\r\nHost: x\r\n", b"POST /a HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\nab"],
)
def test_an_unfinished_request_is_dropped(server, start):
    with connect(server) as caller:
        caller.sendall(start)
        started = time.monotonic()
        assert b"200" not in ends(caller) and time.monotonic() - started < 2


def test_dripping_does_not_give_more_time(server):
    with connect(server) as caller:
        caller.sendall(b"POST /a HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
        started = time.monotonic()
        with pytest.raises(OSError):
            while time.monotonic() - started < 3:
                caller.sendall(b"x")
                time.sleep(0.1)
        assert time.monotonic() - started < 2


def test_a_second_request_in_the_same_packet_has_a_limit_too(server):
    first = b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"
    with connect(server) as caller:
        caller.sendall(first + b"POST /a HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\nab")
        started = time.monotonic()
        assert ends(caller).count(b"HTTP/1.1") == 1 and time.monotonic() - started < 2


def test_an_answer_ends_a_long_upload(server, monkeypatch):
    """A stranger is refused at once. The time a real restore gets must not keep his connection open."""
    monkeypatch.setattr(funcs_connections, "UPLOAD_SECONDS", 30)
    monkeypatch.setattr(funcs_connections, "AFTER_ANSWER_SECONDS", 0.5)
    with connect(server) as caller:
        caller.sendall(b"POST /admin/backups/restore?refuse HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\nab")
        started = time.monotonic()
        assert b"403" in ends(caller) and time.monotonic() - started < 2


@pytest.mark.parametrize(
    ("address", "group"),
    [("::ffff:192.0.2.1", "192.0.2.1"), ("192.0.2.1", "192.0.2.1"), ("2001:db8:1:2::5", "2001:db8:1:2::/64"),
     ("2001:db8:1:2:ffff::1", "2001:db8:1:2::/64"), ("unknown", "unknown")],
)  # fmt: skip
def test_who_counts_as_one(address, group):
    assert caller_group(address) == group


def test_normal_callers_notice_nothing(server):
    with connect(server) as caller:
        for _ in range(3):  # one connection, several requests
            caller.sendall(b"POST /a HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\n\r\nabc")
            answer = b""
            while not answer.endswith(b"\r\n\r\n3"):  # the headers and the body may come apart
                part = caller.recv(4096)
                assert part, answer
                answer += part
            assert answer.startswith(b"HTTP/1.1 200")
            time.sleep(0.3)


def test_a_slow_restore_has_more_time(server, monkeypatch):
    monkeypatch.setattr(funcs_connections, "UPLOAD_SECONDS", 5)
    with connect(server) as caller:
        caller.sendall(b"POST /admin/backups/restore HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\na")
        time.sleep(1)
        caller.sendall(b"b")
        assert caller.recv(4096).startswith(b"HTTP/1.1 200")


def test_one_address_gets_only_so_many_connections(server):
    with contextlib.ExitStack() as opened:
        for _ in range(5):
            opened.enter_context(connect(server)).sendall(b"GET /")
        sixth = opened.enter_context(connect(server))
        with contextlib.suppress(ConnectionError):
            sixth.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert ends(sixth) == b""
    wait_for(lambda: not PatientProtocol._open)
    with connect(server) as caller:  # and later it may come back
        caller.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert caller.recv(4096).startswith(b"HTTP/1.1 200")


def test_a_proxy_carries_many_visitors(server):
    server.app.state.proxies = ("127.0.0.1",)
    with contextlib.ExitStack() as opened:
        callers = [opened.enter_context(connect(server)) for _ in range(12)]
        for caller in callers:
            caller.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert all(caller.recv(4096).startswith(b"HTTP/1.1 200") for caller in callers)


def test_a_caller_that_never_reads_the_answer_is_dropped(server, monkeypatch):
    monkeypatch.setattr(funcs_connections, "WRITE_SECONDS", 0.5)

    @server.app.get("/large")
    async def large():
        return PlainTextResponse("x" * 30_000_000)

    with connect(server) as caller:
        caller.sendall(b"GET /large HTTP/1.1\r\nHost: x\r\n\r\n")
        wait_for(lambda: PatientProtocol._open)
        wait_for(lambda: not PatientProtocol._open)
    with connect(server) as caller:  # slow, but reading
        caller.sendall(b"GET /large HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        size = 0
        while part := caller.recv(1_000_000):
            size += len(part)
            time.sleep(0.02)
        assert size > 30_000_000


@pytest.fixture
def secure(monkeypatch, tmp_path):
    """A server with TLS. Returns a function that connects, from any address of this machine."""
    monkeypatch.setattr(funcs_connections, "HANDSHAKE_SECONDS", 1)
    monkeypatch.setattr(funcs_connections, "HANDSHAKES_PER_ADDRESS", 3)
    certificate, key = tmp_path / "c.pem", tmp_path / "k.pem"
    create_certificate(certificate, key, "127.0.0.1")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    config = uvicorn.Config(
        FastAPI(), port=port, http=PatientProtocol, loop=funcs_connections.LOOP, log_config=None,
        ssl_certfile=str(certificate), ssl_keyfile=str(key),
    )  # fmt: skip
    running = uvicorn.Server(config)
    thread = threading.Thread(target=running.run)
    thread.start()
    wait_for(lambda: running.started)
    trust = ssl.create_default_context(cafile=certificate)
    trust.check_hostname = False

    def reach(address="127.0.0.1"):
        return socket.create_connection(("127.0.0.1", port), timeout=4, source_address=(address, 0))

    def answers(address="127.0.0.1"):
        with reach(address) as plain, trust.wrap_socket(plain) as caller:
            caller.sendall(b"GET /x HTTP/1.1\r\nHost: x\r\n\r\n")
            return caller.recv(4096).startswith(b"HTTP/1.1 404")

    yield reach, answers
    running.should_exit = True
    thread.join(10)


def test_silent_callers_cannot_pile_up_before_the_handshake(secure):
    reach, answers = secure
    with contextlib.ExitStack() as opened:
        silent = [opened.enter_context(reach()) for _ in range(3)]
        fourth, started = opened.enter_context(reach()), time.monotonic()
        assert ends(fourth) == b"" and time.monotonic() - started < 0.8
        assert answers("127.0.0.2")  # somebody else is not held up
        assert all(ends(caller) == b"" for caller in silent) and time.monotonic() - started < 3
    assert all(answers() for _ in range(5))  # finished handshakes do not count


@pytest.mark.parametrize("said", [b"", b"this is not TLS\r\n\r\n"])
def test_a_failed_handshake_gives_its_place_back_at_once(secure, said):
    reach, answers = secure
    started = time.monotonic()
    for _ in range(12):
        with reach() as caller:
            caller.sendall(said)
            caller.shutdown(socket.SHUT_WR)
            ends(caller)  # so the server has seen this one before the next comes
        wait_for(lambda: not funcs_connections.PatientLoop.handshakes)
    assert answers() and time.monotonic() - started < 3  # 12 that wait for the time limit would take 4


def test_all_addresses_together_have_a_limit_too(secure, monkeypatch):
    monkeypatch.setattr(funcs_connections, "HANDSHAKES_AT_ONCE", 4)
    reach, _ = secure
    with contextlib.ExitStack() as opened:
        for number in range(4):
            opened.enter_context(reach(f"127.0.0.{number + 2}"))
        started = time.monotonic()
        assert ends(opened.enter_context(reach("127.0.0.9"))) == b"" and time.monotonic() - started < 0.8
