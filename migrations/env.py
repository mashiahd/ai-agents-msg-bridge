"""Runs migrations against the database named in config.toml, or the one the caller passed in."""

from pathlib import Path

from alembic import context
from sqlalchemy import text

from functions.funcs_config import read_database_path
from functions.funcs_db import create_migration_engine
from models.tables import metadata

if context.is_offline_mode():
    raise SystemExit("offline migrations are not supported")

path = context.config.attributes.get("database_path") or read_database_path(
    Path(__file__).resolve().parents[1] / "config.toml"
)
engine = create_migration_engine(path)
try:
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=metadata,
            render_as_batch=True,
            transactional_ddl=True,  # one failed step undoes the whole run
        )
        with context.begin_transaction():
            context.run_migrations()
            if connection.execute(text("PRAGMA foreign_key_check")).first():
                raise RuntimeError("migration would leave broken foreign keys, rolled back")
finally:
    engine.dispose()
