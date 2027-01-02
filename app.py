"""Entry point: python app.py -dev | -prod"""

import asyncio
import contextlib
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from sqlalchemy import Engine
from starlette.staticfiles import StaticFiles

from functions.funcs_agent_gate import AgentGate
from functions.funcs_backup import BackupStore, backup_forever
from functions.funcs_capture import RawCapture
from functions.funcs_config import ConfigError, Mode, Settings, load_settings
from functions.funcs_connections import AT_ONCE, LOOP, PatientProtocol
from functions.funcs_crypto import SecretBox
from functions.funcs_db import check_schema, create_read_engine, create_write_engine
from functions.funcs_guard import GuardMiddleware
from functions.funcs_inbox import Inbox
from functions.funcs_logging import setup_logging
from functions.funcs_login import Login
from functions.funcs_notify import Notifier
from functions.funcs_phone_check import PhoneChecker
from functions.funcs_proxy import ProxyMiddleware, trusted_proxies
from functions.funcs_request_log import RequestLogMiddleware
from functions.funcs_retention import Purger
from functions.funcs_releases import ReleaseChecker
from functions.funcs_sending import Sender
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_telegram import LinkFactory, TelegramConnector
from functions.funcs_terminal import give_up
from functions.funcs_tls import ensure_certificate
from functions.funcs_updates import UpdateChecker
from functions.funcs_watchdog import Watchdog
from functions.funcs_writer import QueueFull, WriteQueue
from integrations.integration_telegram import TelegramLink
from routes import (
    routes_address, routes_admin, routes_agents, routes_api, routes_greenapi, routes_backups, routes_chats, routes_confirm, routes_contacts, routes_context,
    routes_health, routes_home, routes_login, routes_notifications, routes_people, routes_preview, routes_provider, routes_security, routes_system, routes_telegram,
    routes_playground, routes_update, routes_waf, routes_webhook,
)  # fmt: skip

ROOT = Path(__file__).resolve().parent
HTTP_TIMEOUT_SECONDS = 5
CONNECT_RETRIES = 2
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the database and the writer, and close them in the right order."""
    settings: Settings = app.state.settings
    setup_logging(settings)
    write_engine = create_write_engine(settings.database_path)
    read_engine = create_read_engine(settings.database_path)
    try:
        check_schema(write_engine)
        app.state.proxies = _read_proxies(read_engine, settings.host)
        queue = WriteQueue(write_engine, settings.queue_max_size, settings.drain_timeout_seconds)
        queue.start()
        app.state.write_queue = queue
        app.state.read_engine = read_engine
        app.state.secret_box = SecretBox(settings.fernet_key)
        transport = app.state.http_transport or httpx2.AsyncHTTPTransport(retries=CONNECT_RETRIES)
        client = httpx2.AsyncClient(transport=transport, timeout=HTTP_TIMEOUT_SECONDS)
        app.state.agent_gate = AgentGate(read_engine, queue)
        app.state.backups = BackupStore(settings.backup_dir, settings.database_path, app.state.secret_box)
        app.state.backups.clean_up()
        app.state.notifier = Notifier(read_engine, app.state.secret_box, client)
        app.state.login = Login(queue, read_engine, app.state.secret_box, app.state.notifier)
        app.state.watchdog = watchdog = Watchdog(
            queue, read_engine, lambda: app.state.telegram, app.state.notifier, app.state.backups,
            settings.tls_cert_file,
        )  # fmt: skip
        app.state.capture = RawCapture(read_engine)
        app.state.updates = UpdateChecker(queue, read_engine, client, app.state.notifier)
        app.state.releases = ReleaseChecker(queue, read_engine, client)
        app.state.releases.load()
        app.state.sender = Sender(queue, read_engine, app.state.secret_box)
        app.state.purger = Purger(queue, write_engine)
        app.state.http_client = client
        app.state.inbox = Inbox(queue, read_engine, app.state.secret_box, client, watchdog.heard)
        app.state.telegram = TelegramConnector(
            queue, read_engine, app.state.secret_box, app.state.inbox, app.state.telegram_link
        )
        await app.state.telegram.start()
        purge = asyncio.create_task(app.state.purger.run(), name="purge")
        updates = asyncio.create_task(app.state.updates.run(), name="updates")
        backup = asyncio.create_task(backup_forever(app.state.backups), name="backup")
        watch = asyncio.create_task(watchdog.run(), name="watchdog")
        app.state.phone_checker = PhoneChecker(queue, read_engine, app.state.secret_box, client)
        releases = asyncio.create_task(app.state.releases.run(), name="releases")
        phone = asyncio.create_task(app.state.phone_checker.run(), name="phone check")
        if settings.is_local_dev:
            logger.warning("DEV MODE: the admin login is off")
        logger.info("started in %s mode", settings.mode)
        yield
        logger.info("stopping, %d write jobs waiting", queue.size)
        purge.cancel()
        backup.cancel()
        updates.cancel()
        watch.cancel()
        phone.cancel()
        releases.cancel()
        await app.state.telegram.stop()
        await asyncio.gather(watch, return_exceptions=True)
        with contextlib.suppress(QueueFull):
            await watchdog.save()
        await queue.stop()
        await app.state.inbox.stop()
        await asyncio.gather(purge, backup, updates, phone, releases, return_exceptions=True)
        await client.aclose()
        logger.info("stopped")
    finally:
        # cancelling a task does not stop its thread, and that may still be reading
        await asyncio.get_running_loop().shutdown_default_executor(settings.drain_timeout_seconds)
        read_engine.dispose()
        write_engine.dispose()


def _read_proxies(engine: Engine, own_address: str) -> tuple[str, ...]:
    """Return the proxies that are believed about who is calling."""
    with engine.connect() as connection:
        stored = read_settings(connection)
    return trusted_proxies(stored.get(SettingName.PROXY_ADDRESSES, ""), own_address)


def create_app(
    settings: Settings,
    http_transport: httpx2.AsyncBaseTransport | None = None,
    telegram_link: LinkFactory = TelegramLink,
) -> FastAPI:
    """Build the app. Nothing is opened until it starts. Tests pass their own transport and link to stay offline."""
    docs = {} if settings.is_local_dev else {"openapi_url": None, "docs_url": None, "redoc_url": None}
    app = FastAPI(title="ai-agents-msg-bridge", version="0.1.0", lifespan=lifespan, **docs)
    app.state.settings = settings
    app.state.folder = ROOT
    app.state.unknown_proxy = None
    app.state.http_transport = http_transport
    app.state.telegram_link = telegram_link
    app.add_middleware(GuardMiddleware, dev_bypass=settings.is_local_dev)
    if settings.mode is Mode.PROD:
        app.add_middleware(ProxyMiddleware, own_address=settings.host)
    app.add_middleware(RequestLogMiddleware)  # last added runs first, so refusals are logged with their id
    app.include_router(routes_health.router)
    app.include_router(routes_webhook.router)
    app.include_router(routes_api.router)
    app.include_router(routes_login.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_home.router)
    app.include_router(routes_address.router)
    app.include_router(routes_security.router)
    app.include_router(routes_confirm.router)
    app.include_router(routes_chats.router)
    app.include_router(routes_people.router)
    app.include_router(routes_provider.router)
    app.include_router(routes_greenapi.router)
    app.include_router(routes_preview.router)
    app.include_router(routes_agents.router)
    app.include_router(routes_context.router)
    app.include_router(routes_backups.router)
    app.include_router(routes_telegram.router)
    app.include_router(routes_notifications.router)
    app.include_router(routes_contacts.router)
    app.include_router(routes_playground.router)
    app.include_router(routes_waf.router)
    app.include_router(routes_system.router)
    app.include_router(routes_update.router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    return app


def main() -> None:
    """Start the server. One worker only: the queue and the writer live in this process."""
    load_dotenv(ROOT / ".env")
    try:
        settings = load_settings(sys.argv[1:], os.environ, ROOT / "config.toml")
    except ConfigError as error:
        give_up(f"cannot start: {error}")
    setup_logging(settings)
    if settings.tls_cert_file and settings.tls_key_file:
        ensure_certificate(settings.tls_cert_file, settings.tls_key_file, settings.host)
    if settings.lan:
        logger.warning("LAN MODE: reachable from the network. Never use it with real user data")
    uvicorn.run(
        create_app(settings),
        http=PatientProtocol,
        loop=LOOP,
        limit_concurrency=AT_ONCE,
        host=settings.host,
        port=settings.port,
        workers=1,
        log_config=None,
        access_log=False,  # it would log real paths; RequestLogMiddleware logs the route instead
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=settings.drain_timeout_seconds,
        ssl_certfile=settings.tls_cert_file,
        ssl_keyfile=settings.tls_key_file,
    )


if __name__ == "__main__":
    main()
