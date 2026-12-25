from hashlib import sha256

from app.config import settings
from app.ingestion.chunking import chunk_document
from app.ingestion.embeddings import EmbeddingProvider, create_embedding_provider
from app.ingestion.knowledge_types import KnowledgeEvent
from app.ingestion.renderers import RENDERER_VERSION, render_material
from app.repositories.knowledge_repository import KnowledgeRepository
from app.repositories.knowledge_index_job_repository import IndexClaim, KnowledgeIndexJobRepository


class KnowledgeIngestionService:
    def __init__(self, repository: KnowledgeRepository, embeddings: EmbeddingProvider | None = None):
        self.repository = repository
        self.embeddings = embeddings

    def process(self, event: KnowledgeEvent) -> None:
        if event.operation == "delete":
            self.repository.delete_source(event.source_type, event.source_id)
            return
        material = self.repository.load(event.source_type, event.source_id)
        if material is None:
            self.repository.delete_source(event.source_type, event.source_id)
            return
        self._index(material)

    def process_claim(self, claim: IndexClaim, jobs: KnowledgeIndexJobRepository) -> bool:
        material = self.repository.load(claim.source_type, claim.source_id)
        if material is None:
            self.repository.release_read_snapshot()
            if not jobs.lock_current(claim):
                return False
            self.repository.delete_source(claim.source_type, claim.source_id, commit=False)
            jobs.finish(claim)
            return True
        return self._index(material, claim=claim, jobs=jobs)

    def _index(self, material, *, claim=None, jobs=None) -> bool:
        if self.embeddings is None:
            self.embeddings = create_embedding_provider()
        document = render_material(material)
        identity = dict(
            content_hash=sha256(document.pages[0].markdown_content.encode()).hexdigest(),
            renderer_version=RENDERER_VERSION,
            chunker_version=f"knowledge-word-v1:{settings.ingestion_chunk_tokens}:{settings.ingestion_chunk_overlap_tokens}",
            embedding_provider=self.embeddings.provider,
            embedding_model=self.embeddings.model,
            embedding_dimensions=self.embeddings.dimensions,
        )
        reuse = self.repository.can_reuse_embeddings(material, **identity)
        self.repository.release_read_snapshot()
        chunks, vectors = [], []
        if not reuse:
            chunks, vectors = self._embed(document)
        if jobs is not None and not jobs.lock_current(claim):
            return False
        # No parser/model work under the generation fence. Publish only when
        # current; the last valid index remains searchable during computation.
        if reuse:
            if not self.repository.can_reuse_embeddings(material, **identity):
                raise RuntimeError("Index changed before metadata refresh")
            self.repository.refresh_metadata(material, commit=False)
        else:
            self.repository.begin(material, **identity, commit=False)
            self.repository.replace(material, **identity, chunks=chunks, embeddings=vectors, commit=False)
        if jobs is not None:
            jobs.finish(claim)
        else:
            self.repository.commit()
        return True

    def _embed(self, document):
        chunks = chunk_document(
            document,
            chunk_tokens=settings.ingestion_chunk_tokens,
            overlap_tokens=settings.ingestion_chunk_overlap_tokens,
        )
        vectors = self.embeddings.embed([chunk.content for chunk in chunks])
        return chunks, vectors
