"""Stands in front of every route: admin login, agent keys, cross-site protection, security headers."""

import logging
import time
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from functions.funcs_agent_gate import AgentRefused
from functions.funcs_config import LOCALHOST
from functions.funcs_login import session_cookie
from functions.funcs_pages import PAGES

logger = logging.getLogger(__name__)

LOGIN_PATH = "/admin/login"
LOGIN_PATHS = frozenset({LOGIN_PATH, f"{LOGIN_PATH}/code", f"{LOGIN_PATH}/language"})
PUBLIC_PATHS = frozenset({"/healthz", "/webhook/wasender", "/webhook/greenapi"})  # each has its own check, or shows nothing
API_DOCS_PATHS = frozenset({"/docs", "/redoc"})
LOCAL_PATHS = frozenset({"/health"})  # open to this machine, see funcs_proxy
# asked for by an open page, not by a person: they must not keep a login alive
SELF_REFRESHING = frozenset({"/admin/home/live", "/admin/telegram/connection/status"})
AGENT_PREFIX = "/api/"
STATIC_PREFIX = "/static/"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOCAL_NAMES = frozenset({LOCALHOST, "localhost"})
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


class Refused(Exception):
    """The request may not go on. The text is a reason for the log."""


class NotLoggedIn(Exception):
    """The browser has to log in first."""


class GuardMiddleware:
    """Closed by default: /api/* needs an agent key, and all but PUBLIC_PATHS needs the admin login."""

    def __init__(self, app: ASGIApp, dev_bypass: bool) -> None:
        self.app = app
        self._dev_bypass = dev_bypass

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Check the request, then run it with security headers on the answer."""
        if scope["type"] == "websocket":
            await send({"type": "websocket.close"})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                self._add_headers(scope["path"], MutableHeaders(scope=message))
            await send(message)

        if scope["path"].startswith(AGENT_PREFIX):
            await self._run_for_agent(scope, receive, send_secured)
            return
        is_local = scope["path"] in LOCAL_PATHS and scope.get("state", {}).get("is_local")
        is_open = scope["path"] in PUBLIC_PATHS or scope["path"].startswith(STATIC_PREFIX) or is_local
        if not is_open:
            headers = Headers(scope=scope)
            try:
                if scope["path"] not in LOGIN_PATHS:
                    await self._check_admin(scope, headers)
                _check_same_origin(scope["method"], headers)
            except NotLoggedIn:
                await _to_login(scope, headers)(scope, receive, send_secured)
                return
            except Refused as error:
                address = scope["client"][0] if scope.get("client") else "unknown"
                logger.warning("admin access refused: %s, from %s", error, address)
                await PlainTextResponse("Access denied", 403)(scope, receive, send_secured)
                return
        await self.app(scope, receive, send_secured)

    async def _run_for_agent(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run an agent's request, if its key allows it. An admin login does not count here."""
        gate = scope["app"].state.agent_gate
        address = scope["client"][0] if scope.get("client") else "unknown"
        started = time.perf_counter()
        try:
            agent = await gate.check(Headers(scope=scope), address)
        except AgentRefused as error:
            logger.warning("agent refused: %s, from %s", error, address)
            headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
            await JSONResponse({"detail": error.detail}, error.status, headers)(scope, receive, send)
            return
        auth_ms = (time.perf_counter() - started) * 1000

        async def send_timed(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.append("Server-Timing", f"auth;dur={auth_ms:.1f}")
                gate.steps.add(", ".join(headers.getlist("Server-Timing")))
            await send(message)

        scope.setdefault("state", {})["agent"] = agent
        await self.app(scope, receive, send_timed)
        gate.add_timing(agent.id, (time.perf_counter() - started) * 1000)

    async def _check_admin(self, scope: Scope, headers: Headers) -> None:
        """Require a valid login. Without one (local dev), only that the browser asked for this machine."""
        if not self._dev_bypass:
            state = scope["app"].state
            cookies = cookie_parser(headers.get("Cookie", ""))
            session = await state.login.find(cookies.get(session_cookie(state.settings), ""), scope["path"] not in SELF_REFRESHING)
            if session is None:
                raise NotLoggedIn
            scope.setdefault("state", {})["session"] = session
            if unknown := scope["state"].get("unknown_proxy"):  # the Address page offers to trust it
                state.unknown_proxy = unknown
        elif urlsplit(f"//{headers.get('Host', '')}").hostname not in LOCAL_NAMES:
            raise Refused("host is not this machine")

    def _add_headers(self, path: str, headers: MutableHeaders) -> None:
        """Set the security headers."""
        if not (self._dev_bypass and path in API_DOCS_PATHS):  # those pages load scripts from a CDN
            headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Referrer-Policy"] = "same-origin"
        if not path.startswith(STATIC_PREFIX):
            headers.setdefault("Cache-Control", "no-store")


def _to_login(scope: Scope, headers: Headers) -> Response:
    """Send a browser to the login page, and remember which page it wanted."""
    wanted = next((page.key for page in PAGES if page.path == scope["path"]), None)
    target = f"{LOGIN_PATH}?page={wanted}" if wanted else LOGIN_PATH
    if "HX-Request" in headers:  # a part of a page: the whole page has to move
        return Response(status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def _check_same_origin(method: str, headers: Headers) -> None:
    """Refuse a change that another site asked the browser to make.

    The login travels in a cookie, so the browser would attach it. Browsers state where a request
    comes from, and a page cannot fake these headers.
    """
    if method in SAFE_METHODS:
        return
    site = headers.get("Sec-Fetch-Site")
    if site is None:  # not sent over plain HTTP, only possible in -lan mode
        origin = urlsplit(headers.get("Origin", ""))
        same = bool(origin.netloc) and origin.netloc == headers.get("Host")
    else:
        same = site == "same-origin"
    if not same:
        raise Refused("cross-site request")
