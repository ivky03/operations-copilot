# Limitations

What this project does not show, does not do, or does imperfectly. Each item says what would change it.

## What the evidence covers

- **The data is synthetic and there are no real users.** The evaluations measure correctness against known answers, not whether people find it useful, trust it, or ask the questions we expected. A pilot with real questions would be the next source of truth.
- **The question sets are small.** There are 47 Stage C questions, 51 at Stage B, 45 at Stage A, plus held-out sets of 25 and 13. Run-to-run variation on free-tier models is one or two questions out of 47 (measured: two questions failed once, then passed 12 of 12 repeats). A difference that size between two single runs is not evidence of anything.
- **The model changes mid-run.** When Groq rate-limits, Gemini answers, so a report mixes two models. Each report records which model answered each call, but no score belongs to one model alone. The scale experiment avoids this by pinning one provider with no fallback.
- **Document retrieval was ranked only on Stage A** (12 documents, 34 queries). The 114 Stage C documents are searched by the same code, and end-to-end answers use them, but recall and MRR at that size are unmeasured.
- **Full and retrieved table descriptions were never compared on the main model at Stage C scale.** Groq's free tier rejects a full 50-table prompt (HTTP 413), so the comparison ran on Gemini Flash-Lite.
- **The independent oracle implements 88 of the 135 metrics** across the three data stages. Questions can only be scored on metrics it implements.

## What a question can ask

- **The query plan language is deliberately small.**
  - Each query is one metric, up to 4 dimensions, filters, a time range and grain, order and limit.
  - An answer can use up to 3 queries.
  - It can't express window functions, nested queries, "the top product in each store", or arithmetic between arbitrary metrics. The only arithmetic is derived metrics declared in a manifest.

  The system declines such questions rather than guessing. The language grows when evaluations show a recurring need.
- **Value matching is spelling-based.** It uses exact names, declared aliases and trigram similarity. "Berlin shop" finds Berlin Store; a synonym with different spelling ("takings" for "sales") works only through the planner or an alias. Several close matches lead to a clarifying question, not a guess.
- **Table retrieval misses some everyday wording.** "Which shop brought in the most money?" doesn't retrieve the sales tables at 30 or 50 tables (1 of 36 held-out questions at 50 tables).
- **Known answer flaws:**
  - Ratios are sometimes shown raw (`0.333984375`) instead of as a percentage.
  - "Currently" is sometimes read as "this month" on a table of snapshots, which returns no rows.

  Both are visible in the reports, and neither produces a wrong number that passes verification.
- **English only, Markdown documents only.** There's no PDF, Word or scanned-document ingestion.
- **Only first questions are cached.** A follow-up depends on its conversation.

## Security and access

- **No SSO, MFA or self-service password reset.** Accounts are created by an administrator. A real deployment would use the customer's identity provider and get MFA from it.
- **Authorization lives in application SQL, not Postgres row-level security.** The filters are centralised and covered by the leakage suite. Row-level security would add a second, independent layer.
- **The leakage suite covers known channels.** It probes every place content can appear today: listings, prompts, search, value matching, answers, conversations, cache, notifications, and after deletion the database and file store. A new feature that shows content in a new place needs a new probe.
- **One organisation.** There is no multi-tenant isolation.
- **Free-tier model providers may keep or use what they're sent.** That's acceptable for synthetic data. Real company data would need paid tiers with data-processing terms, or self-hosted models.

## Operations

- **Not deployed.** Everything runs locally, with Floci standing in for S3 and SQS. A single-host AWS deployment is designed (one VM, Compose, TLS, real S3/SQS, nightly backups, a budget alarm) but deliberately not built yet, because it costs money and needs explicit approval.
- **One machine.** It has no high availability, a restart means downtime, and it can only scale vertically. Losing the host means restoring the last backup kept elsewhere.
- **Backups are manual and unencrypted.** The recovery point is the time since the last backup. Restore and verify are tested; scheduling and encryption belong with deployment.
- **Untested failures:** a full disk and running out of database connections.
- **Budgets are soft.** The per-person and organisation token budgets are checked before an answer starts, so one answer can take a total slightly past the limit.
- **Latency depends on free-tier rate limits.** The slowest 5% of answers (10–14 s at Stage C) are mostly time spent waiting out HTTP 429s. Paid tiers or a self-hosted model would remove most of the tail.

See [scale.md](scale.md) for what would have to change at 100 times the size.
