# Deferred database-source indexing

## Why and what changes

Business updates remain synchronous and durable. Only the derived RAG index is eventually
consistent. High-frequency edits to an Issue, Project, Comment or Project Update coalesce by
`(source_type, source_id)`. The React issue/project text editors use a 600 ms trailing-edge
debounce; explicit Save flushes pending changes. Discrete property edits are immediate.
Comment creation and updates still require explicit submission; attachments keep their existing
CDC → Kafka → Docling flow.

```mermaid
flowchart TD
    edit[Business mutation] --> tx[(Business row + outbox + one dirty job)]
    tx --> cdc[Debezium / Kafka]
    cdc --> consumer[Attachment consumer / legacy event scheduling]
    tx --> due[Due-job scheduler thread]
    due --> claim[Claim with SKIP LOCKED and commit]
    claim --> read[Load latest source via repository]
    read --> digest{Same rendered content and embedding profile?}
    digest -->|yes| meta[Refresh version / scope / metadata]
    digest -->|no| model[Chunk and embed through model gateway]
    meta --> fence{Generation and lease still current?}
    model --> fence
    fence -->|yes| publish[Atomic index publication + delete job]
    fence -->|no| retain[Keep newer pending job]
```

The source job is created beside the outbox in the **same business transaction**. This is an
intentional refinement of a consumer-only debounce: a new committed mutation invalidates an
in-flight result even if its Kafka message is delayed. Each new event carries a
`metadata.index_job_scheduled` marker. The consumer acknowledges marked events and schedules
older/unmarked messages for backward compatibility. Replays may schedule an extra check, but
matching content/profile avoids a repeated model call. The event stream is not removed.

## Scheduler and schema

`app.ingestion.worker` starts an additional thread in the existing ingestion worker process.
It checks the indexed due rows every five seconds (`threading.Event.wait`), drains at most 20
jobs per pass, one at a time, with a dedicated SQLAlchemy session per job. No full-table scan of
issues/projects, no Redis timers, and no new container or cron service. Attachments continue on
the original consumer path. Configuration:

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| KNOWLEDGE_INDEX_QUIET_SECONDS | 10 | Allow bursts to settle |
| KNOWLEDGE_INDEX_MAX_WAIT_SECONDS | 60 | Limit postponement of a pending generation |
| KNOWLEDGE_INDEX_POLL_SECONDS | 5 | Scheduler's wait between bounded passes |
| KNOWLEDGE_INDEX_LEASE_SECONDS | 1800 | Reclaim after worker death; size for worst-case model duration |
| INGESTION_MAX_ATTEMPTS | 5 | Terminal failure threshold |

The maximum wait limits readiness, not end-to-end indexing latency. An idle worker normally
claims within another poll interval; backlog, a running job and model latency add delay.

`knowledge_index_jobs` uses a composite primary key, a partial index on due time for non-failed
jobs, and a workspace FK. The latest generation is an event UUID, not a business-version counter
(project child edits may not increment the parent's version). The first pending timestamp,
deadline and due timestamp persist the window; lease token/generation and expiration identify
the worker; attempts, failed_at and error_code record durable retries. A new edit while a job
is running starts a fresh window; subsequent edits extend it only to the maximum deadline.

Claiming uses a short transaction, commits the lease, then reads source data and releases that
read transaction before computation. At publication, the repository locks and checks the
generation/token again. The index and pending-job removal commit together. A superseded
worker releases only its own lease, never deleting a newer generation. Expired leases can be
reclaimed; duplicate computations after expiry are possible but the old token cannot publish.
On temporary failure the job retries with exponential backoff (capped at 60 seconds); terminal
failure remains inspectable until a new mutation resets it. No model call is part of an API
transaction. All database access stays in repositories.

For ordinary updates, the last completed index remains searchable until replacement.
The content hash, renderer/chunker config and embedding profile decide reuse; pure filter
metadata changes update the existing nodes without embedding. Fields actually included in rendered
text (e.g. workflow-state name) legitimately change the hash. Existing chunker-version strings
are refreshed on the next indexed mutation, so the first post-upgrade edit may re-embed once.
Delete jobs have immediate due time. Retrieval additionally checks live parent scope and deleted
records/files in SQL, without waiting for stale vector rows to be removed. This applies to new
retrieval queries; an answer already in flight may already have fetched evidence.

## Verify locally

1. Stop the old ingestion worker before migration (avoid a mixed fleet doing eager indexing).
   Apply `alembic upgrade head`, then start the new API and ingestion worker.
   Do not downgrade while pending jobs exist unless their loss/re-indexing has been planned.
2. Edit an existing issue description several times quickly. In the browser Network view,
   multiple keystrokes within 600 ms should produce one PATCH after typing pauses. Save flushes
   immediately. The issue page shows its current draft and save state.
3. Watch the pending job and worker logs. Within the quiet window, generation and due time
   change but there remains only one job row per source.

```sql
SELECT source_type, source_id, generation, first_pending_at, due_at,
       deadline_at, lease_until, attempts, failed_at, error_code
FROM knowledge_index_jobs
ORDER BY due_at;

SELECT s.source_type, s.source_id, s.source_version, s.indexed_at,
       s.status, n.ordinal, n.content
FROM knowledge_sources s
JOIN knowledge_nodes n ON n.knowledge_source_id = s.id
WHERE s.source_type = 'issue'
ORDER BY s.indexed_at DESC, n.ordinal;
```

Once the job succeeds it disappears and the indexed text contains the final draft.
Use `docker compose logs -f ingestion-worker` to see indexed/superseded jobs.
For a controlled manual test, `python -m app.ingestion.worker --index-once` processes one
already-due job without connecting to Kafka. The existing `--once` option consumes one
broker event only. Attachment logs and DLQ behavior are unchanged.

Test rapid updates, edit during model execution, worker lease recovery, failed-job retry,
metadata-only change and deletion independently before deploying.

### PostgreSQL regression tests

Run the ingestion suite against a **disposable migrated PostgreSQL/pgvector test database**,
not the app's database. Set `TEST_DATABASE_URL` to that database and run from `backend/`:

```bash
DATABASE_URL="$TEST_DATABASE_URL" alembic upgrade head
python -m pytest -q tests/test_attachment_service.py tests/test_retrieval_postgres.py
```

The attachment and structured-source ingestion tests run with both SQLite and PostgreSQL
when this variable is set. The PostgreSQL variants use an outer transaction with savepoints
and roll back test data. They exercise actual node/embedding foreign keys, multi-chunk writes,
atomic job completion and lexical/vector retrieval of a newly created issue and comment.
Without `TEST_DATABASE_URL`, PostgreSQL variants are skipped; SQLite alone is insufficient
to validate the FK insertion order. Repositories flush parent knowledge nodes before adding
embedding rows, with no intermediate commit.
