import argparse
from functools import lru_cache
import logging
from threading import Event, Thread
import time

from app.config import settings
from app.database import SessionLocal
from app.ingestion.embeddings import create_embedding_provider
from app.ingestion.knowledge_service import KnowledgeIngestionService
from app.ingestion.parsers import ParserRegistry
from app.ingestion.service import IngestionError, IngestionService
from app.infrastructure.event_bus import KafkaEventBus
from app.infrastructure.object_storage import get_object_storage
from app.repositories.ingestion_repository import IngestionRepository
from app.repositories.knowledge_repository import KnowledgeRepository
from app.repositories.knowledge_index_job_repository import (
    DATABASE_SOURCE_TYPES, SCHEDULED_MARKER, KnowledgeIndexJobRepository,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("commonplan.ingestion")


@lru_cache(maxsize=1)
def parser_registry() -> ParserRegistry:
    return ParserRegistry()


@lru_cache(maxsize=1)
def embedding_provider():
    return create_embedding_provider()


def process_event(event) -> None:
    with SessionLocal() as db:
        try:
            if event.source_type == "attachment":
                IngestionService(
                    IngestionRepository(db), get_object_storage(),
                    parser_registry(), embedding_provider(),
                ).process(event)
            elif event.source_type in DATABASE_SOURCE_TYPES:
                # New mutations already marked the index dirty in the business
                # transaction. A replay must not reset their debounce window.
                # Old outbox events remain supported during rolling upgrades.
                if not event.metadata.get(SCHEDULED_MARKER):
                    KnowledgeIndexJobRepository(db).enqueue(
                        source_type=event.source_type, source_id=event.source_id,
                        workspace_id=event.workspace_id, operation=event.operation,
                        generation=event.event_id or None,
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


def process_one_due_job(provider=None) -> bool:
    with SessionLocal() as db:
        jobs = KnowledgeIndexJobRepository(db)
        claim = jobs.claim()
        if claim is None:
            return False
        try:
            published = KnowledgeIngestionService(
                KnowledgeRepository(db), provider
            ).process_claim(claim, jobs)
            logger.info("knowledge job %s source=%s/%s generation=%s",
                        "indexed" if published else "superseded",
                        claim.source_type, claim.source_id, claim.generation)
        except Exception as exc:
            logger.exception("knowledge job failed source=%s/%s", claim.source_type, claim.source_id)
            jobs.fail(claim, exc)
        return True


def run_due_jobs(stop: Event):
    while not stop.is_set():
        try:
            # Bounded batches avoid a hot loop and allow graceful shutdown.
            for _ in range(20):
                if stop.is_set() or not process_one_due_job():
                    break
        except Exception:
            logger.exception("Could not drain due knowledge index jobs")
        stop.wait(settings.knowledge_index_poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Consume CommonPlan knowledge events")
    parser.add_argument("--once", action="store_true", help="process at most one event")
    parser.add_argument("--index-once", action="store_true", help="process at most one due index job without Kafka")
    args = parser.parse_args()
    if args.index_once:
        process_one_due_job()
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
            for attempt in range(1, settings.ingestion_max_attempts + 1):
                try:
                    process_event(delivery.event)
                    delivery.acknowledge()
                    logger.info(
                        "handled knowledge event source=%s/%s event=%s",
                        delivery.event.source_type, delivery.event.source_id,
                        delivery.event.event_id,
                    )
                    break
                except Exception as exc:
                    logger.exception(
                        "indexing attempt=%s failed source=%s/%s",
                        attempt, delivery.event.source_type, delivery.event.source_id,
                    )
                    terminal = isinstance(exc, IngestionError) and not exc.retryable
                    if terminal or attempt == settings.ingestion_max_attempts:
                        delivery.dead_letter(exc)
                        break
                    else:
                        time.sleep(min(30, 2 ** (attempt - 1)))
            if args.once:
                return
    finally:
        stop.set()
        if scheduler.is_alive():
            scheduler.join(timeout=5)
        bus.close()


if __name__ == "__main__":
    main()
