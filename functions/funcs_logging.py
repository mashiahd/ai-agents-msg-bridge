"""The one place that configures logging."""

import logging
import traceback
from contextvars import ContextVar
from logging.handlers import TimedRotatingFileHandler

from functions.funcs_config import Mode, Settings

LINE_FORMAT = "[%(levelname)s] [%(asctime)s] [%(request_id)s] %(message)s"
DATE_FORMAT = "%d/%m/%y %H:%M:%S"
HISTORY_DAYS = 14
NOISY_LOGGERS = ("asyncio", "functions.funcs_connections")  # a flood of connections must not become a flood of lines
QUIET_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2", "telethon")

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class PrivateFormatter(logging.Formatter):
    """Prints where and what kind of error, never its message: that can quote chat content or secrets."""

    def format(self, record: logging.LogRecord) -> str:
        """Add the current request id to the line."""
        if record.name.partition(".")[0] == "telethon" and record.args:
            record = logging.makeLogRecord(record.__dict__ | {"args": None})  # its values can be raw chat content
        record.exc_text = None  # another handler may have cached the trace with its message
        record.request_id = request_id_var.get()
        return super().format(record)

    def formatException(self, ei) -> str:  # noqa: N802 - name set by the stdlib
        """Format a trace with its causes, without the exception messages."""
        parts: list[str] = []
        seen: set[int] = set()
        error = ei[1]
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            kind = f"{type(error).__module__}.{type(error).__qualname__}"
            frames = "".join(traceback.format_tb(error.__traceback__))
            parts.append(f"Traceback (message hidden):\n{frames}{kind}")
            error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        return "\n\nCaused by:\n".join(parts)


class _Rarely(logging.Filter):
    """Lets a few lines a minute through: a library that repeats one error must not fill the disk."""

    def __init__(self, per_minute: int) -> None:
        super().__init__()
        self._per_minute = per_minute
        self._minute, self._count = 0, 0

    def filter(self, record: logging.LogRecord) -> bool:
        """Say whether this line is written."""
        minute = int(record.created // 60)
        self._count = self._count + 1 if minute == self._minute else 1
        self._minute = minute
        return self._count <= self._per_minute


class _AppHandler:
    """Marks the handlers this module added, so a second setup replaces them."""


class _File(_AppHandler, logging.FileHandler):
    pass


class _RotatingFile(_AppHandler, TimedRotatingFileHandler):
    pass


class _Console(_AppHandler, logging.StreamHandler):
    pass


def setup_logging(settings: Settings) -> None:
    """Send every log line to the console and to a file: DEBUG in dev, INFO with 14 days of history in prod."""
    settings.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if settings.mode is Mode.DEV:
        level = logging.DEBUG
        file: logging.Handler = _File(settings.log_dir / "dev.log", encoding="utf-8")
    else:
        level = logging.INFO
        file = _RotatingFile(
            settings.log_dir / "app.log", when="midnight", backupCount=HISTORY_DAYS, encoding="utf-8"
        )

    root = logging.getLogger()
    for old in [handler for handler in root.handlers if isinstance(handler, _AppHandler)]:
        root.removeHandler(old)
        old.close()
    for handler in (file, _Console()):
        handler.setFormatter(PrivateFormatter(LINE_FORMAT, DATE_FORMAT))
        root.addHandler(handler)
    root.setLevel(level)
    for name in NOISY_LOGGERS:
        noisy = logging.getLogger(name)
        if not any(isinstance(found, _Rarely) for found in noisy.filters):
            noisy.addFilter(_Rarely(10))
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
