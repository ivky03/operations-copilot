"""Failure injection (M9d): break a dependency on purpose and check what a person sees.

Covered elsewhere: model providers failing, rate-limited or slow (test_answer_pipeline,
test_usage_limits), the ingestion worker crashing, duplicate or lost messages and the dead-letter
queue (test_ingestion_jobs), a failed clean-up (test_lifecycle), a crash mid-stream
(test_streaming). This file adds the database, file storage and the trace collector.
"""

import os
import time

import pytest
from botocore.exceptions import EndpointConnectionError
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from app.models import Job
from tests.conftest import _clear_caches, login
from tests.test_answer_pipeline import IRELAND_MARCH, fake, olivia  # noqa: F401 - fixture
from tests.test_ingestion_jobs import setup, upload_stores  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

STAFF = "someone@example.com"


def _unreachable_database():
    """Point the app at a port where nothing listens, as if Postgres had stopped."""
    real = os.environ["DATABASE_URL"]
    dead = make_url(real).set(port=1)  # whatever port the real one uses (5433 here, 5432 in CI)
    os.environ["DATABASE_URL"] = dead.render_as_string(hide_password=False)
    _clear_caches()
    return real


def _restore(real: str) -> None:
    os.environ["DATABASE_URL"] = real
    _clear_caches()


def test_database_down_is_a_clean_503(client, make_user):
    make_user(STAFF)
    login(client, STAFF)
    real = _unreachable_database()
    try:
        resp = client.get("/api/sources")
    finally:
        _restore(real)
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "5"
    assert resp.json() == {
        "detail": "The service is temporarily unavailable. Please try again shortly."
    }
    for leak in ("psycopg", "postgresql", "5433", "copilot", "Traceback"):
        assert leak not in resp.text  # no connection details or stack traces


def test_the_app_recovers_by_itself_when_the_database_restarts(client, make_user, test_database):
    make_user(STAFF)
    login(client, STAFF)
    assert client.get("/api/sources").status_code == 200  # the pool now holds a connection
    # A restart drops every connection the app holds. Do exactly that, from outside.
    admin = create_engine(test_database, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        killed = conn.scalar(
            text(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        )
    admin.dispose()
    assert killed >= 1
    # No restart of the app: the pool notices dead connections (pool_pre_ping) and reconnects.
    assert client.get("/api/sources").status_code == 200


def test_storage_down_during_an_upload_is_a_clean_503_and_saves_nothing(setup, db, monkeypatch):  # noqa: F811
    from app.aws import get_client

    s3 = get_client("s3")

    def down(**kwargs):
        raise EndpointConnectionError(endpoint_url="http://localhost:4566")

    monkeypatch.setattr(s3, "put_object", down)
    files = {"manifest": ("m.yaml", b"x"), "data": ("d.csv", b"y")}
    resp = setup.post("/api/steward/sources/stores/uploads", files=files)
    assert resp.status_code == 503
    assert (
        resp.json()["detail"]
        == "File storage is temporarily unavailable. Please try again shortly."
    )
    assert "localhost" not in resp.text
    assert db.scalar(select(func.count()).select_from(Job)) == 0  # no job without its files

    monkeypatch.undo()  # storage is back: the same upload now works
    assert upload_stores(setup)["status"] == "pending"


def test_a_trace_collector_that_is_down_never_slows_an_answer(db, olivia, monkeypatch):  # noqa: F811
    """Spans go to a port where nothing listens. Export happens in a background thread, so
    the answer takes as long as without tracing."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    from app.answer.pipeline import answer_question

    def timed() -> float:
        start = time.monotonic()
        planner, _ = fake(IRELAND_MARCH)
        writer, _ = fake({"answer": "Ireland: -€509.00 [D1]."})
        assert answer_question(db, olivia, "Ireland, March?", planner, writer).status == "answered"
        return time.monotonic() - start

    baseline = timed()
    provider = TracerProvider()
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint="http://localhost:1/v1/traces", timeout=1))
    )
    dead = provider.get_tracer("test")
    monkeypatch.setattr("app.answer.pipeline.tracer", dead)
    monkeypatch.setattr("app.llm.client.tracer", dead)
    with_dead_collector = timed()
    provider.force_flush(timeout_millis=2000)  # the export does fail, in the background
    assert with_dead_collector < baseline + 0.5
