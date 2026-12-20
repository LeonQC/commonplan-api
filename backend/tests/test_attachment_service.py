from datetime import datetime, timedelta, timezone
from contextlib import ExitStack
import os

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.config import settings
from app.infrastructure.object_storage import LocalObjectStorage, StoredObject
from app.ingestion.embeddings import LocalHashEmbeddingProvider
from app.ingestion.knowledge_service import KnowledgeIngestionService
from app.ingestion.parsers import ParserRegistry
from app.ingestion.service import IngestionService
from app.ingestion.knowledge_types import INDEX_REQUEST_EVENT, KnowledgeEvent
from app.ingestion.worker import process_index_request
from app.ingestion import worker
from app.infrastructure.event_bus import decode_knowledge_event
from app.models import (
    DocumentIngestion, DocumentPage, EmbeddingProfile, KnowledgeEmbedding, KnowledgeNode,
    KnowledgeSource, KnowledgeIndexJob, OutboxEvent, User,
)
from app.repositories.attachment_repository import SqlAlchemyAttachmentRepository
from app.repositories.issue_repository import SqlAlchemyIssueRepository
from app.repositories.ingestion_repository import IngestionRepository
from app.repositories.knowledge_repository import KnowledgeRepository
from app.repositories.outbox_repository import SqlAlchemyOutboxRepository
from app.repositories.project_repository import SqlAlchemyProjectRepository
from app.repositories.workspace_repository import SqlAlchemyWorkspaceRepository
from app.services.attachment_service import (
    AttachmentConflict, AttachmentForbidden, AttachmentService, AttachmentValidationError,
)
from app.services.issue_service import IssueService
from app.services.project_service import ProjectService
from app.services.workspace_service import WorkspaceService
from app.events import DomainEvent, OutboxEventPublisher
from app.repositories.knowledge_index_job_repository import KnowledgeIndexJobRepository, IndexJobExhausted
from app.repositories.retrieval_repository import SqlAlchemyRetrievalRepository
from app.retrieval.types import RetrievalScope


class FakeStorage:
    def __init__(self):
        self.objects = {}
        self.content = {}
        self.deleted = []

    def upload_url(self, storage_key, content_type, byte_size):
        return f"https://uploads.example/{storage_key}?type={content_type}"

    def download_url(self, storage_key, filename):
        return f"https://downloads.example/{storage_key}?filename={filename}"

    def stat(self, storage_key):
        return self.objects.get(storage_key)

    def read(self, storage_key):
        return self.content[storage_key]

    def delete(self, storage_key):
        self.deleted.append(storage_key)
        self.objects.pop(storage_key, None)
        self.content.pop(storage_key, None)


@pytest.fixture(params=[
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(
        not os.getenv("TEST_DATABASE_URL"), reason="requires a migrated PostgreSQL test database"
    )),
])
def context(request):
    postgres = request.param == "postgres"
    engine = create_engine(os.environ["TEST_DATABASE_URL"] if postgres else "sqlite://")
    if not postgres:
        Base.metadata.create_all(engine)
    with ExitStack() as stack:
        stack.callback(engine.dispose)
        if postgres:
            # Service/repository commits release savepoints, never the outer
            # test transaction. Use real PostgreSQL constraints and pgvector.
            connection = stack.enter_context(engine.connect())
            transaction = connection.begin()
            stack.callback(transaction.rollback)
            db = stack.enter_context(Session(bind=connection, join_transaction_mode="create_savepoint"))
        else:
            db = stack.enter_context(Session(engine))
        now = datetime.now(timezone.utc)
        owner = User(
            email="owner@example.com", name="Owner", auth_issuer="issuer",
            auth_subject="owner", is_deleted=False, created_at=now, updated_at=now,
        )
        db.add(owner)
        db.commit()
        db.refresh(owner)
        workspaces = WorkspaceService(SqlAlchemyWorkspaceRepository(db))
        workspace, _ = workspaces.create_workspace(owner, name="CommonPlan", slug="commonplan", description=None)
        team, _ = workspaces.create_team(owner, workspace.id, name="Core", issue_prefix="KEY", description=None)
        issue = IssueService(SqlAlchemyIssueRepository(db), workspaces).create_issue(
            owner, workspace.id, team.id, title="Attach a design", label_ids=[]
        )[0]
        project = ProjectService(SqlAlchemyProjectRepository(db), workspaces).create_project(
            owner, workspace.id, team.id, name="Attachment project", status="planned"
        )["project"]
        storage = FakeStorage()
        service = AttachmentService(
            SqlAlchemyAttachmentRepository(db), workspaces, storage,
            OutboxEventPublisher(SqlAlchemyOutboxRepository(db)),
        )
        yield db, service, storage, owner, workspace, team, issue, project


def test_new_issue_and_comment_are_indexed_and_retrievable(context, monkeypatch):
    db, _, _, owner, workspace, team, _, project = context
    workspaces = WorkspaceService(SqlAlchemyWorkspaceRepository(db))
    issues = IssueService(SqlAlchemyIssueRepository(db), workspaces,
                          OutboxEventPublisher(SqlAlchemyOutboxRepository(db)))
    new_issue, _ = issues.create_issue(
        owner, workspace.id, team.id, title="Debounce integration test",
        description="Repeated edits should coalesce into a searchable latest snapshot.",
        project_id=project.id, label_ids=[],
    )
    comment = issues.add_comment(owner, workspace.id, new_issue.key, "Debounce verified in a comment")
    issue_id, comment_id = new_issue.id, comment["id"]
    workspace_id, team_id = workspace.id, team.id
    monkeypatch.setattr(settings, "ingestion_chunk_tokens", 8)
    monkeypatch.setattr(settings, "ingestion_chunk_overlap_tokens", 2)
    provider = LocalHashEmbeddingProvider(12)
    jobs = KnowledgeIndexJobRepository(db)
    due = datetime.now(timezone.utc) + timedelta(minutes=2)
    assert db.scalars(select(OutboxEvent)).first() is None
    indexed = set()
    for _ in range(2):
        event = jobs.dispatch_due(now=due)
        assert event is not None
        persisted = db.get(OutboxEvent, event.event_id)
        assert persisted.event_type == INDEX_REQUEST_EVENT
        assert db.scalars(select(KnowledgeSource).where(
            KnowledgeSource.source_id == event.source_id
        )).first() is None
        delivery = decode_knowledge_event(persisted.payload)
        process_index_request(delivery, jobs, KnowledgeRepository(db), provider)
        process_index_request(delivery, jobs, KnowledgeRepository(db), provider)  # broker replay
        indexed.add(event.source_id)
    assert indexed == {issue_id, comment_id}
    assert jobs.dispatch_due(now=due) is None

    sources = list(db.scalars(select(KnowledgeSource).where(
        KnowledgeSource.source_id.in_(indexed)
    )))
    assert len(sources) == 2 and all(source.status == "ready" for source in sources)
    for source in sources:
        nodes = list(db.scalars(select(KnowledgeNode).where(
            KnowledgeNode.knowledge_source_id == source.id
        )))
        assert len(nodes) >= 2
        for node in nodes:
            embedding = db.get(KnowledgeEmbedding, (node.id, source.active_embedding_profile_id))
            assert embedding is not None and len(embedding.embedding) == 12
            assert embedding.content_hash == node.content_hash

    if db.get_bind().dialect.name == "postgresql":
        retrieval = SqlAlchemyRetrievalRepository(db)
        scope = RetrievalScope(workspace_id, (team_id,))
        assert {hit.source_id for hit in retrieval.lexical_search("debounce", scope, 50)} == indexed
        profile = db.get(EmbeddingProfile, sources[0].active_embedding_profile_id)
        hits = retrieval.vector_search(provider.embed(["debounce"])[0], profile.profile_key, scope, 50)
        assert {hit.source_id for hit in hits} == indexed


def test_issue_attachment_upload_complete_download_delete_and_outbox(context):
    db, service, storage, owner, workspace, _team, issue, _project = context
    asset, upload_url = service.initiate_issue(
        owner, workspace.id, issue.key, filename="architecture.pdf",
        content_type="application/pdf", byte_size=2048, sha256="a" * 64,
    )
    assert upload_url.startswith("https://uploads.example/")
    assert service.list_issue(owner, workspace.id, issue.key)[0].upload_status == "pending"

    with pytest.raises(AttachmentConflict):
        service.complete(owner, workspace.id, asset.id)

    storage.objects[asset.storage_key] = StoredObject(2048, "application/pdf")
    completed = service.complete(owner, workspace.id, asset.id)
    assert completed.upload_status == "ready"
    assert service.complete(owner, workspace.id, asset.id).id == completed.id
    assert "architecture.pdf" in service.download_url(owner, workspace.id, asset.id)
    assert len(list(db.scalars(select(OutboxEvent).where(
        OutboxEvent.event_type == "knowledge.source.upserted"
    )))) == 1

    service.delete(owner, workspace.id, asset.id)
    assert service.list_issue(owner, workspace.id, issue.key) == []
    assert asset.storage_key in storage.deleted
    assert db.scalars(select(OutboxEvent).where(
        OutboxEvent.event_type == "knowledge.source.deleted"
    )).one()


def test_project_attachment_and_validation(context):
    _db, service, storage, owner, workspace, team, _issue, project = context
    asset, _ = service.initiate_project(
        owner, workspace.id, team.id, project.id, filename="brief.md",
        content_type="text/markdown", byte_size=12, sha256=None,
    )
    storage.objects[asset.storage_key] = StoredObject(12, "text/markdown")
    service.complete(owner, workspace.id, asset.id)
    assert service.list_project(owner, workspace.id, team.id, project.id)[0].id == asset.id

    with pytest.raises(AttachmentValidationError):
        service.initiate_project(
            owner, workspace.id, team.id, project.id, filename="../../secret",
            content_type="text/plain", byte_size=10, sha256=None,
        )


def test_attachment_access_fails_for_non_member(context):
    db, service, _storage, _owner, workspace, team, issue, project = context
    outsider = User(
        email="outsider@example.com", name="Outsider", auth_issuer="issuer",
        auth_subject="outsider", is_deleted=False,
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    db.add(outsider)
    db.commit()
    db.refresh(outsider)

    with pytest.raises(AttachmentForbidden):
        service.list_issue(outsider, workspace.id, issue.key)
    with pytest.raises(AttachmentForbidden):
        service.list_project(outsider, workspace.id, team.id, project.id)


def test_local_storage_urls_are_signed_and_bytes_stay_outside_database(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "object_storage_local_path", str(tmp_path))
    monkeypatch.setattr(settings, "object_storage_local_public_url", "http://api.test")
    storage = LocalObjectStorage()
    key = "workspaces/workspace-1/file-1"
    upload_url = storage.upload_url(key, "text/plain", 5)
    assert upload_url.startswith("http://api.test/storage/uploads/")
    assert "signature=" in upload_url

    storage.put(key, b"hello")
    assert storage.stat(key) == StoredObject(byte_size=5, content_type=None)
    assert storage.path(key).read_bytes() == b"hello"
    assert "signature=" in storage.download_url(key, "hello.txt")


def test_ready_event_is_ingested_idempotently_and_delete_tombstones(context, monkeypatch):
    db, attachments, storage, owner, workspace, _team, issue, _project = context
    content = ("# Retrieval notes\n" + " ".join(f"word-{i}" for i in range(24))).encode()
    asset, _ = attachments.initiate_issue(
        owner, workspace.id, issue.key, filename="notes.md",
        content_type="text/markdown", byte_size=len(content), sha256=None,
    )
    storage.objects[asset.storage_key] = StoredObject(len(content), "text/markdown")
    storage.content[asset.storage_key] = content
    attachments.complete(owner, workspace.id, asset.id)
    monkeypatch.setattr(settings, "ingestion_chunk_tokens", 10)
    monkeypatch.setattr(settings, "ingestion_chunk_overlap_tokens", 2)

    repository = IngestionRepository(db)
    event = KnowledgeEvent(
        event_id="ready-event", workspace_id=workspace.id,
        source_type="attachment", source_id=asset.id,
        source_version=1, operation="upsert",
    )
    ingestion = IngestionService(
        repository, storage, ParserRegistry(), LocalHashEmbeddingProvider(16)
    )
    ingestion.process(event)

    record = db.scalars(select(DocumentIngestion)).one()
    assert record.status == "ready"
    assert db.get(EmbeddingProfile, record.embedding_profile_id).provider == "local_hash"
    assert len(list(db.scalars(select(DocumentPage)))) == 1
    chunks = list(db.scalars(select(KnowledgeNode).order_by(KnowledgeNode.ordinal)))
    assert len(chunks) == 4
    assert chunks[0].issue_id == issue.id and chunks[0].project_id is None
    embeddings = list(db.scalars(select(KnowledgeEmbedding)))
    assert len(embeddings) == 4
    assert len(embeddings[0].embedding) == 16
    assert attachments.ingestion_status(owner, workspace.id, asset.id)["chunk_count"] == 4

    ingestion.process(event)
    assert len(list(db.scalars(select(KnowledgeNode)))) == 4

    attachments.delete(owner, workspace.id, asset.id)
    deleted = KnowledgeEvent(
        event_id="delete-event", workspace_id=workspace.id,
        source_type="attachment", source_id=asset.id,
        source_version=1, operation="delete",
    )
    ingestion.process(deleted)
    db.refresh(record)
    assert record.status == "deleted"
    assert list(db.scalars(select(DocumentPage))) == []
    assert list(db.scalars(select(KnowledgeNode))) == []
    assert list(db.scalars(select(KnowledgeEmbedding))) == []


def test_database_record_ingestion_uses_canonical_nodes_and_profiles(context, monkeypatch):
    db, _attachments, _storage, _owner, workspace, _team, issue, project = context
    issue.project_id = project.id
    db.commit()
    monkeypatch.setattr(settings, "ingestion_chunk_tokens", 300)
    monkeypatch.setattr(settings, "ingestion_chunk_overlap_tokens", 50)
    service = KnowledgeIngestionService(
        KnowledgeRepository(db), LocalHashEmbeddingProvider(12)
    )
    event = KnowledgeEvent(
        event_id="issue-upsert", workspace_id=workspace.id,
        source_type="issue", source_id=issue.id,
        source_version=issue.version, operation="upsert",
    )

    service.process(event)

    source = db.scalars(select(KnowledgeSource).where(
        KnowledgeSource.source_type == "issue",
        KnowledgeSource.source_id == issue.id,
    )).one()
    nodes = list(db.scalars(select(KnowledgeNode).where(
        KnowledgeNode.knowledge_source_id == source.id
    )))
    assert source.status == "ready"
    assert len(nodes) == 1
    assert nodes[0].node_key == "chunk:0"
    assert nodes[0].issue_id == issue.id and nodes[0].project_id == project.id
    embedding = db.get(KnowledgeEmbedding, (nodes[0].id, source.active_embedding_profile_id))
    assert embedding is not None and len(embedding.embedding) == 12

    service.process(event)
    assert len(list(db.scalars(select(KnowledgeNode).where(
        KnowledgeNode.knowledge_source_id == source.id
    )))) == 1

    service.process(KnowledgeEvent(
        event_id="issue-delete", workspace_id=workspace.id,
        source_type="issue", source_id=issue.id,
        source_version=issue.version, operation="delete",
    ))
    db.refresh(source)
    assert source.status == "deleted"
    assert list(db.scalars(select(KnowledgeNode).where(
        KnowledgeNode.knowledge_source_id == source.id
    ))) == []


def dispatch_and_claim(jobs, *, now):
    event = jobs.dispatch_due(now=now)
    return jobs.claim_dispatched(event, now=now) if event else None


def test_coalesces_latest_text_and_reuses_embedding_for_metadata(context):
    db, _, _, _, workspace, _, issue, _ = context
    jobs = KnowledgeIndexJobRepository(db)
    start = datetime.now(timezone.utc)

    def edit(description, seconds):
        issue.description = description
        issue.version += 1
        jobs.enqueue(source_type="issue", source_id=issue.id, workspace_id=workspace.id,
                     operation="upsert", now=start + timedelta(seconds=seconds))
        db.commit()

    class CountingProvider(LocalHashEmbeddingProvider):
        calls = 0

        def embed(self, texts):
            self.calls += 1
            return super().embed(texts)

    provider = CountingProvider(12)
    service = KnowledgeIngestionService(KnowledgeRepository(db), provider)
    edit("Old draft", 0)
    edit("Second draft", 3)
    edit("Final searchable text", 6)
    assert len(list(db.scalars(select(KnowledgeIndexJob)))) == 1
    assert jobs.dispatch_due(now=start + timedelta(seconds=15)) is None
    claim = dispatch_and_claim(jobs, now=start + timedelta(seconds=16))
    assert claim and service.process_claim(claim, jobs)
    assert provider.calls == 1
    node = db.scalars(select(KnowledgeNode)).one()
    assert "Final searchable text" in node.content and "Second draft" not in node.content
    node_id = node.id
    issue.priority = 3
    edit("Final searchable text", 20)
    assert service.process_claim(dispatch_and_claim(jobs, now=start + timedelta(seconds=30)), jobs)
    assert provider.calls == 1
    node = db.scalars(select(KnowledgeNode)).one()
    assert node.id == node_id and node.node_metadata["priority"] == 3
    assert db.scalars(select(KnowledgeIndexJob)).first() is None


def test_generation_fence_preserves_edit_during_embedding_and_delete(context):
    db, _, _, _, workspace, _, issue, _ = context
    jobs = KnowledgeIndexJobRepository(db)
    start = datetime.now(timezone.utc)
    def enqueue(seconds, operation="upsert"):
        jobs.enqueue(source_type="issue", source_id=issue.id, workspace_id=workspace.id,
                     operation=operation, now=start + timedelta(seconds=seconds))
        db.commit()

    class EditingProvider(LocalHashEmbeddingProvider):
        def embed(self, texts):
            issue.description = "New edit during model call"
            issue.version += 1
            enqueue(11)
            return super().embed(texts)

    enqueue(0)
    claim = dispatch_and_claim(jobs, now=start + timedelta(seconds=10))
    assert not KnowledgeIngestionService(KnowledgeRepository(db), EditingProvider(12)).process_claim(claim, jobs)
    assert db.scalars(select(KnowledgeNode)).first() is None
    service = KnowledgeIngestionService(KnowledgeRepository(db), LocalHashEmbeddingProvider(12))
    assert service.process_claim(dispatch_and_claim(jobs, now=start + timedelta(seconds=22)), jobs)
    assert "New edit during model call" in db.scalars(select(KnowledgeNode)).one().content
    issue.archived_at = datetime.now(timezone.utc)
    enqueue(23, "delete")
    assert service.process_claim(dispatch_and_claim(jobs, now=start + timedelta(seconds=23)), jobs)
    assert db.scalars(select(KnowledgeNode)).first() is None
    assert db.scalars(select(KnowledgeSource)).one().status == "deleted"


def test_max_wait_lease_recovery_and_failure(context, monkeypatch):
    db, _, _, _, workspace, _, issue, _ = context
    jobs = KnowledgeIndexJobRepository(db)
    monkeypatch.setattr(settings, "knowledge_index_lease_seconds", 20)
    monkeypatch.setattr(settings, "ingestion_max_attempts", 2)
    start = datetime.now(timezone.utc)
    for seconds in range(0, 60, 5):
        jobs.enqueue(source_type="issue", source_id=issue.id, workspace_id=workspace.id,
                     operation="upsert", now=start + timedelta(seconds=seconds))
        db.commit()
    assert jobs.dispatch_due(now=start + timedelta(seconds=59)) is None
    event = jobs.dispatch_due(now=start + timedelta(seconds=60))
    assert event and jobs.dispatch_due(now=start + timedelta(seconds=61)) is None
    first = jobs.claim_dispatched(event, now=start + timedelta(seconds=60))
    assert first and jobs.dispatch_due(now=start + timedelta(seconds=79)) is None
    replacement = jobs.dispatch_due(now=start + timedelta(seconds=80))
    assert replacement and replacement.event_id != event.event_id
    reclaimed = jobs.claim_dispatched(replacement, now=start + timedelta(seconds=80))
    assert reclaimed and reclaimed.lease_token != first.lease_token
    assert not jobs.lock_current(first)
    assert jobs.fail(reclaimed, ValueError("test"), now=start + timedelta(seconds=80)) == "retry"
    assert jobs.dispatch_due(now=start + timedelta(seconds=81)) is None
    second = jobs.claim_dispatched(replacement, now=start + timedelta(seconds=82))
    assert jobs.fail(second, ValueError("test"), now=start + timedelta(seconds=82)) == "terminal"
    assert jobs.dispatch_due(now=start + timedelta(seconds=200)) is None
    with pytest.raises(IndexJobExhausted):
        jobs.claim_dispatched(replacement, now=start + timedelta(seconds=201))
    assert db.scalars(select(KnowledgeIndexJob)).one().failed_at is not None


def test_business_mutation_only_marks_dirty_and_scheduler_atomically_dispatches(context, monkeypatch):
    db, _, _, _, workspace, _, issue, _ = context
    publisher = OutboxEventPublisher(SqlAlchemyOutboxRepository(db))
    event = DomainEvent(workspace.id, "issue", issue.id)
    publisher.publish(event)
    db.rollback()
    assert db.scalars(select(KnowledgeIndexJob)).first() is None
    assert db.scalars(select(OutboxEvent)).first() is None
    publisher.publish(event)
    db.commit()
    job = db.scalars(select(KnowledgeIndexJob)).one()
    assert db.scalars(select(OutboxEvent)).first() is None
    assert job.dispatch_id is None
    due = datetime.now(timezone.utc) + timedelta(minutes=2)
    original_commit = db.commit
    with monkeypatch.context() as patch:
        def fail_commit():
            raise RuntimeError("simulated commit failure")
        patch.setattr(db, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            KnowledgeIndexJobRepository(db).dispatch_due(now=due)
    assert db.commit == original_commit
    db.rollback()
    assert db.scalars(select(OutboxEvent)).first() is None
    assert db.scalars(select(KnowledgeIndexJob)).one().dispatch_id is None
    jobs = KnowledgeIndexJobRepository(db)
    dispatched = jobs.dispatch_due(now=due)
    outbox = db.scalars(select(OutboxEvent)).one()
    assert outbox.event_type == INDEX_REQUEST_EVENT
    assert outbox.id == dispatched.event_id
    assert outbox.payload["metadata"]["generation"] == job.generation
    assert db.scalars(select(KnowledgeIndexJob)).one().dispatch_id == dispatched.event_id
    assert jobs.dispatch_due(now=due + timedelta(seconds=90)) is None


def test_project_and_update_use_coalesced_consumer_path(context):
    db, _, _, owner, workspace, team, _, project = context
    workspaces = WorkspaceService(SqlAlchemyWorkspaceRepository(db))
    service = ProjectService(
        SqlAlchemyProjectRepository(db), workspaces,
        OutboxEventPublisher(SqlAlchemyOutboxRepository(db)),
    )
    service.update_project(owner, workspace.id, team.id, project.id, {"description": "Intermediate draft"})
    service.update_project(owner, workspace.id, team.id, project.id, {"description": "Final project context"})
    update = service.add_update(owner, workspace.id, team.id, project.id,
                                body="Latest milestone progress", health="on_track")["update"]
    assert {(job.source_type, job.source_id) for job in db.scalars(select(KnowledgeIndexJob))} == {
        ("project", project.id), ("project_update", update.id),
    }
    assert db.scalars(select(OutboxEvent)).first() is None
    jobs = KnowledgeIndexJobRepository(db)
    due = datetime.now(timezone.utc) + timedelta(minutes=2)
    events = [jobs.dispatch_due(now=due), jobs.dispatch_due(now=due)]
    assert all(event and event.event_type == INDEX_REQUEST_EVENT for event in events)
    assert jobs.dispatch_due(now=due) is None
    for event in events:
        process_index_request(event, jobs, KnowledgeRepository(db), LocalHashEmbeddingProvider(12))
    assert db.scalars(select(KnowledgeIndexJob)).first() is None
    content = " ".join(node.content for node in db.scalars(select(KnowledgeNode)))
    assert "Final project context" in content and "Intermediate draft" not in content
    assert "Latest milestone progress" in content


def test_dispatched_event_superseded_before_consumption(context):
    db, _, _, _, workspace, _, issue, _ = context
    jobs = KnowledgeIndexJobRepository(db)
    start = datetime.now(timezone.utc)
    jobs.enqueue(source_type="issue", source_id=issue.id, workspace_id=workspace.id,
                 operation="upsert", now=start)
    db.commit()
    old = jobs.dispatch_due(now=start + timedelta(seconds=10))
    issue.description = "Only the newest generation should be indexed"
    jobs.enqueue(source_type="issue", source_id=issue.id, workspace_id=workspace.id,
                 operation="upsert", now=start + timedelta(seconds=11))
    db.commit()
    assert jobs.claim_dispatched(old, now=start + timedelta(seconds=12)) is None
    assert jobs.dispatch_due(now=start + timedelta(seconds=20)) is None
    new = jobs.dispatch_due(now=start + timedelta(seconds=21))
    assert new.event_id != old.event_id
    process_index_request(new, jobs, KnowledgeRepository(db), LocalHashEmbeddingProvider(12))
    assert "Only the newest generation" in db.scalars(select(KnowledgeNode)).one().content


def test_consumer_owns_retries_terminal_state_and_dlq(context, monkeypatch):
    db, _, _, _, workspace, _, issue, _ = context
    jobs = KnowledgeIndexJobRepository(db)
    start = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "ingestion_max_attempts", 2)
    jobs.enqueue(source_type="issue", source_id=issue.id, workspace_id=workspace.id,
                 operation="upsert", now=start)
    db.commit()
    event = jobs.dispatch_due(now=start + timedelta(seconds=10))

    class FailingProvider(LocalHashEmbeddingProvider):
        calls = 0

        def embed(self, texts):
            self.calls += 1
            raise ValueError("model unavailable")

    class Delivery:
        def __init__(self):
            self.event = event
            self.acks = 0
            self.errors = []

        def acknowledge(self):
            self.acks += 1

        def dead_letter(self, error):
            self.errors.append(error)
            self.acknowledge()

    provider = FailingProvider(12)
    monkeypatch.setattr(worker, "process_event", lambda event: process_index_request(
        event, jobs, KnowledgeRepository(db), provider
    ))
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    delivery = Delivery()
    worker.handle_delivery(delivery)
    assert provider.calls == 2
    assert len(delivery.errors) == delivery.acks == 1
    row = db.scalars(select(KnowledgeIndexJob)).one()
    assert row.attempts == 2 and row.failed_at is not None
    assert row.error_code == "ValueError"
    assert db.scalars(select(KnowledgeSource)).first() is None
    assert jobs.dispatch_due(now=start + timedelta(minutes=5)) is None
    # If the DLQ publish/offset commit was interrupted, replay goes back to
    # DLQ without another model invocation.
    replay = Delivery()
    worker.handle_delivery(replay)
    assert len(replay.errors) == replay.acks == 1
    assert provider.calls == 2
