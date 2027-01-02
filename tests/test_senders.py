"""The four outbound alert senders, with no network."""

import asyncio
import json
import logging
import smtplib
import socket
import ssl
from urllib.parse import parse_qs

import httpx2
import pytest

from integrations.integration_gmail import send_gmail
from integrations.integration_pushover import send_pushover
from integrations.integration_wasender import send_whatsapp
from integrations.integration_webhook import is_webhook_url, send_webhook
from models.alerts import Alert, SendResult, Severity, Source

HOOK = "https://hooks.example.test/private-path-991"
NUMBER = "+972500000000"
SENDER = "sender@example.test"
RECEIVER = "receiver@example.test"
AT_MS = 1_767_225_600_123  # 2026-01-01 00:00:00 UTC


def alert(severity=Severity.CRITICAL, title="Secret title", message="Secret body text"):
    return Alert("connector_stale", Source.TELEGRAM, severity, title, message, AT_MS)


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    monkeypatch.setattr("integrations.integration_http.RETRY_PAUSES", (0, 0))


class Service:
    """Answers from a list; the last answer repeats. An exception class is raised."""

    def __init__(self, *answers, body="body-text-778"):
        self.answers = list(answers) or [200]
        self.body = body
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, type):
            raise answer(f"failed for {request.url}", request=request)
        return httpx2.Response(answer, headers={"Location": "https://elsewhere.example.test/"}, text=self.body)


def run(service, send, *args):
    async def scenario():
        transport = httpx2.MockTransport(service)
        async with httpx2.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await send(client, *args)

    return asyncio.run(scenario())


@pytest.fixture(autouse=True)
def names(monkeypatch):
    """No real name lookups. Every name leads to a public address, unless a test says otherwise."""
    known = {}

    def look_up(host, port, *_, **__):
        found = known.get(host, ["93.184.216.34"])
        if not found:
            raise socket.gaierror
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in found]

    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    return known


SENDERS = [
    (send_pushover, ("user-key-1", "app-token-1", "", alert())),
    (send_webhook, (HOOK, "hook-secret-1", False, alert())),
    (send_whatsapp, ("wa-key-1", NUMBER, "hello")),
]


def test_pushover_request():
    service = Service()
    long = alert(title="t" * 300, message="m" * 2000)
    assert run(service, send_pushover, "user-key-1", "app-token-1", "siren", long) is SendResult.SENT
    (request,) = service.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.pushover.net/1/messages.json")
    assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert {name: values[0] for name, values in parse_qs(request.content.decode()).items()} == {
        "token": "app-token-1",
        "user": "user-key-1",
        "title": "t" * 250,
        "message": "m" * 1024,
        "timestamp": "1767225600",
        "priority": "1",
        "sound": "siren",
    }


@pytest.mark.parametrize(("severity", "priority"), [("info", "-1"), ("warning", "0"), ("critical", "1")])
def test_pushover_priority_and_no_sound(severity, priority):
    service = Service()
    run(service, send_pushover, "u", "t", "", alert(Severity(severity)))
    form = parse_qs(service.requests[0].content.decode())
    assert form["priority"] == [priority] and "sound" not in form


def test_webhook_request():
    service = Service(204)
    assert run(service, send_webhook, HOOK, "hook-secret-1", False, alert()) is SendResult.SENT
    (request,) = service.requests
    assert (request.method, str(request.url)) == ("POST", HOOK)
    assert request.headers["X-Alert-Secret"] == "hook-secret-1"
    assert json.loads(request.content) == {
        "event_type": "connector_stale",
        "source": "telegram",
        "severity": "critical",
        "title": "Secret title",
        "message": "Secret body text",
        "timestamp": "2026-01-01T02:00:00+02:00",
        "metadata": {"app": "ai-agents-msg-bridge"},
    }


@pytest.mark.parametrize("secret", [None, ""])
def test_webhook_without_secret_sends_no_header(secret):
    service = Service()
    run(service, send_webhook, HOOK, secret, False, alert())
    assert "X-Alert-Secret" not in service.requests[0].headers


def test_whatsapp_request():
    service = Service()
    assert run(service, send_whatsapp, "wa-key-1", NUMBER, "title\nbody") is SendResult.SENT
    (request,) = service.requests
    assert (request.method, str(request.url)) == ("POST", "https://www.wasenderapi.com/api/send-message")
    assert request.headers["Authorization"] == "Bearer wa-key-1"
    assert json.loads(request.content) == {"to": NUMBER, "text": "title\nbody"}


def test_whatsapp_success_false_is_refused():
    service = Service(body=json.dumps({"success": False, "message": NUMBER}))
    assert run(service, send_whatsapp, "wa-key-1", NUMBER, "hello") is SendResult.REFUSED
    assert len(service.requests) == 1


@pytest.mark.parametrize("body", ['{"success": true}', "", "<html>", "[]", "null", "{}"])
def test_whatsapp_success_or_unreadable_answer_is_sent(body):
    service = Service(body=body)
    assert run(service, send_whatsapp, "wa-key-1", NUMBER, "hello") is SendResult.SENT
    assert len(service.requests) == 1


def test_whatsapp_answer_that_breaks_off_is_sent_once():
    class Broken(httpx2.AsyncByteStream):
        async def __aiter__(self):
            raise httpx2.ReadTimeout("slow")
            yield b""

    calls = []

    def service(request):
        calls.append(request)
        return httpx2.Response(200, stream=Broken())

    assert run(service, send_whatsapp, "wa-key-1", NUMBER, "hello") is SendResult.SENT
    assert len(calls) == 1


@pytest.mark.parametrize(("send", "args"), SENDERS)
@pytest.mark.parametrize(
    ("answers", "result", "calls"),
    [
        ((429, 200), SendResult.SENT, 2),
        ((503, 500, 200), SendResult.SENT, 3),
        ((500,), SendResult.UNREACHABLE, 3),
        ((httpx2.ConnectError,), SendResult.UNREACHABLE, 3),
        ((httpx2.ConnectTimeout, 200), SendResult.SENT, 2),
        ((httpx2.ReadTimeout, 200), SendResult.UNREACHABLE, 1),
        ((400, 200), SendResult.REFUSED, 1),
        ((401, 200), SendResult.REFUSED, 1),
        ((302, 200), SendResult.REFUSED, 1),
        ((307, 200), SendResult.REFUSED, 1),
    ],
)
def test_retries_and_redirects(send, args, answers, result, calls):
    service = Service(*answers)
    assert run(service, send, *args) is result
    assert len(service.requests) == calls


@pytest.mark.parametrize(
    "url",
    [
        "https://hooks.example.test/a?b=c",
        "https://n8n:5678/webhook/x",
        "HTTPS://localhost/x",
        "https://127.0.0.1:5678/",
        "https://192.168.1.20/",
        "https://10.0.0.5:65535/",
        "https://[::1]:8000/",
        "https://[fd00::5]/",
        "https://example.test/a@b",
        "https://example.test/" + "a" * (2000 - len("https://example.test/")),
    ],
)
def test_webhook_url_allowed(url):
    assert is_webhook_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://hooks.example.test/x",
        "hooks.example.test/x",
        "ftp://example.test/",
        "file:///etc/passwd",
        "https://",
        "https:///x",
        "https://:80/",
        "https://user:pass@example.test/",
        "https://user@example.test/",
        "https://@example.test/",
        "https://169.254.169.254\\@example.test/",
        "https://example.test/a b",
        "https://example.test/\n",
        "https://example.test/\x00",
        "https://exämple.test/",
        "https://169。254.169.254/",
        "https://example.test/" + "a" * 2000,
        "https://example.test:0/",
        "https://example.test:65536/",
        "https://example.test:abc/",
        "https://[::1/",
        "https://169.254.169.254/",
        "https://169.254.0.1./",
        "https://2852039166/",
        "https://0xa9fea9fe/",
        "https://0251.0376.0251.0376/",
        "https://169.254.43518/",
        "https://169.16689662/",
        "https://0.0.0.0/",
        "https://0/",
        "https://224.0.0.1/",
        "https://[::]/",
        "https://[fe80::1]/",
        "https://[fe80::1%25eth0]/",
        "https://[ff02::1]/",
        "https://[::ffff:169.254.169.254]/",
        "https://[::ffff:a9fe:a9fe]/",
        "https://[::ffff:0.0.0.0]/",
    ],
)
def test_webhook_url_refused(url):
    assert not is_webhook_url(url)


def test_webhook_does_not_call_a_refused_url():
    service = Service()
    assert run(service, send_webhook, "https://169.254.169.254/", "s", True, alert()) is SendResult.REFUSED
    assert service.requests == []


@pytest.mark.parametrize(
    ("address", "allow_private", "result"),
    [
        ("93.184.216.34", False, SendResult.SENT), ("192.168.1.20", False, SendResult.PRIVATE_ADDRESS),
        ("192.168.1.20", True, SendResult.SENT), ("127.0.0.1", False, SendResult.PRIVATE_ADDRESS),
        ("::ffff:10.0.0.5", False, SendResult.PRIVATE_ADDRESS), ("fd00::5", False, SendResult.PRIVATE_ADDRESS),
        ("169.254.169.254", True, SendResult.REFUSED), ("fe80::1%eth0", True, SendResult.REFUSED),
        ("", True, SendResult.UNREACHABLE),
    ],
)  # fmt: skip
def test_webhook_goes_where_the_name_leads_only_if_allowed(names, address, allow_private, result):
    """A public address does not help when the name also leads to a private one."""
    names["hooks.example.test"] = ["93.184.216.34", address] if address else []
    service = Service()
    assert run(service, send_webhook, "https://hooks.example.test/x", "s", allow_private, alert()) is result
    assert len(service.requests) == (result is SendResult.SENT)


class Mail:
    """Stands in for smtplib.SMTP_SSL. `fail` maps a step to the errors it raises, in order."""

    def __init__(self, **fail):
        self.fail = {step: list(errors) for step, errors in fail.items()}
        self.connections = []
        self.logins = []
        self.sent = []

    def step(self, name):
        if self.fail.get(name):
            raise self.fail[name].pop(0)

    def __call__(self, host, port, timeout, context):
        self.connections.append((host, port, timeout, context))
        self.step("connect")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.step("quit")

    def login(self, user, password):
        self.logins.append((user, password))
        self.step("login")

    def send_message(self, message):
        self.step("send")
        self.sent.append(message)


def mail(monkeypatch, mailbox, password="abcd efgh ijkl mnop", item=None):
    monkeypatch.setattr(smtplib, "SMTP_SSL", mailbox)
    return asyncio.run(send_gmail(SENDER, password, RECEIVER, item or alert()))


def test_gmail_mail(monkeypatch):
    mailbox = Mail()
    assert mail(monkeypatch, mailbox) is SendResult.SENT
    ((host, port, timeout, context),) = mailbox.connections
    assert (host, port, timeout) == ("smtp.gmail.com", 465, 20)
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
    assert mailbox.logins == [(SENDER, "abcdefghijklmnop")]
    (message,) = mailbox.sent
    assert (message["From"], message["To"], message["Subject"]) == (SENDER, RECEIVER, "[critical] Secret title")
    assert message.get_content_type() == "text/plain" and message.get_content() == "Secret body text\n"


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("login", smtplib.SMTPAuthenticationError(535, b"no")),
        ("send", smtplib.SMTPRecipientsRefused({RECEIVER: (550, b"no")})),
        ("send", smtplib.SMTPSenderRefused(553, b"no", SENDER)),
    ],
)
def test_gmail_refused_is_not_retried(monkeypatch, step, error):
    mailbox = Mail(**{step: [error]})
    assert mail(monkeypatch, mailbox) is SendResult.REFUSED
    assert len(mailbox.connections) == 1


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("connect", OSError("down")),
        ("connect", ssl.SSLCertVerificationError("bad certificate")),
        ("login", smtplib.SMTPServerDisconnected("gone")),
        ("send", smtplib.SMTPDataError(451, b"later")),
    ],
)
def test_gmail_retries_once(monkeypatch, step, error):
    once = Mail(**{step: [error]})
    assert mail(monkeypatch, once) is SendResult.SENT
    assert (len(once.connections), len(once.sent)) == (2, 1)

    always = Mail(**{step: [error, error, error]})
    assert mail(monkeypatch, always) is SendResult.UNREACHABLE
    assert (len(always.connections), len(always.sent)) == (2, 0)


@pytest.mark.parametrize("error", [smtplib.SMTPServerDisconnected("read timed out"), TimeoutError()])
def test_gmail_no_answer_after_handing_over_is_not_sent_again(monkeypatch, error):
    mailbox = Mail(send=[error])
    assert mail(monkeypatch, mailbox) is SendResult.UNREACHABLE
    assert len(mailbox.connections) == 1


@pytest.mark.parametrize("error", [smtplib.SMTPResponseException(421, b"bye"), OSError("reset")])
def test_gmail_failed_goodbye_counts_as_sent(monkeypatch, error):
    mailbox = Mail(quit=[error])
    assert mail(monkeypatch, mailbox) is SendResult.SENT
    assert (len(mailbox.connections), len(mailbox.sent)) == (1, 1)


def test_gmail_line_break_in_the_title_is_refused(monkeypatch):
    mailbox = Mail()
    assert mail(monkeypatch, mailbox, item=alert(title="a\nBcc: x@example.test")) is SendResult.REFUSED
    assert mailbox.connections == []


def test_nothing_private_is_logged(monkeypatch, caplog):
    for name in ("httpx2", "httpcore2"):  # the app keeps these at WARNING (funcs_logging)
        caplog.set_level(logging.WARNING, logger=name)
    caplog.set_level(logging.DEBUG)  # last: it also sets what the capture handler takes
    for answers in ((200,), (400,), (500,), (httpx2.ConnectError,), (httpx2.ReadTimeout,)):
        for send, args in SENDERS:
            run(Service(*answers), send, *args)
    run(Service(body='{"success": false, "to": "+972500000000"}'), send_whatsapp, "wa-key-1", NUMBER, "hello")
    run(Service(), send_webhook, "http://user:hook-secret-1@private-path-991.test/", None, True, alert())
    mail(monkeypatch, Mail())
    mail(monkeypatch, Mail(login=[smtplib.SMTPAuthenticationError(535, b"body-text-778")]))
    mail(monkeypatch, Mail(connect=[OSError(RECEIVER), OSError(RECEIVER)]))

    ours = [record for record in caplog.records if record.name.startswith("integrations.")]
    assert len(ours) == 5 * len(SENDERS) + 5  # one line per call
    assert all(record.levelno == logging.INFO and not record.exc_info for record in ours)
    for private in (
        "user-key-1", "app-token-1", "hook-secret-1", "wa-key-1", "private-path-991", "example.test", "pushover.net",
        "wasenderapi", NUMBER, "abcd", "Secret title", "Secret body", "hello", "body-text-778",
    ):  # fmt: skip
        assert private not in caplog.text
