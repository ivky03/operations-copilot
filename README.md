# Operations Copilot: a governed GenAI copilot for enterprise data and documents

**LLM-powered natural-language analytics and permission-aware RAG, with hallucination guardrails, prompt-injection defence, evaluation suites and LLM observability.**

[![CI](https://github.com/ivky03/operations-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/ivky03/operations-copilot/actions/workflows/ci.yml)
![LLM](https://img.shields.io/badge/LLM-gpt--oss--120b%20(Groq)%20%2B%20Gemini%20fallback-6E56CF)
![RAG](https://img.shields.io/badge/RAG-hybrid%20full--text%20%2B%20pgvector-0A7EA4)
![Evals](https://img.shields.io/badge/evals-45%2F47%20end--to--end-2E7D32)
![Leakage](https://img.shields.io/badge/leakage%20suite-0%20leaks-2E7D32)
![Observability](https://img.shields.io/badge/observability-OpenTelemetry%20%2B%20Phoenix-E8710A)
![Stack](https://img.shields.io/badge/stack-FastAPI%20%C2%B7%20React%20%C2%B7%20PostgreSQL-333333)

Employees ask questions in plain language. The AI copilot answers with numbers computed from approved datasets, passages cited from approved documents, and the exact source versions used, drawing only on sources each employee is authorized to see.

![An answer that combines computed data and policy passages, every figure verified and every claim cited](docs/images/hero-answer.png)

## Demo

![Demo: ask, inspect the evidence and SQL, resolve an ambiguous name, block a prompt injection, publish a new document version, trace an answer](docs/images/demo.gif)

**[Watch the full 3-minute captioned walkthrough](docs/media/operations-copilot-tour.webm)** (WebM; plays in Chrome, Firefox and Edge). The demo shows one employee asking about data and policy, a clarifying question, a blocked prompt injection, a Finance employee seeing what Operations can't, a steward publishing a new document version, the admin metrics and an OpenTelemetry trace. Every frame is the real app running locally, with live model calls; the data is synthetic.

## AI engineering at a glance

| Capability | How it's built |
|---|---|
| **Natural-language analytics** (text-to-SQL, done safely) | The LLM returns a **typed query plan** (structured output, validated with Pydantic) over a **semantic layer** of governed metrics. Code validates it against the catalog and the user's permissions, then compiles it to parameterized, read-only SQL. The model never writes SQL. |
| **Permission-aware RAG** | Hybrid retrieval: PostgreSQL full-text search and **pgvector** embeddings (`bge-small-en-v1.5`, run locally), merged with Reciprocal Rank Fusion. Access filters are applied in SQL *before* ranking. |
| **Schema RAG** at 50 tables | TableRAG-style retrieval shows the model only the 5 most relevant tables and the tables linked to them: a **3,916-token** prompt instead of 12,346, with the same accuracy. |
| **Entity resolution** | Names in a question are grounded to real values (exact, alias, trigram fuzzy match). When several match, the copilot asks a clarifying question instead of guessing. |
| **Hallucination guardrails** | Every number in an answer must match the computed evidence, and every citation must exist. A failed check gets one retry, then a deterministic fallback showing the raw results. |
| **Prompt-injection and data-leak defence** | Restricted tables and documents never enter the LLM's context. A leakage red-team suite probes every channel on every CI run: **0 leaks**. |
| **Compound AI system**, deliberately not an autonomous agent | A fixed pipeline with 2–3 LLM calls per question, so cost and latency are bounded and every stage is testable. |
| **LLM evaluation** | Golden and held-out question sets scored against an independent pandas oracle, with versioned reports recording model, prompt version, tokens, latency and cost. |
| **LLMOps** | OpenTelemetry tracing in Arize Phoenix, token and cost accounting, model fallback (Groq → Gemini), rate limits and token budgets, an answer cache keyed to source versions. |
| **Streaming UX** | Server-sent events stream the pipeline's live steps; citations in the answer jump to the evidence they name. |
| **Ingestion pipeline** | Uploads go to S3 and an SQS queue; background workers validate, chunk, embed and stage each version for review before it's published. |

## The problem

Teams want to ask questions like *"Compare last month's net revenue by region, and what's our policy on refunds after 30 days?"* and get an answer they can trust. A general-purpose chatbot connected to company data tends to fail in predictable ways:

- **It invents or miscalculates numbers.** Language models are not calculators, and they don't know the business's metric definitions.
- **It leaks restricted information** when access control lives in the UI rather than in the data layer.
- **It can't show its work.** There's no record of which dataset version or policy revision an answer relied on.
- **It goes stale.** Cached answers survive after the underlying source is updated, revoked or deleted.

Operations Copilot is designed around those failure modes.

## Results

Measured, not claimed. Every number comes from a saved run in `evals/reports/`; details in [docs/evaluation.md](docs/evaluation.md).

| | |
|---|---|
| End-to-end answers at 50 tables and 114 documents | **45 / 47** correct against an independent oracle |
| Questions never used for tuning | **25 / 25** (Stage A), **13 / 13** (Stage C) |
| Restricted, revoked, archived or deleted content reaching any answer, search, cache, notification or model prompt | **0**, checked on every CI run |
| Prompt size at 50 tables, retrieved vs every table described | **3,916 vs 12,346** tokens, with the same accuracy |
| Time to answer at 50 tables (median / 95th percentile, free tiers) | **2.6–3.5 s / 10–14 s** |
| Cost per answer at list prices | **$0.0016** (actual spend $0 on free tiers) |
| Recovery after a database restart | **1.3 s**, without restarting the API |

## Screenshots

| | |
|---|---|
| ![Citations jump to the evidence](docs/images/citation-jump.png) **Click a citation** to jump to the passage the LLM was given. | ![What was calculated, the SQL and its values](docs/images/evidence-sql.png) **Evidence:** the query plan in plain English, result rows, source versions and the exact SQL with its bound values. |
| ![Clarifying question with choices](docs/images/clarification.png) **Ambiguous names** get a clarifying question built from the real values in the data. | ![Prompt injection declined](docs/images/prompt-injection-declined.png) **Prompt injection** finds nothing: restricted content never reaches the model. |
| ![Steward reviews a new version](docs/images/steward-review.png) **Stewards** review a new document version, processed by the background worker, before publishing it. | ![Admin metrics](docs/images/metrics.png) **Admin metrics:** answers by outcome, latency percentiles, cache hits, model fallback, tokens and cost. |
| ![OpenTelemetry trace in Phoenix](docs/images/tracing-phoenix.png) **LLM observability:** one answer as a trace (cache lookup, table choice, planning, each LLM call, search, writing, verification). | ![Dark mode](docs/images/answer-dark.png) **Dark mode** and a layout that works down to phone width. |

<p align="center"><img src="docs/images/phone.png" width="280" alt="The same answer on a phone"></p>

## Documentation

| Document | What it covers |
|---|---|
| [Architecture](docs/architecture.md) | Components, one answer step by step, ingestion, security model, main decisions and the alternatives rejected |
| [Evaluation](docs/evaluation.md) | Every measured result: answers by data stage, held-out sets, the scale experiment, retrieval, leakage, cost and latency |
| [Reliability](docs/reliability.md) | What happens when each part fails, backups, restore drills |
| [Limitations](docs/limitations.md) | What the evidence doesn't cover and what the system doesn't do |
| [At 100× scale](docs/scale.md) | What would break first, and what would change |
| [Five-minute demo](docs/demo.md) | A script for showing it live |

## Domain-agnostic by design

Nothing in the engine is specific to one industry:

- **Datasets are registered, not hard-coded.** A data steward uploads a table with a manifest that declares its columns, relationships to other tables, value aliases, and governed metric definitions (for example, `net_revenue` or `on_time_delivery_rate`).
- **Documents are any approved text:** policies, procedures, metric definitions, runbooks.
- **Access is managed per group and per source,** independent of subject matter.

The repository ships a **synthetic online-retail reference dataset** (transactions, products, stores, returns, plus policy documents). It was chosen because it produces realistic, verifiable questions, and it deliberately includes hard cases: cancellations, missing values, ambiguous names, superseded policies and restricted documents. The same engine can serve logistics, HR, finance or healthcare operations by registering different sources.

A larger **Stage B** (`data/stage_b/`) adds eleven tables around the same core: inventory, purchasing, suppliers, shipments, support tickets, staff and shifts, plus Finance-only targets and budgets. That makes 15 tables, the largest with 22,500 rows, and 21 documents, including look-alike tables that make choosing the right one harder. Administrators register new sources in the browser, and stewards publish their first versions.

**Stage C** (`data/stage_c/`) grows the same company to 50 tables, 367 columns and 114 documents across seven more domains: customers and loyalty, marketing and web, catalogue, store operations, warehousing, people and finance. Nearly every common question now has a look-alike that answers something else. Revenue can be net sales, browser-tracked online revenue, campaign-attributed revenue or ledger revenue; stock can be in stores or in distribution centres; "satisfaction" can mean four different scores. Tables that record the same events are derived from each other, so they differ only in the ways real systems do. It is the data for the scale experiment: does describing every table to the model still work at 50 tables, or must the right ones be found first?

## How an answer is produced

The language model **interprets** the question and **phrases** the answer. Code does everything else: it authorizes, computes and verifies.

```mermaid
flowchart LR
    Q[Question] --> A[Authorize<br/>user's readable<br/>source versions]
    A --> T[Choose tables<br/>to describe<br/><i>retrieved, k = 5</i>]
    T --> P[Plan<br/><i>LLM → typed query plan</i>]
    P --> V[Validate plan<br/>against catalog<br/>+ permissions]
    V --> S[Compile to SQL<br/>& execute]
    V --> D[Permission-filtered<br/>document search]
    S --> E[Evidence bundle]
    D --> E
    E --> W[Write answer<br/><i>LLM, must cite evidence</i>]
    W --> C{Verify numbers<br/>& citations}
    C -->|pass| R[Answer + calculations<br/>+ citations + versions]
    C -->|fail| F[Fallback: show raw<br/>results & sources]
```

## Design principles

1. **Numbers come from SQL, never from the model.** The model outputs a typed query plan over registered tables and governed metrics. Code validates it and compiles it to parameterized SQL. A post-generation check rejects any number in the answer that isn't present in the computed results.
2. **Authorization is enforced in the data layer.** Every search, query, download, cache lookup and notification is filtered by the requesting user's current permissions, including the *schema descriptions* the model sees. Hiding a button is not access control.
3. **Every answer is pinned to source versions.** Publishing a new version changes what new answers use and invalidates affected caches. Historical answers keep a record of the versions they relied on.
4. **Deletion and revocation propagate.** Removed or revoked sources must not resurface through search, cached answers, notifications or saved conversation context. Background jobs check tombstones so they can't recreate deleted content.
5. **Clarify or abstain instead of guessing.** Ambiguous references ("the lamp" when several products match) trigger a clarifying question. Questions the data can't answer are acknowledged as unanswerable.
6. **A fixed pipeline, not an autonomous agent.** Each question takes a bounded number of model calls (2–3), keeping latency and cost predictable and each stage testable.
7. **Measured, not claimed.** Quality is reported from versioned evaluation runs, with mocked workflow tests kept separate from real model evaluations.

## Architecture

| Component | Technology | Role |
|---|---|---|
| Web app | React, TypeScript, Vite | Chat with streamed progress, clickable citations and evidence views, steward and admin consoles, light and dark themes. Served from the API's origin. |
| API | Python, FastAPI, Pydantic | Authentication, authorization, answer pipeline, source management |
| Database | PostgreSQL 16, pgvector, pg_trgm | Application data, versioned dataset tables, document chunks and embeddings, full-text and fuzzy search, jobs, chat history |
| Object storage | S3 (Floci emulator locally) | Uploaded source files, one object per version |
| Job queue | SQS + dead-letter queue (Floci locally) | Asynchronous validation, loading, chunking and embedding, with idempotent workers |
| Models | `openai/gpt-oss-120b` on Groq (primary), `gemini-3.5-flash-lite` (fallback); `bge-small-en-v1.5` embeddings on the CPU | Query planning and answer writing; semantic search without a GPU |
| Observability | Structured logs, telemetry tables, OpenTelemetry, Arize Phoenix | Per-answer traces, latency, token and cost accounting |

Everything runs locally today; a single-host deployment is designed but not built ([limitations](docs/limitations.md#operations)).

## Evaluation

Each capability is evaluated separately, and results are published in `evals/reports/` with the model, prompt version, dataset stage, cost and latency recorded:

| Area | What is measured |
|---|---|
| Calculations | Plan correctness; numeric answers vs an independent pandas oracle |
| Value grounding | Correct resolution of names and aliases, or a correct clarifying question |
| Table choice (Stage B) | Look-alike tables reach the right one: net sales vs dashboard revenue, customer vs purchase orders, actuals vs targets |
| Schema retrieval (Stage C) | Whether every table a question needs is among those shown to the model, at 4, 15, 30 and 50 tables, and how much smaller the description gets |
| Scale experiment (Stage C) | Full against retrieved table descriptions with a real planner at 4, 15, 30 and 50 tables: correct results, prompt tokens, latency |
| Document retrieval | Recall@k, MRR, citation support |
| Combined answers & follow-ups | Both parts correct; context carried across turns |
| Ambiguous / unanswerable | Clarifies or abstains instead of fabricating |
| Permission boundaries | Zero restricted content in answers, search, caches, notifications or model prompts (hard gate) |
| Failure recovery | Worker crashes, duplicate messages, restarts, backup restore |

Deterministic tests (unit, integration, and mocked-model workflow tests) run in CI on every pull request; this includes the document and schema retrieval evaluations, which use local embeddings and fail the build if retrieval quality regresses. Model-quality evaluations of answers run separately against real models:

```bash
cd backend
uv run python -m evals.run_retrieval_eval   # seconds; deterministic
DATABASE_URL=<a Stage C database> uv run python -m evals.run_schema_eval   # seconds; deterministic
DATABASE_URL=<a Stage C database> uv run python -m evals.run_scale_eval --provider gemini   # ~30 min
uv run python -m evals.run_answer_eval      # ~25 min on free tiers; results vary between runs
uv run python -m evals.run_answer_eval --golden stage_a.heldout   # questions never used for tuning
DATABASE_URL=<a Stage B database> uv run python -m evals.run_answer_eval --golden stage_b
```
Held-out questions (`evals/golden/stage_a.heldout.yaml`, `evals/golden/stage_c.labels_heldout.yaml`) are committed before the change they measure, so a change can't be tuned to them. Each question set belongs to one data stage, and the runner refuses a database holding another: a question with no answer in Stage A may have one in Stage B. If an answer key turns out to be wrong, the key is corrected under a new version and the saved answers are scored again (`--rescore`), without new model calls; the original report is kept.
 **No result is claimed before it has been measured.**

## Running locally

Prerequisites: Docker Desktop, [uv](https://docs.astral.sh/uv/), Node 22 (`frontend/.nvmrc`; run `nvm use` in `frontend/`).

```bash
cp .env.example .env                  # then add GROQ_API_KEY (free tier) to ask questions
docker compose up -d                  # Postgres (host port 5433) + Floci S3/SQS emulator (4566)

cd backend
uv sync                               # install Python dependencies exactly as locked
uv run alembic upgrade head           # apply database migrations
uv run python -m app.cli seed-reference     # groups, demo users (passwords printed once), sources
uv run python -m app.cli publish-reference  # validate, load and publish the reference dataset
                                      # (first run downloads the ~64 MB local embedding model)
uv run pytest                         # unit, integration and end-to-end tests
uv run uvicorn app.main:app --reload --port 8010  # API on http://localhost:8010

# In a second terminal: the ingestion worker (processes steward uploads)
cd backend && uv run python -m app.worker

# In a third terminal
cd frontend && nvm use && npm ci && npm run dev  # web app on http://localhost:5173
```

To see each answer as a timeline (optional):

```bash
docker compose --profile tracing up -d phoenix   # trace viewer on http://localhost:6006
# then start the API (and worker) with:
TRACING_ENDPOINT=http://localhost:6006/v1/traces uv run uvicorn app.main:app --port 8010
```

Stewards upload new versions under **Manage sources**. The API stores the files in S3 and records a job, and the worker validates and loads them in the background. The new version stays invisible to answers until the steward reviews it and presses **Publish**. A duplicated message, a worker crash mid-job and a lost send are each covered by a test. `data/reference/sample_uploads/` has files to try it with.

A steward can **archive** a source: it disappears from every answer, search and saved conversation, for everyone, until it is restored. An administrator can **delete** a source permanently by typing its name to confirm. This removes every version's table, index entries, passages and uploaded files, and erases the content of saved answers that used it. A tombstone keeps the name, so a late background job can't recreate the source and the name can't be reused.

Every data answer shows its evidence: what was calculated, in plain English ("Net sales, where country is “Ireland”, in March 2026, for each store name"), with the metric's governed definition. Below that come the result rows, the source versions, and the exact SQL that ran with the value bound to each placeholder. A person can check the filters and dates without reading SQL, and anyone who wants to can audit the SQL itself.

Answers are cached. The key combines the question, every source version the asker can read, and the models and prompt versions. Publishing a new version of anything they can read, or any change to their access, gives a new key, so a stale answer is never served. Two people share a cached answer only if they can read exactly the same versions. Only first questions are cached, because a follow-up means something different in each conversation. A reused answer is marked as such and costs no model calls.

Asking has usage limits, checked before any model is called: 6 questions a minute per person, 60,000 model tokens a day per person, and 250,000 a day for everyone together (roughly the free tiers' daily allowance). Over a limit, the API answers `429` with a `Retry-After` header and a sentence saying when to try again. A database lock per person stops questions sent at the same moment from all slipping past the per-minute limit. Each answer also has a 90-second deadline covering every model call, retry and rate-limit wait. All four numbers are settings, and `0` turns a limit off.

Administrators have a **Metrics** page: answers by outcome, time to answer (median and 95th percentile), how often the cache answered and how often the backup model was needed, tokens per answer, model failures by type, questions refused by usage limits, background jobs, and a day-by-day table. It also shows what the tokens would cost at list prices; on the free tiers nothing is billed. Every number comes from the app's own tables (`answer_runs`, `llm_calls`, `jobs`). The page shows counts and timings only, never questions, answers or who asked.

Each answer can also be **traced** with OpenTelemetry and viewed in Phoenix. The trace is a tree of timed steps nested under the HTTP request: cache lookup, choosing tables, planning, each model call (provider, model, tokens), each query, document search, writing and verification. Rate-limit waits, failovers and repairs are events on the step they delayed. Spans carry metadata only (ids, counts, statuses, tokens and timings), never the question, prompts, rows or answer, because a trace store sits outside the app's access control. `TRACING_RECORD_CONTENT=true` adds the question and answer for local debugging with synthetic data. Without `TRACING_ENDPOINT`, tracing is off and costs nothing.

Employees can **follow** a source. When a new version is published, followers who can read it at that moment get an in-app notification. The list is filtered by current access every time it's read, so revoking access hides notifications as well.

The leakage suite (`backend/tests/test_leakage.py`) plants words found nowhere else in a dataset and a document. It then hides them in four ways: never granted, access revoked, archived, deleted. For each, it probes everything an employee and a steward can reach for those words: listings, the steward console, the model's prompts, search, value matching, answers, saved conversations, cached answers and notifications. After a delete, it also checks every database table and the file store. Each scenario first confirms that the probes find the words while access is granted.

What happens when each part fails is in [docs/reliability.md](docs/reliability.md): the database, file storage, the queue, the worker, the models, the trace collector. Each row names the test or drill that shows it. With the database down, people get a `503` with a plain sentence, and the app recovers by itself when Postgres comes back (1.3 s after a restart, measured). `python -m app.backup` creates, restores and **verifies** backups (database plus uploaded files) against a fingerprint of every table and file. The Stage C database restores identically in under 2 seconds.

`GET /health` returns `200` when the API can reach PostgreSQL and the S3/SQS emulator, and `503` with per-dependency status otherwise. The application refuses to start if it's configured to target real AWS without an explicit `ALLOW_REAL_AWS=true`.

## Repository layout

```
backend/            FastAPI application, worker, migrations, tests, evaluation runners
frontend/           React + TypeScript web app
data/               Synthetic datasets, manifests and documents (Stages A, B, C)
evals/              Golden question sets and saved evaluation reports
docs/               Architecture, evaluation, reliability, limitations, scale, demo; images/ and media/ hold the screenshots and recording
.github/workflows/  CI pipeline
docker-compose.yml  Local PostgreSQL, AWS emulator and (optional) trace viewer
```

---

*All data in this repository is synthetic. Company names, transactions and documents are fictional.*
