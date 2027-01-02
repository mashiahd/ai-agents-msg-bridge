"""What the system page shows: database size, speed, and cleaning up."""

import logging
import shutil
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)

KEPT_STEPS = 200
STEPS = ("auth", "db", "render")  # the names in the Server-Timing header


class NoRoom(Exception):
    """Not enough free disk space to compact the database."""


@dataclass(frozen=True)
class TableSize:
    """How much one table takes, with its indexes."""

    name: str
    bytes: int


@dataclass(frozen=True)
class DatabaseSize:
    """Where the space goes."""

    file_bytes: int
    wal_bytes: int  # newest changes, not in the main file yet
    free_bytes: int  # inside the file, given back by compacting
    tables: tuple[TableSize, ...]


def read_size(connection: Connection, path: Path) -> DatabaseSize:
    """Measure the database. Tables by size, largest first. Empty when this SQLite cannot tell."""
    page_size = connection.scalar(text("PRAGMA page_size"))
    free = connection.scalar(text("PRAGMA freelist_count")) * page_size
    query = text(
        "SELECT m.tbl_name AS name, SUM(s.pgsize) AS bytes FROM dbstat AS s JOIN sqlite_schema AS m ON m.name = s.name "
        "WHERE s.aggregate = TRUE GROUP BY m.tbl_name ORDER BY bytes DESC, name"
    )
    try:
        tables = tuple(TableSize(row.name, row.bytes) for row in connection.execute(query))
    except OperationalError:
        logger.info("this SQLite has no dbstat, table sizes are not shown")
        tables = ()
    wal = path.with_name(path.name + "-wal")
    return DatabaseSize(path.stat().st_size, wal.stat().st_size if wal.exists() else 0, free, tables)


def compact(engine: Engine, path: Path) -> int:
    """Rewrite the database file without gaps. Returns the bytes saved. Run it as an exclusive write job."""
    before = path.stat().st_size
    if shutil.disk_usage(path.parent).free < 2 * before + 10 * 1024**2:
        raise NoRoom
    connection = engine.raw_connection()
    try:
        connection.driver_connection.execute("VACUUM")
        connection.driver_connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    finally:
        connection.close()
    saved = max(0, before - path.stat().st_size)
    logger.info("database compacted, %d bytes saved", saved)
    return saved


class StepTimes:
    """How long the parts of an agent's request take, since the app started."""

    def __init__(self) -> None:
        self._times = {name: deque(maxlen=KEPT_STEPS) for name in STEPS}

    def add(self, header: str) -> None:
        """Read a Server-Timing header."""
        for part in header.split(","):
            name, _, value = part.strip().partition(";dur=")
            if name in self._times:
                self._times[name].append(float(value))

    def medians(self) -> dict[str, float | None]:
        """Return the middle time of each part in milliseconds."""
        return {name: median(times) if times else None for name, times in self._times.items()}
