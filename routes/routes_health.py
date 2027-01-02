"""Health checks."""

import asyncio
import logging
import time
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from functions.funcs_telegram import TelegramState
from functions.funcs_tls import days_left
from functions.funcs_watchdog import ConnectorState
from models.events import Platform

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])


class Alive(BaseModel):
    status: Literal["ok"] = "ok"


class ConnectorHealth(BaseModel):
    name: str
    status: ConnectorState
    is_connected: bool | None = None  # only for a source that holds a connection
    last_event_at_ms: int | None
    hours_since_last: float | None


class Health(BaseModel):
    status: Literal["ok", "error"]
    queue_size: int
    connectors: list[ConnectorHealth]
    last_backup_at: int | None
    certificate_days_left: int | None


@router.get("/healthz")
async def healthz() -> Alive:
    """Say that the app is up. Public, no details."""
    return Alive()


@router.get("/health", responses={503: {"model": Health}})
async def health(request: Request, response: Response) -> Health:
    """Say how the parts are doing. For this machine and the admin only."""
    state = request.app.state
    try:
        connectors = await asyncio.to_thread(_read_connectors, request)
    except Exception:
        logger.exception("health check: the database cannot be read")
        response.status_code, connectors = 503, []
    certificate = state.settings.tls_cert_file
    backups = await asyncio.to_thread(state.backups.list)
    return Health(
        status="ok" if response.status_code != 503 else "error",
        queue_size=state.write_queue.size,
        connectors=connectors,
        last_backup_at=backups[0].made_at if backups else None,
        certificate_days_left=days_left(certificate) if certificate else None,
    )


def _read_connectors(request: Request) -> list[ConnectorHealth]:
    """Return what is known about every message source."""
    state = request.app.state
    with state.read_engine.connect() as connection:
        views = state.watchdog.look(connection)
    return [
        ConnectorHealth(
            name=view.source,
            status=view.state,
            is_connected=state.telegram.status.state is TelegramState.CONNECTED if platform is Platform.TELEGRAM else None,
            last_event_at_ms=view.last_event_at_ms,
            hours_since_last=round((time.time() * 1000 - view.last_event_at_ms) / 3_600_000, 1)
            if view.last_event_at_ms
            else None,
        )
        for platform, view in views.items()
    ]
