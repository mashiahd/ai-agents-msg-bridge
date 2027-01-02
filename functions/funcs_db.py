"""SQLite engines and migrations."""

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import URL, Engine, create_engine, event

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
BUSY_TIMEOUT_MS = 5000


class SchemaOutOfDate(Exception):
    """The database does not have the structure this code expects."""


def _create_engine(path: Path, pragmas: tuple[str, ...], begin: str) -> Engine:
    """Create an engine that sets the pragmas on every connection and controls its own transactions."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # hide_parameters: database errors must not quote message text or secrets
    engine = create_engine(URL.create("sqlite", database=str(path)), hide_parameters=True)

    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection, _record) -> None:
        dbapi_connection.isolation_level = None  # the driver's own BEGIN skips DDL, so we send it
        for pragma in (f"busy_timeout={BUSY_TIMEOUT_MS}", *pragmas):
            dbapi_connection.execute(f"PRAGMA {pragma}").close()

    @event.listens_for(engine, "begin")
    def on_begin(connection) -> None:
        connection.exec_driver_sql(begin)

    return engine


def create_write_engine(path: Path) -> Engine:
    """Engine for the single writer. Deleted text is overwritten in the file, not just unlinked."""
    return _create_engine(path, ("journal_mode=WAL", "foreign_keys=ON", "secure_delete=ON"), "BEGIN IMMEDIATE")


def create_read_engine(path: Path) -> Engine:
    """Engine for routes. SQLite itself refuses any write on it."""
    return _create_engine(path, ("foreign_keys=ON", "query_only=ON"), "BEGIN")


def create_migration_engine(path: Path) -> Engine:
    """Engine for migrations. Foreign keys are off: rebuilding a table would otherwise delete its children."""
    return _create_engine(path, ("journal_mode=WAL", "foreign_keys=OFF"), "BEGIN IMMEDIATE")


def _alembic_config(path: Path | None = None) -> Config:
    """Alembic settings, pointed at one database."""
    config = Config(ROOT / "alembic.ini")
    if path is not None:
        config.attributes["database_path"] = path
    return config


def migrate(path: Path, revision: str = "head") -> None:
    """Bring a database up to a revision."""
    command.upgrade(_alembic_config(path), revision)


def downgrade(path: Path, revision: str) -> None:
    """Take a database back to a revision."""
    command.downgrade(_alembic_config(path), revision)


def read_revision(path: Path) -> str | None:
    """Return the revision a database file is at."""
    engine = create_read_engine(path)
    try:
        with engine.connect() as connection:
            return MigrationContext.configure(connection).get_current_revision()
    finally:
        engine.dispose()


def is_known_revision(revision: str) -> bool:
    """Say whether this version of the app has the migration."""
    return revision in {script.revision for script in ScriptDirectory.from_config(_alembic_config()).walk_revisions()}


def check_schema(engine: Engine) -> None:
    """Refuse to work with a database whose migrations did not run.

    A newer database is fine: every migration must work with the version before it, or no update could be undone.
    """
    expected = ScriptDirectory.from_config(_alembic_config()).get_current_head()
    with engine.connect() as connection:
        actual = MigrationContext.configure(connection).get_current_revision()
    if actual and not is_known_revision(actual):
        logger.warning("the database is at %s, newer than this version of the app (%s)", actual, expected)
    elif actual != expected:
        raise SchemaOutOfDate(f"database is at {actual}, code needs {expected}: run alembic upgrade head")
