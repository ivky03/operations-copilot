"""Usage limits and the answer deadline (M9a).

Real database and API, scripted fake models. The limits are checked before the pipeline, so
a refused question must make no model call and save no answer.
"""

import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.answer.planner import AnswerPlan
from app.config import get_settings
from app.db import _session_factory
from app.llm.client import (
    CallRecord,
    DeadlineExceededError,
    LLMClient,
    LLMUnavailableError,
    OpenAICompatibleProvider,
)
from app.models import AnswerRun, AskAdmission, LlmCall, User
from app.usage import UsageLimitExceeded, admit
from tests.conftest import login
from tests.test_answer_pipeline import IRELAND_MARCH, _ok, _transport
from tests.test_conversations import FINANCE, OPS, _ask, api, users  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration

NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def limits(monkeypatch):
    """Set limits for one test: limits(ask_limit_per_minute=2, ...)."""

    def set_limits(**values):
        for name, value in values.items():
            monkeypatch.setenv(name.upper(), str(value))
        get_settings.cache_clear()

    yield set_limits
    get_settings.cache_clear()


def _spend(db, user, tokens: int, at: datetime) -> None:
    """Record an earlier answer of `user` that used `tokens` model tokens at `at`."""
    run = AnswerRun(user_id=user.id, question="earlier", status="answered", created_at=at)
    db.add(run)
    db.flush()
    db.add(
        LlmCall(
            answer_run_id=run.id, at=at, purpose="plan", provider="groq", model="m",
            status="ok", prompt_tokens=tokens, completion_tokens=0, latency_ms=1,
        )
    )  # fmt: skip
    db.commit()


def _user(db, email) -> User:
    return db.scalar(select(User).where(User.email == email))


# ----------------------------------------------------------------------------- through the API


def test_too_many_questions_a_minute_is_refused_before_any_model_call(client, api, db, limits):  # noqa: F811
    limits(ask_limit_per_minute=2)
    plans, answers = api
    csrf = login(client, OPS)
    for _ in range(2):
        plans.append(IRELAND_MARCH)
        answers.append({"answer": "Ireland: -€509.00 [D1]."})
        assert _ask(client, csrf, "Ireland net sales March 2026?").status_code == 200

    refused = _ask(client, csrf, "Ireland net sales March 2026?")
    assert refused.status_code == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 60
    assert "2 questions in the last minute" in refused.json()["detail"]
    assert db.scalar(select(func.count()).select_from(AnswerRun)) == 2  # nothing saved
    # Plan + write for the first; the second came from the cache (no model calls) and still
    # counted as a question. The refused third made none.
    assert db.scalar(select(func.count()).select_from(LlmCall)) == 2


def test_streaming_is_limited_too(client, api, limits):  # noqa: F811
    limits(ask_limit_per_minute=1)
    plans, answers = api
    csrf = login(client, OPS)
    plans.append({"kind": "unanswerable", "reason": "no"})
    headers = {"X-CSRF-Token": csrf}
    assert client.post("/api/ask/stream", json={"question": "q??"}, headers=headers).is_success
    refused = client.post("/api/ask/stream", json={"question": "q??"}, headers=headers)
    assert refused.status_code == 429 and "Retry-After" in refused.headers


def test_daily_budget_is_per_person(client, api, db, limits):  # noqa: F811
    limits(user_daily_token_budget=1000)
    _spend(db, _user(db, OPS), 1000, datetime.now(UTC))
    plans, answers = api

    csrf = login(client, OPS)
    refused = _ask(client, csrf, "Ireland net sales March 2026?")
    assert refused.status_code == 429
    assert "You've reached today's usage limit" in refused.json()["detail"]
    assert int(refused.headers["Retry-After"]) <= 24 * 3600

    plans.append({"kind": "unanswerable", "reason": "no"})
    client.cookies.clear()
    csrf = login(client, FINANCE)  # someone else still has their allowance
    assert _ask(client, csrf, "Something else?").status_code == 200


# ----------------------------------------------------------------------------- the rules


def test_the_minute_rolls_over(db, users, limits):  # noqa: F811
    limits(ask_limit_per_minute=1)
    ops = _user(db, OPS)
    admit(db, ops, NOON)
    with pytest.raises(UsageLimitExceeded) as e:
        admit(db, ops, NOON + timedelta(seconds=20))
    assert e.value.limit == "rate" and e.value.retry_after == 40
    admit(db, ops, NOON + timedelta(seconds=61))  # the first question has left the window


def test_yesterdays_tokens_dont_count(db, users, limits):  # noqa: F811
    limits(user_daily_token_budget=1000)
    ops = _user(db, OPS)
    _spend(db, ops, 5000, NOON - timedelta(days=1))
    admit(db, ops, NOON)
    _spend(db, ops, 1000, NOON + timedelta(minutes=1))
    with pytest.raises(UsageLimitExceeded) as e:
        admit(db, ops, NOON + timedelta(minutes=2))
    assert e.value.limit == "user_daily_tokens"
    assert e.value.retry_after == 12 * 3600 - 120  # until midnight UTC


def test_everyones_budget_stops_everyone(db, users, limits):  # noqa: F811
    limits(org_daily_token_budget=3000, user_daily_token_budget=0)
    _spend(db, _user(db, FINANCE), 3000, NOON)
    with pytest.raises(UsageLimitExceeded) as e:
        admit(db, _user(db, OPS), NOON + timedelta(minutes=1))
    assert e.value.limit == "org_daily_tokens" and "for everyone" in e.value.message


def test_zero_turns_a_limit_off(db, users, limits):  # noqa: F811
    limits(ask_limit_per_minute=0, user_daily_token_budget=0, org_daily_token_budget=0)
    ops = _user(db, OPS)
    _spend(db, ops, 10**7, NOON)
    for _ in range(20):
        admit(db, ops, NOON)


def test_questions_sent_at_the_same_moment_cant_both_take_the_last_place(db, users, limits):  # noqa: F811
    """The check-then-act race: without the lock, both threads count 0 and both get in."""
    limits(ask_limit_per_minute=1)
    user_id = _user(db, OPS).id
    start, outcomes = threading.Barrier(4), []

    def ask_now():
        with _session_factory()() as own:
            me = own.get(User, user_id)
            start.wait()
            try:
                admit(own, me, NOON)
                outcomes.append("in")
            except UsageLimitExceeded:
                outcomes.append("refused")

    threads = [threading.Thread(target=ask_now) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["in", "refused", "refused", "refused"]
    assert db.scalar(select(func.count()).select_from(AskAdmission)) == 1


# ----------------------------------------------------------------------------- answer deadline


@pytest.fixture
def sleeps(monkeypatch):
    """Record the client's waits instead of sleeping."""
    waited: list[float] = []
    monkeypatch.setattr("app.llm.client.time.sleep", waited.append)
    return waited


def _provider(name, *responses):
    return OpenAICompatibleProvider(
        name, f"https://{name}.test", "k", "m", transport=_transport(list(responses))
    )


def test_if_the_fallback_is_down_too_the_skipped_wait_is_waited_out(sleeps):
    busy = _provider(
        "groq", httpx.Response(429, headers={"retry-after": "20"}), _ok({"kind": "clarify"})
    )
    down = _provider("gemini", httpx.Response(503), httpx.Response(503))
    calls: list[CallRecord] = []
    plan = LLMClient([busy, down], retry_delay=0).complete_json("plan", [], AnswerPlan, calls)
    assert plan.kind == "clarify"
    assert [(c.provider, c.status) for c in calls] == [
        ("groq", "error"), ("gemini", "error"), ("gemini", "error"), ("groq", "ok")
    ]  # fmt: skip
    assert 20 in sleeps


def test_a_wait_longer_than_the_time_left_is_not_started(sleeps):
    busy = _provider("groq", httpx.Response(429, headers={"retry-after": "20"}))
    down = _provider("gemini", httpx.Response(503), httpx.Response(503))
    client = LLMClient([busy, down], retry_delay=0)
    with pytest.raises(LLMUnavailableError):
        client.complete_json("plan", [], AnswerPlan, [], deadline=time.monotonic() + 10)
    assert 20 not in sleeps


def test_no_call_is_started_after_the_deadline(sleeps):
    never = _provider("groq")  # would fail the test if asked: no responses scripted
    calls: list[CallRecord] = []
    with pytest.raises(DeadlineExceededError):
        LLMClient([never]).complete_json("plan", [], AnswerPlan, calls, time.monotonic() - 1)
    assert calls == []


def test_each_call_gets_at_most_the_time_left():
    seen: list[float] = []

    class Recording:
        name, model = "fake", "m"

        def complete(self, messages, timeout):
            seen.append(timeout)
            raise httpx.ConnectError("down")

    with pytest.raises(LLMUnavailableError):
        LLMClient([Recording()], timeout=45, retry_delay=0).complete_json(
            "plan", [], AnswerPlan, [], time.monotonic() + 10
        )
    assert seen and all(t <= 10 for t in seen)


def test_a_question_that_runs_out_of_time_is_a_clear_error(db, users, limits):  # noqa: F811
    from app.answer.pipeline import answer_question
    from tests.test_answer_pipeline import fake

    limits(answer_deadline_seconds=0)
    planner, provider = fake(IRELAND_MARCH)
    result = answer_question(
        db, _user(db, OPS), "Ireland net sales March 2026?", planner, fake()[0]
    )
    assert result.status == "error" and "took too long" in result.answer
    assert provider.prompts == []  # never called
