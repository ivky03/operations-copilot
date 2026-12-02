"""The M8c scale experiment's harness, with a scripted planner (no real model).

These tests say nothing about model quality. They check that the harness measures what it
claims: the catalog is narrowed to each size, retrieved mode shows fewer tables than full,
the right plan scores correct and a look-alike metric doesn't, a plan naming a table the
planner wasn't shown is invalid, and a rate limit stops the run instead of counting as a miss.
"""

import json

import httpx
import pytest

from app.llm.client import LLMClient
from app.query.catalog import Catalog
from evals.golden import GOLDEN_DIR, load_golden
from evals.scale_eval import (
    QuotaExhausted,
    Trial,
    answer_key_mismatches,
    run_trial,
    same_numbers,
    summarise,
    trials_to_run,
)
from evals.schema_eval import experiment_sizes
from tests.test_answer_pipeline import FakeProvider
from tests.test_stage_c import published  # noqa: F401 - fixture: Stage C seeded and published

REVENUE = "c4-01"  # "What was our revenue in March 2026?" (net sales; Operations)


def plan(metric: str) -> dict:
    march = {"start": "2026-03-01", "end": "2026-04-01"}
    return {"kind": "data", "queries": [{"metric": metric, "time_range": march}]}


@pytest.fixture
def experiment(db, published):  # noqa: F811
    _, users = published
    cases = {c["id"]: c for c in load_golden("stage_c")["cases"]}
    oracle = json.loads((GOLDEN_DIR / "stage_c.expected.json").read_text())
    catalogs = {p: Catalog.for_user(db, u) for p, u in users.items()}

    def trial(size: int, mode: str, *replies):
        """Run the revenue case at `size` tables with a planner returning `replies`."""
        case = cases[REVENUE]
        catalog = next(c for _, s, c in trials_to_run([case], catalogs) if s == size)
        provider = FakeProvider(list(replies))
        llm = LLMClient([provider], retry_delay=0)
        user = users[case["persona"]]
        t = run_trial(db, user, case, size, catalog, mode, llm, "fake", oracle[REVENUE])
        return t, provider, catalog

    return cases, catalogs, trial


@pytest.mark.integration
def test_each_case_runs_at_every_size_that_holds_its_tables(experiment):
    cases, catalogs, _ = experiment
    sizes = experiment_sizes()
    runs = list(trials_to_run(list(cases.values()), catalogs))
    for case, size, catalog in runs:
        assert set(case["tables"]) <= set(catalog.datasets) <= sizes[size]
    assert sorted(s for c, s, _ in runs if c["id"] == REVENUE) == [4, 15, 30, 50]
    assert len(runs) == 103  # the same case-size pairs the schema evaluation scores


@pytest.mark.integration
def test_the_right_plan_is_correct_in_both_modes_with_fewer_tables_retrieved(experiment):
    *_, trial = experiment
    full, provider, catalog = trial(50, "full", plan("net_sales"))
    retrieved, _, _ = trial(50, "retrieved", plan("net_sales"))
    assert "transactions" in provider.prompts[0][1]["content"]
    assert full.correct and retrieved.correct and full.right_metric
    assert full.tables_shown == len(catalog.datasets) > retrieved.tables_shown
    assert retrieved.missing_tables == [] and full.prompt_tokens == 100
    paired = summarise([full, retrieved])[0]["paired"]
    assert paired == {"cases": 1, "only_full": [], "only_retrieved": []}


@pytest.mark.integration
def test_a_look_alike_metric_is_wrong_even_though_it_runs(experiment):
    *_, trial = experiment
    t, _, _ = trial(50, "full", plan("online_revenue"))  # web analytics: incl. VAT
    assert t.status == "answered" and not t.correct and not t.right_metric
    assert t.metrics == ["online_revenue"]


@pytest.mark.integration
def test_a_metric_from_a_table_outside_the_size_is_an_invalid_plan(experiment):
    *_, trial = experiment
    # online_revenue is in the database, but not among the 4 tables: refused, retried, refused.
    t, provider, _ = trial(4, "full", plan("online_revenue"), plan("online_revenue"))
    assert t.status == "invalid_plan" and not t.correct
    assert t.planning_calls == 2 and len(provider.prompts) == 2


@pytest.mark.integration
def test_a_rate_limit_stops_the_run_rather_than_counting_as_a_miss(experiment):
    *_, trial = experiment
    request = httpx.Request("POST", "https://example.invalid")
    response = httpx.Response(429, request=request)
    limited = httpx.HTTPStatusError("429", request=request, response=response)
    with pytest.raises(QuotaExhausted):
        trial(4, "full", *[limited] * 4)


@pytest.mark.integration
def test_the_run_refuses_a_database_that_disagrees_with_the_answer_key(db, experiment):
    cases, catalogs, _ = experiment
    key = json.loads((GOLDEN_DIR / "stage_c.expected.json").read_text())
    assert answer_key_mismatches(db, list(cases.values()), key, catalogs) == []
    stale = {**key, REVENUE: [{**key[REVENUE][0], "rows": [{"net_sales": 1.0}]}]}
    (mismatch,) = answer_key_mismatches(db, [cases[REVENUE]], stale, catalogs)
    assert mismatch.startswith(f"{REVENUE}: expected")


def test_same_numbers_ignores_labels_but_not_values():
    oracle = [
        {
            "query": {"metric": "hours_worked", "group_by": ["store_name"]},
            "rows": [
                {"store_name": "Berlin Store", "hours_worked": 552.5},
                {"store_name": "UK Online", "hours_worked": 279.0},
            ],
        }
    ]

    def trial(rows):
        return Trial(
            "c15-06", "calculation", "operations", 15, "full", "fake", "answered", False,
            True, ["hours_worked"], 13, [], 100, 1, 900,
            evidence=[{"metric": "hours_worked", "rows": rows}],
        )  # fmt: skip

    by_id = [{"store_id": "S02", "hours_worked": 279.0}, {"store_id": "S05", "hours_worked": 552.5}]
    assert same_numbers(trial(by_id), oracle)
    wrong = [{"store_id": "S02", "hours_worked": 279.0}, {"store_id": "S05", "hours_worked": 9.0}]
    assert not same_numbers(trial(wrong), oracle)
