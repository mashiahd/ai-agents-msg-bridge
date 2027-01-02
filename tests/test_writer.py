import asyncio
import logging
import threading

import pytest
from sqlalchemy import text

from functions.funcs_logging import setup_logging
from functions.funcs_writer import QueueClosed, QueueFull, WriteQueue


@pytest.fixture
def log_table(write_engine):
    with write_engine.begin() as connection:
        connection.execute(text("CREATE TABLE log (n INTEGER)"))
    return write_engine


def insert(n):
    return lambda connection: connection.execute(text("INSERT INTO log VALUES (:n)"), {"n": n}).rowcount


def rows(engine):
    with engine.connect() as connection:
        return list(connection.scalars(text("SELECT n FROM log ORDER BY rowid")))


def test_jobs_are_written_in_order_and_drained_on_stop(log_table):
    async def scenario():
        queue = WriteQueue(log_table, max_size=100, drain_timeout=5)
        queue.start()
        for n in range(20):
            queue.submit("insert", insert(n))
        await queue.stop()

    asyncio.run(scenario())
    assert rows(log_table) == list(range(20))


def test_execute_returns_the_result(log_table):
    async def scenario():
        queue = WriteQueue(log_table, max_size=10, drain_timeout=5)
        queue.start()
        result = await queue.execute("insert", insert(1))
        await queue.stop()
        return result

    assert asyncio.run(scenario()) == 1


def test_failed_job_rolls_back_and_the_next_one_still_runs(log_table, settings):
    setup_logging(settings)
    private = "secret words"

    def broken(connection):
        insert(1)(connection)
        raise RuntimeError(private)

    async def scenario():
        queue = WriteQueue(log_table, max_size=10, drain_timeout=5)
        queue.start()
        queue.submit("broken job", broken)
        queue.submit("insert", insert(2))
        await queue.stop()

    asyncio.run(scenario())
    log = "".join(path.read_text() for path in settings.log_dir.iterdir())
    assert rows(log_table) == [2]
    assert "broken job" in log and "RuntimeError" in log
    assert "secret words" not in log


def test_execute_raises_the_job_error(log_table):
    async def scenario():
        queue = WriteQueue(log_table, max_size=10, drain_timeout=5)
        queue.start()
        try:
            await queue.execute("fail", lambda connection: 1 / 0)
        finally:
            await queue.stop()

    with pytest.raises(ZeroDivisionError):
        asyncio.run(scenario())


def test_full_queue_refuses_and_reports_its_size(log_table):
    async def scenario():
        queue = WriteQueue(log_table, max_size=2, drain_timeout=5)
        queue.submit("insert", insert(1))
        queue.submit("insert", insert(2))
        assert queue.size == 2
        with pytest.raises(QueueFull):
            queue.submit("insert", insert(3))

    asyncio.run(scenario())


def test_stopped_queue_refuses_new_jobs(log_table):
    async def scenario():
        queue = WriteQueue(log_table, max_size=10, drain_timeout=5)
        queue.start()
        await queue.stop()
        with pytest.raises(QueueClosed):
            queue.submit("insert", insert(1))

    asyncio.run(scenario())


def test_drain_gives_up_after_the_timeout_and_says_what_was_lost(log_table, caplog):
    release = threading.Event()

    async def scenario():
        queue = WriteQueue(log_table, max_size=10, drain_timeout=0.05)
        queue.start()
        queue.submit("stuck", lambda connection: release.wait(5))
        queue.submit("insert", insert(1))
        waiting = asyncio.create_task(queue.execute("insert", insert(2)))
        await asyncio.sleep(0)
        await queue.stop()
        release.set()
        with pytest.raises(QueueClosed):
            await waiting

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    assert rows(log_table) == []
    assert "3 write jobs did not finish" in caplog.text


def test_event_loop_stays_free_while_a_job_runs(log_table):
    release = threading.Event()

    async def scenario():
        queue = WriteQueue(log_table, max_size=10, drain_timeout=5)
        queue.start()
        slow = asyncio.create_task(queue.execute("slow", lambda connection: release.wait(5)))
        await asyncio.sleep(0.01)
        release.set()
        assert await slow is True
        await queue.stop()

    asyncio.run(scenario())
