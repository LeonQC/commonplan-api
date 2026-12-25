import math
from types import SimpleNamespace

import httpx
import pytest

from app.ingestion import chunking
from app.ingestion.embeddings import (
    ModelGatewayEmbeddingProvider,
    TEIEmbeddingProvider,
    create_embedding_provider,
)
from app.ingestion.parsers import ParserRegistry
from app.ingestion.types import ParsedDocument, ParsedPage


def test_docling_keeps_unheaded_chunk_and_preserves_later_heading(monkeypatch):
    # Docling exposes headings=None on unheaded blocks, not a missing attribute.
    def chunk(text, headings, page):
        meta = SimpleNamespace(
            headings=headings,
            doc_items=[SimpleNamespace(prov=[SimpleNamespace(page_no=page)])],
            export_json_dict=lambda: {"headings": headings},
        )
        return SimpleNamespace(text=text, meta=meta)

    blocks = [chunk("Order total", None, 1), chunk("Shipment", ["Orders", "Delivery"], 2)]
    chunker = SimpleNamespace(
        chunk=lambda dl_doc: iter(blocks),
        contextualize=lambda chunk: chunk.text,
    )
    tokenizer = SimpleNamespace(count_tokens=lambda content: len(content.split()))
    monkeypatch.setattr(chunking, "_docling_chunker", lambda *_: (chunker, tokenizer))
    document = ParsedDocument(
        "docling", "test", [ParsedPage(1, "Order total", "Order total"),
                            ParsedPage(2, "Shipment", "Shipment")], native_document=object(),
    )
    result = chunking.chunk_document(document, chunk_tokens=128, overlap_tokens=16)
    assert [(row.content, row.heading_path, row.page_number) for row in result] == [
        ("Order total", None, 1), ("Shipment", "Orders > Delivery", 2),
    ]
    assert [row.chunk_index for row in result] == [0, 1]
    assert result[0].metadata["page_numbers"] == [1]
    assert result[0].token_count == 2


class FakeDoclingParser:
    name = "docling"
    version = "test"

    def __init__(self):
        self.calls = []

    def parse(self, content: bytes, filename: str) -> ParsedDocument:
        self.calls.append((content, filename))
        return ParsedDocument(
            self.name,
            self.version,
            [ParsedPage(1, "# Parsed", "Parsed", "Parsed")],
            native_document=object(),
        )


def test_registry_routes_office_files_to_docling_and_preserves_filename():
    docling = FakeDoclingParser()
    document = ParserRegistry(docling).parse(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        b"docx bytes",
        "product-plan.docx",
    )

    assert document.parser_name == "docling"
    assert docling.calls == [(b"docx bytes", "product-plan.docx")]


def test_tei_provider_batches_validates_and_normalizes(monkeypatch):
    requests = []

    def fake_post(url, *, json, timeout):
        requests.append((url, json, timeout))
        vectors = [[3.0, 4.0, 0.0] for _ in json["inputs"]]
        return httpx.Response(200, json=vectors, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = TEIEmbeddingProvider(
        "http://embedding-service/",
        "Qwen/Qwen3-Embedding-0.6B",
        "revision",
        3,
        batch_size=2,
        timeout_seconds=10,
    )

    vectors = provider.embed(["one", "two", "three"])

    assert len(requests) == 2
    assert requests[0][0] == "http://embedding-service/embed"
    assert requests[0][1] == {
        "inputs": ["one", "two"], "truncate": True, "normalize": True,
    }
    assert provider.model == "Qwen/Qwen3-Embedding-0.6B@revision"
    assert all(math.isclose(sum(value * value for value in vector), 1.0) for vector in vectors)


def test_tei_provider_rejects_wrong_dimensions(monkeypatch):
    def fake_post(url, *, json, timeout):
        return httpx.Response(200, json=[[1.0, 2.0]], request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = TEIEmbeddingProvider("http://embedding-service", "model", "revision", 3)

    with pytest.raises(ValueError, match="expected 3"):
        provider.embed(["text"])


def test_model_gateway_provider_authenticates_batches_orders_and_normalizes(monkeypatch):
    requests = []

    def fake_post(url, *, headers, json, timeout):
        requests.append((url, headers, json, timeout))
        data = [
            {"object": "embedding", "index": index, "embedding": [0.0, 3.0, 4.0]}
            for index, _ in reversed(list(enumerate(json["input"])))
        ]
        return httpx.Response(
            200,
            json={"object": "list", "data": data, "model": json["model"]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = ModelGatewayEmbeddingProvider(
        "http://model-gateway:4000/v1/",
        "sk-service-key",
        "commonplan-embedding-v1",
        "Qwen/Qwen3-Embedding-0.6B",
        "revision",
        3,
        batch_size=2,
        timeout_seconds=9,
    )

    vectors = provider.embed(["one", "two", "three"])

    assert len(requests) == 2
    assert requests[0] == (
        "http://model-gateway:4000/v1/embeddings",
        {"Authorization": "Bearer sk-service-key"},
        {
            "model": "commonplan-embedding-v1",
            "input": ["one", "two"],
            "encoding_format": "float",
        },
        9,
    )
    assert provider.provider == "model_gateway"
    assert provider.model == (
        "commonplan-embedding-v1:Qwen/Qwen3-Embedding-0.6B@revision"
    )
    assert len(vectors) == 3
    assert all(math.isclose(sum(value * value for value in vector), 1.0) for vector in vectors)


def test_model_gateway_provider_rejects_missing_or_duplicate_indexes(monkeypatch):
    def fake_post(url, *, headers, json, timeout):
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 0, "embedding": [1.0, 0.0]},
                    {"index": 0, "embedding": [0.0, 1.0]},
                ]
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = ModelGatewayEmbeddingProvider(
        "http://gateway/v1", "sk-key", "alias", "model", "revision", 2
    )

    with pytest.raises(ValueError, match="invalid embedding indexes"):
        provider.embed(["one", "two"])


def test_embedding_factory_never_silently_falls_back(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ingestion_embedding_provider", "unknown")
    with pytest.raises(ValueError, match="Unknown embedding provider"):
        create_embedding_provider()


def test_embedding_factory_builds_gateway_client(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ingestion_embedding_provider", "model_gateway")
    monkeypatch.setattr(settings, "model_gateway_base_url", "http://gateway/v1")
    monkeypatch.setattr(settings, "model_gateway_api_key", "sk-worker")
    monkeypatch.setattr(settings, "model_gateway_embedding_alias", "embedding-v1")

    provider = create_embedding_provider()

    assert isinstance(provider, ModelGatewayEmbeddingProvider)
    assert provider.alias == "embedding-v1"
    assert provider.api_key == "sk-worker"
