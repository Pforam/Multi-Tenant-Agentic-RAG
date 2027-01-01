import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

DocumentType = Literal[
    "sop",
    "drawing",
    "manual",
    "specification",
    "report",
    "clinical_record",
    "policy",
    "other",
]

DocumentStatus = Literal["pending", "approved", "rejected", "archived"]
SearchMode = Literal["hybrid", "semantic", "keyword"]
MatchSource = Literal["hybrid", "semantic", "keyword"]


class DocumentVersionResponse(BaseModel):
    """Serialized immutable physical file revision metadata."""

    id: uuid.UUID
    document_id: uuid.UUID
    revision_number: int
    original_filename: str
    mime_type: str
    file_size_bytes: int
    sha256_checksum: str
    approval_status: str
    uploaded_by: uuid.UUID
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    change_notes: str | None
    created_at: datetime


class DocumentResponse(BaseModel):
    """Serialized logical document record visible to the caller."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    department_id: uuid.UUID
    department_code: str
    department_name: str
    title: str
    doc_type: str
    scope_key: str | None
    current_revision_number: int
    status: str
    uploaded_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class DocumentDetailResponse(DocumentResponse):
    """Document metadata paired with its visible revision history."""

    versions: list[DocumentVersionResponse]


class DocumentUploadResponse(BaseModel):
    """Returned upon successful upload of a new document and initial revision."""

    document: DocumentResponse
    version: DocumentVersionResponse


class ExtractedChunkResponse(BaseModel):
    """Single extracted and chunked text segment with citation and tenant metadata."""

    chunk_index: int
    content: str
    char_count: int
    metadata: dict[str, Any]


class DocumentChunkPreviewResponse(BaseModel):
    """Extraction and chunking result for an authorized document revision."""

    document_id: uuid.UUID
    document_version_id: uuid.UUID
    revision_number: int
    title: str
    doc_type: str
    scope_key: str | None
    total_chunks: int
    chunks: list[ExtractedChunkResponse]


class DocumentIndexResponse(BaseModel):
    """Result of embedding and storing an approved document revision in pgvector."""

    document_id: uuid.UUID
    document_version_id: uuid.UUID
    revision_number: int
    status: Literal["indexed", "skipped_no_text"]
    indexed_chunks: int
    embedding_model: str
    indexed_at: datetime


class DocumentSearchRequest(BaseModel):
    """Hybrid, semantic, or keyword search query over approved chunks visible to the caller."""

    query: str = Field(min_length=2, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    search_mode: SearchMode = "hybrid"
    department_id: uuid.UUID | None = None
    doc_type: str | None = None
    scope_key: str | None = None


class DocumentSearchHit(BaseModel):
    """Single ranked chunk match returned from hybrid pgvector + full-text search."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    revision_number: int
    department_id: uuid.UUID
    department_code: str
    department_name: str
    title: str
    doc_type: str
    scope_key: str | None
    chunk_index: int
    content: str
    similarity_score: float
    keyword_score: float = 0.0
    rrf_score: float = 0.0
    match_source: MatchSource = "semantic"
    metadata: dict[str, Any]


class DocumentSearchResponse(BaseModel):
    """Ranked search hits restricted to the caller's authorized scope."""

    query: str
    search_mode: SearchMode = "hybrid"
    total_hits: int
    hits: list[DocumentSearchHit]


class PendingRevisionResponse(BaseModel):
    """Single pending new document or revision waiting in the Content Admin queue."""

    document_id: uuid.UUID
    version_id: uuid.UUID
    department_id: uuid.UUID
    department_code: str
    department_name: str
    title: str
    doc_type: str
    scope_key: str | None
    revision_number: int
    current_revision_number: int
    document_status: str
    original_filename: str
    mime_type: str
    file_size_bytes: int
    sha256_checksum: str
    uploaded_by: uuid.UUID
    change_notes: str | None
    created_at: datetime


class RevisionDecisionRequest(BaseModel):
    """Optional rationale attached when approving or restoring a revision."""

    reason: str | None = Field(default=None, max_length=500)


class RevisionRejectRequest(BaseModel):
    """Mandatory explanation required when rejecting a pending document or revision."""

    reason: str = Field(min_length=3, max_length=500)


class RevisionActionResponse(BaseModel):
    """Outcome of a revision upload, approval, rejection, or historical restore."""

    document: DocumentResponse
    version: DocumentVersionResponse
    superseded_version_ids: list[uuid.UUID] = Field(default_factory=list)
    index_status: Literal["indexed", "skipped_no_text"] | None = None
    indexed_chunks: int | None = None

class DocumentScopeUpdateRequest(BaseModel):
    """Payload for updating a document's scope_key (pass null/empty to clear)."""

    scope_key: str | None = Field(default=None, max_length=120)