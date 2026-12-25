from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RetrievalSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    mode: Literal["vector", "lexical", "both"] = "both"
    team_ids: list[str] | None = Field(default=None, max_length=50)
    project_id: str | None = None
    issue_id: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


class RetrievalHitRead(BaseModel):
    node_id: str
    source_id: str
    source_type: str
    content: str
    method: Literal["vector", "lexical"]
    score: float
    workspace_id: str
    team_id: str
    project_id: str | None
    issue_id: str | None
    heading_path: str | None
    page_from: int | None
    page_to: int | None
    metadata: dict
    citation_target: str
    model_config = ConfigDict(from_attributes=True)


class RetrievalScopeRead(BaseModel):
    workspace_id: str
    team_ids: list[str]
    project_id: str | None
    issue_id: str | None


class RetrievalSearchResponse(BaseModel):
    scope: RetrievalScopeRead
    embedding_profile_key: str | None
    vector_results: list[RetrievalHitRead]
    lexical_results: list[RetrievalHitRead]


class HybridRetrievalSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    team_ids: list[str] | None = Field(default=None, max_length=50)
    project_id: str | None = None
    issue_id: str | None = None
    limit: int = Field(default=10, ge=1, le=30)
    candidate_limit: int = Field(default=40, ge=10, le=100)
    neighbor_window: int = Field(default=1, ge=0, le=3)
    include_parent: bool = True


class RetrievalContextRead(BaseModel):
    passage_id: str
    relation: Literal["parent_page", "previous", "next"]
    content: str
    ordinal: int | None
    heading_path: str | None
    page_from: int | None
    page_to: int | None


class HybridRetrievalHitRead(BaseModel):
    node_id: str
    source_id: str
    source_type: str
    content: str
    workspace_id: str
    team_id: str
    project_id: str | None
    issue_id: str | None
    heading_path: str | None
    page_from: int | None
    page_to: int | None
    metadata: dict
    citation_target: str
    rrf_score: float
    rerank_score: float
    final_score: float
    vector_rank: int | None
    lexical_rank: int | None
    vector_score: float | None
    lexical_score: float | None
    context: list[RetrievalContextRead]


class RetrievalPipelineRead(BaseModel):
    orchestrator: str = "langgraph-retrieval-v1"
    fusion: str
    reranker: str
    candidate_limit: int
    neighbor_window: int
    include_parent: bool
    timings_ms: dict[str, float]


class HybridRetrievalSearchResponse(BaseModel):
    scope: RetrievalScopeRead
    embedding_profile_key: str | None
    vector_results: list[RetrievalHitRead]
    lexical_results: list[RetrievalHitRead]
    fused_results: list[HybridRetrievalHitRead]
    pipeline: RetrievalPipelineRead


class GroundedAnswerRequest(HybridRetrievalSearchRequest):
    max_citations: int = Field(default=6, ge=1, le=12)


class GroundedClaimRead(BaseModel):
    text: str
    citation_ids: list[str]


class AnswerCitationRead(BaseModel):
    id: str
    target: str
    source_id: str
    source_type: str
    excerpt: str
    heading_path: str | None
    page_from: int | None
    page_to: int | None


class AnswerGenerationRead(BaseModel):
    provider: str
    model: str
    status: Literal["answered", "evidence_only", "insufficient_evidence", "direct_reply"]
    reply_kind: Literal["direct_reply", "clarify"] | None = None
    grounding_status: Literal["citation_validated", "agent_validated", "not_generated"]
    grounded: bool
    insufficient_evidence: bool
    timings_ms: dict[str, float]


class AgenticStepRead(BaseModel):
    node: str
    query: str
    attempt: int
    decision: str
    detail: str | None = None


class AgenticUsageRead(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class AgenticRunRead(BaseModel):
    strategy: str
    final_query: str
    rewrites: int
    answer_retries: int
    model_calls: int
    usage: AgenticUsageRead
    steps: list[AgenticStepRead]


class GroundedAnswerResponse(BaseModel):
    query: str
    answer: str | None
    claims: list[GroundedClaimRead]
    citations: list[AnswerCitationRead]
    generation: AnswerGenerationRead
    retrieval: HybridRetrievalSearchResponse
    agent: AgenticRunRead | None = None
