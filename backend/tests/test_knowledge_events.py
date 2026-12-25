import json
import pytest

from app.events import DomainEvent, OutboxEventPublisher
from app.infrastructure.event_bus import _decode_payload, decode_knowledge_event
from app.ingestion.knowledge_types import INDEX_REQUEST_EVENT, SourceMaterial
from app.ingestion.renderers import RENDERER_VERSION, render_material


class RecordingOutbox:
    def __init__(self):
        self.rows = []

    def append(self, **values):
        self.rows.append(values)


def test_outbox_publisher_persists_reference_event_without_calling_a_broker():
    repository = RecordingOutbox()
    publisher = OutboxEventPublisher(repository)

    publisher.publish(DomainEvent(
        workspace_id="workspace-1",
        source_type="issue",
        source_id="issue-1",
        source_version=7,
        metadata={"team_id": "team-1"},
    ))

    assert len(repository.rows) == 1
    row = repository.rows[0]
    assert row["event_type"] == "knowledge.source.upserted"
    assert row["partition_key"] == "workspace-1:issue:issue-1"
    assert row["payload"]["source_version"] == 7
    assert row["payload"]["metadata"] == {"team_id": "team-1"}


def test_delete_event_uses_tombstone_operation():
    event = DomainEvent(
        workspace_id="workspace-1", source_type="issue_comment",
        source_id="comment-1", operation="delete",
    )
    assert event.event_type == "knowledge.source.deleted"


def test_database_renderer_is_deterministic_and_preserves_context():
    material = SourceMaterial(
        workspace_id="workspace-1", team_id="team-1", source_type="issue",
        source_id="issue-1", source_version=3, title="TA-1: Fix login",
        sections=(("Description", "Handle OAuth cancellation"), ("Labels", "auth, bug")),
        metadata={"priority": 2}, issue_id="issue-1",
    )

    first = render_material(material)
    second = render_material(material)

    assert first == second
    assert first.parser_version == RENDERER_VERSION
    assert first.pages[0].markdown_content == (
        "# TA-1: Fix login\n\n## Description\n\nHandle OAuth cancellation"
        "\n\n## Labels\n\nauth, bug"
    )


def test_debezium_payload_decoder_accepts_expanded_or_string_json():
    payload = {"source_type": "project", "source_id": "project-1"}
    assert _decode_payload(json.dumps(payload).encode()) == payload
    assert _decode_payload(json.dumps(json.dumps(payload))) == payload


def test_index_request_event_type_and_generation_survive_debezium_decode():
    payload = {
        "event_id": "dispatch-1", "event_type": INDEX_REQUEST_EVENT,
        "workspace_id": "workspace-1", "source_type": "issue", "source_id": "issue-1",
        "source_version": 1, "operation": "index", "metadata": {"generation": "g1"},
    }
    event = decode_knowledge_event(json.dumps(json.dumps(payload)))
    assert event.event_type == INDEX_REQUEST_EVENT
    assert event.metadata == {"generation": "g1"}
    assert event.event_id == "dispatch-1"


def test_consumer_leaves_index_message_unacked_on_infrastructure_failure(monkeypatch):
    from app.ingestion import worker
    from app.config import settings

    class Delivery:
        event = decode_knowledge_event({
            "event_id": "dispatch-1", "event_type": INDEX_REQUEST_EVENT,
            "workspace_id": "workspace-1", "source_type": "issue", "source_id": "issue-1",
            "metadata": {"generation": "g1"},
        })

        def acknowledge(self):
            pytest.fail("Infrastructure failure must not commit the offset")

        def dead_letter(self, error):
            pytest.fail("Must not DLQ without durable terminal job state")

    def unavailable(event):
        raise ConnectionError("Database unavailable")

    monkeypatch.setattr(settings, "ingestion_max_attempts", 2)
    monkeypatch.setattr(worker, "process_event", unavailable)
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    with pytest.raises(ConnectionError):
        worker.handle_delivery(Delivery())
