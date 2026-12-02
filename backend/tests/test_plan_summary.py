"""The plain-English summary shown next to the SQL: dates said the way people say them (the
plan's end date is exclusive), filters with their values quoted, grouping, and ordering."""

import pytest

from app.answer.evidence import summarise
from app.query.plan import QueryPlan


def plan(**fields) -> QueryPlan:
    return QueryPlan(metric="net_sales", **fields)


def month(start: str, end: str) -> dict:
    return {"time_range": {"start": start, "end": end}}


@pytest.mark.parametrize(
    ("time_range", "said"),
    [
        (month("2026-03-01", "2026-04-01"), "in March 2026"),  # end is exclusive
        (month("2026-02-01", "2026-04-01"), "from February to March 2026"),
        (month("2025-12-01", "2026-02-01"), "from December 2025 to January 2026"),
        (month("2026-03-03", "2026-03-10"), "from 3 to 9 March 2026"),
        (month("2026-02-27", "2026-03-04"), "from 27 February to 3 March 2026"),
        (month("2025-12-30", "2026-01-02"), "from 30 December 2025 to 1 January 2026"),
        (month("2026-03-05", "2026-03-06"), "on 5 March 2026"),
        ({}, "over all dates in the data"),
    ],
)
def test_dates_are_said_the_way_people_say_them(time_range, said):
    assert summarise(plan(**time_range), "Net sales") == f"Net sales, {said}."


@pytest.mark.parametrize(
    ("filters", "said"),
    [
        ([{"dimension": "country", "values": ["Ireland"]}], "where country is “Ireland”"),
        (
            [{"dimension": "product_name", "op": "in", "values": ["Desk Lamp", "Floor Lamp"]}],
            "where product name is “Desk Lamp” or “Floor Lamp”",
        ),
        (
            [{"dimension": "country", "op": "!=", "values": ["France"]}],
            "where country is not “France”",
        ),
        (
            [{"dimension": "stores.country", "op": "not in", "values": ["France", "Spain"]}],
            "where country is none of “France” and “Spain”",
        ),
    ],
)
def test_filters_name_the_column_and_quote_the_values(filters, said):
    assert (
        summarise(plan(filters=filters), "Net sales")
        == f"Net sales, {said}, over all dates in the data."
    )


def test_grouping_and_ordering():
    full = plan(
        dimensions=["stores.store_name", "category"],
        time_grain="month",
        order="metric_desc",
        limit=5,
        **month("2026-03-01", "2026-04-01"),
    )
    assert summarise(full, "Net sales") == (
        "Net sales, in March 2026, per month, for each store name and category, "
        "top 5, largest first."
    )
    assert summarise(plan(order="metric_asc"), "Net sales").endswith("smallest first.")
