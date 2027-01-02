"""The real app in production mode, with invented data, for the browser tests: python -m e2e.server <folder> <port>"""

import sys
import time
from pathlib import Path

import uvicorn
from cryptography.fernet import Fernet

from app import create_app
from functions.funcs_account import prepare_login, store_login
from functions.funcs_chats import ChatForm, approve_chat
from functions.funcs_config import Mode, Settings
from functions.funcs_connections import LOOP, PatientProtocol
from functions.funcs_crypto import SecretBox
from functions.funcs_db import create_write_engine, migrate
from functions.funcs_ingest import apply_event
from functions.funcs_logging import setup_logging
from functions.funcs_login import Login
from functions.funcs_releases import ReleaseChecker
from functions.funcs_secrets import SecretName, save_secret
from functions.funcs_settings import SettingName, save_setting
from functions.funcs_tls import create_certificate
from functions.funcs_updates import UpdateChecker
from models.events import ChatRef, ChatType, IdentifierType, MessageType, NormalizedMessage, Person, Platform

USERNAME, PASSWORD = "noa", "correct-horse-battery"
WEBHOOK_SECRET = "webhook-secret-123456"
HOST = "hub.example.com"
LATER = "later"  # a file with seconds: moves the clock of the login
TALK = (("Ronit", "מחר טיול, להביא כובע ומים"), ("Danny", "באיזו שעה יוצאים?"), ("Ronit", "ב-8:00"), ("Noa", "תודה!"))
GROUPS = ((Platform.WHATSAPP, "1@g.us", "הורים כיתה ב"), (Platform.WHATSAPP, "2@g.us", "משפחה"), (Platform.TELEGRAM, "-10", "חברים"))
WAITING = 30


def write_talk(connection, platform: Platform, chat: ChatRef, now: int) -> None:
    """Four messages of three people."""
    for number, (name, text) in enumerate(TALK):
        kind, value = (IdentifierType.LID, f"{name}@lid") if platform is Platform.WHATSAPP else (IdentifierType.TG_USER_ID, name)
        person = Person(((kind, value),), name)
        sent = (now - 7200 + number * 60) * 1000
        apply_event(connection, NormalizedMessage(platform, chat, f"m{number}", False, sent, MessageType.TEXT, person, text), now * 1000)


def fill(settings: Settings) -> None:
    """An account, three approved groups with messages, and many chats that wait."""
    engine, now = create_write_engine(settings.database_path), int(time.time())
    with engine.begin() as connection:
        store_login(connection, prepare_login(USERNAME, PASSWORD), now)
        save_secret(connection, SecretBox(settings.fernet_key), SecretName.WASENDER_WEBHOOK_SECRET, WEBHOOK_SECRET, now)
        save_setting(connection, SettingName.PUBLIC_HOST, HOST, now)
        save_setting(connection, SettingName.RELEASE_LATEST, "v99.0.0", now)
        save_setting(connection, SettingName.RELEASE_NOTES, '[{"version": "v99.0.0", "he": ["חדש"], "en": ["New"]}]', now)
        save_setting(connection, SettingName.RELEASE_CHECKED_AT, str(now), now)
        for number, (platform, external_id, title) in enumerate(GROUPS, 1):
            chat = ChatRef(ChatType.GROUP, (external_id,), title)
            write_talk(connection, platform, chat, now)
            approve_chat(connection, platform, number, ChatForm(f"chat-{number}", "school"))
            write_talk(connection, platform, chat, now)
        for number in range(WAITING):
            chat = ChatRef(ChatType.PRIVATE, (f"97250000{number:04}@s.whatsapp.net",), f"Dana & {number}")
            message = NormalizedMessage(Platform.WHATSAPP, chat, "w", False, now * 1000 - number, MessageType.TEXT, None, "x")
            apply_event(connection, message, now * 1000)
    engine.dispose()


def main(folder: Path, port: int) -> None:
    """Start it."""
    settings = Settings(
        mode=Mode.PROD, lan=False, host="127.0.0.1", port=port, fernet_key=Fernet.generate_key().decode(),
        database_path=folder / "app.db", log_dir=folder / "logs", queue_max_size=100, drain_timeout_seconds=5, cookie_secure=True,
        tls_cert_file=folder / "cert.pem", tls_key_file=folder / "key.pem", backup_dir=folder / "backups",
    )  # fmt: skip
    migrate(settings.database_path)
    create_certificate(settings.tls_cert_file, settings.tls_key_file, settings.host)
    setup_logging(settings)
    fill(settings)
    later, build = folder / LATER, Login.__init__

    def build_with_clock(self, *args, **values) -> None:
        build(self, *args, **values)
        self.ticks = lambda: time.monotonic() + (float(later.read_text()) if later.exists() else 0)

    async def stay_offline(self) -> None:
        """Ask nobody about newer versions."""

    Login.__init__, UpdateChecker.run, ReleaseChecker.run = build_with_clock, stay_offline, stay_offline
    uvicorn.run(
        create_app(settings), http=PatientProtocol, loop=LOOP, host="127.0.0.1", port=port, log_config=None, access_log=False,
        proxy_headers=False, ssl_certfile=settings.tls_cert_file, ssl_keyfile=settings.tls_key_file,
    )  # fmt: skip


if __name__ == "__main__":
    main(Path(sys.argv[1]), int(sys.argv[2]))
