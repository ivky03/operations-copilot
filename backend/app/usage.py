"""Usage limits: checked before a question reaches any language model.

Three limits, each a setting (0 turns it off):

- **Questions per minute, per person** (`ask_limit_per_minute`). Stops one person, or a script
  using their session, from draining the shared model quota in a burst.
- **Model tokens per day, per person** (`user_daily_token_budget`). A fair share of the day.
- **Model tokens per day, for everyone** (`org_daily_token_budget`). Keeps the whole copilot
  inside what the providers allow (Groq's free tier: about 200,000 tokens a day).

Days are UTC days. A refused question gets HTTP 429 with a Retry-After header and a sentence a
person can act on; it never reaches the pipeline, so it costs no tokens and saves no answer.

**Why a lock.** "Count, then let in" is a check-then-act race: two questions sent at the same
moment both count 5, both see room for a 6th, and both get in. A per-person database lock
(`pg_advisory_xact_lock`) makes the second wait until the first has counted *and* recorded its
admission. It is held for milliseconds, not for the answer.

**Budgets are soft.** Tokens are known only after the calls are made, so a question let in at
59,000 of 60,000 can finish a few thousand over. The per-minute limit bounds how far over:
at most `ask_limit_per_minute` questions can be in flight at once.

Answers from the cache cost no tokens but still count as questions: the per-minute limit is
about requests, not cost. Evaluation runs call the pipeline directly and are not limited, but
their tokens do count towards the day's total for everyone (they share the same quota).
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AnswerRun, AskAdmission, LlmCall, UsageRefusal, User

WINDOW = timedelta(minutes=1)


@dataclass
class UsageLimitExceeded(Exception):  # noqa: N818 - reads better at the call site than "...Error"
    limit: str  # rate | user_daily_tokens | org_daily_tokens
    message: str
    retry_after: int  # seconds until asking again can succeed


@dataclass
class Usage:
    questions_last_minute: int
    tokens_today: int
    org_tokens_today: int


def _tokens():
    return func.coalesce(
        func.sum(
            func.coalesce(LlmCall.prompt_tokens, 0) + func.coalesce(LlmCall.completion_tokens, 0)
        ),
        0,
    )


def usage(db: Session, user: User, now: datetime) -> Usage:
    midnight = datetime.combine(now.date(), time(), tzinfo=UTC)
    return Usage(
        questions_last_minute=db.scalar(
            select(func.count())
            .select_from(AskAdmission)
            .where(AskAdmission.user_id == user.id, AskAdmission.at > now - WINDOW)
        )
        or 0,
        tokens_today=db.scalar(
            select(_tokens())
            .join(AnswerRun, AnswerRun.id == LlmCall.answer_run_id)
            .where(AnswerRun.user_id == user.id, LlmCall.at >= midnight)
        ),
        org_tokens_today=db.scalar(select(_tokens()).where(LlmCall.at >= midnight)),
    )


def _until_midnight(now: datetime) -> int:
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time(), tzinfo=UTC)
    return math.ceil((tomorrow - now).total_seconds())


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" + ("" if n == 1 else "s")


def _in_words(seconds: int) -> str:
    if seconds < 90:
        return _count(seconds, "second")
    if seconds < 90 * 60:
        return _count(round(seconds / 60), "minute")
    return "about " + _count(round(seconds / 3600), "hour")


def _refused(db: Session, limit: str, now: datetime) -> None:
    """Release the lock and count the refusal (for the metrics page)."""
    db.rollback()
    db.add(UsageRefusal(limit_name=limit, at=now))
    db.commit()


def admit(db: Session, user: User, now: datetime | None = None) -> None:
    """Let the question in (recording that it was) or raise UsageLimitExceeded.

    Commits: the lock and the admission must be released and visible before the answer starts,
    which can take many seconds.
    """
    s = get_settings()
    now = now or datetime.now(UTC)
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"ask:{user.id}"}
    )
    used = usage(db, user, now)

    if s.ask_limit_per_minute and used.questions_last_minute >= s.ask_limit_per_minute:
        oldest = db.scalar(
            select(func.min(AskAdmission.at)).where(
                AskAdmission.user_id == user.id, AskAdmission.at > now - WINDOW
            )
        )
        wait = max(1, math.ceil((oldest + WINDOW - now).total_seconds()))
        _refused(db, "rate", now)
        raise UsageLimitExceeded(
            "rate",
            f"You've asked {_count(s.ask_limit_per_minute, 'question')} in the last minute, "
            f"the most allowed. Try again in {_in_words(wait)}.",
            wait,
        )
    for limit, spent, budget, who in (
        ("user_daily_tokens", used.tokens_today, s.user_daily_token_budget, "You've"),
        ("org_daily_tokens", used.org_tokens_today, s.org_daily_token_budget, "The copilot has"),
    ):
        if budget and spent >= budget:
            wait = _until_midnight(now)
            _refused(db, limit, now)
            raise UsageLimitExceeded(
                limit,
                f"{who} reached today's usage limit for answering questions"
                + (" (for everyone)" if limit == "org_daily_tokens" else "")
                + f". It resets at midnight UTC, in {_in_words(wait)}.",
                wait,
            )

    db.add(AskAdmission(user_id=user.id, at=now))
    # Only the last minute matters: drop this person's older rows so the table stays small.
    db.execute(
        delete(AskAdmission).where(AskAdmission.user_id == user.id, AskAdmission.at < now - WINDOW)
    )
    db.commit()
