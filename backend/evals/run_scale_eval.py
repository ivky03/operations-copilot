"""Run the M8c scale experiment against a real planner and write the report.

A model-quality experiment, not a CI test: it uses free-tier quota and results vary between
runs. Each trial is appended to a JSON Lines file as it finishes, so a run stopped by a daily
quota resumes where it left off when started again.

Usage (from backend/, with Stage C seeded, published and schema-indexed in DATABASE_URL):

    uv run python -m evals.run_scale_eval --provider gemini            # both modes, all sizes
    uv run python -m evals.run_scale_eval --provider groq --modes retrieved --sizes 50
    uv run python -m evals.run_scale_eval --report-only                # re-render the report

One provider per run and no fallback, so every trial in a comparison uses the same model.
Groq's free tier allows 8,000 tokens a minute; a full 50-table planning prompt is about 11,000,
which Groq refuses outright. That is why the full-against-retrieved comparison uses Gemini.
"""

import argparse
import json
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.db import _session_factory
from app.llm.client import GEMINI_URL, GROQ_URL, LLMClient, OpenAICompatibleProvider
from app.models import User
from app.query.catalog import Catalog
from evals.golden import GOLDEN_DIR, load_golden
from evals.run_answer_eval import PERSONAS, REPORTS, _git, check_stage
from evals.scale_eval import (
    MODES,
    QuotaExhausted,
    Trial,
    answer_key_mismatches,
    run_trial,
    summarise,
    trials_to_run,
)
from evals.schema_eval import SIZES

TRIALS = REPORTS / "scale"


def planner_client(provider: str) -> tuple[LLMClient, str]:
    s = get_settings()
    if provider == "groq":
        key, url, model, extra = (
            s.groq_api_key,
            GROQ_URL,
            s.llm_planner_model,
            {
                "reasoning_effort": "low"  # as in production (app/llm/client.py)
            },
        )
    else:
        key, url, model, extra = s.gemini_api_key, GEMINI_URL, s.llm_fallback_model, {}
    if key is None:
        raise SystemExit(f"No {provider} API key in .env.")
    p = OpenAICompatibleProvider(provider, url, key.get_secret_value(), model, extra=extra)
    return LLMClient([p], timeout=s.llm_timeout_seconds), f"{provider}/{model}"


def load_trials(path: Path) -> list[Trial]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        data = json.loads(line)
        data.pop("commit", None)
        out.append(Trial(**data))
    return out


def run(args: argparse.Namespace) -> None:
    golden = load_golden("stage_c")
    oracle = json.loads((GOLDEN_DIR / "stage_c.expected.json").read_text())
    db = _session_factory()()
    check_stage(db, "stage_c")
    users = {p: db.scalar(select(User).where(User.email == e)) for p, e in PERSONAS.items()}
    catalogs = {p: Catalog.for_user(db, u) for p, u in users.items()}
    if mismatches := answer_key_mismatches(db, golden["cases"], oracle, catalogs):
        raise SystemExit(
            f"This database disagrees with the answer key on {len(mismatches)} questions "
            f"(first: {mismatches[0]}). Re-seed and publish Stage C from the current data."
        )
    db.rollback()
    llm, model = planner_client(args.provider)
    path = TRIALS / f"{args.provider}.jsonl"
    TRIALS.mkdir(parents=True, exist_ok=True)
    done = {t.key for t in load_trials(path)}
    commit = _git("rev-parse", "--short", "HEAD")
    cases = [c for c in golden["cases"] if not args.only or c["id"] in args.only]
    todo = [
        (case, size, catalog, mode)
        for case, size, catalog in trials_to_run(cases, catalogs)
        if size in args.sizes
        for mode in args.modes
        if (case["id"], size, mode, model) not in done
    ]
    print(f"{model}: {len(todo)} trials to run ({len(done)} already saved in {path.name})")
    for n, (case, size, catalog, mode) in enumerate(todo, start=1):
        for attempt in range(args.quota_waits + 1):
            try:
                trial = run_trial(
                    db, users[case["persona"]], case, size, catalog, mode, llm, model,
                    oracle[case["id"]],
                )  # fmt: skip
                break
            except QuotaExhausted as e:
                db.rollback()
                if attempt == args.quota_waits:
                    print(f"Stopping: rate limit persists ({e}). Run again later to resume.")
                    return
                print(f"  rate limited; waiting 65 s ({attempt + 1}/{args.quota_waits})")
                time.sleep(65)
        db.rollback()  # the trial only reads; release its transaction
        with path.open("a") as f:
            f.write(json.dumps({**trial.__dict__, "commit": commit}) + "\n")
        mark = "OK  " if trial.correct else "MISS"
        print(
            f"[{n:>3}/{len(todo)}] {case['id']:<6} {size:>2} tables {mode:<9} {mark} "
            f"{trial.status:<13} {trial.prompt_tokens or '-':>6} tok {trial.latency_ms:>6} ms  "
            f"{'; '.join(trial.notes)[:70]}"
        )
        time.sleep(args.delay)


def render(trials: list[Trial], oracle: dict) -> str:
    rows = summarise(trials, oracle)
    out = [
        f"# Scale experiment: full against retrieved schema ({datetime.now(UTC).date()})",
        "",
        "> Model-quality experiment with real planners on free tiers; one run per trial, so "
        "differences of one or two cases are noise. Planning step only: the writer gets the "
        "same evidence in both modes.",
        "",
        f"Commits: {', '.join(sorted(_commits()))}. Retrieved mode uses k = 5 "
        "plus the tables those need. *Correct* = the computed rows match the oracle's. "
        "*Same numbers* = the expected values, however the rows are labelled (grouping by "
        "store_id instead of store_name is not *correct*, but is counted here). "
        "*Right metric* = the plan used an expected metric. Tokens are the provider's "
        "count for the planning calls (a retry adds a second call).",
        "",
    ]
    for model in sorted({r["model"] for r in rows}):
        out += [
            f"## {model}",
            "",
            "| Tables | Mode | Correct | Same numbers | Right metric | Errors | Tables shown "
            "| Prompt tokens (median) | Planning latency (median) |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        model_rows = [r for r in rows if r["model"] == model]
        for r in model_rows:
            for m in MODES:
                s = r[m]
                if not s["cases"]:
                    continue
                out.append(
                    f"| {r['size']} | {m} | {s['correct']}/{s['cases']} "
                    f"| {s['same_numbers']}/{s['cases']} "
                    f"| {s['right_metric']}/{s['cases']} | {s['errors']} | {s['tables_shown']} "
                    f"| {_num(s['prompt_tokens_median'])} "
                    f"| {s['latency_ms_median']:,} ms |"
                )
        calls = [c for t in trials if t.model == model for c in t.calls]
        ok = sorted(c["latency_ms"] for c in calls if c["status"] == "ok")
        failed = Counter((c.get("error") or c["status"]) for c in calls if c["status"] != "ok")
        tokens = sum(
            (c["prompt_tokens"] or 0) + (c["completion_tokens"] or 0)
            for c in calls
            if c["status"] == "ok"
        )
        out += [
            "",
            f"Model calls: {len(ok)} answered (median {ok[len(ok) // 2]:,} ms each), "
            f"{tokens:,} tokens in all; not answered: {dict(failed) or 'none'}. Planning "
            "latency includes waiting out rate limits (HTTP 429).",
        ]
        paired = [r for r in model_rows if "paired" in r]
        if paired:
            out += ["", "Same cases, both modes: right in one mode only", ""]
            for r in paired:
                p = r["paired"]
                out.append(
                    f"- {r['size']} tables ({p['cases']} cases): only full "
                    f"{', '.join(p['only_full']) or 'none'}; only retrieved "
                    f"{', '.join(p['only_retrieved']) or 'none'}"
                )
        misses = [t for t in trials if t.model == model and not t.correct]
        if misses:
            out += ["", "<details><summary>Every miss</summary>", ""]
            for t in sorted(misses, key=lambda t: (t.size, t.case_id, t.mode)):
                out.append(
                    f"- {t.size} tables, {t.mode}, {t.case_id}: {t.status}; used "
                    f"{', '.join(t.metrics) or 'nothing'}"
                    + (f"; not shown {', '.join(t.missing_tables)}" if t.missing_tables else "")
                    + (f"; {'; '.join(t.notes)[:160]}" if t.notes else "")
                )
            out += ["", "</details>"]
        out.append("")
    return "\n".join(out)


def _num(value: int | None) -> str:
    return f"{value:,}" if value is not None else "–"


def _commits() -> set[str]:
    commits = set()
    for path in TRIALS.glob("*.jsonl"):
        commits |= {json.loads(line)["commit"] for line in path.read_text().splitlines()}
    return commits or {"none"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--provider", choices=["gemini", "groq"], default="gemini")
    parser.add_argument("--modes", nargs="*", choices=MODES, default=list(MODES))
    parser.add_argument("--sizes", nargs="*", type=int, choices=SIZES, default=list(SIZES))
    parser.add_argument("--only", nargs="*", help="case ids")
    parser.add_argument("--delay", type=float, default=4.5, help="seconds between trials")
    parser.add_argument("--quota-waits", type=int, default=3, help="65 s waits before stopping")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if not args.report_only:
        run(args)
    trials = [t for path in sorted(TRIALS.glob("*.jsonl")) for t in load_trials(path)]
    if not trials:
        return
    oracle = json.loads((GOLDEN_DIR / "stage_c.expected.json").read_text())
    stem = f"{datetime.now(UTC).date()}-{_git('rev-parse', '--short', 'HEAD')}-stage_c-scale"
    (REPORTS / f"{stem}.md").write_text(render(trials, oracle))
    (REPORTS / f"{stem}.json").write_text(json.dumps(summarise(trials, oracle), indent=2) + "\n")
    print(f"→ {REPORTS / stem}.md")


if __name__ == "__main__":
    main()
