"""Operational metrics (M9b): every number checked against rows planted by hand.

The fixture plants a small, known history: answers fresh and cached, model calls from both
providers with failures, a usage refusal, jobs, and one answer outside the window.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.metrics import collect
from app.models import AnswerRun, Job, JobStatus, LlmCall, Source, SourceKind, UsageRefusal
from tests.conftest import login

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
PRIVATE_QUESTION = "What is the margin on the zebra-striped lamp?"


def _run(db, user, latency, at, status="answered", cached_from=None, calls=()):
    run = AnswerRun(
        user_id=user.id, question=PRIVATE_QUESTION, answer="Secret answer text", status=status,
        latency_ms=latency, created_at=at, cached_from=cached_from,
    )  # fmt: skip
    db.add(run)
    db.flush()
    for provider, model, status_, prompt, completion, error in calls:
        db.add(
            LlmCall(
                answer_run_id=run.id, at=at, purpose="plan", provider=provider, model=model,
                status=status_, prompt_tokens=prompt, completion_tokens=completion,
                latency_ms=100, error=error,
            )
        )  # fmt: skip
    return run


GROQ, GEMINI = "openai/gpt-oss-120b", "gemini-3.5-flash-lite"


@pytest.fixture
def history(db, make_user, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")  # Groq is the primary when configured
    from app.config import get_settings

    get_settings.cache_clear()
    user = make_user("someone@example.com")
    t = NOW - timedelta(hours=1)
    # 1. Groq only: 1,000 in + 1,000 out.
    first = _run(db, user, 1000, t, calls=[("groq", GROQ, "ok", 1000, 1000, None)])
    # 2. Groq rate-limited, Gemini answered: the backup was used.
    _run(db, user, 3000, t, calls=[
        ("groq", GROQ, "error", None, None, "HTTP 429"),
        ("gemini", GEMINI, "ok", 2000, 0, None),
    ])  # fmt: skip
    # 3. Both failed.
    _run(db, user, 5000, t, status="error", calls=[
        ("groq", GROQ, "error", None, None, "HTTP 429"),
        ("gemini", GEMINI, "error", None, None, "HTTP 503"),
    ])  # fmt: skip
    # 4. From the cache: no calls.
    _run(db, user, 20, t, cached_from=first.id)
    # Outside a 7-day window.
    _run(db, user, 99999, NOW - timedelta(days=8), calls=[("groq", GROQ, "ok", 10**6, 0, None)])
    db.add(UsageRefusal(limit_name="rate", at=t))
    source = Source(slug="s", kind=SourceKind.DATASET, title="S")
    db.add(source)
    db.flush()
    for status, locked in [
        (JobStatus.SUCCEEDED, None),
        (JobStatus.FAILED, None),
        (JobStatus.RUNNING, NOW - timedelta(minutes=5)),  # its worker died: stuck
    ]:
        db.add(
            Job(kind="prepare_dataset", source_id=source.id, status=status, max_attempts=3,
                payload={}, created_at=t, locked_until=locked)
        )  # fmt: skip
    db.commit()
    yield
    get_settings.cache_clear()


def test_counts_rates_and_percentiles(db, history):
    m = collect(db, days=7, now=NOW)
    assert m["answers"]["total"] == 4  # the 8-day-old answer is outside the window
    assert m["answers"]["by_status"] == {"answered": 3, "error": 1}
    assert m["answers"]["cached"] == 1 and m["answers"]["cache_hit_rate"] == 0.25
    assert m["answers"]["refused"] == {"rate": 1}
    assert m["latency_ms"]["fresh"] == {"count": 3, "p50": 3000, "p95": 4800}
    assert m["latency_ms"]["cached"]["p50"] == 20


def test_model_calls_and_the_backup(db, history):
    models = collect(db, days=7, now=NOW)["models"]
    assert models["calls_by_provider"] == {
        "groq": {"ok": 1, "failed": 2},
        "gemini": {"ok": 1, "failed": 1},
    }
    assert models["errors"] == {"HTTP 429": 2, "HTTP 503": 1}
    # Three answers made calls; one of them was answered by Gemini.
    assert models["answers_with_calls"] == 3 and models["answers_using_backup"] == 1


def test_tokens_and_list_price_cost(db, history):
    m = collect(db, days=7, now=NOW)
    assert m["tokens"]["total"] == 4000
    # Groq: 1,000 x $0.15/M + 1,000 x $0.60/M = $0.00075. Gemini: 2,000 x $0.30/M = $0.0006.
    assert m["cost_usd"]["list_price_total"] == pytest.approx(0.00135)
    assert m["cost_usd"]["actual"] == 0.0 and m["cost_usd"]["unpriced_calls"] == 0


def test_jobs_including_stuck_ones(db, history):
    jobs = collect(db, days=7, now=NOW)["jobs"]
    assert jobs["by_status"] == {"succeeded": 1, "failed": 1, "running": 1}
    assert jobs["stuck"] == 1


def test_only_admins_see_metrics_and_never_any_content(client, db, history, make_user):
    make_user("admin@example.com", role="admin")
    login(client, "someone@example.com")
    assert client.get("/api/admin/metrics").status_code == 403
    client.cookies.clear()
    login(client, "admin@example.com")
    resp = client.get("/api/admin/metrics?days=30")
    assert resp.status_code == 200 and resp.json()["answers"]["total"] >= 4
    assert "zebra" not in resp.text and "Secret answer" not in resp.text
    assert "someone@example.com" not in resp.text
    assert client.get("/api/admin/metrics?days=0").status_code == 422


def test_a_refused_question_is_counted(db, make_user, monkeypatch):
    from app.config import get_settings
    from app.usage import UsageLimitExceeded, admit

    monkeypatch.setenv("ASK_LIMIT_PER_MINUTE", "1")
    get_settings.cache_clear()
    user = make_user("someone@example.com")
    admit(db, user, NOW)
    with pytest.raises(UsageLimitExceeded):
        admit(db, user, NOW)
    assert collect(db, days=1, now=NOW + timedelta(seconds=1))["answers"]["refused"] == {"rate": 1}
    get_settings.cache_clear()
