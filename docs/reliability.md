# Reliability

What happens when each part of the system fails, what a person sees, how it recovers, and the test or drill that shows it. Measured locally (Docker Desktop on a laptop), December 2026.

## Failure modes

| What fails | What a person sees | How it recovers | Shown by |
|---|---|---|---|
| **Database stops or restarts** | `503` "The service is temporarily unavailable. Please try again shortly.", with `Retry-After: 5`. No connection details. | By itself. The pool tests connections before use and reconnects. In a real restart the app answered again **1.3 s** after Postgres started, without restarting the API, and the user stayed signed in. | `test_failure_injection.py`; restart drill below |
| **File storage (S3) down during an upload** | `503` "File storage is temporarily unavailable." Nothing is saved: no job without its files. | Upload again when storage is back. | `test_failure_injection.py` |
| **Queue (SQS) down after an upload is saved** | The upload is accepted. | The sweeper re-sends jobs that were never sent. | `test_ingestion_jobs.py` (lost send) |
| **Worker killed mid-job** | The job stays "running" until its lock expires. | Another worker takes it over, and nothing half-written remains. | `test_ingestion_jobs.py` |
| **A file that crashes the worker every time** | The job ends "failed", and a steward can retry it. | The message moves to the dead-letter queue after 5 receives. | `test_ingestion_jobs.py` |
| **Primary model rate-limited** | A slower answer, or one written by the backup model. | It waits up to the provider's hint, or switches provider. If the backup is down too, it waits out the primary's limit within the deadline. | `test_answer_pipeline.py`, `test_usage_limits.py` |
| **Both models down** | An answer with status "error": "The language model service is unavailable… Please try again shortly." It is saved like any answer. | Ask again. | `test_answer_pipeline.py` |
| **A model reply that isn't valid** | Nothing different, if one repair works. Otherwise "I couldn't interpret that question reliably." | Automatic repair, once. | `test_answer_pipeline.py` |
| **A slow chain of calls** | "The answer took too long to prepare." after at most 90 s. | Ask again. | `test_usage_limits.py` |
| **A query that runs too long** | "Can't answer": the query timed out. | A statement timeout on the read-only role. | `test_query.py` |
| **The trace collector (Phoenix) down or refusing** | Nothing. Answers take the same time. | Spans are exported in the background; lost spans are only logged. | `test_failure_injection.py`, `test_tracing.py` |
| **Crash during a streamed answer** | An `error` event, not a broken stream. | Ask again. | `test_streaming.py` |

## Backups

```bash
cd backend
uv run python -m app.backup create                                 # → backups/<db>-<time>/
uv run python -m app.backup restore backups/<folder> --database copilot_restored
uv run python -m app.backup verify  backups/<folder> --database copilot_restored
uv run python -m app.backup drill                                  # all three, timed, cleaned up
```

A backup holds three things:
- the database, as `pg_dump`'s custom format;
- every uploaded file the database refers to;
- a manifest with a fingerprint (row count and checksum) of every table, including each published dataset table, and the SHA-256 of every file.

**Verify** compares a restored copy against those fingerprints, so "it restored without errors" becomes "it is the same data". Restore never overwrites an existing database.

| Drill (2026-12-02) | Tables | Rows | Files | Backup | Restore | Verify | Differences |
|---|---:|---:|---:|---:|---:|---:|---|
| `copilot_stage_c` (Stage C: 50 datasets, 114 documents) | 70 | 66,109 | 0 | 0.7 s | 0.6 s | 0.3 s | none |
| `copilot_demo` (with steward uploads) | 21 | 822 | 6 | 0.3 s | 0.4 s | 0.0 s | none; 1 file already missing (below) |

- **Recovery point (RPO):** whatever changed since the last backup. Backups are manual for now. A deployment would run `create` nightly and copy the folder off the machine.
- **Recovery time (RTO):** seconds of restore at this size, plus the time to notice and decide. The restore itself is not the slow part.

### What the drill found
The demo database referred to an uploaded document that no longer existed in storage.

The cause: two local databases share one upload bucket. Deleting a source in one of them removed every file under that source's name, including a file the other database had uploaded under the same name.

A real deployment has one bucket per environment, so it is not affected. Locally, give each database its own `UPLOAD_BUCKET`. The backup reports such files as `missing_files` instead of failing.

Fixed since: deletion now removes only the files that the database's own jobs uploaded (`purge_uploads` in `app/ingest/lifecycle.py`, with a test).

## Database restart drill

The API was running, and a signed-in user requested `/api/sources` in a loop while Postgres stopped and started (`docker stop`, then `docker start`):

```
22:16:42 before              200  12 sources
22:16:42 postgres down       503  The service is temporarily unavailable. Please try again shortly.
22:16:42 postgres starting   503  The service is temporarily unavailable. Please try again shortly.
22:16:44 postgres starting   200  12 sources
back 1.3 s after start; API never restarted
```

## Not covered
- **Disk full, and Postgres running out of connections**: not injected.
- **One machine**: everything runs on one host. If the host is lost, recovery means restoring from a copy of the latest backup that was kept somewhere else.
- **Backups aren't scheduled or encrypted.** That's for the deployment step: nightly, encrypted, copied off the host.
