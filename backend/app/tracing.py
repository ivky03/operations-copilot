"""Tracing: a timeline of each answer (and each ingestion job), in OpenTelemetry format.

A *trace* is one request; a *span* is one timed step inside it, nested under its parent:

    answer                      1.9 s   status=answered
    ├─ choose tables            0.1 s   mode=retrieved, shown=8
    ├─ plan                     0.9 s
    │  └─ llm plan (groq)       0.9 s   3,744 + 120 tokens
    ├─ query 1                  0.02 s  metric=net_sales, rows=4
    ├─ search documents         0.05 s  passages=4
    ├─ write                    0.8 s
    │  └─ llm answer (groq)     0.8 s
    └─ verify                   0.001 s ok=true

Where the time goes, which call was retried or failed over, and how long a rate limit made us
wait, for one request. The metrics page (app/metrics.py) answers "how are we doing over days";
a trace answers "what happened to this question".

Off unless `TRACING_ENDPOINT` is set (locally: Phoenix, `docker compose --profile tracing up`).
With no endpoint the OpenTelemetry API is a no-op: spans cost almost nothing and go nowhere.
A collector that requires a login gets `TRACING_API_KEY` as a Bearer token.

Spans are exported in the background, and a failed export is only logged by OpenTelemetry: a
missing or refusing collector never slows or breaks an answer, but traces can be lost quietly
(Phoenix with its login on answers 401). Check that traces arrive after changing the setup.

Spans carry metadata only (ids, statuses, counts, tokens, timings, model names), never the
question, prompts, rows or answer text, because a trace store is another copy of data that
access control, deletion and the leakage suite don't cover. `TRACING_RECORD_CONTENT=true` adds
the question and answer to the top span, for local debugging with synthetic data only.

Attribute names follow OpenInference (`openinference.span.kind`, `llm.*`), the convention
Phoenix uses to show model calls with their token counts.
"""

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from app.config import get_settings

tracer = trace.get_tracer("opscopilot")

KIND = "openinference.span.kind"  # CHAIN (a step), LLM (a model call), RETRIEVER (a search)

_configured = False


def setup(service_name: str) -> bool:
    """Send spans to TRACING_ENDPOINT, if set. Call once per process. Returns True if on."""
    global _configured
    settings = get_settings()
    endpoint = settings.tracing_endpoint
    if not endpoint or _configured:
        return _configured
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create(
        # Phoenix groups traces by project; API and worker spans land in the same one.
        {"service.name": service_name, "openinference.project.name": "opscopilot"}
    )
    provider = TracerProvider(resource=resource)
    # Batched, in a background thread: a slow or absent collector never delays an answer.
    key = settings.tracing_api_key
    headers = {"Authorization": f"Bearer {key.get_secret_value()}"} if key else None
    exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _configured = True
    return True


def record_content() -> bool:
    return get_settings().tracing_record_content


def fail(span: trace.Span, description: str) -> None:
    span.set_status(Status(StatusCode.ERROR, description))
