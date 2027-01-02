"""Backups: unreadable without the passphrase, and a restore never undoes a deletion."""

import asyncio
import dataclasses
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, text, update

from app import create_app
from functions import funcs_backup
from functions.funcs_account import (
    enable_otp, find_session, is_password, new_otp_secret, open_session, prepare_login, read_account, read_login,
    stop_otp, store_login,
)  # fmt: skip
from functions.funcs_agents import (
    AgentForm, create_agent, get_agent, read_key, find_agent_by_key, revoke_key, rotate_key, set_agent_active, update_agent,
)  # fmt: skip
from functions.funcs_backup import (
    KEEP_DAYS, MAGIC, BackupStore, NewerBackup, NoPassphrase, NotABackup, WrongPassphrase, backup_forever,
    carry_over, new_passphrase, seal, unseal,
)  # fmt: skip
from functions.funcs_chats import ChatForm, approve_chat, exclude_chat
from functions.funcs_crypto import SecretBox
from functions.funcs_db import create_read_engine, create_write_engine, migrate
from functions.funcs_ingest import apply_event
from functions.funcs_secrets import SecretName, delete_secret, read_secret, save_secret
from functions.funcs_settings import SettingName, read_settings, save_setting
from functions.funcs_writer import WriteQueue
from models.events import ChatRef, ChatType, MessageType, NormalizedMessage, NormalizedRevoke, Platform, Quote
from models.tables import admin_sessions, ai_agents, chats, messages, monitors
from models.tables import settings as settings_table

WA = Platform.WHATSAPP
PASSPHRASE = "correct-horse-battery"
DAY = 86400
PRIVATE_TEXT = "very private words"


@pytest.fixture(autouse=True)
def fast_key(monkeypatch):
    """The real key derivation is slow on purpose."""
    real = funcs_backup.Scrypt
    monkeypatch.setattr(funcs_backup, "Scrypt", lambda **values: real(**values | {"n": 2}))


@pytest.fixture
def box(settings):
    return SecretBox(settings.fernet_key)


@pytest.fixture
def store(settings, write_engine, box):
    with write_engine.begin() as connection:
        save_secret(connection, box, SecretName.BACKUP_PASSPHRASE, PASSPHRASE, now=1)
    return BackupStore(settings.backup_dir, settings.database_path, box)


def group(name):
    return ChatRef(ChatType.GROUP, (f"{name}@g.us",))


def send(connection, chat, message_id, words=PRIVATE_TEXT, at=None):
    now = time.time_ns() // 10**6
    event = NormalizedMessage(WA, group(chat), message_id, True, at or now, MessageType.TEXT, None, words)
    apply_event(connection, event, now)


def add_chat(connection, name):
    send(connection, name, "first")
    chat_id = connection.scalar(select(chats.c.id).order_by(chats.c.id.desc()).limit(1))
    approve_chat(connection, WA, chat_id, ChatForm(name, "school"))
    return chat_id


def texts(engine):
    with engine.connect() as connection:
        return dict(connection.execute(select(messages.c.external_msg_id, messages.c.text)).all())


def read(store, backup):
    return store.path(backup.name).read_bytes()


def test_a_backup_is_private_and_complete(store, write_engine, settings):
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        send(connection, "kita", "m1")
    backup = store.create()
    path = store.path(backup.name)
    assert path.stat().st_mode & 0o777 == 0o600 and settings.backup_dir.stat().st_mode & 0o777 == 0o700
    sealed = path.read_bytes()
    assert PRIVATE_TEXT.encode() not in sealed and b"SQLite" not in sealed
    assert PRIVATE_TEXT.encode() in unseal(sealed, PASSPHRASE)
    assert [item.name for item in settings.backup_dir.iterdir()] == [backup.name]


def test_restore_brings_the_data_back(store, write_engine, read_engine):
    with write_engine.begin() as connection:
        chat_id = add_chat(connection, "kita")
        send(connection, "kita", "m1")
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        connection.execute(messages.delete())
        connection.execute(update(chats).where(chats.c.id == chat_id).values(alias="broken"))
        send(connection, "kita", "m2")
    with read_engine.connect() as open_reader:
        assert open_reader.scalar(select(chats.c.alias)) == "broken"
        open_reader.rollback()
        store.restore(sealed, f" {PASSPHRASE}\n", write_engine)
        assert open_reader.scalar(select(chats.c.alias)) == "kita"
    assert texts(read_engine) == {"m1": PRIVATE_TEXT}
    assert [backup.is_safety_copy for backup in store.list()].count(True) == 1


def test_restore_does_not_undo_deletions(store, write_engine, settings, box):
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        send(connection, "kita", "gone", "deleted words")
        send(connection, "kita", "old", "expired words", at=time.time_ns() // 10**6 - 2 * DAY * 1000)
        excluded = add_chat(connection, "work")
        send(connection, "work", "w1", "excluded words")
        form = AgentForm("A", "a", "", ("whatsapp",), ("school",))
        agents = {}
        for slug in ("same", "rotated", "revoked", "off", "missing"):
            agents[slug] = create_agent(connection, dataclasses.replace(form, slug=slug), 1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        apply_event(connection, NormalizedRevoke(WA, group("kita"), "gone"), time.time_ns() // 10**6)
        connection.execute(update(chats).where(chats.c.alias == "kita").values(retention_days=1))
        exclude_chat(connection, WA, excluded)
        new_key = rotate_key(connection, agents["rotated"][0], 2)
        revoke_key(connection, agents["revoked"][0], 2)
        set_agent_active(connection, agents["off"][0], False)
        connection.execute(ai_agents.delete().where(ai_agents.c.slug == "missing"))
        narrow = dataclasses.replace(form, slug="same", categories=("work",))
        update_agent(connection, agents["same"][0], narrow)
    store.restore(sealed, PASSPHRASE, write_engine)
    engine = create_read_engine(settings.database_path)
    assert texts(engine) == {"gone": None}  # "old" is past the retention of today
    with engine.connect() as connection:
        works = {slug: find_agent_by_key(connection, key.value) is not None for slug, (_, key) in agents.items()}
        assert works == {"same": True, "rotated": False, "revoked": False, "off": False, "missing": False}
        assert find_agent_by_key(connection, new_key.value) is None  # nothing proves it is the same agent
        assert find_agent_by_key(connection, agents["same"][1].value).categories == ("work",)
    engine.dispose()
    for file in settings.database_path.parent.iterdir():
        assert b"deleted words" not in file.read_bytes() and b"excluded words" not in file.read_bytes()


def revoke(engine, chat, message_id):
    with engine.begin() as connection:
        apply_event(connection, NormalizedRevoke(WA, group(chat), message_id), time.time_ns() // 10**6)


def test_a_second_restore_still_knows_every_deletion(store, write_engine, read_engine):
    oldest = read(store, store.create(int(time.time()) - 60))
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        send(connection, "kita", "m1")
        excluded = add_chat(connection, "work")
        send(connection, "work", "w1")
    newer = read(store, store.create())
    revoke(write_engine, "kita", "m1")
    with write_engine.begin() as connection:
        exclude_chat(connection, WA, excluded)
    store.restore(oldest, PASSPHRASE, write_engine)
    store.restore(newer, PASSPHRASE, write_engine)
    assert texts(read_engine) == {"m1": None}
    with read_engine.connect() as connection:
        assert set(connection.scalars(select(chats.c.state))) == {"approved", "excluded"}


def test_a_restore_does_not_bring_back_the_quote_of_a_deleted_message(store, write_engine, read_engine):
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        quote = Quote("never stored", MessageType.TEXT, None, PRIVATE_TEXT)
        now = time.time_ns() // 10**6
        reply = NormalizedMessage(WA, group("kita"), "reply", True, now, MessageType.TEXT, None, "ok", quote=quote)
        apply_event(connection, reply, now)
    sealed = read(store, store.create())
    revoke(write_engine, "kita", "never stored")
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert connection.execute(select(messages.c.quoted_type, messages.c.quoted_preview)).one() == ("revoked", None)


def test_a_restore_keeps_lock_discovery_of_today(store, write_engine, read_engine):
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        save_setting(connection, SettingName.LOCK_DISCOVERY_WHATSAPP, "off", 1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.LOCK_DISCOVERY_WHATSAPP, "on", 2)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert read_settings(connection)[SettingName.LOCK_DISCOVERY_WHATSAPP] == "on"


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TRIGGER t AFTER INSERT ON monitors BEGIN DELETE FROM chats; END",
        "CREATE VIEW v AS SELECT 1",
        "DROP TABLE agent_ips",
        "CREATE TABLE more (id)",
        "ALTER TABLE chats ADD COLUMN more TEXT",
        "DROP INDEX ix_messages_external",
    ],
)
def test_a_backup_with_another_structure_is_refused(store, write_engine, tmp_path, statement):
    path = tmp_path / "made.db"
    migrate(path)
    with sqlite3.connect(path) as connection:
        connection.execute(statement)
    connection.close()
    with pytest.raises(NotABackup):
        store.restore(seal(path.read_bytes(), "x"), "x", write_engine)


def test_a_killed_restore_leaves_nothing_after_the_next_start(store, settings):
    folder = settings.database_path.parent
    (folder / "restore-abc").mkdir()
    (folder / "restore-abc" / "draft.db").write_text(PRIVATE_TEXT)
    (folder / "restore-notes.txt").write_text("mine")
    store.clean_up()
    assert not (folder / "restore-abc").exists() and (folder / "restore-notes.txt").exists()
    assert settings.database_path.exists()


def test_a_backup_from_the_future_does_not_stop_the_daily_one(store):
    now = 1_800_000_000
    store.create(now + 90 * DAY)
    assert store.is_due(now) and store.latest(now) is None


def test_a_chat_keeps_the_category_of_today(store, write_engine, read_engine):
    with write_engine.begin() as connection:
        chat_id = add_chat(connection, "kita")
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        connection.execute(update(chats).where(chats.c.id == chat_id).values(category="private", alias="other"))
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert connection.execute(select(chats.c.category, chats.c.alias)).one() == ("private", "kita")


def test_an_emptied_server_is_not_a_new_one(store, write_engine, read_engine):
    empty = read(store, store.create(now=1_800_000_000))
    with write_engine.begin() as connection:
        agent_id, key = create_agent(connection, AgentForm("A", "a", "", ("whatsapp",), ("school",)), 1)
    full = read(store, store.create(now=1_800_000_001))
    with write_engine.begin() as connection:
        revoke_key(connection, agent_id, 2)
    store.restore(empty, PASSPHRASE, write_engine)
    store.restore(full, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert find_agent_by_key(connection, key.value) is None


def test_a_key_never_moves_to_another_agent(store, write_engine, read_engine):
    form = AgentForm("A", "one", "", ("whatsapp",), ("school",))
    with write_engine.begin() as connection:
        create_agent(connection, form, 1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        connection.execute(ai_agents.delete())
        connection.execute(text("DELETE FROM sqlite_sequence"))
        other_id, other_key = create_agent(connection, dataclasses.replace(form, slug="two"), 5)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert other_id == 1 and find_agent_by_key(connection, other_key.value) is None


@pytest.mark.parametrize("now_stored", ["new-webhook-secret", None])
def test_an_old_provider_secret_does_not_come_back(store, write_engine, read_engine, box, now_stored):
    name = SecretName.WASENDER_WEBHOOK_SECRET
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        save_secret(connection, box, name, "old-webhook-secret", now=1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        delete_secret(connection, name)
        if now_stored:
            save_secret(connection, box, name, now_stored, now=2)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert read_secret(connection, box, name) == now_stored


def test_a_new_server_gets_the_keys_and_secrets(store, write_engine, box, tmp_path):
    with write_engine.begin() as connection:
        save_secret(connection, box, SecretName.WASENDER_WEBHOOK_SECRET, "webhook-secret", now=1)
        key = create_agent(connection, AgentForm("A", "a", "", ("whatsapp",), ("school",)), 1)[1]
    sealed = read(store, store.create())
    path = tmp_path / "new" / "app.db"
    migrate(path)
    engine = create_write_engine(path)
    with engine.begin() as connection:
        save_secret(connection, box, SecretName.BACKUP_PASSPHRASE, "of-the-new-server", now=1)
    BackupStore(tmp_path / "new" / "backups", path, box).restore(sealed, PASSPHRASE, engine)
    with engine.connect() as connection:
        assert find_agent_by_key(connection, key.value)
        assert read_secret(connection, box, SecretName.WASENDER_WEBHOOK_SECRET) == "webhook-secret"
        assert read_secret(connection, box, SecretName.BACKUP_PASSPHRASE) == "of-the-new-server"
    engine.dispose()


def test_expired_messages_do_not_come_back(store, write_engine, read_engine):
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        send(connection, "kita", "m1")
        connection.execute(update(messages).values(timestamp=time.time_ns() // 10**6 - 4 * DAY * 1000))
    store.restore(read(store, store.create()), PASSPHRASE, write_engine)
    assert texts(read_engine) == {}


def test_restore_keeps_this_servers_own_settings(store, write_engine, read_engine, box):
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PROXY_ADDRESSES, "10.0.0.1", now=1)
        save_setting(connection, SettingName.BACKUP_DOWNLOADED_AT, "5", now=1)
        save_setting(connection, SettingName.AGENT_RULES, "from the backup", now=1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PROXY_ADDRESSES, "10.0.0.2", now=2)
        save_setting(connection, SettingName.PUBLIC_HOST, "hub.example.com", now=2)
        save_setting(connection, SettingName.AGENT_RULES, "newer", now=2)
        save_secret(connection, box, SecretName.BACKUP_PASSPHRASE, "a-newer-passphrase", now=2)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        found = read_settings(connection)
        assert read_secret(connection, box, SecretName.BACKUP_PASSPHRASE) == "a-newer-passphrase"
    assert found[SettingName.PROXY_ADDRESSES] == "10.0.0.2" and found[SettingName.PUBLIC_HOST] == "hub.example.com"
    assert found[SettingName.AGENT_RULES] == "from the backup"


def test_a_restore_never_changes_who_may_log_in(store, write_engine, read_engine, box):
    """A backup can be old, or come from another server. It must not bring its password or phone along."""
    with write_engine.begin() as connection:
        store_login(connection, prepare_login("old", "password-of-the-backup"), 1)
        enable_otp(connection, box, new_otp_secret(), 0, 1)
        open_session(connection, "10.0.0.1", "old browser", 1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        store_login(connection, prepare_login("noa", "password-of-today"), 2)
        stop_otp(connection)
        token = open_session(connection, "10.0.0.2", "this browser", int(time.time()))
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        name, hashed, _ = read_login(connection)
        assert name == "noa" and is_password("password-of-today", hashed)
        assert read_account(connection).otp_enabled_at is None
        assert read_secret(connection, box, SecretName.ADMIN_OTP) is None
        assert find_session(connection, token, int(time.time())) is not None  # the admin stays logged in
        assert connection.scalar(select(func.count()).select_from(admin_sessions)) == 1


def test_an_older_backup_is_migrated(store, write_engine, read_engine, tmp_path):
    old = tmp_path / "old.db"
    migrate(old, "0002")
    store.restore(seal(old.read_bytes(), "x"), "x", write_engine)
    assert texts(read_engine) == {}


def broken_databases(tmp_path):
    newer, foreign, plain = (tmp_path / name for name in ("newer.db", "foreign.db", "plain.db"))
    for path in (newer, foreign):
        migrate(path)
    for path, statement in (
        (newer, "UPDATE alembic_version SET version_num = '9999'"),
        (foreign, "INSERT INTO chat_identities VALUES ('whatsapp', 'x', 99)"),
        (plain, "CREATE TABLE anything (id)"),
    ):
        with sqlite3.connect(path) as connection:
            connection.execute(statement)
        connection.close()
    return newer.read_bytes(), foreign.read_bytes(), plain.read_bytes()


def test_a_bad_backup_changes_nothing(store, write_engine, read_engine, tmp_path, settings):
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        send(connection, "kita", "m1")
    good = read(store, store.create())
    newer, foreign, plain = broken_databases(tmp_path)
    damaged = bytearray(good)
    damaged[-1] ^= 1
    for sealed, passphrase, error in (
        (good, "wrong", WrongPassphrase),
        (bytes(damaged), PASSPHRASE, WrongPassphrase),
        (b"", PASSPHRASE, NotABackup),
        (MAGIC, PASSPHRASE, NotABackup),
        (b"SQLite format 3", PASSPHRASE, NotABackup),
        (seal(b"not a database" * 99, "x"), "x", NotABackup),
        (seal(b"", "x"), "x", NotABackup),
        (seal(plain, "x"), "x", NotABackup),
        (seal(foreign, "x"), "x", NotABackup),
        (seal(newer, "x"), "x", NewerBackup),
    ):
        with pytest.raises(error):
            store.restore(sealed, passphrase, write_engine)
    assert texts(read_engine) == {"m1": PRIVATE_TEXT}
    assert not list(settings.database_path.parent.glob("restore-*"))
    assert len(store.list()) == 1  # no safety copy for a restore that never began


def test_old_backups_are_deleted(store, settings):
    now = 1_800_000_000
    names = [store.create(now - days * DAY).name for days in (KEEP_DAYS + 2, KEEP_DAYS - 1, 1)]
    (settings.backup_dir / "notes.txt").write_text("mine")
    store.create(now)
    assert names[0] not in {backup.name for backup in store.list()}
    assert len(store.list()) == 3 and (settings.backup_dir / "notes.txt").exists()


def test_one_backup_a_day(store):
    now = 1_800_000_000
    assert store.is_due(now)
    store.create(now)
    assert not store.is_due(now + DAY - 1) and store.is_due(now + DAY)
    store.create(now + DAY, safety_copy=True)
    assert store.is_due(now + DAY)


def test_only_listed_names_have_a_path(store, settings):
    backup = store.create()
    assert store.path(backup.name)
    (settings.backup_dir / "x.bak").write_text("x")
    for name in ("../app.db", "x.bak", f"./{backup.name}", "", "backup-20260101-000000.bak"):
        assert store.path(name) is None


def test_no_passphrase_no_backup(settings, database, box, caplog):
    store = BackupStore(settings.backup_dir, settings.database_path, box)
    with pytest.raises(NoPassphrase):
        store.create()

    async def run():
        task = asyncio.create_task(backup_forever(store))
        await asyncio.sleep(0.3)
        task.cancel()

    asyncio.run(run())
    assert "there is no backup passphrase yet" in caplog.text


def test_passphrases_are_strong_and_different():
    first, second = new_passphrase(), new_passphrase()
    assert first != second and len(first) == 35


def test_an_exclusive_job_runs_alone_and_in_order(write_engine):
    steps = []

    async def run():
        queue = WriteQueue(write_engine, 10, 5)
        queue.start()
        before = queue.enqueue("before", lambda _: steps.append("before"))
        alone = asyncio.create_task(queue.execute_exclusive("alone", lambda engine: steps.append(engine is write_engine)))
        await asyncio.sleep(0)
        await queue.execute("after", lambda connection: steps.append(connection.scalar(text("SELECT 'after'"))))
        await asyncio.gather(before, alone)
        with pytest.raises(ValueError):
            await queue.execute_exclusive("bad", lambda _: int("x"))
        await queue.stop()

    asyncio.run(run())
    assert steps == ["before", True, "after"]


def test_alert_choices_of_today_stay_but_a_new_server_takes_them(write_engine, tmp_path):
    def fill(connection, hours, heard):
        save_setting(connection, SettingName.STALE_HOURS_WASENDER, hours, 1)
        save_setting(connection, SettingName.NOTIFY_GMAIL, "critical", 1)
        save_setting(connection, SettingName.GREENAPI_INSTANCE, hours, 1)  # must stay with the key of this server
        save_setting(connection, SettingName.GREENAPI_STATE, "notAuthorized", 1)
        connection.execute(insert(monitors).values(source="wasender", last_event_at=heard))

    def restore_onto(name, today):
        path = tmp_path / name / "a.db"
        path.parent.mkdir()
        migrate(path)
        old = create_write_engine(path)
        try:
            with write_engine.begin() as current, old.begin() as restored:
                fill(restored, "5", 100)
                if today:
                    add_chat(current, "today")
                    fill(current, "9", 900)
                    current.execute(delete(settings_table).where(settings_table.c.name == "notify_gmail"))
                carry_over(current, restored)
                return read_settings(restored), restored.execute(select(monitors.c.last_event_at)).all()
        finally:
            old.dispose()

    stored, heard = restore_onto("new", today=False)
    assert (stored[SettingName.STALE_HOURS_WASENDER], stored[SettingName.NOTIFY_GMAIL], heard) == ("5", "critical", [])
    assert stored[SettingName.GREENAPI_INSTANCE] == "5" and SettingName.GREENAPI_STATE not in stored
    stored, heard = restore_onto("used", today=True)
    assert (stored[SettingName.STALE_HOURS_WASENDER], heard) == ("9", [(900,)])
    assert stored[SettingName.GREENAPI_INSTANCE] == "9"
    assert SettingName.NOTIFY_GMAIL not in stored


def test_deletions_from_before_the_table_are_remembered(tmp_path):
    path = tmp_path / "old.db"
    migrate(path, "0005")
    with sqlite3.connect(path) as connection:
        for chat, kind, name in ((1, "group", "1@g.us"), (2, "private", "2@lid")):
            row = "INSERT INTO chats VALUES (?,'whatsapp',?,'approved',NULL,NULL,NULL,'',3,NULL,1,1)"
            connection.execute(row, (chat, kind))
            connection.execute("INSERT INTO chat_identities VALUES ('whatsapp', ?, ?)", (name, chat))
        insert_row = (
            "INSERT INTO messages (chat_id, external_msg_id, from_me, timestamp, msg_type, is_deleted, "
            "reply_to_msg_id, quoted_type) VALUES (?, ?, 0, 1, 'text', ?, ?, ?)"
        )
        connection.execute(insert_row, (1, "gone", 1, None, None))
        connection.execute(insert_row, (2, "reply", 0, "never stored", "revoked"))
        connection.execute(insert_row, (2, "normal", 0, "gone too", "text"))
    connection.close()
    migrate(path)
    with sqlite3.connect(path) as connection:
        rows = connection.execute("SELECT platform, scope, external_msg_id FROM revocations").fetchall()
    connection.close()
    assert set(rows) == {("whatsapp", "1@g.us", "gone"), ("whatsapp", "private", "never stored")}


def test_starting_the_app_cleans_up_a_killed_restore(settings, database):
    left = settings.database_path.parent / "restore-abc"
    left.mkdir()
    (left / "draft.db").write_text(PRIVATE_TEXT)
    with TestClient(create_app(settings)):
        assert not left.exists()


def test_a_backup_too_big_to_upload_is_told(store, monkeypatch, caplog):
    monkeypatch.setattr(funcs_backup, "MAX_UPLOAD_BYTES", 10)
    store.create()
    assert "too big" in caplog.text


def test_a_restore_switches_sending_off(store, write_engine, read_engine):
    """The alias and the address of a chat come from the backup: a message could reach another person."""
    may = AgentForm("A", "a", "", ("whatsapp",), ("school",), max_sends_per_day="50")
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        connection.execute(update(chats).values(allow_sending=1))
        agents = {slug: create_agent(connection, dataclasses.replace(may, slug=slug), 1)[0] for slug in ("a", "b", "c")}
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        update_agent(connection, agents["b"], dataclasses.replace(may, slug="b", max_sends_per_day="0"))
        rotate_key(connection, agents["c"], 2)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert connection.scalar(select(chats.c.allow_sending)) == 0
        limits = dict(connection.execute(select(ai_agents.c.slug, ai_agents.c.max_sends_per_day)).all())
    assert limits == {"a": 50, "b": 0, "c": 0}  # c has no key we can trust, so nobody decided on it


@pytest.mark.parametrize("twin_state", ["none", "pending", "excluded"])
def test_a_deletion_under_another_id_survives_a_restore(store, write_engine, read_engine, twin_state):
    """The deletion can name the person by an id that belongs to a chat we do not read."""
    by_account, by_phone = (ChatRef(ChatType.PRIVATE, (name,)) for name in ("111@lid", "972500000001@s.whatsapp.net"))
    now = time.time_ns() // 10**6

    def talk(connection, ref, message_id):
        event = NormalizedMessage(WA, ref, message_id, True, now, MessageType.TEXT, None, PRIVATE_TEXT)
        apply_event(connection, event, now)
        return connection.scalar(select(chats.c.id).order_by(chats.c.id.desc()).limit(1))

    with write_engine.begin() as connection:
        if twin_state != "none":
            twin = talk(connection, by_phone, "x")
            if twin_state == "excluded":
                exclude_chat(connection, WA, twin)
        approve_chat(connection, WA, talk(connection, by_account, "y"), ChatForm("dana", "school"))
        talk(connection, by_account, "m1")
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        apply_event(connection, NormalizedRevoke(WA, by_phone, "m1"), now)
    assert texts(read_engine) == {"m1": None}
    store.restore(sealed, PASSPHRASE, write_engine)
    assert texts(read_engine) == {"m1": None}


def test_a_restore_keeps_a_new_message_that_uses_an_old_id_again(store, write_engine, read_engine):
    now, hour = time.time_ns() // 10**6, 3_600_000
    revoked = NormalizedRevoke(WA, group("kita"), "7")
    with write_engine.begin() as connection:
        add_chat(connection, "kita")
        apply_event(connection, revoked, now - 2 * hour)
        send(connection, "kita", "7", "a new message", at=now - hour)
    sealed = read(store, store.create())
    store.restore(sealed, PASSPHRASE, write_engine)
    assert texts(read_engine) == {"7": "a new message"}
    with write_engine.begin() as connection:  # and when that one is deleted too, it stays deleted
        apply_event(connection, revoked, now)
    store.restore(sealed, PASSPHRASE, write_engine)
    assert texts(read_engine) == {"7": None}


def test_the_backup_command_says_what_happened(store, settings, monkeypatch, capsys):
    values = (settings.backup_dir, settings.database_path, settings.fernet_key)
    monkeypatch.setattr("functions.funcs_config.load_backup_settings", lambda *_: values)
    funcs_backup.main()
    shown = capsys.readouterr().out
    assert "✓ An encrypted backup was made: backup-" in shown and str(settings.backup_dir) in shown
    assert "\x1b" not in shown  # not a terminal


def test_a_password_changed_during_a_restore_stays_changed(store, write_engine, read_engine, monkeypatch):
    with write_engine.begin() as connection:
        store_login(connection, prepare_login("noa", "password-of-the-backup"), 1)
    sealed = read(store, store.create())
    real = store.create

    def create(*args, **more):  # the safety copy takes a while, and the command on the server is another process
        with write_engine.begin() as connection:
            store_login(connection, prepare_login("noa", "changed-meanwhile"), 9)
        return real(*args, **more)

    monkeypatch.setattr(store, "create", create)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert is_password("changed-meanwhile", read_login(connection)[1])


def test_every_limit_of_an_agent_stays_as_it_is_today(store, write_engine, read_engine):
    """A backup is older: an agent that was limited since then must not get its old freedom back."""
    form = AgentForm("A", "a", "", ("whatsapp",), ("school",), "400", "50", "300")
    with write_engine.begin() as connection:
        agent_id, _ = create_agent(connection, form, 1)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        update_agent(connection, agent_id, AgentForm("A", "a", "^Muse/", ("whatsapp",), (), "10", "1", "2"))
        before = get_agent(connection, agent_id)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert get_agent(connection, agent_id) == before


def test_a_restored_key_can_still_be_shown(store, write_engine, read_engine, box):
    with write_engine.begin() as connection:
        agent_id, key = create_agent(connection, AgentForm("A", "a", "", ("whatsapp",), ("school",)), 1, box)
        gone, _ = create_agent(connection, AgentForm("B", "b", "", ("whatsapp",), ("school",)), 1, box)
    sealed = read(store, store.create())
    with write_engine.begin() as connection:
        rotate_key(connection, gone, 2, box)
    store.restore(sealed, PASSPHRASE, write_engine)
    with read_engine.connect() as connection:
        assert read_key(connection, box, agent_id) == key.value
        assert read_key(connection, box, gone) is None  # a key that does not work any more
