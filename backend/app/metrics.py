"""Operational metrics for administrators, computed from our own tables.

`answer_runs`, `llm_calls`, `jobs` and `usage_refusals` are the source of truth: every number
here can be traced back to rows (and the evaluation reports use the same rows). Tracing
(OpenTelemetry, M9c) adds the timeline of one request; it doesn't replace these.

Aggregates only. Administrators manage sources and people but have no access to content, so
nothing here includes a question, an answer, or who asked.

Definitions:
- *Fresh* answer: computed by the pipeline. *Cached*: reused from an earlier identical one.
- Latency: `answer_runs.latency_ms`, the time inside the pipeline (not network or streaming).
- *Used the backup model*: a fresh answer in which any successful model call came from a
  provider other than the primary (Groq when configured).
- Cost: what the tokens would cost at list prices. The free tiers we use cost nothing, so the
  actual spend is $0; the estimate shows what the same traffic would cost on a paid plan.
"""

from datetime import UTC, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings

# US dollars per million tokens (input, output), standard tier. Checked 2026-12-01 against
# third-party price trackers that cite the providers' pages; re-check before relying on them.
PRICES_AS_OF = "2026-12-01"
PRICES_PER_MILLION: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.60),  # Groq
    "gemini-3.5-flash-lite": (0.30, 2.50),  # Google
}


def _price(model: str, prompt: int, completion: int) -> float | None:
    if model not in PRICES_PER_MILLION:
        return None
    p_in, p_out = PRICES_PER_MILLION[model]
    return (prompt * p_in + completion * p_out) / 1_000_000


def _round(value: float | None, digits: int = 0):
    if value is None:
        return None
    return round(value) if digits == 0 else round(value, digits)


def collect(db: Session, days: int = 7, now: datetime | None = None) -> dict:
    s = get_settings()
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    window = {"since": since, "now": now}
    primary = "groq" if s.groq_api_key else "gemini"

    by_status = dict(
        db.execute(
            text(
                "SELECT status, count(*) FROM answer_runs "
                "WHERE created_at >= :since AND created_at < :now GROUP BY status"
            ),
            window,
        ).all()
    )
    total = sum(by_status.values())
    row = db.execute(
        text(
            "SELECT "
            "count(*) FILTER (WHERE cached_from IS NULL), "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) "
            "  FILTER (WHERE cached_from IS NULL), "
            "percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) "
            "  FILTER (WHERE cached_from IS NULL), "
            "count(*) FILTER (WHERE cached_from IS NOT NULL), "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) "
            "  FILTER (WHERE cached_from IS NOT NULL), "
            "percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) "
            "  FILTER (WHERE cached_from IS NOT NULL) "
            "FROM answer_runs WHERE created_at >= :since AND created_at < :now"
        ),
        window,
    ).one()
    latency = {
        "fresh": {"count": row[0], "p50": _round(row[1]), "p95": _round(row[2])},
        "cached": {"count": row[3], "p50": _round(row[4]), "p95": _round(row[5])},
    }

    # Model calls of answers in the window, one row per (answer, call).
    calls = db.execute(
        text(
            "SELECT c.answer_run_id, c.provider, c.model, c.status, c.error, "
            "coalesce(c.prompt_tokens, 0), coalesce(c.completion_tokens, 0) "
            "FROM llm_calls c JOIN answer_runs r ON r.id = c.answer_run_id "
            "WHERE r.created_at >= :since AND r.created_at < :now"
        ),
        window,
    ).all()
    providers: dict[str, dict[str, int]] = {}
    errors: dict[str, int] = {}
    per_answer: dict = {}  # run id -> [tokens, cost, used backup]
    unpriced = 0
    for run_id, provider, model, status, error, prompt, completion in calls:
        p = providers.setdefault(provider, {"ok": 0, "failed": 0})
        p["ok" if status == "ok" else "failed"] += 1
        if status == "error":
            errors[error or "unknown"] = errors.get(error or "unknown", 0) + 1
        a = per_answer.setdefault(run_id, [0, 0.0, False])
        a[0] += prompt + completion
        cost = _price(model, prompt, completion)
        if cost is None:
            unpriced += 1
        else:
            a[1] += cost
        if status == "ok" and provider != primary:
            a[2] = True
    tokens = sorted(a[0] for a in per_answer.values())
    answers_with_calls = len(per_answer)
    backup = sum(1 for a in per_answer.values() if a[2])
    cost_total = sum(a[1] for a in per_answer.values())

    midnight = datetime.combine(now.date(), time(), tzinfo=UTC)
    tokens_today = db.scalar(
        text(
            "SELECT coalesce(sum(coalesce(prompt_tokens, 0) + coalesce(completion_tokens, 0)), 0) "
            "FROM llm_calls WHERE at >= :midnight"
        ),
        {"midnight": midnight},
    )
    refused = dict(
        db.execute(
            text(
                "SELECT limit_name, count(*) FROM usage_refusals "
                "WHERE at >= :since AND at < :now GROUP BY limit_name"
            ),
            window,
        ).all()
    )
    jobs = dict(
        db.execute(
            text(
                "SELECT status::text, count(*) FROM jobs "
                "WHERE created_at >= :since AND created_at < :now GROUP BY status"
            ),
            window,
        ).all()
    )
    stuck = db.scalar(
        text("SELECT count(*) FROM jobs WHERE status = 'running' AND locked_until < :now"),
        window,
    )
    daily = [
        {"day": day.isoformat(), "answers": n, "p95_ms": _round(p95), "tokens": int(tok or 0)}
        for day, n, p95, tok in db.execute(
            text(
                "SELECT r.created_at::date AS day, count(*), "
                "percentile_cont(0.95) WITHIN GROUP (ORDER BY r.latency_ms) "
                "FILTER (WHERE r.cached_from IS NULL), "
                "sum((SELECT sum(coalesce(prompt_tokens, 0) + coalesce(completion_tokens, 0)) "
                "     FROM llm_calls c WHERE c.answer_run_id = r.id)) "
                "FROM answer_runs r WHERE r.created_at >= :since AND r.created_at < :now "
                "GROUP BY day ORDER BY day"
            ),
            window,
        ).all()
    ]

    def share(part: int, whole: int) -> float | None:
        return round(part / whole, 3) if whole else None

    cached = latency["cached"]["count"]
    return {
        "days": days,
        "since": since.isoformat(),
        "answers": {
            "total": total,
            "by_status": by_status,
            "cached": cached,
            "cache_hit_rate": share(cached, total),
            "refused": refused,
        },
        "latency_ms": latency,
        "models": {
            "primary": primary,
            "calls_by_provider": providers,
            "errors": dict(sorted(errors.items(), key=lambda e: -e[1])),
            "answers_with_calls": answers_with_calls,
            "answers_using_backup": backup,
            "backup_rate": share(backup, answers_with_calls),
        },
        "tokens": {
            "total": sum(tokens),
            "per_answer_p50": tokens[len(tokens) // 2] if tokens else None,
            "per_answer_p95": tokens[min(len(tokens) - 1, int(len(tokens) * 0.95))]
            if tokens
            else None,
            "today": tokens_today,
            "org_daily_budget": s.org_daily_token_budget,
        },
        "cost_usd": {
            "actual": 0.0,
            "list_price_total": round(cost_total, 6),
            "list_price_per_answer": round(cost_total / answers_with_calls, 6)
            if answers_with_calls
            else None,
            "prices_as_of": PRICES_AS_OF,
            "unpriced_calls": unpriced,
        },
        "jobs": {"by_status": jobs, "stuck": stuck},
        "daily": daily,
    }
