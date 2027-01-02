"""One log line and one id per request."""

import logging
import re
import time
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from functions.funcs_logging import request_id_var

logger = logging.getLogger(__name__)

HEADER = "X-Request-ID"
VALID_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class RequestLogMiddleware:
    """Logs method, route and status. Never the real path: it can hold a chat name."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Give the request an id, run it, log the outcome."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        given = Headers(scope=scope).get(HEADER, "")
        request_id = given if VALID_ID.fullmatch(given) else uuid4().hex
        request_id_var.set(request_id)  # not reset: the server's own error line needs it too
        status = 0
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception("%s %s failed", scope["method"], _route(scope))
            raise
        milliseconds = (time.perf_counter() - started) * 1000
        logger.info("%s %s %d %.1fms", scope["method"], _route(scope), status, milliseconds)


def _route(scope: Scope) -> str:
    """Return the route pattern, e.g. /items/{id}, not the requested path."""
    return getattr(scope.get("route"), "path", "(no route)")
