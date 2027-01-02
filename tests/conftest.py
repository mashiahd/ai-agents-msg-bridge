"""Shared fixtures: throwaway settings and a fresh migrated database per test."""

import asyncio
import dataclasses
import logging
import shutil

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import create_app
from functions.funcs_account import prepare_login, store_login
from functions.funcs_config import Mode, Settings
from functions.funcs_db import create_read_engine, create_write_engine, migrate
from functions.funcs_settings import SettingName, save_setting


@pytest.fixture(autouse=True)
def restore_logging():
    """Undo whatever a test did to the global logging setup."""
    root = logging.getLogger()
    before = root.handlers[:]
    yield
    for handler in root.handlers[:]:
        if handler not in before:
            root.removeHandler(handler)
            handler.close()


@pytest.fixture(autouse=True)
def no_library_check(monkeypatch):
    """Starting the app must not ask PyPI or GitHub. Tests of the check call it themselves."""
    monkeypatch.setattr("app.UpdateChecker.run", lambda _: asyncio.sleep(0))
    monkeypatch.setattr("app.ReleaseChecker.run", lambda _: asyncio.sleep(0))


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Dev settings that only ever touch the test's temp folder."""
    return Settings(
        mode=Mode.DEV,
        lan=False,
        host="127.0.0.1",
        port=8000,
        fernet_key=Fernet.generate_key().decode(),
        database_path=tmp_path / "data" / "app.db",
        log_dir=tmp_path / "logs",
        queue_max_size=100,
        drain_timeout_seconds=5,
        cookie_secure=False,
        tls_cert_file=None,
        tls_key_file=None,
        backup_dir=tmp_path / "backups",
    )


@pytest.fixture(scope="session")
def migrated(tmp_path_factory):
    """One database built by running the real migrations. Every test gets a copy: building it takes far longer."""
    path = tmp_path_factory.mktemp("migrated") / "app.db"
    migrate(path)
    return path


@pytest.fixture
def database(settings, migrated):
    """Path of a fresh migrated database."""
    settings.database_path.parent.mkdir(mode=0o700)
    shutil.copy(migrated, settings.database_path)
    return settings.database_path


@pytest.fixture
def write_engine(database):
    """Engine that may write."""
    engine = create_write_engine(database)
    yield engine
    engine.dispose()


@pytest.fixture
def read_engine(database):
    """Engine that may only read."""
    engine = create_read_engine(database)
    yield engine
    engine.dispose()


PROXY = "192.0.2.10"
ADMIN = ("noa", "correct-horse-battery")


@pytest.fixture(autouse=True)
def fast_passwords(monkeypatch):
    """The real hash is slow on purpose."""
    monkeypatch.setattr("functions.funcs_account.SCRYPT_LOG_N", 4)
    monkeypatch.setattr("functions.funcs_account.SCRYPT_P", 1)


@pytest.fixture
def prod(settings, write_engine) -> Settings:
    """Production settings with a trusted proxy at PROXY and an account for ADMIN."""
    with write_engine.begin() as connection:
        save_setting(connection, SettingName.PROXY_ADDRESSES, PROXY, now=1)
        store_login(connection, prepare_login(*ADMIN), 1)
    return dataclasses.replace(settings, mode=Mode.PROD, cookie_secure=True, host="192.0.2.1")


@pytest.fixture
def client(settings, database):
    """Client for the running app, startup and shutdown included."""
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8000", raise_server_exceptions=False) as test_client:
        yield test_client
