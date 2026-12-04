# Architecture

Operations Copilot answers employees' questions from approved datasets and documents, using only the sources each person may read. This page covers how it is built, how one answer is produced, how data gets in, and why the main choices were made. Results are in [evaluation.md](evaluation.md), failure handling in [reliability.md](reliability.md), and known gaps in [limitations.md](limitations.md).

## Components

```mermaid
flowchart LR
    B[Browser<br/>React SPA] -- "same-origin cookie session<br/>JSON + server-sent events" --> API[FastAPI API<br/>answer pipeline]
    API --> PG[(PostgreSQL 16<br/>pgvector, pg_trgm)]
    API --> S3[(S3<br/>uploaded files)]
    API -- job id --> Q[[SQS<br/>+ dead-letter queue]]
    Q --> W[Worker]
    W --> S3
    W --> PG
    API --> LLM[Groq → Gemini<br/>planner + writer]
    API -. OTLP spans .-> PH[Phoenix<br/>trace viewer]
```

| Part | What it holds or does |
|---|---|
| **PostgreSQL** | Everything with state: users, groups, sessions, sources and versions, the catalog, one typed table per published dataset version (schema `datasets`), value index, document chunks with full-text and vector indexes, conversations, answer runs, model calls, cache, jobs, notifications, audit log. One database means one transaction can check permissions and rank results, and deleting a source can't leave copies behind in a second system. |
| **S3** (Floci emulator locally) | Raw uploads, one key per version. Never read by the answer path. |
| **SQS + DLQ** (Floci locally) | Delivers "process job X" to the worker. The `jobs` row in Postgres is the truth; the message is only a wake-up call. |
| **Worker** | Same codebase. Validates an upload against its manifest, loads the typed table, builds the value index, chunks and embeds documents. |
| **Models** | Groq `gpt-oss-120b` plans the question and writes the answer; Gemini Flash-Lite takes over when Groq refuses. Embeddings run locally on the CPU (`bge-small-en-v1.5` via fastembed): free, deterministic, offline. |
| **Phoenix** (optional) | Shows each answer as a tree of timed steps (OpenTelemetry). Spans carry metadata only. |

## One answer, step by step

The model does two things: it turns the question into a structured plan, and it phrases the answer from evidence. Code does the rest. Each step below is a span in the trace, and the code is in [`backend/app/answer/pipeline.py`](../backend/app/answer/pipeline.py).

1. **Admit.** [`usage.py`](../backend/app/usage.py) applies the rate limit (6 a minute) and the daily token budgets (per person and organisation-wide) under a per-person database lock. Refusals are `429` with `Retry-After`.
2. **Authorize.** Compute the source versions this person can read *now*, from their groups and the grants. Nothing is trusted from the session except who they are.
3. **Follow-ups.** In a conversation, the question is rewritten as a standalone question. Earlier turns are included only if their sources are still readable.
4. **Cache lookup.** The key combines the standalone question, a fingerprint of every readable version, and the models and prompt versions. Publishing anything they can read, or any change to their access, changes the key.
5. **Choose tables.** Out of the *readable* tables only, describe the 5 whose embedded descriptions are most similar to the question, plus the tables they link to so joins stay possible ([`schema_retrieval.py`](../backend/app/query/schema_retrieval.py)). Restricted table names never reach the prompt.
6. **Plan** (model call 1). The model returns JSON, validated by Pydantic into an `AnswerPlan`. A plan is one of four kinds:
   - **data:** up to 3 queries, each a metric with dimensions, filters, a time range, grain, order and limit;
   - **documents:** search phrases;
   - **clarify:** a question back;
   - **unanswerable:** the reason.

   A data plan can also carry search phrases. An invalid reply gets one repair attempt.
7. **Ground values.** Each filter value is matched against the values that exist ([`grounding.py`](../backend/app/query/grounding.py)):
   - an exact or alias match first ("UK" → United Kingdom);
   - then a trigram match ("berlin shop" → Berlin Store);
   - several close candidates → ask which one;
   - no match → say so.

   A filter that silently matches nothing would produce a confident "zero".
8. **Validate and compile.** Every metric and column is checked against the catalog and the person's access ([`catalog.py`](../backend/app/query/catalog.py)). The compiler builds parameterised SQL, finds join paths along declared relationships, and expands governed metric definitions such as `net_sales` ([`compiler.py`](../backend/app/query/compiler.py)).
9. **Execute.** The SQL runs as `copilot_reader`, a role that can only `SELECT` from dataset tables, inside a `READ ONLY` transaction with a statement timeout ([`executor.py`](../backend/app/query/executor.py)). Derived values (ratios, changes) are computed in code.
10. **Search documents.** Postgres full-text search and pgvector similarity, merged by Reciprocal Rank Fusion. Results are filtered to readable, current versions *in SQL, before ranking* ([`search.py`](../backend/app/documents/search.py)).
11. **Write** (model call 2). The model gets an evidence bundle: result tables `[D1]` and passages `[C1]`. It must cite them.
12. **Verify.** Every number in the text must match a value in the evidence (within rounding), and every citation must exist ([`verify.py`](../backend/app/answer/verify.py)). On failure the writer gets one retry with the reason. If that also fails, the person sees the results and sources laid out by code.
13. **Save.** The answer, plan, SQL, evidence, source versions, model calls, tokens, latency and outcome are saved to `answer_runs` and `llm_calls`. The streamed endpoint sends progress steps and evidence as they happen. The answer text arrives only after verification.

The person sees the answer, the evidence and the source versions. The evidence shows what was calculated in plain English, the governed metric definition, the result rows, and the SQL with its bound values.

## Getting data in

```mermaid
sequenceDiagram
    participant S as Steward
    participant A as API
    participant P as Postgres
    participant Q as SQS
    participant W as Worker
    S->>A: upload file + manifest
    A->>A: (S3) store files under uploads/<source>/<job>/
    A->>P: commit job (pending)
    A->>Q: send {job_id}
    Q->>W: deliver (at least once)
    W->>P: claim job (atomic UPDATE)
    W->>W: validate, load typed table, index values / chunk + embed
    W->>P: version ready + job succeeded (one transaction)
    S->>A: review preview, Publish
    A->>P: flip active version, supersede old, notify followers (one transaction)
```

- **A manifest describes each dataset:** columns with types and roles, relationships to other tables, value aliases, and governed metrics written in a small expression grammar, never raw SQL.
- **Each published version is a real typed table**, named by code, never from user input. Deleting a version means dropping its table.
- **Delivery is at least once,** so processing must be safe to repeat. A job is claimed with one atomic update. A duplicate message claims nothing. A crash leaves either nothing or a finished version. A sweeper re-sends jobs whose message was never sent. A message that kills the worker repeatedly goes to the dead-letter queue, and its job is marked failed.
- **A new version is invisible to answers until a steward publishes it.** Publishing is one transaction.
- **Archive** hides a source everywhere until it is restored. **Delete** removes every version's table, index rows, chunks, uploaded files and cached answers, and redacts saved answers that used it. It leaves a tombstone, so a late job can't recreate the source.

## Security model

- **Sessions:** passwords are hashed with argon2. The session id is a random value in an `HttpOnly`, `SameSite` cookie, stored server-side so revoking it takes effect immediately. Every state-changing request needs a CSRF token.
- **Roles:**
  - *employees* ask questions;
  - *stewards* manage sources in their own groups;
  - *admins* manage users, grants and deletion.

  Every action by a steward or admin is audit-logged.
- **Authorization is in the data layer.** Permission filters are part of the SQL for:
  - search, value matching and table selection;
  - downloads, notifications, conversations and cache lookups.

  Table *names and descriptions* count as data: a Finance-only table is never described to an Operations user's planner.
- **The model can't reach data it shouldn't:**
  - it never writes SQL;
  - it sees only readable table descriptions, never table rows;
  - everything it proposes is validated against the catalog and the person's access.

  A prompt-injected plan can only ask for what the person could already read.
- **Guardrails on infrastructure and cost:**
  - the app refuses to run against real AWS without `ALLOW_REAL_AWS=true`;
  - API keys live only in `.env`;
  - traces leave out content by default.

## Main decisions

| Decision | Main alternative | Why |
|---|---|---|
| **A typed query plan compiled by code**, not model-written SQL | Text-to-SQL | Metric definitions stay consistent (cancellations are always handled the same way). Access is checked on a small structure, not by parsing arbitrary SQL. Injection has less reach. The cost: window functions and nested queries can't be expressed, and the system says so. |
| **A fixed pipeline with 2–3 model calls**, not an agent | An autonomous tool-using agent | Predictable cost and latency, stages that can be tested on their own, and permissions enforced at fixed points. No evaluated question needed multi-step reasoning. |
| **Retrieve table descriptions** (k = 5 plus linked tables) | Describe every table | Measured at 4–50 tables: the same accuracy, a third of the tokens at 50 tables, and a full 50-table prompt doesn't fit Groq's free tier at all ([evaluation](evaluation.md#scale-describe-every-table-or-retrieve-the-relevant-ones)). |
| **Postgres for vectors, search, jobs and data** | A vector database, a separate queue store | Permission filtering and ranking happen in one query, and deletion has nowhere to leak. The sizes here (thousands of chunks) are well within pgvector's range. |
| **SQS with a Postgres job table** | A Postgres-only queue | Real at-least-once semantics, visibility timeouts and a dead-letter queue, with the job's state still queryable for the UI. |
| **A thin in-house model client** (about 360 lines) | LangChain, LiteLLM | The call surface is small: JSON output, repair, timeouts, failover, rate-limit waits, a deadline and call logging. Owning it keeps every behaviour testable. |
| **Our own tables as the record of truth for monitoring, plus OpenTelemetry traces** | LangSmith or a hosted tracer | Budgets, metrics and evaluations need data we control. OpenTelemetry keeps the trace viewer swappable. |
| **Own session auth** | Cognito, Auth0 | Shows sessions, CSRF and revocation end to end. A real customer would bring their identity provider ([limitations](limitations.md)). |
| **No MCP server** | Expose tools over MCP | Every tool is called internally by our own pipeline. MCP would add a protocol and a second authorization surface. |

## Code map

```
backend/app/
  api/         HTTP routes: ask (+ streaming), sources, steward, admin, notifications
  answer/      pipeline, planner and writer prompts, context, evidence, verification, cache, history
  query/       plan types, catalog, schema retrieval, value grounding, compiler, executor
  documents/   chunking, local embeddings, hybrid search
  ingest/      manifests, validation, jobs, publishing, archive/delete
  llm/         model client: failover, repair, rate limits, deadline
  usage.py     rate limits and token budgets      metrics.py   admin metrics
  tracing.py   OpenTelemetry                      backup.py    backup, restore, verify
backend/evals/ oracle, golden-set tooling, evaluation runners
data/          synthetic generator output: Stage A (reference), B and C
evals/         golden question sets and saved reports
frontend/src/  React app: chat, evidence, steward console, admin pages
```
