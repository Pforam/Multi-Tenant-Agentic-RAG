import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.documents import MatchSource, SearchMode


class AgentHistoryMessage(BaseModel):
    """Single prior conversation turn supplied as context for follow-up questions."""

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)


class AgentAskRequest(BaseModel):
    """Request payload for asking the RAG agent a grounded question."""

    question: str = Field(min_length=2, max_length=2000)
    search_mode: SearchMode = "hybrid"
    top_k: int = Field(default=6, ge=1, le=12)
    department_id: uuid.UUID | None = None
    doc_type: str | None = None
    scope_key: str | None = None
    conversation_history: list[AgentHistoryMessage] = Field(default_factory=list, max_length=20)
    use_haiku_grading: bool | None = None


class AgentCitation(BaseModel):
    """Source citation linking an inline marker (e.g. S1) back to a verified document chunk."""

    citation_id: str
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    revision_number: int
    title: str
    doc_type: str
    department_code: str
    department_name: str
    scope_key: str | None
    page_number: int | None = None
    section_title: str | None = None
    sheet_name: str | None = None
    row_range: str | None = None
    match_source: MatchSource
    rrf_score: float
    similarity_score: float
    keyword_score: float
    excerpt: str


class AgentUsage(BaseModel):
    """Aggregated Anthropic token and prompt-cache usage across all calls in one turn."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    api_calls: int = 0
    grader_calls: int = 0
    synthesis_calls: int = 0
    models_used: list[str] = Field(default_factory=list)


class AgentAskResponse(BaseModel):
    """Grounded agent answer paired with citations, retrieval stats, and token usage."""

    answer: str
    citations: list[AgentCitation]
    search_queries_used: list[str]
    retrieved_chunks_count: int
    graded_chunks_count: int
    tool_rounds: int
    insufficient_context: bool
    model_used: str
    usage: AgentUsage


class TenantApiKeyUpdateRequest(BaseModel):
    """Payload used by Tenant Super Admin to save or rotate the tenant Claude API key."""

    api_key: str = Field(min_length=16, max_length=256)


class TenantApiKeyStatusResponse(BaseModel):
    """Non-sensitive status of a tenant's BYOK Claude API key configuration."""

    configured: bool
    key_hint: str | None = None
    updated_at: datetime | None = None
    using_env_fallback: bool = False
    sonnet_model: str
    haiku_model: str