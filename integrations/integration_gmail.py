"""Gmail SMTP: outbound alerts."""

import asyncio
import logging
import smtplib
import ssl
import time
from email.message import EmailMessage

from integrations import integration_http
from models.alerts import Alert, SendResult

logger = logging.getLogger(__name__)

HOST = "smtp.gmail.com"
PORT = 465
TIMEOUT_SECONDS = 20
_REFUSALS = (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, UnicodeError)


async def send_gmail(address: str, app_password: str, to: str, alert: Alert) -> SendResult:
    """Mail one alert from the admin's Gmail account, with one more try when that cannot send it twice."""
    started = time.perf_counter()
    try:
        message = EmailMessage()
        message["From"] = address
        message["To"] = to
        message["Subject"] = f"[{alert.severity}] {alert.title}"
        message.set_content(alert.message)
    except ValueError as error:  # a line break in an address or the title
        result, outcome = SendResult.REFUSED, type(error).__name__
    else:
        password = app_password.replace(" ", "")
        result, outcome, retry = await asyncio.to_thread(_attempt, address, password, message)
        if retry:
            await asyncio.sleep(integration_http.RETRY_PAUSES[0])
            result, outcome, _ = await asyncio.to_thread(_attempt, address, password, message)
    logger.info("Gmail send: %s in %.0fms", outcome, (time.perf_counter() - started) * 1000)
    return result


def _attempt(address: str, password: str, message: EmailMessage) -> tuple[SendResult, str, bool]:
    """Try once. Return the result, what to log, and whether another try is safe."""
    handed_over = accepted = False
    try:
        with smtplib.SMTP_SSL(HOST, PORT, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context()) as server:
            server.login(address, password)
            handed_over = True
            server.send_message(message)
            accepted = True
    except (smtplib.SMTPException, OSError, UnicodeError) as error:
        if not accepted:  # otherwise only the goodbye failed
            if isinstance(error, _REFUSALS):
                return SendResult.REFUSED, type(error).__name__, False
            # no answer once the mail was on its way: it may have arrived
            unsure = handed_over and not isinstance(error, smtplib.SMTPResponseException)
            return SendResult.UNREACHABLE, type(error).__name__, not unsure
    return SendResult.SENT, "sent", False
