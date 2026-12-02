"""Scale experiment (M8c): full against retrieved schema context, with a real planner.

For each Stage C golden case, at each experiment size (4, 15, 30, 50 tables) that contains the
tables it needs, the planner is asked twice: once with every table described ("full") and once
with only the retrieved tables ("retrieved", k = 5). Everything else is held constant: the same
model, the same document titles, the same prompt, and the pipeline's own grounding, compiling
and query steps. The writer is not run: it receives the same evidence in both modes, so it
can't explain a difference, and skipping it halves the free quota used.

A trial scores:
- correct: the computed rows match the oracle's (as the answer evaluation's data check).
- right metric: the plan used an expected metric, whatever its filters. Separates choosing
  the wrong table from choosing the right one and filtering it wrongly.
- the provider's real prompt tokens and the planning latency.

Each persona's catalog is narrowed to the size's tables in this harness, rather than seeding
four databases: the variable under test is the table descriptions, and narrowing keeps the
documents, users and data identical across sizes.

The two modes of one case run back to back, so a slow or overloaded provider affects both.
"""

import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field

from sqlalchemy.orm import Session

from app.answer.evidence import build_evidence
from app.answer.pipeline import _ground_plan, _plan_with_retry, _Stop
from app.llm.client import CallRecord, LLMClient, LLMOutputError, LLMUnavailableError
from app.models import User
from app.query.catalog import Catalog, PlanError
from app.query.compiler import compile_plan
from app.query.executor import QueryTimeoutError, execute
from app.query.plan import QueryPlan
from app.query.schema_retrieval import select_tables
from evals.answer_eval import _round, data_matches, rows_match, unqualify
from evals.golden import plan_from_oracle_spec
from evals.schema_eval import SIZES, experiment_sizes

MODES = ("full", "retrieved")


@dataclass
class Trial:
    case_id: str
    category: str
    persona: str
    size: int
    mode: str
    model: str
    status: str  # answered | clarification | unanswerable | invalid_plan | error
    correct: bool
    right_metric: bool
    metrics: list[str]  # metrics the plan used
    tables_shown: int
    missing_tables: list[str]  # needed tables not shown (retrieved mode only)
    prompt_tokens: int | None  # summed over the planning calls (a retry counts)
    planning_calls: int
    latency_ms: int
    notes: list[str] = field(default_factory=list)
    calls: list[dict] = field(default_factory=list)
    plans: list[dict] = field(default_factory=list)  # the planner's queries, as written
    evidence: list[dict] = field(default_factory=list)  # computed rows, for diagnosing misses

    @property
    def key(self) -> tuple:
        return (self.case_id, self.size, self.mode, self.model)


class QuotaExhausted(Exception):  # noqa: N818 - stop the run; it resumes from the saved trials
    pass


def answer_key_mismatches(
    db: Session, cases: list[dict], oracle: dict, catalogs: dict[str, Catalog]
) -> list[str]:
    """Run every answer-key query, as a perfect planner would write it, against this database.

    Any disagreement means the database doesn't hold the data the key was computed from (for
    example, published before the generator last changed), and every trial would be scored
    against the wrong numbers."""
    out = []
    for case in cases:
        for item in oracle[case["id"]]:
            for option in item.get("any_of", [item]):
                spec = option["query"]
                plan = QueryPlan(**plan_from_oracle_spec(spec))
                rows = execute(compile_plan(plan, catalogs[case["persona"]])).rows
                if not rows_match(option["rows"], rows, spec["metric"], False):
                    out.append(f"{case['id']}: expected {option['rows'][:2]}, got {rows[:2]}")
    return out


def same_numbers(trial: "Trial", oracle: list[dict]) -> bool:
    """The plan computed the expected values, however its rows are labelled. A diagnostic
    beside `correct`: rows grouped by store_id instead of store_name hold the right numbers but
    are scored wrong, since "S01: 534.5 hours" is a worse answer for a person."""

    def values(rows: list[dict], metric: str) -> list:
        return sorted(_round(metric, r.get(metric)) or 0 for r in unqualify(rows))

    for item in oracle:
        options = item.get("any_of", [item])
        if not any(
            values(o["rows"], o["query"]["metric"]) == values(e["rows"], o["query"]["metric"])
            for o in options
            for e in trial.evidence
            if e["metric"].rsplit(".", 1)[-1] == o["query"]["metric"]
        ):
            return False
    return True


def expected_metrics(oracle: list[dict]) -> set[str]:
    return {o["query"]["metric"] for item in oracle for o in item.get("any_of", [item])}


def trials_to_run(cases: list[dict], catalogs: dict[str, Catalog]) -> Iterator[tuple]:
    """(case, size, catalog at that size) for every size where the persona can answer it."""
    sizes = experiment_sizes()
    for case in cases:
        full = catalogs[case["persona"]]
        for size in SIZES:
            catalog = Catalog({s: d for s, d in full.datasets.items() if s in sizes[size]})
            if set(case["tables"]) <= set(catalog.datasets):
                yield case, size, catalog


def run_trial(
    db: Session,
    user: User,
    case: dict,
    size: int,
    catalog: Catalog,
    mode: str,
    llm: LLMClient,
    model: str,
    oracle: list[dict],
    k: int = 5,
) -> Trial:
    calls: list[CallRecord] = []
    notes: list[str] = []
    evidence: list[dict] = []
    metrics: list[str] = []
    plans: list[dict] = []
    shown = None
    if mode == "retrieved":
        shown = select_tables(db, catalog, [case["question"]], k).tables
    start = time.monotonic()
    try:
        plan = _plan_with_retry(llm, db, user, catalog, case["question"], calls, only=shown)
        status = {"clarify": "clarification", "unanswerable": "unanswerable"}.get(
            plan.kind, "answered"
        )
        if plan.kind == "clarify":
            notes.append(f"asked: {plan.clarification}")
        if plan.kind == "unanswerable":
            notes.append(f"said unanswerable: {plan.reason}")
        for i, query in enumerate(plan.queries if plan.kind == "data" else [], start=1):
            metrics.append(query.metric)
            plans.append(query.model_dump(mode="json", exclude_defaults=True))
            grounded = _ground_plan(db, catalog, query, case["question"], notes)
            compiled = compile_plan(grounded, catalog)
            item = build_evidence(i, grounded, compiled, execute(compiled))
            evidence.append({"metric": item.metric, "rows": item.rows})
        if status == "answered" and not evidence:
            status = "unanswerable"
    except _Stop as stop:
        status = stop.status
        notes.append(stop.answer)
    except (PlanError, QueryTimeoutError) as e:
        status = "invalid_plan"
        notes.append(str(e))
    except LLMOutputError as e:
        status = "error"
        notes.append(str(e))
    except LLMUnavailableError as e:
        if any(c.error and "429" in c.error for c in calls):
            raise QuotaExhausted(str(e)) from e
        status = "error"
        notes.append(str(e))
    latency = int((time.monotonic() - start) * 1000)
    correct = False
    if status == "answered":
        correct, data_notes = data_matches(oracle, evidence)
        notes += data_notes
    ok_calls = [c for c in calls if c.status == "ok"]
    prompt = [c.prompt_tokens for c in ok_calls if c.prompt_tokens is not None]
    tables = shown if shown is not None else set(catalog.datasets)
    return Trial(
        case_id=case["id"],
        category=case["category"],
        persona=case["persona"],
        size=size,
        mode=mode,
        model=model,
        status=status,
        correct=correct,
        right_metric=bool(set(metrics) & expected_metrics(oracle)),
        metrics=metrics,
        tables_shown=len(tables),
        missing_tables=sorted(set(case["tables"]) - tables),
        prompt_tokens=sum(prompt) if prompt else None,
        planning_calls=len(ok_calls),
        latency_ms=latency,
        notes=notes,
        calls=[asdict(c) for c in calls],
        plans=plans,
        evidence=evidence,
    )


def summarise(trials: list[Trial], oracle: dict | None = None) -> list[dict]:
    """One row per (model, size): each mode's results, and the paired comparison.

    The same cases run in both modes, so the useful comparison is per case: how many each
    mode got right that the other got wrong. With a few dozen cases, a difference of one or
    two of those is noise."""
    rows = []
    for model in sorted({t.model for t in trials}):
        for size in SIZES:
            by_mode = {
                m: {t.case_id: t for t in trials if (t.model, t.size, t.mode) == (model, size, m)}
                for m in MODES
            }
            if not any(by_mode.values()):
                continue
            row: dict = {"model": model, "size": size}
            for m, group in by_mode.items():
                ts = list(group.values())
                tokens = sorted(t.prompt_tokens for t in ts if t.prompt_tokens)
                latency = sorted(t.latency_ms for t in ts)
                row[m] = {
                    "cases": len(ts),
                    "correct": sum(t.correct for t in ts),
                    "right_metric": sum(t.right_metric for t in ts),
                    "same_numbers": sum(same_numbers(t, oracle[t.case_id]) for t in ts)
                    if oracle
                    else None,
                    "errors": sum(t.status == "error" for t in ts),
                    "tables_shown": round(sum(t.tables_shown for t in ts) / len(ts), 1)
                    if ts
                    else None,
                    "prompt_tokens_median": tokens[len(tokens) // 2] if tokens else None,
                    "latency_ms_median": latency[len(latency) // 2] if latency else None,
                }
            paired = set(by_mode["full"]) & set(by_mode["retrieved"])
            if paired:
                f, r = by_mode["full"], by_mode["retrieved"]
                row["paired"] = {
                    "cases": len(paired),
                    "only_full": sorted(c for c in paired if f[c].correct and not r[c].correct),
                    "only_retrieved": sorted(
                        c for c in paired if r[c].correct and not f[c].correct
                    ),
                }
            rows.append(row)
    return rows
