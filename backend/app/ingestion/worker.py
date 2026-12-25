import argparse
from functools import lru_cache
import logging
from threading import Event, Thread
import time

from app.config import settings
from app.database import SessionLocal
from app.ingestion.embeddings import create_embedding_provider
from app.ingestion.knowledge_service import KnowledgeIngestionService
from app.ingestion.knowledge_types import INDEX_REQUEST_EVENT
from app.ingestion.parsers import ParserRegistry
from app.ingestion.service import IngestionError, IngestionService
from app.infrastructure.event_bus import KafkaEventBus
from app.infrastructure.object_storage import get_object_storage
from app.repositories.ingestion_repository import IngestionRepository
from app.repositories.knowledge_repository import KnowledgeRepository
from app.repositories.knowledge_index_job_repository import (
    DATABASE_SOURCE_TYPES, SCHEDULED_MARKER, IndexJobExhausted, KnowledgeIndexJobRepository,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("commonplan.ingestion")


@lru_cache(maxsize=1)
def parser_registry() -> ParserRegistry:
    return ParserRegistry()


@lru_cache(maxsize=1)
def embedding_provider():
    return create_embedding_provider()


def process_index_request(event, jobs, repository, provider=None) -> None:
    if event.source_type not in DATABASE_SOURCE_TYPES or not event.event_id or not event.metadata.get("generation"):
        raise IngestionError("invalid_index_event", "Missing index dispatch identity", retryable=False)
    try:
        claim = jobs.claim_dispatched(event)
    except IndexJobExhausted as exc:
        raise IngestionError("index_retries_exhausted", str(exc), retryable=False) from exc
    if claim is None:
        logger.info("ignored stale/completed dispatch source=%s/%s event=%s",
                    event.source_type, event.source_id, event.event_id)
        return
    try:
        published = KnowledgeIngestionService(repository, provider).process_claim(claim, jobs)
    except Exception as exc:
        outcome = jobs.fail(claim, exc)
        if outcome == "superseded":
            return
        if outcome == "terminal":
            raise IngestionError(
                "index_retries_exhausted", f"Indexing failed: {type(exc).__name__}", retryable=False,
            ) from exc
        raise
    logger.info("knowledge job %s source=%s/%s generation=%s",
                "indexed" if published else "superseded",
                claim.source_type, claim.source_id, claim.generation)


def process_event(event) -> None:
    with SessionLocal() as db:
        if event.event_type == INDEX_REQUEST_EVENT:
            process_index_request(event, KnowledgeIndexJobRepository(db), KnowledgeRepository(db))
            return
        try:
            if event.source_type == "attachment":
                IngestionService(
                    IngestionRepository(db), get_object_storage(),
                    parser_registry(), embedding_provider(),
                ).process(event)
            elif event.source_type in DATABASE_SOURCE_TYPES:
                # Pre-change messages may still be in Kafka. Marked legacy
                # events already have a durable job; unmarked legacy events
                # enqueue one rather than calling the model eagerly.
                if not event.metadata.get(SCHEDULED_MARKER):
                    KnowledgeIndexJobRepository(db).enqueue(
                        source_type=event.source_type, source_id=event.source_id,
                        workspace_id=event.workspace_id, operation=event.operation,
                        generation=event.event_id or None, preserve_existing=True,
                    )
                    db.commit()
            else:
                raise ValueError(f"Unsupported knowledge source: {event.source_type}")
        except Exception as exc:
            if event.source_type == "attachment":
                repository = IngestionRepository(db)
                repository.rollback()
                code = exc.code if isinstance(exc, IngestionError) else exc.__class__.__name__
                message = (
                    str(exc) if isinstance(exc, IngestionError)
                    else "Document processing failed; retry or contact support"
                )
                repository.mark_ingestion_failed(
                    event.source_id, code, message,
                )
            raise


def dispatch_one_due_job() -> bool:
    with SessionLocal() as db:
        event = KnowledgeIndexJobRepository(db).dispatch_due()
        if event is None:
            return False
        logger.info("dispatched knowledge index source=%s/%s event=%s generation=%s",
                    event.source_type, event.source_id, event.event_id, event.metadata["generation"])
        return True


def run_due_jobs(stop: Event):
    while not stop.is_set():
        try:
            # Bounded batches avoid a hot loop and allow graceful shutdown.
            for _ in range(20):
                if stop.is_set() or not dispatch_one_due_job():
                    break
        except Exception:
            logger.exception("Could not dispatch due knowledge index jobs")
        stop.wait(settings.knowledge_index_poll_seconds)


def handle_delivery(delivery):
    for attempt in range(1, settings.ingestion_max_attempts + 1):
        try:
            process_event(delivery.event)
        except Exception as exc:
            logger.exception("indexing attempt=%s failed source=%s/%s",
                             attempt, delivery.event.source_type, delivery.event.source_id)
            terminal = isinstance(exc, IngestionError) and not exc.retryable
            if terminal:
                delivery.dead_letter(exc)
                return
            if attempt == settings.ingestion_max_attempts:
                # A dispatched job must have durable terminal state before
                # ACK/DLQ. Infrastructure failures leave the message unacked
                # so Kafka can redeliver it after the worker restarts.
                if delivery.event.event_type == INDEX_REQUEST_EVENT:
                    raise
                delivery.dead_letter(exc)
                return
            time.sleep(min(30, 2 ** (attempt - 1)))
        else:
            # ACK failures are delivery failures, not embedding failures; let
            # the broker redeliver, with generation/idempotency fencing.
            delivery.acknowledge()
            logger.info("handled knowledge event source=%s/%s event=%s",
                        delivery.event.source_type, delivery.event.source_id, delivery.event.event_id)
            return


def main() -> None:
    parser = argparse.ArgumentParser(description="Consume CommonPlan knowledge events")
    parser.add_argument("--once", action="store_true", help="process at most one event")
    parser.add_argument("--dispatch-once", "--index-once", action="store_true",
                        help="append one due index request to outbox; consumer performs indexing")
    args = parser.parse_args()
    if args.dispatch_once:
        dispatch_one_due_job()
        return
    bus = KafkaEventBus()
    stop = Event()
    scheduler = Thread(target=run_due_jobs, args=(stop,), name="knowledge-index-scheduler", daemon=True)
    if not args.once:
        scheduler.start()
    try:
        while True:
            delivery = bus.receive(settings.event_bus_poll_timeout_seconds)
            if delivery is None:
                if args.once:
                    return
                continue
            handle_delivery(delivery)
            if args.once:
                return
    finally:
        stop.set()
        if scheduler.is_alive():
            scheduler.join(timeout=5)
        bus.close()


if __name__ == "__main__":
    main()
