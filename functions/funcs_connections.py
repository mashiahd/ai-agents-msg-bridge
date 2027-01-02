"""Limits for open connections. The server library waits forever for a slow or silent caller; we do not.

Without this, one caller could hold every connection open, and nobody else would get in.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection
from typing import Any, ClassVar

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

from functions.funcs_proxy import caller_group

logger = logging.getLogger(__name__)

HEAD_SECONDS = 15
BODY_SECONDS = 60
UPLOAD_SECONDS = 900
AFTER_ANSWER_SECONDS = 5
WRITE_SECONDS = 30  # without reading anything of a long answer
HANDSHAKE_SECONDS = 10
HANDSHAKES_PER_ADDRESS, HANDSHAKES_AT_ONCE = 30, 500  # unfinished ones, each takes about 0.3 MB
LOOP = "functions.funcs_connections:PatientLoop"
UPLOAD_PATHS = frozenset({b"/admin/backups/restore"})
PER_ADDRESS = 60
AT_ONCE = 1000


class PatientLoop(asyncio.SelectorEventLoop):
    """Limits what happens before a connection reaches the protocol below: callers that never finish the TLS handshake."""

    handshakes: ClassVar[Counter[str]] = Counter()  # unfinished ones, by address

    async def create_server(self, *args: Any, **options: Any) -> asyncio.Server:
        """Listen, with a shorter wait for the handshake."""
        if options.get("ssl"):
            options["ssl_handshake_timeout"] = HANDSHAKE_SECONDS
        return await super().create_server(*args, **options)

    def _make_ssl_transport(
        self, rawsock: Any, protocol: Any, sslcontext: Any, waiter: Any = None, *, server_side: bool = False, **options: Any
    ) -> Any:
        """Start a handshake, unless this address or everybody together has too many unfinished ones.

        A private part of asyncio, but the only place that knows the address and when the handshake ends. An error
        here refuses the connection. `waiter` is done when the handshake worked, failed or took too long.
        """
        if server_side and waiter is not None:
            try:
                address = caller_group(rawsock.getpeername()[0])
            except OSError:  # gone already
                address = "unknown"
            if self.handshakes[address] >= HANDSHAKES_PER_ADDRESS or self.handshakes.total() >= HANDSHAKES_AT_ONCE:
                rawsock.close()
                raise ConnectionRefusedError("too many unfinished handshakes")
            self.handshakes[address] += 1
            waiter.add_done_callback(lambda _: self._end_handshake(address))
        return super()._make_ssl_transport(
            rawsock, protocol, sslcontext, waiter, server_side=server_side, **options
        )

    def _end_handshake(self, address: str) -> None:
        """Give the place back."""
        self.handshakes[address] -= 1
        if self.handshakes[address] <= 0:
            del self.handshakes[address]


class PatientProtocol(H11Protocol):
    """One connection: the request has to be complete in time, and one address gets only so many connections."""

    _open: Counter[str] = Counter()

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        """Take the connection, unless its address has too many already."""
        super().connection_made(transport)
        self._write_timer: asyncio.TimerHandle | None = None
        self._waits_for: str | None = None
        self._timer: asyncio.TimerHandle | None = None
        peer = self.client[0] if self.client else "unknown"
        self._address = caller_group(peer)
        self._open[self._address] += 1
        if self._open[self._address] > PER_ADDRESS and peer.removeprefix("::ffff:") not in self._proxies():
            if self._open[self._address] == PER_ADDRESS + 1:
                logger.warning("too many connections, from %s", self._address)
            transport.abort()
            return
        self._watch()

    def data_received(self, data: bytes) -> None:
        """Handle what came in, and see what is still missing."""
        super().data_received(data)
        self._watch()

    def on_response_complete(self) -> None:
        """Look again after an answer: the next request may have come in with the last one."""
        super().on_response_complete()
        self._stop_timer()
        self._waits_for = None
        if self.conn.their_state is h11.SEND_BODY and self.cycle.response_complete:
            # answered, and still sending: enough time to read the answer, not enough to hold the connection
            self._waits_for = "body"
            self._timer = self.loop.call_later(AFTER_ANSWER_SECONDS, self.transport.abort)
        else:
            self._watch()

    def pause_writing(self) -> None:
        """The caller is not reading fast enough. Give up when it does not read at all."""
        super().pause_writing()
        self._wait_for_reader(self.transport.get_write_buffer_size())

    def _wait_for_reader(self, left: int) -> None:
        """Look again later: a slow caller has read something by then."""

        def look() -> None:
            now_left = self.transport.get_write_buffer_size()
            if now_left >= left:
                self.transport.abort()
            else:
                self._wait_for_reader(now_left)

        self._write_timer = self.loop.call_later(WRITE_SECONDS, look)

    def resume_writing(self) -> None:
        """It read something."""
        super().resume_writing()
        self._stop_write_timer()

    def connection_lost(self, exc: Exception | None) -> None:
        """Forget the connection."""
        self._stop_timer()
        self._stop_write_timer()
        self._open[self._address] -= 1
        if self._open[self._address] <= 0:
            del self._open[self._address]
        super().connection_lost(exc)

    def _proxies(self) -> Collection[str]:
        """The proxies that carry many visitors."""
        return getattr(getattr(self.config.app, "state", None), "proxies", ())

    def _watch(self) -> None:
        """Start a timer for the part of a request that is still missing, and stop it when nothing is."""
        state = self.conn.their_state
        waits_for = "head" if state is h11.IDLE else "body" if state is h11.SEND_BODY else None
        if waits_for == self._waits_for:
            return  # more of the same does not give more time
        self._stop_timer()
        self._waits_for = waits_for
        if waits_for is not None:
            is_upload = waits_for == "body" and self.scope["raw_path"] in UPLOAD_PATHS
            seconds = HEAD_SECONDS if waits_for == "head" else UPLOAD_SECONDS if is_upload else BODY_SECONDS
            self._timer = self.loop.call_later(seconds, self.transport.abort)

    def _stop_timer(self) -> None:
        """Nothing is missing any more."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _stop_write_timer(self) -> None:
        """The caller reads, or is gone."""
        if self._write_timer is not None:
            self._write_timer.cancel()
            self._write_timer = None
