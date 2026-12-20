"""Durable, per-source debounce state. Model calls never hold these locks."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import uuid

from sqlalchemy import case, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import settings
from app.ingestion.knowledge_types import INDEX_REQUEST_EVENT, KnowledgeEvent
from app.models import KnowledgeIndexJob, OutboxEvent

DATABASE_SOURCE_TYPES = frozenset({"issue", "issue_comment", "project", "project_update"})
SCHEDULED_MARKER = "index_job_scheduled"


@dataclass(frozen=True)
class IndexClaim:
    source_type: str
    source_id: str
    generation: str
    lease_token: str


class IndexJobExhausted(Exception):
    """A duplicate delivery of a terminally failed generation still needs DLQ handling."""


class KnowledgeIndexJobRepository:
    def __init__(self, db: Session):
        self.db = db

    def enqueue(self, *, source_type, source_id, workspace_id, operation, generation=None, now=None,
                preserve_existing=False):
        """Part of the caller's transaction. A new edit resets a failed job."""
        if source_type not in DATABASE_SOURCE_TYPES:
            raise ValueError("Not a database knowledge source")
        now = now or datetime.now(timezone.utc)
        quiet = now + timedelta(seconds=settings.knowledge_index_quiet_seconds)
        deadline = now + timedelta(seconds=settings.knowledge_index_max_wait_seconds)
        due = now if operation == "delete" else min(quiet, deadline)
        table = KnowledgeIndexJob.__table__
        insert = sqlite_insert if self.db.get_bind().dialect.name == "sqlite" else pg_insert
        generation = generation or str(uuid.uuid4())
        statement = insert(table).values(
            source_type=source_type, source_id=source_id, workspace_id=workspace_id,
            generation=generation, first_pending_at=now, deadline_at=deadline, due_at=due,
            attempts=0,
        )
        if preserve_existing:
            # Legacy broker backlog must not invalidate a newer, already
            # transactionally scheduled generation.
            self.db.execute(statement.on_conflict_do_nothing(
                index_elements=[table.c.source_type, table.c.source_id],
            ))
            return
        # Keep the original deadline even during continuous edits. A failed
        # job or the first edit after a claim starts a fresh window. Never
        # remove a live worker's lease here.
        new_window = or_(table.c.failed_at.is_not(None), table.c.dispatch_id.is_not(None),
                         table.c.lease_generation == table.c.generation)
        next_deadline = case((new_window, deadline), else_=table.c.deadline_at)
        next_due = now if operation == "delete" else case((quiet < next_deadline, quiet), else_=next_deadline)
        self.db.execute(statement.on_conflict_do_update(
            index_elements=[table.c.source_type, table.c.source_id],
            set_={
                "workspace_id": workspace_id,
                "generation": generation,
                "first_pending_at": case((new_window, now), else_=table.c.first_pending_at),
                "deadline_at": next_deadline,
                "due_at": next_due,
                "dispatch_id": None, "dispatched_at": None,
                "attempts": 0, "failed_at": None, "error_code": None,
            },
            where=table.c.generation != generation,
        ))

    def dispatch_due(self, *, now=None) -> KnowledgeEvent | None:
        """Atomically mark one due generation dispatched and append its outbox event."""
        now = now or datetime.now(timezone.utc)
        row = self.db.scalar(
            select(KnowledgeIndexJob)
            .where(
                KnowledgeIndexJob.failed_at.is_(None), KnowledgeIndexJob.due_at <= now,
                or_(KnowledgeIndexJob.lease_until.is_(None), KnowledgeIndexJob.lease_until <= now),
                # A dispatched event waiting in Kafka is not dispatched again.
                # An expired processing lease needs a new event to recover a
                # crashed consumer, even if its previous delivery was ACKed.
                or_(KnowledgeIndexJob.dispatch_id.is_(None), KnowledgeIndexJob.lease_until <= now),
            )
            .order_by(KnowledgeIndexJob.due_at, KnowledgeIndexJob.source_type, KnowledgeIndexJob.source_id)
            .limit(1).with_for_update(skip_locked=True)
        )
        if row is None:
            self.db.commit()
            return None
        event_id = str(uuid.uuid4())
        event = KnowledgeEvent(
            event_id=event_id, workspace_id=row.workspace_id,
            source_type=row.source_type, source_id=row.source_id, source_version=1,
            operation="index", metadata={"generation": row.generation},
            event_type=INDEX_REQUEST_EVENT,
        )
        row.dispatch_id, row.dispatched_at = event_id, now
        row.lease_token = row.lease_generation = row.lease_until = None
        self.db.add(OutboxEvent(
            id=event_id, workspace_id=row.workspace_id, aggregate_type=row.source_type,
            aggregate_id=row.source_id, event_type=INDEX_REQUEST_EVENT, schema_version=1,
            partition_key=f"{row.workspace_id}:{row.source_type}:{row.source_id}",
            payload={
                "event_id": event_id, "schema_version": 1, "event_type": INDEX_REQUEST_EVENT,
                "workspace_id": row.workspace_id, "source_type": row.source_type,
                "source_id": row.source_id, "source_version": 1, "operation": "index",
                "occurred_at": now.isoformat(), "metadata": event.metadata,
            },
        ))
        self.db.commit()
        return event

    def claim_dispatched(self, event: KnowledgeEvent, *, now=None) -> IndexClaim | None:
        """Only a current Kafka dispatch may acquire the compute lease."""
        now = now or datetime.now(timezone.utc)
        row = self.db.scalar(
            select(KnowledgeIndexJob).where(
                KnowledgeIndexJob.source_type == event.source_type,
                KnowledgeIndexJob.source_id == event.source_id,
                KnowledgeIndexJob.workspace_id == event.workspace_id,
                KnowledgeIndexJob.generation == event.metadata.get("generation"),
                KnowledgeIndexJob.dispatch_id == event.event_id,
            ).with_for_update().execution_options(populate_existing=True)
        )
        if row is None:
            self.db.commit()
            return None
        if row.failed_at is not None:
            self.db.rollback()
            raise IndexJobExhausted("Index generation exhausted its retries")
        lease_until = row.lease_until
        if lease_until is not None:
            # SQLite uses naive timestamps in tests; PostgreSQL uses tz-aware ones.
            if lease_until.tzinfo is None:
                lease_until = lease_until.replace(tzinfo=timezone.utc)
            if lease_until > now:
                self.db.commit()
                return None
        token = str(uuid.uuid4())
        row.lease_token = token
        row.lease_generation = row.generation
        row.lease_until = now + timedelta(seconds=settings.knowledge_index_lease_seconds)
        claim = IndexClaim(row.source_type, row.source_id, row.generation, token)
        self.db.commit()
        return claim

    def _locked(self, claim: IndexClaim):
        return self.db.scalar(
            select(KnowledgeIndexJob).where(
                KnowledgeIndexJob.source_type == claim.source_type,
                KnowledgeIndexJob.source_id == claim.source_id,
            ).with_for_update().execution_options(populate_existing=True)
        )

    def lock_current(self, claim: IndexClaim) -> bool:
        """Fence expired/replaced leases and edits committed while computing."""
        row = self._locked(claim)
        if row is None or row.lease_token != claim.lease_token:
            self.db.rollback()
            return False
        if row.generation != claim.generation:
            row.lease_token = row.lease_until = row.lease_generation = None
            self.db.commit()
            return False
        return True

    def finish(self, claim: IndexClaim):
        """Caller has locked current generation; commit index and job together."""
        row = self.db.get(KnowledgeIndexJob, (claim.source_type, claim.source_id))
        self.db.delete(row)
        self.db.commit()

    def fail(self, claim: IndexClaim, error: Exception, *, now=None) -> str:
        self.db.rollback()
        if not self.lock_current(claim):
            return "superseded"
        now = now or datetime.now(timezone.utc)
        row = self.db.get(KnowledgeIndexJob, (claim.source_type, claim.source_id))
        row.attempts += 1
        row.error_code = type(error).__name__[:80]
        row.lease_token = row.lease_until = row.lease_generation = None
        if row.attempts >= settings.ingestion_max_attempts:
            row.failed_at = now
            outcome = "terminal"
        else:
            row.due_at = now + timedelta(seconds=min(60, 2 ** row.attempts))
            outcome = "retry"
        self.db.commit()
        return outcome
