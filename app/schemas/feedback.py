import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

FeedbackType = Literal[
    "field_observation",
    "correction",
    "outdated_doc",
    "missing_info",
    "ai_answer_issue",
    "safety_note",
    "general",
]
FeedbackStatus = Literal["pending", "approved", "denied"]
FeedbackDecision = Literal["approved", "denied"]


class FeedbackCreateRequest(BaseModel):
    """Payload for submitting field feedback or a document/AI correction note."""

    content: str = Field(min_length=3, max_length=4000)
    feedback_type: FeedbackType = "field_observation"
    document_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    expires_in_days: int = Field(default=30, ge=1, le=365)


class FeedbackReviewRequest(BaseModel):
    """Content Admin moderation payload; denying requires a brief rationale."""

    decision: FeedbackDecision
    review_notes: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def require_notes_when_denied(self) -> "FeedbackReviewRequest":
        """Ensure denied feedback always carries an explanation for the submitter."""
        cleaned = self.review_notes.strip() if self.review_notes else ""
        if self.decision == "denied" and len(cleaned) < 3:
            raise ValueError("review_notes (at least 3 characters) is required when denying feedback.")
        return self


class FeedbackResponse(BaseModel):
    """Serialized feedback record enriched with department, document, and actor names."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    department_id: uuid.UUID
    department_code: str
    department_name: str
    submitted_by: uuid.UUID
    submitted_by_code: str
    submitted_by_name: str
    document_id: uuid.UUID | None
    document_title: str | None
    feedback_type: str
    content: str
    has_attachment: bool
    status: str
    is_expired: bool
    expires_at: datetime
    reviewed_by: uuid.UUID | None
    reviewed_by_code: str | None
    reviewed_by_name: str | None
    reviewed_at: datetime | None
    review_notes: str | None
    created_at: datetime


class FeedbackStatsResponse(BaseModel):
    """Queue counts visible to the caller (own items for employees, tenant-wide for admin)."""

    total: int
    pending: int
    approved: int
    denied: int
    expired_pending: int