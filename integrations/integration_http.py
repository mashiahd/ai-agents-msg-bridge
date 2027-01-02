"""One POST with retries, shared by the outbound senders."""

import asyncio
import json
import logging
import time

import httpx2

from models.alerts import SendResult

logger = logging.getLogger(__name__)

RETRY_PAUSES = (1, 4)


async def post_with_retries(
    client: httpx2.AsyncClient, service: str, url: str, *, check_success: bool = False, **request
) -> SendResult:
    """POST and say how it went. Follows no redirect and logs no URL or payload.

    The answer's body is read only with `check_success`: then a 2xx that says "success": false is a refusal.
    """
    started = time.perf_counter()
    for pause in (*RETRY_PAUSES, None):
        try:
            # streamed: the body stays unread unless it is asked for
            async with client.stream("POST", url, follow_redirects=False, **request) as response:
                status = response.status_code
                said_no = check_success and 200 <= status < 300 and await _says_no(response)
            outcome = f"{status} success=false" if said_no else str(status)
            retry = status == 429 or status >= 500
            if 200 <= status < 300 and not said_no:
                result = SendResult.SENT
            else:
                result = SendResult.UNREACHABLE if retry else SendResult.REFUSED
        except httpx2.HTTPError as error:
            outcome, result = type(error).__name__, SendResult.UNREACHABLE
            retry = not isinstance(error, httpx2.ReadTimeout)  # after a read timeout it may have arrived
        except (httpx2.InvalidURL, UnicodeError) as error:  # a URL or key that cannot be put in a request
            outcome, result, retry = type(error).__name__, SendResult.REFUSED, False
        if not retry or pause is None:
            break
        await asyncio.sleep(pause)
    logger.info("%s send: %s in %.0fms", service, outcome, (time.perf_counter() - started) * 1000)
    return result


async def _says_no(response: httpx2.Response) -> bool:
    """Say whether the answer's JSON says "success": false. An unreadable answer does not."""
    try:
        return json.loads(await response.aread())["success"] is False
    except (httpx2.HTTPError, ValueError, KeyError, TypeError):  # it was accepted: never send it again
        return False
