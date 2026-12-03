"""Evidence: the computed results an answer may use, plus code-computed comparisons.

Each query result becomes an evidence item with an ID (D1, D2, ...) that the answer must cite.
When a result covers exactly two periods, the differences and percentage changes are computed
here, in code, so the language model never has to do arithmetic.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta

from app.query.compiler import CompiledQuery
from app.query.executor import QueryResult
from app.query.plan import QueryPlan


@dataclass
class EvidenceItem:
    id: str
    metric: str
    title: str
    unit: str | None
    description: str  # compact, for the answer writer's prompt ("net_sales; where country = …")
    columns: list[str]
    rows: list[dict]
    sql: str
    sources: list[dict]
    comparisons: list[dict] = field(default_factory=list)
    definition: str = ""  # the metric's governed definition, from its manifest
    summary: str = ""  # the same query in plain English, for people (summarise())
    # The values bound to the SQL's placeholders (:p0, :p1, ...), as text for display. They are
    # sent to the database separately from the SQL (which is what makes injection impossible),
    # so without them the SQL shown would hide every filter value.
    sql_params: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def describe(plan: QueryPlan) -> str:
    parts = [plan.metric]
    groups = ([plan.time_grain] if plan.time_grain else []) + plan.dimensions
    if groups:
        parts.append("by " + ", ".join(groups))
    for f in plan.filters:
        parts.append(f"where {f.dimension} {f.op} {', '.join(f.values)}")
    if plan.time_range:
        parts.append(f"from {plan.time_range.start} up to (not including) {plan.time_range.end}")
    if plan.limit:
        parts.append(f"top {plan.limit}")
    return "; ".join(parts)


def _name(column: str) -> str:
    """'stores.store_name' → 'store name'."""
    return column.rsplit(".", 1)[-1].replace("_", " ")


def _join(items: list[str], word: str = "and") -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" {word} " + items[-1]


def _dates(start: date, end: date) -> str:
    """A half-open range [start, end) as people say it: 'in March 2026', 'from 3 to 9 March'."""
    last = end - timedelta(days=1)
    if start.day == 1 and end.day == 1:  # whole months
        if (start.year, start.month) == (last.year, last.month):
            return f"in {start:%B %Y}"
        first = f"{start:%B}" if start.year == last.year else f"{start:%B %Y}"
        return f"from {first} to {last:%B %Y}"
    if start == last:
        return f"on {start.day} {start:%B %Y}"
    if (start.year, start.month) == (last.year, last.month):
        first = f"{start.day}"
    elif start.year == last.year:
        first = f"{start.day} {start:%B}"
    else:
        first = f"{start.day} {start:%B %Y}"
    return f"from {first} to {last.day} {last:%B %Y}"


def _filter(dimension: str, op: str, values: list[str]) -> str:
    quoted = [f"“{v}”" for v in values]
    if op in ("=", "in"):
        return f"where {_name(dimension)} is {_join(quoted, 'or')}"
    if len(quoted) == 1:
        return f"where {_name(dimension)} is not {quoted[0]}"
    return f"where {_name(dimension)} is none of {_join(quoted)}"


def _shown(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"  # as SQL would write it
    if isinstance(value, list | tuple):
        return "(" + ", ".join(_shown(v) for v in value) + ")"
    return str(value)


def summarise(plan: QueryPlan, title: str) -> str:
    """The query in plain English, so a person can spot a wrong filter or date range without
    reading SQL: 'Net sales, where country is “Ireland”, in March 2026, for each country.'"""
    parts = [title]
    parts += [_filter(f.dimension, f.op, list(f.values)) for f in plan.filters]
    parts.append(
        _dates(plan.time_range.start, plan.time_range.end)
        if plan.time_range
        else "over all dates in the data"
    )
    if plan.time_grain:
        parts.append(f"per {plan.time_grain}")
    if plan.dimensions:
        parts.append("for each " + _join([_name(d) for d in plan.dimensions]))
    smallest = plan.order == "metric_asc"
    if plan.limit:
        parts.append(f"{'bottom' if smallest else 'top'} {plan.limit}, "
                     f"{'smallest' if smallest else 'largest'} first")  # fmt: skip
    elif plan.order != "dimensions":
        parts.append(f"{'smallest' if smallest else 'largest'} first")
    return ", ".join(parts) + "."


def _comparisons(plan: QueryPlan, result: QueryResult, metric: str) -> list[dict]:
    if not plan.time_grain:
        return []
    periods = sorted({row[plan.time_grain] for row in result.rows})
    if len(periods) != 2:
        return []
    earlier, later = periods
    groups: dict[tuple, dict] = {}
    for row in result.rows:
        key = tuple(row[d] for d in plan.dimensions)
        groups.setdefault(key, {})[row[plan.time_grain]] = row[metric]
    out = []
    for key, values in sorted(groups.items(), key=lambda kv: [str(k) for k in kv[0]]):
        a, b = values.get(earlier), values.get(later)
        a0, b0 = (a or 0.0), (b or 0.0)  # a missing period means no data: 0
        change = round(b0 - a0, 2)
        pct = round(change / abs(a0) * 100, 1) if a0 else None
        out.append(
            {
                **dict(zip(plan.dimensions, key, strict=True)),
                "from_period": earlier,
                "to_period": later,
                "from_value": a,
                "to_value": b,
                "change": change,
                "change_pct": pct,  # None when the earlier value was 0 or missing
            }
        )
    return out


def build_evidence(
    index: int, plan: QueryPlan, compiled: CompiledQuery, result: QueryResult
) -> EvidenceItem:
    return EvidenceItem(
        id=f"D{index}",
        metric=compiled.metric,
        title=compiled.title,
        unit=compiled.unit,
        description=describe(plan),
        columns=result.columns,
        rows=result.rows,
        sql=compiled.sql,
        sources=[{"source": s.slug, "version": s.version} for s in compiled.sources],
        comparisons=_comparisons(plan, result, compiled.metric),
        definition=compiled.definition,
        summary=summarise(plan, compiled.title),
        sql_params={name: _shown(value) for name, value in compiled.params.items()},
    )
