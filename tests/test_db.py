import sqlite3

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from functions.funcs_db import SchemaOutOfDate, check_schema, create_write_engine, downgrade, migrate
from functions.funcs_account import is_new_address
from functions.funcs_proxy import caller_group
from models.tables import metadata


def test_connection_pragmas(write_engine):
    with write_engine.connect() as connection:
        assert connection.scalar(text("PRAGMA foreign_keys")) == 1
        assert connection.scalar(text("PRAGMA busy_timeout")) == 5000
        assert connection.scalar(text("PRAGMA journal_mode")) == "wal"


def test_read_engine_cannot_write(read_engine):
    with read_engine.connect() as connection, pytest.raises(OperationalError):
        connection.execute(text("DELETE FROM secrets"))


def test_failed_transaction_leaves_nothing(write_engine):
    with pytest.raises(RuntimeError), write_engine.begin() as connection:
        connection.execute(text("CREATE TABLE half_done (id INTEGER)"))
        raise RuntimeError
    with write_engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM sqlite_master WHERE name = 'half_done'")) == 0


def test_database_errors_hide_the_values(write_engine):
    with pytest.raises(OperationalError) as error, write_engine.begin() as connection:
        connection.execute(text("INSERT INTO missing VALUES (:text)"), {"text": "private words"})
    assert "private words" not in str(error.value)


def test_migrations_match_the_table_definitions(write_engine):
    with write_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), metadata) == []


def test_migrations_can_go_back_and_forward(database):
    downgrade(database, "base")
    with sqlite3.connect(database) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
    connection.close()
    assert names == {"alembic_version"}
    migrate(database)


@pytest.mark.parametrize("sessions", [[], ["198.51.100.7", "2001:db8:1:2::9", "odd"]])
def test_an_update_keeps_telling_about_new_addresses(database, sessions):
    """The list starts empty, and an empty list must not be taken for the very first login."""
    downgrade(database, "0009")
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO admin_account (id, username, password_hash, password_changed_at) VALUES (1, 'noa', 'x', 1)")
        connection.executemany("INSERT INTO admin_sessions VALUES (?, 1, 5, ?, 'x')", [(a, a) for a in sessions])
    connection.close()
    migrate(database)
    engine = create_write_engine(database)
    with engine.begin() as connection:
        for address in sessions:
            assert not is_new_address(connection, caller_group(address), 10)
        assert is_new_address(connection, "203.0.113.8", 10)
    engine.dispose()


def test_schema_check_accepts_a_migrated_database(write_engine):
    check_schema(write_engine)


def test_schema_check_refuses_an_empty_database(tmp_path):
    engine = create_write_engine(tmp_path / "empty.db")
    with pytest.raises(SchemaOutOfDate, match="alembic upgrade head"):
        check_schema(engine)
    engine.dispose()


def test_database_folder_is_private(settings):
    migrate(settings.database_path)
    assert settings.database_path.parent.stat().st_mode & 0o777 == 0o700


def test_the_version_before_can_run_on_a_newer_database(write_engine, caplog):
    """A rollback puts old code back and leaves the database as it is."""
    with write_engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = '9999'"))
    check_schema(write_engine)
    assert "newer than this version" in caplog.text


def test_the_removed_company_lookup_leaves_no_key_behind(settings):
    migrate(settings.database_path, "0013")
    engine = create_write_engine(settings.database_path)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO secrets (name, ciphertext, last4, updated_at) VALUES ('gemini_api_key', 'x', '', 1), ('wasender_api_key', 'y', '', 1)"))
        connection.execute(text("INSERT INTO settings (name, value, updated_at) VALUES ('gemini_model', 'gemini-x', 1), ('waf_agents', '8.8.8.8', 1)"))
    migrate(settings.database_path)
    with engine.connect() as connection:
        assert connection.scalars(text("SELECT name FROM secrets")).all() == ["wasender_api_key"]
        assert connection.scalars(text("SELECT name FROM settings")).all() == ["waf_agents"]
    engine.dispose()
