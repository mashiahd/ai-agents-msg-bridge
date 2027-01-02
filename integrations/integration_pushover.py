"""Pushover: outbound alerts."""

import httpx2

from integrations.integration_http import post_with_retries
from models.alerts import Alert, SendResult, Severity

URL = "https://api.pushover.net/1/messages.json"
PRIORITIES = {Severity.INFO: -1, Severity.WARNING: 0, Severity.CRITICAL: 1}
MAX_TITLE = 250
MAX_MESSAGE = 1024


async def send_pushover(client: httpx2.AsyncClient, user_key: str, token: str, sound: str, alert: Alert) -> SendResult:
    """Send one alert through Pushover. An empty sound leaves the user's default."""
    form = {
        "token": token,
        "user": user_key,
        "title": alert.title[:MAX_TITLE],
        "message": alert.message[:MAX_MESSAGE],
        "timestamp": str(alert.at_ms // 1000),
        "priority": str(PRIORITIES[alert.severity]),
    }
    if sound:
        form["sound"] = sound
    return await post_with_retries(client, "Pushover", URL, data=form)
