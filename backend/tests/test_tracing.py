"""Tracing (M9c): the shape of an answer's trace, what spans carry, and what they never carry.

Spans go to an in-memory exporter instead of Phoenix. OpenTelemetry allows one tracer
provider per process, so it is installed once and emptied before each test.
"""

import json

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.answer.pipeline import answer_question
from app.config import get_settings
from app.tracing import setup
from tests.test_answer_pipeline import IRELAND_MARCH, ask, fake, olivia  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

QUESTION = "What were Ireland's net sales in March 2026?"
ANSWER = "Ireland's net sales in March 2026 were -€509.00 [D1]."
_exporter = InMemorySpanExporter()


@pytest.fixture
def spans():
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(_exporter))
        trace.set_tracer_provider(provider)
    _exporter.clear()
    return _exporter


def _tree(finished) -> dict[str, list[str]]:
    """Span name -> names of its direct children, in start order."""
    by_id = {s.context.span_id: s for s in finished}
    children: dict[str, list] = {s.name: [] for s in finished}
    for s in sorted(finished, key=lambda s: s.start_time):
        if s.parent is not None and s.parent.span_id in by_id:
            children[by_id[s.parent.span_id].name].append(s.name)
    return children


def _one(finished, name):
    [span] = [s for s in finished if s.name == name]
    return span


def test_an_answer_is_one_trace_with_a_span_per_step(db, olivia, spans):  # noqa: F811
    result, _, _ = ask(db, olivia, QUESTION, [IRELAND_MARCH], [{"answer": ANSWER}])
    finished = spans.get_finished_spans()
    assert len({s.context.trace_id for s in finished}) == 1  # one question, one trace
    tree = _tree(finished)
    assert tree["answer"] == ["choose tables", "plan", "query 1", "write", "verify"]
    assert tree["plan"] == ["llm plan (fake)"] and tree["write"] == ["llm answer (fake)"]

    root = _one(finished, "answer")
    assert root.parent is None
    assert root.attributes["answer.run_id"] == result.run_id
    assert root.attributes["answer.status"] == "answered"
    assert _one(finished, "query 1").attributes["query.rows"] == 1
    assert _one(finished, "verify").attributes["verify.ok"] is True
    shown = _one(finished, "choose tables").attributes
    assert shown["schema.mode"] == "retrieved"
    assert shown["schema.tables_shown"] <= shown["schema.readable_tables"]

    llm = _one(finished, "llm plan (fake)").attributes
    assert llm["openinference.span.kind"] == "LLM"
    assert (llm["llm.token_count.prompt"], llm["llm.token_count.completion"]) == (100, 20)


def test_spans_never_carry_the_question_rows_or_answer(db, olivia, spans):  # noqa: F811
    ask(db, olivia, QUESTION, [IRELAND_MARCH], [{"answer": ANSWER}])
    dumped = json.dumps(
        [{**dict(s.attributes), "events": [dict(e.attributes) for e in s.events]}
         for s in spans.get_finished_spans()],
        default=str,
    )  # fmt: skip
    # Not plain "509": spans carry random ids, which can contain any digits.
    for private in ("Ireland", "-509.0", "509.00", "net sales in March"):
        assert private not in dumped


def test_content_is_recorded_only_when_switched_on(db, olivia, spans, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TRACING_RECORD_CONTENT", "true")
    get_settings.cache_clear()
    try:
        ask(db, olivia, QUESTION, [IRELAND_MARCH], [{"answer": ANSWER}])
    finally:
        get_settings.cache_clear()
    root = _one(spans.get_finished_spans(), "answer").attributes
    assert root["input.value"] == QUESTION and root["output.value"] == ANSWER


def test_a_rate_limit_shows_as_a_failed_call_and_a_wait(db, olivia, spans):  # noqa: F811
    limited = httpx.HTTPStatusError(
        "429",
        request=httpx.Request("POST", "https://x.test"),
        response=httpx.Response(429, headers={"retry-after": "0"}),
    )
    planner, _ = fake(limited, IRELAND_MARCH)
    writer, _ = fake({"answer": ANSWER})
    answer_question(db, olivia, QUESTION, planner, writer)
    finished = spans.get_finished_spans()
    first, second = sorted(
        (s for s in finished if s.name == "llm plan (fake)"), key=lambda s: s.start_time
    )
    assert first.status.status_code == StatusCode.ERROR and first.status.description == "HTTP 429"
    assert second.status.status_code != StatusCode.ERROR
    [wait] = [e for e in _one(finished, "plan").events if e.name == "waiting"]
    assert wait.attributes["reason"] == "fake rate limit"


def test_an_error_answer_marks_the_trace_as_failed(db, olivia, spans):  # noqa: F811
    down, _ = fake(httpx.ConnectError("down"), httpx.ConnectError("down"))
    result = answer_question(db, olivia, QUESTION, down, fake()[0])
    assert result.status == "error"
    root = _one(spans.get_finished_spans(), "answer")
    assert root.status.status_code == StatusCode.ERROR
    assert [e.name for e in _one(spans.get_finished_spans(), "plan").events] == [
        "waiting", "provider failed"
    ]  # fmt: skip


def test_a_cached_answer_has_no_model_calls(db, olivia, spans):  # noqa: F811
    planner, _ = fake(IRELAND_MARCH)
    writer, _ = fake({"answer": ANSWER})
    answer_question(db, olivia, QUESTION, planner, writer, use_cache=True)
    spans.clear()
    again = answer_question(db, olivia, QUESTION, fake()[0], fake()[0], use_cache=True)
    finished = spans.get_finished_spans()
    assert again.cached
    assert _tree(finished)["answer"] == ["cache lookup"]
    assert _one(finished, "cache lookup").attributes["cache.hit"] is True
    assert _one(finished, "answer").attributes["answer.cached"] is True


def test_tracing_is_off_without_an_endpoint():
    assert get_settings().tracing_endpoint is None
    assert setup("test") is False


def test_a_streamed_answer_nests_under_its_request(client, db, olivia, spans):  # noqa: F811
    from app.api.ask import get_planner_llm, get_writer_llm
    from app.main import app
    from app.security import hash_password
    from tests.conftest import PASSWORD, login

    olivia.password_hash = hash_password(PASSWORD)
    db.commit()
    app.dependency_overrides[get_planner_llm] = lambda: fake(IRELAND_MARCH)[0]
    app.dependency_overrides[get_writer_llm] = lambda: fake({"answer": ANSWER})[0]
    try:
        csrf = login(client, olivia.email)
        spans.clear()
        client.post("/api/ask/stream", json={"question": QUESTION}, headers={"X-CSRF-Token": csrf})
    finally:
        app.dependency_overrides.clear()
    finished = spans.get_finished_spans()
    request = _one(finished, "POST /api/ask/stream")
    root = _one(finished, "answer")
    assert root.context.trace_id == request.context.trace_id
    assert root.parent.span_id == request.context.span_id
    # FastAPI's own request span records the route and status, not the body.
    assert QUESTION not in json.dumps([dict(s.attributes) for s in finished], default=str)
