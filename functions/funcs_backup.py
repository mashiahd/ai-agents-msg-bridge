"""Encrypted copies of the database: make, list, restore. Run as a module to make one now."""

import asyncio
import gzip
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import zlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from sqlalchemy import Connection, Engine, Row, delete, insert, select, update

from functions.funcs_account import login_lock
from functions.funcs_chats import exclude_chat
from functions.funcs_crypto import SecretBox
from functions.funcs_db import create_read_engine, create_write_engine, is_known_revision, migrate, read_revision
from functions.funcs_ingest import replay_revocations
from functions.funcs_retention import purge_messages, truncate_wal
from functions.funcs_forget import replay_forgotten
from functions.funcs_secrets import SecretName, read_secret
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_terminal import give_up, good
from functions.funcs_tls import write_private
from models.events import ChatState, Platform
from models.tables import admin_account, admin_addresses, admin_sessions, ai_agents, chat_identities, chats, monitors
from models.tables import secrets as secrets_table
from models.tables import settings as settings_table

logger = logging.getLogger(__name__)

MAGIC = b"MSGHUB01"
SALT_BYTES, NONCE_BYTES = 16, 12
KEEP_DAYS = 14
EVERY_SECONDS = 24 * 3600
CHECK_EVERY_SECONDS = 3600
REMIND_AFTER_DAYS = 7
CLOCK_MARGIN_SECONDS = 300
RESTORE_PREFIX = "restore-"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_DATABASE_BYTES = 2 * 1024**3
NAME = re.compile(r"backup-([0-9]{8}-[0-9]{6})(-before-restore)?\.bak")
PASSPHRASE_LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # none that look alike

# these belong to this server, not to the data: a restore must not lock the admin out
_OWN_SETTINGS = (
    SettingName.PUBLIC_HOST, SettingName.PROXY_ADDRESSES, SettingName.PROXY_PORT, SettingName.PROXY_VERIFY,
    SettingName.PROXY_CLOUDFLARE, SettingName.CLOUDFLARE_RANGES, SettingName.CLOUDFLARE_RANGES_AT,
    SettingName.WASENDER_TESTED_AT, SettingName.GREENAPI_STATE, SettingName.GREENAPI_STATE_AT,
    SettingName.BACKUP_DOWNLOADED_AT, SettingName.RESTORED_AT, SettingName.OTP_REMINDER,
    SettingName.RELEASE_LATEST, SettingName.RELEASE_NOTES, SettingName.RELEASE_CHECKED_AT, SettingName.RELEASE_HIDDEN,
)  # fmt: skip

# how this server warns and whom its firewall lets in: a new server takes these from the backup, together with the secrets they need
_ALERT_SETTINGS = (
    SettingName.LOCK_DISCOVERY_WHATSAPP, SettingName.LOCK_DISCOVERY_TELEGRAM,
    SettingName.NOTIFY_PUSHOVER, SettingName.NOTIFY_WEBHOOK, SettingName.NOTIFY_WHATSAPP, SettingName.NOTIFY_GMAIL,
    SettingName.PUSHOVER_SOUND, SettingName.ALERT_WEBHOOK_PRIVATE, SettingName.ALERT_WHATSAPP_TO,
    SettingName.GMAIL_ADDRESS, SettingName.GMAIL_TO, SettingName.QUIET_FROM, SettingName.QUIET_TO,
    SettingName.OUTLOOK_CLIENT_ID, SettingName.WAF_AGENTS, SettingName.WAF_WEBHOOKS,
    SettingName.STALE_HOURS_WASENDER, SettingName.STALE_HOURS_TELEGRAM,
    SettingName.WHATSAPP_PROVIDER, SettingName.GREENAPI_URL, SettingName.GREENAPI_INSTANCE, SettingName.GREENAPI_SET_UP_AT,
)  # fmt: skip


class BackupError(Exception):
    """The backup cannot be used."""


class WrongPassphrase(BackupError):
    """It does not open with this passphrase, or it is damaged."""


class NotABackup(BackupError):
    """Not a file we made, or its content is broken."""


class NewerBackup(BackupError):
    """Made by a newer version of the app."""


class NoPassphrase(BackupError):
    """No passphrase is stored, so nothing can be encrypted."""


@dataclass(frozen=True)
class Backup:
    """One stored backup."""

    name: str
    made_at: int
    size: int
    is_safety_copy: bool


def new_passphrase() -> str:
    """Make a passphrase that can be written down: 6 groups of 5, about 148 bits."""
    return "-".join("".join(secrets.choice(PASSPHRASE_LETTERS) for _ in range(5)) for _ in range(6))


def _key(passphrase: str, salt: bytes) -> bytes:
    """Turn a passphrase into a key."""
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(passphrase.strip().encode())


def seal(content: bytes, passphrase: str) -> bytes:
    """Compress and encrypt."""
    head = MAGIC + os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    key = _key(passphrase, head[len(MAGIC) :])
    return head + nonce + AESGCM(key).encrypt(nonce, gzip.compress(content), head)


def unseal(sealed: bytes, passphrase: str) -> bytes:
    """Decrypt and unpack."""
    head_size = len(MAGIC) + SALT_BYTES
    if not sealed.startswith(MAGIC) or len(sealed) < head_size + NONCE_BYTES:
        raise NotABackup
    head, nonce = sealed[:head_size], sealed[head_size : head_size + NONCE_BYTES]
    try:
        packed = AESGCM(_key(passphrase, head[len(MAGIC) :])).decrypt(nonce, sealed[head_size + NONCE_BYTES :], head)
    except InvalidTag:
        raise WrongPassphrase from None
    unpacker = zlib.decompressobj(wbits=31)
    try:
        content = unpacker.decompress(packed, MAX_DATABASE_BYTES)
    except zlib.error:
        raise NotABackup from None
    if not unpacker.eof:
        raise NotABackup
    return content


class BackupStore:
    """The backup folder of this server."""

    def __init__(self, folder: Path, database: Path, box: SecretBox) -> None:
        self._folder = folder
        self._database = database
        self._box = box
        self._lock = threading.Lock()  # one at a time: it holds the whole database in memory

    def list(self) -> list[Backup]:
        """Return the stored backups, newest first."""
        found = []
        for path in self._folder.glob("backup-*.bak"):
            if match := NAME.fullmatch(path.name):
                made = datetime.strptime(match[1], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
                found.append(Backup(path.name, int(made.timestamp()), path.stat().st_size, bool(match[2])))
        return sorted(found, key=lambda backup: (backup.made_at, backup.name), reverse=True)

    def path(self, name: str) -> Path | None:
        """Return the file of a listed backup, or None. The name comes from a client."""
        return self._folder / name if name in {backup.name for backup in self.list()} else None

    def create(self, now: int | None = None, safety_copy: bool = False) -> Backup:
        """Encrypt a copy of the live database, and drop copies that are too old."""
        with self._lock:
            now = int(time.time()) if now is None else now
            content, passphrase = self._read_live()
            stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d-%H%M%S")
            path = self._folder / f"backup-{stamp}{'-before-restore' if safety_copy else ''}.bak"
            write_private(path, seal(content, passphrase))
            self._drop_old(now)
        size = path.stat().st_size
        logger.info("backup made: %s, %d bytes", path.name, size)
        if size > MAX_UPLOAD_BYTES or len(content) > MAX_DATABASE_BYTES:
            logger.warning("this backup is too big for the restore page")
        return Backup(path.name, now, size, safety_copy)

    def latest(self, now: int, daily_only: bool = False) -> int | None:
        """Return when the newest backup was made. One dated in the future says nothing: the clock was wrong."""
        times = (
            backup.made_at
            for backup in self.list()
            if backup.made_at <= now + CLOCK_MARGIN_SECONDS and not (daily_only and backup.is_safety_copy)
        )
        return next(times, None)

    def is_due(self, now: int) -> bool:
        """Say whether the last daily backup is a day old."""
        newest = self.latest(now, daily_only=True)
        return newest is None or now - newest >= EVERY_SECONDS

    def clean_up(self) -> None:
        """Delete what a killed restore left behind: a database in clear. Call before anything writes."""
        for folder in self._database.parent.glob(f"{RESTORE_PREFIX}*"):
            if folder.is_dir() and not folder.is_symlink():
                shutil.rmtree(folder)
                logger.warning("deleted what an unfinished restore left behind")

    def _read_live(self) -> tuple[bytes, str]:
        """Return a consistent copy of the database and the passphrase. The copy never touches the disk in clear."""
        engine = create_read_engine(self._database)
        try:
            with engine.connect() as connection:
                passphrase = read_secret(connection, self._box, SecretName.BACKUP_PASSPHRASE)
        finally:
            engine.dispose()
        if passphrase is None:
            raise NoPassphrase
        with closing(sqlite3.connect(self._database)) as live, closing(sqlite3.connect(":memory:")) as copy:
            live.backup(copy)
            return copy.serialize(), passphrase

    def _drop_old(self, now: int) -> None:
        """Delete backups older than the limit."""
        for backup in self.list():
            if backup.made_at < now - KEEP_DAYS * EVERY_SECONDS:
                (self._folder / backup.name).unlink(missing_ok=True)
                logger.info("old backup deleted: %s", backup.name)

    def restore(self, sealed: bytes, passphrase: str, engine: Engine) -> None:
        """Replace the live database. Everything is checked and prepared on a copy first.

        Must be the only writer. The live file is filled through SQLite itself, so open readers are safe and
        a failure leaves the old content.
        """
        content = unseal(sealed, passphrase)
        with tempfile.TemporaryDirectory(dir=self._database.parent, prefix=RESTORE_PREFIX) as folder:
            draft = Path(folder) / "draft.db"
            write_private(draft, content)
            _prepare(draft, engine)
            self.create(safety_copy=True)
            with login_lock(self._database):
                _copy_login(draft, engine)  # again: the password may have been changed on the server meanwhile
                live = engine.raw_connection()
                try:
                    with closing(sqlite3.connect(draft)) as source:
                        source.backup(live.driver_connection)
                finally:
                    live.close()
        truncate_wal(engine)
        logger.warning("database restored from a backup")


def _prepare(draft: Path, live: Engine) -> None:
    """Check a restored copy, bring it up to date, and carry over what must not be undone."""
    try:
        with closing(sqlite3.connect(draft)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise NotABackup
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise NotABackup
            if connection.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('trigger', 'view')").fetchall():
                raise NotABackup  # code that would run later, inside the live database
        revision = read_revision(draft)
    except sqlite3.DatabaseError:
        raise NotABackup from None
    if revision is None:
        raise NotABackup
    if not is_known_revision(revision):
        raise NewerBackup
    migrate(draft)
    empty = draft.with_name("empty.db")
    migrate(empty)
    if _structure(draft) != _structure(empty):
        raise NotABackup
    engine = create_write_engine(draft)
    try:
        with live.connect() as current, engine.begin() as restored:
            carry_over(current, restored)
            purge_messages(restored, time.time_ns() // 10**6)
        truncate_wal(engine)
    finally:
        engine.dispose()


def _structure(path: Path) -> set[tuple]:
    """Return every table and index with its definition."""
    with closing(sqlite3.connect(path)) as connection:
        query = "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_stat%'"
        return set(connection.execute(query))


def carry_over(current: Connection, restored: Connection) -> None:
    """Keep what happened after the backup: deletions, exclusions, access rules, and this server's own settings.

    Only a new, empty server takes agent keys and provider secrets from the backup.
    """
    was_restored = SettingName.RESTORED_AT in read_settings(current)  # which may have emptied the tables
    is_new = not was_restored and not any(current.execute(select(table.c.id).limit(1)).first() for table in (ai_agents, chats))
    own_secrets = select(secrets_table.c.name)
    secret_names = list(current.scalars(own_secrets)) if is_new else list(restored.scalars(own_secrets))
    secret_names += current.scalars(own_secrets)
    own_settings = [name.value for name in (_OWN_SETTINGS if is_new else _OWN_SETTINGS + _ALERT_SETTINGS)]
    for table, wanted in ((settings_table, own_settings), (secrets_table, secret_names)):
        restored.execute(delete(table).where(table.c.name.in_(wanted)))
        for row in current.execute(select(table).where(table.c.name.in_(wanted))):
            restored.execute(insert(table).values(**row._mapping))
    _keep_login(current, restored)
    restored.execute(delete(monitors))  # old times would look like a broken connection
    for row in current.execute(select(monitors)):
        restored.execute(insert(monitors).values(**row._mapping))
    now = int(time.time())
    save_setting(restored, SettingName.RESTORED_AT, str(now), now)

    replay_forgotten(current, restored)
    ids: dict[int, list[str]] = {}
    for row in current.execute(select(chat_identities)):
        ids.setdefault(row.chat_id, []).append(row.external_id)
    decided = (ChatState.APPROVED.value, ChatState.EXCLUDED.value)
    for chat in current.execute(select(chats).where(chats.c.state.in_(decided))):
        same = select(chat_identities.c.chat_id).where(
            chat_identities.c.platform == chat.platform, chat_identities.c.external_id.in_(ids.get(chat.id, []))
        )
        known_as = set(restored.scalars(same))
        if chat.state == ChatState.EXCLUDED and not known_as:  # the backup is older: remember the decision
            _add_excluded(restored, chat, ids.get(chat.id, []))
        for chat_id in known_as:
            if chat.state == ChatState.EXCLUDED:
                exclude_chat(restored, Platform(chat.platform), chat_id)
            else:  # who may read it, and for how long
                values = {"category": chat.category, "retention_days": chat.retention_days}
                restored.execute(update(chats).where(chats.c.id == chat_id).values(**values))
    # An alias or an address of the backup can lead to another person than today, so the admin decides again.
    restored.execute(update(chats).values(allow_sending=0))
    replay_revocations(current, restored)

    if not is_new:
        _keep_access(current, restored)


def _keep_login(current: Connection, restored: Connection) -> None:
    """Who may log in is decided on this server, never by a backup."""
    is_login = secrets_table.c.name.in_((SecretName.ADMIN_OTP.value, SecretName.ADMIN_RECOVERY.value))
    restored.execute(delete(secrets_table).where(is_login))
    otp = select(secrets_table).where(is_login)
    for table, rows in ((secrets_table, otp), (admin_account, select(admin_account)), (admin_sessions, select(admin_sessions)),
                        (admin_addresses, select(admin_addresses))):  # fmt: skip
        if table is not secrets_table:
            restored.execute(delete(table))
        for row in current.execute(rows).all():
            restored.execute(insert(table).values(**row._mapping))


def _copy_login(draft: Path, live: Engine) -> None:
    """Bring the login in a draft up to this moment."""
    engine = create_write_engine(draft)
    try:
        with live.connect() as current, engine.begin() as restored:
            _keep_login(current, restored)
        truncate_wal(engine)
    finally:
        engine.dispose()


def _add_excluded(restored: Connection, chat: Row, external_ids: list[str]) -> None:
    """Copy an excluded chat that the backup does not know yet."""
    values = {name: value for name, value in chat._mapping.items() if name != "id"}
    chat_id = restored.execute(insert(chats).values(**values)).inserted_primary_key[0]
    for value in external_ids:
        restored.execute(insert(chat_identities).values(platform=chat.platform, external_id=value, chat_id=chat_id))


def _keep_access(current: Connection, restored: Connection) -> None:
    """Let a restored agent in only with a key that works today, and only as far as it may go today.

    The key itself is the match: ids can mean another agent after an earlier restore.
    """
    no_key = {"key_hash": None, "key_last4": None, "key_cipher": None, "max_sends_per_day": 0}
    today = {agent.key_hash: agent for agent in current.execute(select(ai_agents)) if agent.key_hash}
    rules = (
        "is_active", "allowed_platforms", "allowed_categories", "user_agent_regex", "max_messages", "max_sends_per_day",
        "max_requests_per_minute", "key_cipher",
    )  # fmt: skip
    for old in restored.execute(select(ai_agents)).all():
        agent = today.get(old.key_hash)
        values = {name: getattr(agent, name) for name in rules} if agent else no_key
        restored.execute(update(ai_agents).where(ai_agents.c.id == old.id).values(**values))


async def backup_forever(store: BackupStore, clock: Callable[[], float] = time.time) -> None:
    """Make a backup a day. Checked every hour, so a restart neither skips nor repeats one."""
    while True:
        try:
            if await asyncio.to_thread(store.is_due, int(clock())):
                await asyncio.to_thread(store.create)
        except NoPassphrase:
            logger.warning("no backup made: there is no backup passphrase yet")
        except Exception:
            logger.exception("backup failed, next try in %ds", CHECK_EVERY_SECONDS)
        await asyncio.sleep(CHECK_EVERY_SECONDS)


def main() -> None:
    """Make one backup now, for the deploy script."""
    from dotenv import dotenv_values

    from functions.funcs_config import ConfigError, load_backup_settings

    root = Path(__file__).resolve().parents[1]
    try:
        folder, database, key = load_backup_settings(dotenv_values(root / ".env"), root / "config.toml")
        backup = BackupStore(folder, database, SecretBox(key)).create()
    except (ConfigError, NoPassphrase) as error:
        give_up(f"No backup was made: {error or 'there is no backup passphrase yet. Finish the setup first'}")
    good(f"An encrypted backup was made: {backup.name}")
    print(f"    It is in {folder}")


if __name__ == "__main__":
    main()
