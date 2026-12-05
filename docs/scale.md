# What changes at 100× scale

Today: 50 tables and 367 columns, the largest table 27,270 rows; 114 documents; a handful of users; one machine; free-tier models.

At 100×:
- **Data:** about 5,000 tables, some with millions of rows.
- **Documents:** about 10,000, which is several hundred thousand chunks.
- **People:** hundreds asking at once.

> **Nothing on this page has been measured at that scale.** It is reasoning from what the measurements at the current scale show, ordered by what would break first. Each item names the change and what to measure before making it.

## 1. Model limits and cost break first

- **Today:**
  - each answer is 2–3 model calls and about 5,000 tokens;
  - the slowest 5% of answers are mostly waits for free-tier rate limits (Groq allows 8,000 tokens a minute).
- **At 100×:** hundreds of users would exhaust a free tier in minutes. At the measured $0.0016 per answer (list price), 10,000 answers a day costs about $16 a day before caching.
- **Change:**
  - paid tiers, or a self-hosted model, with data-processing terms;
  - a smaller, cheaper model for the writer, which only phrases verified evidence.

  The cache already serves repeat questions to people with identical access at no cost. The admin Metrics page reports how often it hits on real traffic; that rate decides how much the cache saves.
- **Measure first:** the planner's accuracy on a smaller model, using the golden sets. Routing a step to a cheaper model is safe only where the scores hold.

## 2. Table selection gets harder before it gets slower

- **Today:** retrieval describes the 5 most relevant tables plus their linked tables. It found every needed table for 47 of 47 tuning questions and 35 of 36 held-out questions at 50 tables, with a prompt a third the size of describing everything.
- **At 5,000 tables:** finding similar descriptions stays fast (a few thousand vectors). The problem is look-alikes: 100 tables that could all be "revenue". Top-5 by similarity will start missing the right one more often.
- **Change:**
  - retrieve in two stages: domain first, then tables within it;
  - search **metrics** first, since a governed metric names its table;
  - let stewards mark certified metrics;
  - use what people actually asked about as a signal.
- **Measure first:** recall at 500 and 5,000 tables with the existing schema evaluation, extended with generated look-alikes. It is deterministic, so it costs nothing to run.

## 3. Queries over large tables need a different store

- **Today:** each published version is a typed Postgres table, queried read-only with a statement timeout. At 27,000 rows everything returns in milliseconds.
- **At millions of rows:** full scans for monthly totals approach the timeout, and heavy analytic queries compete with the app's own transactions on the same database.
- **Change:**
  - index the date and common filter columns when a version is loaded;
  - precompute daily aggregates for the governed metrics;
  - move dataset tables to a separate analytic store, a read replica first and a columnar warehouse later.

  The typed query plan makes the last step practical: the compiler can produce another SQL dialect without touching the planner, the permission checks or the evaluations.
- **Measure first:** p95 query time per metric on scaled-up generated data. The data generator is parametric, so the sizes are configuration.

## 4. Document search: filtering before ranking

- **Today:** permission and version filters are applied in SQL *before* ranking. At 114 documents that is exact.
- **At several hundred thousand chunks:** vector search needs an approximate index (HNSW). Approximate indexes filter *after* finding nearest neighbours, so a person with narrow access can get too few results.
- **Change:**
  - use pgvector's iterative index scans, or partition chunks by access group;
  - add the cross-encoder reranker the plan deferred, if it raises ranking quality enough to justify its latency.
- **Measure first:** recall@5 with and without the approximate index for a narrow-access user. The deterministic retrieval evaluation already has the harness.

## 5. One machine becomes many

- **Today:** API, worker, Postgres and storage on one host.
- **Change:**
  - **API:** several stateless instances behind a load balancer. Sessions, rate limits and budgets already live in Postgres, so any instance can serve anyone.
  - **Workers:** scale on queue depth. Delivery is already at-least-once with atomic claims, so adding workers needs no code change.
  - **Postgres:** a managed instance with a standby, plus a connection pooler. Hundreds of streamed answers hold connections open for seconds.
  - **Storage and queues:** real S3 and SQS, which the code already targets.
- **Embedding** on the CPU becomes the ingestion bottleneck for tens of thousands of documents. Batch it on a GPU or an embedding API. Changing the embedding model means re-embedding everything and re-running the retrieval evaluation.

## 6. Governance and evaluation have to grow with it

- **Stewards:** with hundreds of them, two teams will define "net revenue" differently. Metric definitions need owners, review before publishing, and visible lineage. The catalog, versions and audit log are the start of that.
- **Evaluation:** 47 hand-written questions can't represent 5,000 tables. Collect real (consented) questions, have domain owners write the expected answers, and sample production answers for review. Keep a held-out set that nobody tunes on. The current reports record commit, models and prompt versions, so the format scales; the questions are what must grow.
- **Leakage:** with more groups and more sources, the cost of one leak grows. The leakage suite should run against generated access patterns (many groups, overlapping grants), not only the planted examples. Postgres row-level security becomes worth adding as a second, independent layer.

## What would not change

- **The model still never writes SQL or does arithmetic.** That protects correctness and access at any size.
- **Verification still runs:** every number must come from evidence, and every citation must exist.
- **Answers stay pinned to source versions,** and cache keys still include every readable version.
- **Deletion still leaves no copies,** with a tombstone stopping late jobs.
