import dataclasses
import logging
import pytest
from logging.handlers import TimedRotatingFileHandler

from functions.funcs_config import Mode
from functions.funcs_logging import request_id_var, setup_logging


def written(settings):
    return "".join(path.read_text() for path in settings.log_dir.iterdir())


def test_dev_writes_debug_lines_to_a_file(settings):
    setup_logging(settings)
    logging.getLogger("app").debug("hello")
    assert "[DEBUG]" in written(settings) and "hello" in written(settings)


def test_prod_writes_info_and_keeps_14_days(settings):
    setup_logging(dataclasses.replace(settings, mode=Mode.PROD))
    logging.getLogger("app").debug("too detailed")
    logging.getLogger("app").info("started")
    assert "started" in written(settings) and "too detailed" not in written(settings)
    rotating = [h for h in logging.getLogger().handlers if isinstance(h, TimedRotatingFileHandler)]
    assert [(h.when, h.backupCount) for h in rotating] == [("MIDNIGHT", 14)]


def test_every_line_carries_the_request_id(settings):
    setup_logging(settings)
    token = request_id_var.set("abc-123")
    logging.getLogger("app").info("inside")
    request_id_var.reset(token)
    logging.getLogger("app").info("outside")
    inside, outside = written(settings).splitlines()
    assert "[abc-123] inside" in inside and "[-] outside" in outside


def test_chatty_libraries_stay_quiet(settings):
    setup_logging(settings)
    for name in ("httpx", "httpcore", "httpx2", "httpcore2", "telethon"):
        logging.getLogger(name).info("https://example.test/?key=secret")
    assert "secret" not in written(settings)


def test_setting_up_twice_does_not_double_the_lines(settings):
    setup_logging(settings)
    setup_logging(settings)
    logging.getLogger("app").info("once")
    assert written(settings).count("once") == 1


def test_traces_keep_the_place_and_type_but_not_the_message(settings):
    setup_logging(settings)
    private = "secret words"
    try:
        try:
            raise ValueError(private)
        except ValueError as cause:
            raise RuntimeError(private) from cause
    except RuntimeError:
        logging.getLogger("app").exception("import failed")
    log = written(settings)
    assert "test_logging.py" in log and "RuntimeError" in log and "ValueError" in log
    assert "secret words" not in log


@pytest.mark.parametrize("name", ["asyncio", "functions.funcs_connections"])
def test_a_repeated_line_cannot_fill_the_disk(settings, name):
    logging.getLogger(name).filters.clear()  # other tests used up this minute
    setup_logging(settings)
    for _ in range(500):
        logging.getLogger(name).error("the same trouble again")
    log = "".join(path.read_text() for path in settings.log_dir.iterdir())
    assert 1 <= log.count("the same trouble again") <= 20
