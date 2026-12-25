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
    edit[Business mutation] --> tx[(Business row + one dirty job)]
    tx --> due[Due-job scheduler thread]
    due --> dispatch[(Dispatch ID + index requested outbox event)]
    dispatch --> cdc[Debezium / Kafka]
    cdc --> consumer[Ingestion consumer]
    consumer --> claim{Current generation and dispatch?}
    claim -->|no| ack[ACK stale / completed event]
    claim -->|yes| read[Claim lease; load latest source]
    read --> digest{Same rendered content and embedding profile?}
    digest -->|yes| meta[Refresh version / scope / metadata]
    digest -->|no| model[Chunk and embed through model gateway]
    meta --> fence{Generation and lease still current?}
    model --> fence
    fence -->|yes| publish[Atomic index publication + delete job]
    fence -->|no| retain[Keep newer pending job]
    publish --> ackDone[ACK after commit]
    retain --> ackDone
    model -.->|failure| retry[Consumer retry; terminal failure + DLQ]
```

For database sources, the dirty job is upserted in the **same business transaction** as the record.
No redundant `knowledge.source.upserted` or `knowledge.source.deleted` event is appended for
new structured mutations. At the quiet/deadline boundary, the scheduler records a dispatch ID and
appends exactly one `knowledge.index.requested` event to the transactional outbox. Debezium routes
it to the existing Kafka knowledge topic. Only the consumer calls the ingestion service.

Attachment mutations still append their original source events immediately. Previously queued
structured events with `metadata.index_job_scheduled` are ACKed; older unmarked events can
create a job only if one does not already exist. This compatibility path never overrides a
newer transactionally scheduled generation.

## Scheduler and schema

`app.ingestion.worker` starts an additional thread in the existing ingestion worker process.
It checks the indexed due rows every five seconds (`threading.Event.wait`) and dispatches up to 20
jobs per pass, one short transaction each. It does not load or embed business content. The
existing Kafka consumer processes both due index requests and attachment events. No full-table
scan, Redis timers, extra container, or cron service. Configuration:

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| KNOWLEDGE_INDEX_QUIET_SECONDS | 10 | Allow bursts to settle |
| KNOWLEDGE_INDEX_MAX_WAIT_SECONDS | 60 | Limit postponement of a pending generation |
| KNOWLEDGE_INDEX_POLL_SECONDS | 5 | Scheduler's wait between bounded passes |
| KNOWLEDGE_INDEX_LEASE_SECONDS | 1800 | Reclaim after worker death; size for worst-case model duration |
| INGESTION_MAX_ATTEMPTS | 5 | Terminal failure threshold |

The maximum wait limits readiness, not end-to-end indexing latency. An available scheduler
normally dispatches within another poll interval; CDC/broker lag, an active lease and model latency
add delay.

`knowledge_index_jobs` uses a composite primary key, a partial index on due time for non-failed
jobs, and a workspace FK. The latest generation is a mutation UUID, not a business-version counter
(project child edits may not increment the parent's version). The first pending timestamp,
deadline and due timestamp persist the window; lease token/generation and expiration identify
the consumer; dispatch_id/dispatched_at identify the committed outbox message. Attempts,
failed_at and error_code record durable retries. A new edit after dispatch or during computation
starts a fresh window; subsequent edits extend it only to the maximum deadline.

Dispatch uses `FOR UPDATE SKIP LOCKED` and atomically commits the dispatch ID and outbox row.
The consumer validates the event ID and generation, commits a compute lease, then loads the
latest source through the repository and releases the read transaction before model calls. At
publication it checks the generation and lease token again. Index publication and job removal
are atomic; the Kafka offset is committed only after successful processing. Superseded or
completed deliveries are ACKed without recomputation. An expired processing lease allows the
scheduler to dispatch a replacement event, fencing the old token; an event just waiting in
Kafka is not dispatched repeatedly. Consumer retries use bounded exponential backoff and
persist attempts. Terminal failures remain in the ledger and go to the Kafka DLQ. A new mutation
reactivates a failed source. All database access stays in repositories.

For ordinary updates, the last completed index remains searchable until replacement.
The content hash, renderer/chunker config and embedding profile decide reuse; pure filter
metadata changes update the existing nodes without embedding. Fields actually included in rendered
text (e.g. workflow-state name) legitimately change the hash. Existing chunker-version strings
are refreshed on the next indexed mutation, so the first post-upgrade edit may re-embed once.
Delete jobs have immediate due time. Retrieval additionally checks live parent scope and deleted
records/files in SQL, without waiting for stale vector rows to be removed. This applies to new
retrieval queries; an answer already in flight may already have fetched evidence.

## Verify locally

1. Stop the old API and ingestion worker before migration (avoid mixed dispatch semantics).
   Apply `alembic upgrade head`, then start the new API and ingestion worker.
   Do not downgrade while pending jobs exist unless their loss/re-indexing has been planned.
2. Edit an existing issue description several times quickly. In the browser Network view,
   multiple keystrokes within 600 ms should produce one PATCH after typing pauses. Save flushes
   immediately. The issue page shows its current draft and save state.
3. Watch the pending job and worker logs. Within the quiet window, generation and due time
   change but there remains only one job row per source.

```sql
SELECT source_type, source_id, generation, first_pending_at, due_at,
       deadline_at, dispatch_id, dispatched_at, lease_until, attempts, failed_at, error_code
FROM knowledge_index_jobs
ORDER BY due_at;

SELECT event_type, aggregate_type, aggregate_id,
       payload->'metadata'->>'generation' AS generation, created_at
FROM outbox_events
WHERE event_type = 'knowledge.index.requested'
ORDER BY created_at DESC LIMIT 20;

SELECT s.source_type, s.source_id, s.source_version, s.indexed_at,
       s.status, n.ordinal, n.content
FROM knowledge_sources s
JOIN knowledge_nodes n ON n.knowledge_source_id = s.id
WHERE s.source_type = 'issue'
ORDER BY s.indexed_at DESC, n.ordinal;
```

Once the job succeeds it disappears and the indexed text contains the final draft.
Use `docker compose logs -f ingestion-worker` to see dispatched/indexed/superseded jobs.
For a controlled manual test, `python -m app.ingestion.worker --dispatch-once` appends one
already-due request to the outbox (the previous `--index-once` alias now also dispatches only).
The normal consumer must be running for embeddings to complete. `--once` consumes one broker
event only. Attachment logs and DLQ behavior are unchanged.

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
