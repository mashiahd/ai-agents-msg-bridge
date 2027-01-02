import asyncio
import dataclasses
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from waiting import wait_for

from app import create_app
from functions.funcs_config import Mode
from functions.funcs_db import SchemaOutOfDate
from functions.funcs_openapi import render_openapi

LOCAL = "http://127.0.0.1:8000"


def log_text(settings):
    return "".join(path.read_text() for path in settings.log_dir.iterdir())


def test_healthz(client):
    response = client.get("/healthz")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


def test_unknown_path_is_404(client):
    assert client.get("/nope").status_code == 404


def test_start_refuses_a_database_without_migrations(settings):
    with pytest.raises(SchemaOutOfDate), TestClient(create_app(settings)):
        pass


def test_shutdown_writes_what_is_still_queued(settings, write_engine):
    app = create_app(settings)
    with TestClient(app):
        for n in range(10):
            app.state.write_queue.submit(
                "insert",
                lambda connection, n=n: connection.execute(
                    text("INSERT INTO secrets VALUES (:n, 'x', '', 0)"), {"n": f"s{n}"}
                ),
            )
    with write_engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM secrets")) == 10


def test_request_id_is_kept_when_valid(client, settings):
    response = client.get("/healthz", headers={"X-Request-ID": "from-nginx-1"})
    assert response.headers["X-Request-ID"] == "from-nginx-1"
    assert "[from-nginx-1] GET /healthz 200" in log_text(settings)


@pytest.mark.parametrize("bad", ["a b", "x" * 65, "[ERROR]"])
def test_bad_request_id_is_replaced(client, bad):
    new = client.get("/healthz", headers={"X-Request-ID": bad}).headers["X-Request-ID"]
    assert new and new != bad


def test_log_never_holds_the_real_path_or_query(client, settings):
    client.get("/private-chat-name?key=private-key")
    assert "private" not in log_text(settings)


def test_crash_gives_a_plain_500_and_a_trace_in_the_log(settings, database):
    app = create_app(settings)
    detail = "inner words"

    @app.get("/crash")
    def crash():
        raise RuntimeError(detail)

    with TestClient(app, base_url=LOCAL, raise_server_exceptions=False) as client:
        response = client.get("/crash", headers={"X-Request-ID": "crash-1"})
    assert response.status_code == 500
    assert "inner words" not in response.text + log_text(settings)
    assert "[crash-1] GET /crash failed" in log_text(settings)
    assert "Traceback" in log_text(settings)


def test_api_docs_are_dev_only(settings):
    paths = {"/docs", "/openapi.json", "/redoc"}
    for changed in ({"mode": Mode.PROD}, {"lan": True}):
        app = create_app(dataclasses.replace(settings, **changed))
        assert paths.isdisjoint(getattr(route, "path", None) for route in app.routes)
    client = TestClient(create_app(settings), base_url=LOCAL)
    assert {client.get(path).status_code for path in paths} == {200}


def test_openapi_file_is_up_to_date():
    committed = (Path(__file__).parents[1] / "openapi.yaml").read_text()
    assert committed == render_openapi(), "run: .venv/bin/python -m functions.funcs_openapi"


def test_a_stop_waits_for_reads_that_are_still_running(settings, database, monkeypatch):
    """Cancelling a task does not stop its thread, and the database must not close under it."""
    steps = []

    async def run(self):
        event.listen(self._engine, "engine_disposed", lambda _: steps.append("closed"))

        def read():
            with self._engine.connect() as connection:
                steps.append("started")
                time.sleep(0.4)
                steps.append(connection.scalar(text("SELECT 'finished'")))

        await asyncio.to_thread(read)

    monkeypatch.setattr("app.UpdateChecker.run", run)
    with TestClient(create_app(settings)):
        wait_for(lambda: steps)
    assert steps == ["started", "finished", "closed"]
