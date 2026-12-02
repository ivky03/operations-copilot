"""A small client for language-model providers. No framework: about 150 lines we fully own.

- Groq and Gemini both expose an OpenAI-compatible /chat/completions API, so one class serves
  both. Providers are tried in order: Groq first, then Gemini only if its key is configured.
- Temporary failures (timeouts, 5xx) get one retry, then the next provider. Rate limits (429)
  get up to two retries, waiting as long as the provider says (Retry-After or the token-reset
  header), capped at MAX_RATE_LIMIT_WAIT seconds; but if the wait is longer than
  FAILOVER_INSTEAD_OF_WAITING and another provider exists, we switch to it straight away.
- If every provider fails but one only asked us to wait (a 429 we skipped to switch), we wait
  that out and try it once more, instead of giving up while it would have answered.
- An optional deadline (time.monotonic() value) bounds everything: each call's timeout is cut
  to the time left, and a wait that wouldn't finish in time is skipped (next provider) or, if
  none is left, the call fails with DeadlineExceededError.
- Replies must be JSON matching a Pydantic model. If one doesn't, the model is asked once more
  with the validation error ("repair"); a second failure raises LLMOutputError.
- Every attempt is recorded as a CallRecord (provider, model, tokens, latency, outcome) for
  the llm_calls table, and as a tracing span (app/tracing.py); waits, failovers and repairs
  are events on the surrounding step's span. API keys are SecretStr and never logged.
"""

import json
import re
import time
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

import httpx
from opentelemetry import trace
from pydantic import BaseModel, ValidationError

from app.config import Settings, get_settings
from app.tracing import KIND, fail, tracer

GROQ_URL = "https://api.groq.com/openai/v1"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
MAX_RATE_LIMIT_WAIT = 30.0
# If a provider asks us to wait longer than this and another provider is configured, switch
# immediately instead of waiting: two free tiers' allowances effectively add up.
FAILOVER_INSTEAD_OF_WAITING = 5.0

T = TypeVar("T", bound=BaseModel)


class LLMUnavailableError(RuntimeError):
    """No provider could answer (all failed or none configured)."""


class DeadlineExceededError(LLMUnavailableError):
    """The time allowed for the whole answer ran out before a provider replied."""


class LLMOutputError(RuntimeError):
    """The model's reply didn't match the required structure, even after one repair attempt."""


@dataclass
class CallRecord:
    purpose: str
    provider: str
    model: str
    status: str  # ok | error | invalid_output
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str | None = None


@dataclass
class Completion:
    text: str
    prompt_tokens: int | None
    completion_tokens: int | None


class Provider(Protocol):
    name: str
    model: str

    def complete(self, messages: list[dict], timeout: float) -> Completion: ...


@dataclass
class OpenAICompatibleProvider:
    name: str
    base_url: str
    api_key: str
    model: str
    extra: dict = field(default_factory=dict)  # provider-specific options
    transport: httpx.BaseTransport | None = None  # tests inject a fake network here

    def complete(self, messages: list[dict], timeout: float) -> Completion:
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,  # as repeatable as the provider allows
            "response_format": {"type": "json_object"},
            **self.extra,
        }
        with httpx.Client(timeout=timeout, transport=self.transport) as client:
            resp = client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
            )
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") or {}
        return Completion(
            text=data["choices"][0]["message"]["content"] or "",
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )


def _is_transient(error: Exception) -> bool:
    if isinstance(error, httpx.TimeoutException | httpx.TransportError):
        return True
    return (
        isinstance(error, httpx.HTTPStatusError) and error.response.status_code in TRANSIENT_STATUS
    )


def _parse_duration(value: str) -> float | None:
    """'2', '1.14s', '2m3.5s' or '450ms' → seconds."""
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    total, number = 0.0, ""
    for part in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", value):
        number, unit = part
        total += float(number) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if number else None


def _rate_limit_wait(error: Exception) -> float | None:
    if not (isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429):
        return None
    headers = error.response.headers
    wait = _parse_duration(headers.get("retry-after", "")) or _parse_duration(
        headers.get("x-ratelimit-reset-tokens", "")
    )
    return min(wait if wait is not None else 5.0, MAX_RATE_LIMIT_WAIT)


def _describe(error: Exception) -> str:
    # Never include request headers (they carry the API key).
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


class LLMClient:
    def __init__(self, providers: list[Provider], timeout: float = 45.0, retry_delay: float = 1.0):
        self.providers = providers
        self.timeout = timeout
        self.retry_delay = retry_delay

    def complete_json(
        self,
        purpose: str,
        messages: list[dict],
        schema: type[T],
        calls: list[CallRecord],
        deadline: float | None = None,
    ) -> T:
        """Return the reply parsed as `schema`. Appends a CallRecord per attempt to `calls`."""
        if not self.providers:
            raise LLMUnavailableError("No language model provider is configured.")
        last_error: Exception | None = None
        skipped: tuple[Provider, float] | None = None  # rate-limited, left for the next provider
        for i, provider in enumerate(self.providers):
            has_next = i + 1 < len(self.providers)
            try:
                return self._with_repair(
                    provider, purpose, messages, schema, calls, has_next, deadline
                )
            except (LLMOutputError, DeadlineExceededError):
                raise  # the provider answered (our prompt is the problem), or time is up
            except Exception as e:  # provider failed after retry: try the next one
                last_error = e
                trace.get_current_span().add_event(
                    "provider failed", {"provider": provider.name, "error": _describe(e)}
                )
                wait = _rate_limit_wait(e)
                if skipped is None and has_next and wait and wait > FAILOVER_INSTEAD_OF_WAITING:
                    skipped = (provider, wait)
        if skipped and _fits(skipped[1] + self.retry_delay, deadline):
            # Every provider failed, but one only asked us to wait: better late than never.
            provider, wait = skipped
            _waiting("every provider failed; waiting out a rate limit", wait + self.retry_delay)
            time.sleep(wait + self.retry_delay)
            try:
                return self._with_repair(
                    provider, purpose, messages, schema, calls, False, deadline
                )
            except (LLMOutputError, DeadlineExceededError):
                raise
            except Exception as e:
                last_error = e
        raise LLMUnavailableError(
            f"The language model service is unavailable ({_describe(last_error)})."
        ) from last_error

    def _with_repair(
        self, provider, purpose, messages, schema, calls, has_next=False, deadline=None
    ):
        text = self._call(provider, purpose, messages, calls, has_next, deadline)
        try:
            return schema.model_validate_json(_extract_json(text))
        except (ValidationError, ValueError) as first:
            calls[-1].status = "invalid_output"
            trace.get_current_span().add_event("invalid output; asking again", {"purpose": purpose})
            repair = [
                *messages,
                {"role": "assistant", "content": text},
                {
                    "role": "user",
                    "content": "Your reply did not match the required JSON structure: "
                    f"{_short(first)}. Reply again with only the corrected JSON object.",
                },
            ]
            text = self._call(provider, f"{purpose}_repair", repair, calls, has_next, deadline)
            try:
                return schema.model_validate_json(_extract_json(text))
            except (ValidationError, ValueError) as second:
                calls[-1].status = "invalid_output"
                raise LLMOutputError(f"Model reply was not valid: {_short(second)}") from second

    def _call(
        self,
        provider: Provider,
        purpose: str,
        messages: list[dict],
        calls,
        has_next=False,
        deadline: float | None = None,
    ) -> str:
        transient_retries, rate_limit_retries = 1, 2
        while True:
            left = _time_left(deadline)
            if left is not None and left <= 0:
                raise DeadlineExceededError("The answer took too long to prepare.")
            start = time.monotonic()
            span = tracer.start_span(
                f"llm {purpose} ({provider.name})",
                attributes={
                    KIND: "LLM",
                    "llm.provider": provider.name,
                    "llm.model_name": provider.model,
                    "llm.purpose": purpose,
                },
            )
            try:
                timeout = self.timeout if left is None else min(self.timeout, left)
                completion = provider.complete(messages, timeout)
            except Exception as e:
                fail(span, _describe(e))
                span.end()
                calls.append(
                    CallRecord(
                        purpose,
                        provider.name,
                        provider.model,
                        "error",
                        int((time.monotonic() - start) * 1000),
                        error=_describe(e),
                    )
                )
                wait = _rate_limit_wait(e)
                if wait is not None and wait > FAILOVER_INSTEAD_OF_WAITING and has_next:
                    raise  # another provider can answer now; don't sit idle
                pause = wait if wait is not None else self.retry_delay
                if not _fits(pause + self.retry_delay, deadline):
                    raise  # no time to wait: the next provider, or give up
                if wait is not None and rate_limit_retries > 0:
                    rate_limit_retries -= 1
                    _waiting(f"{provider.name} rate limit", wait + self.retry_delay)
                    time.sleep(wait + self.retry_delay)
                    continue
                if wait is None and _is_transient(e) and transient_retries > 0:
                    transient_retries -= 1
                    _waiting(f"{provider.name} {_describe(e)}; retrying", self.retry_delay)
                    time.sleep(self.retry_delay)
                    continue
                raise
            calls.append(
                CallRecord(
                    purpose,
                    provider.name,
                    provider.model,
                    "ok",
                    int((time.monotonic() - start) * 1000),
                    completion.prompt_tokens,
                    completion.completion_tokens,
                )
            )
            span.set_attributes(
                {
                    "llm.token_count.prompt": completion.prompt_tokens or 0,
                    "llm.token_count.completion": completion.completion_tokens or 0,
                    "llm.token_count.total": (completion.prompt_tokens or 0)
                    + (completion.completion_tokens or 0),
                }
            )
            span.end()
            return completion.text


def _waiting(reason: str, seconds: float) -> None:
    """Note a deliberate pause on the step's span, so a trace shows where time went idle."""
    trace.get_current_span().add_event("waiting", {"reason": reason, "seconds": seconds})


def _time_left(deadline: float | None) -> float | None:
    return None if deadline is None else deadline - time.monotonic()


def _fits(seconds: float, deadline: float | None) -> bool:
    """Would waiting `seconds` still leave time to make a call before the deadline?"""
    left = _time_left(deadline)
    return left is None or seconds < left - 1.0


def _extract_json(text: str) -> str:
    """Accept a bare JSON object, or one wrapped in a ```json fence."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`").removeprefix("json").strip()
    json.loads(stripped)  # raises ValueError with a useful message if it isn't JSON
    return stripped


def _short(error: Exception) -> str:
    return str(error).replace("\n", " ")[:400]


def build_client(settings: Settings | None = None, purpose_model: str | None = None) -> LLMClient:
    """Groq first; Gemini as fallback if configured."""
    s = settings or get_settings()
    providers: list[Provider] = []
    if s.groq_api_key:
        providers.append(
            OpenAICompatibleProvider(
                "groq",
                GROQ_URL,
                s.groq_api_key.get_secret_value(),
                purpose_model or s.llm_planner_model,
                extra={"reasoning_effort": "low"},  # gpt-oss reasoning models: fast, sufficient
            )
        )
    if s.gemini_api_key:
        providers.append(
            OpenAICompatibleProvider(
                "gemini", GEMINI_URL, s.gemini_api_key.get_secret_value(), s.llm_fallback_model
            )
        )
    return LLMClient(providers, timeout=s.llm_timeout_seconds)
