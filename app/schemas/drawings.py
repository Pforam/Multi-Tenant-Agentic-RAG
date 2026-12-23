import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.agent import AgentUsage

AnnotationType = Literal["pin", "box", "callout", "arrow", "note"]
AnnotationStatus = Literal["open", "resolved"]
ConfidenceLevel = Literal["high", "medium", "low"]
_HEX_COLOR_PATTERN = r"^#[0-9A-Fa-f]{6}$"


def _normalize_tags(raw_tags: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        norm = tag.strip().lower()
        if not norm:
            continue
        if len(norm) > 40:
            raise ValueError("Each tag must be 40 characters or fewer.")
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


class AnnotationCoordinates(BaseModel):
    """Normalized 0.0-1.0 drawing coordinates so overlays scale across screen sizes."""

    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    width: float | None = Field(default=None, gt=0.0, le=1.0)
    height: float | None = Field(default=None, gt=0.0, le=1.0)
    x2: float | None = Field(default=None, ge=0.0, le=1.0)
    y2: float | None = Field(default=None, ge=0.0, le=1.0)
    page_number: int = Field(default=1, ge=1, le=5000)

    @model_validator(mode="after")
    def validate_bounds(self) -> "AnnotationCoordinates":
        """Reject box dimensions that extend outside the normalized canvas."""
        if self.width is not None and (self.x + self.width) > 1.001:
            raise ValueError("x + width must not exceed 1.0.")
        if self.height is not None and (self.y + self.height) > 1.001:
            raise ValueError("y + height must not exceed 1.0.")
        return self


class DrawingAnnotationCreateRequest(BaseModel):
    """Payload for placing a non-destructive redline or callout on a drawing revision."""

    annotation_type: AnnotationType = "pin"
    label: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=2000)
    color: str = Field(default="#E11D48", pattern=_HEX_COLOR_PATTERN)
    coordinates: AnnotationCoordinates
    tags: list[str] = Field(default_factory=list, max_length=10)
    ai_generated: bool = False

    @field_validator("label")
    @classmethod
    def strip_label(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Annotation label cannot be blank.")
        return cleaned

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, value: list[str]) -> list[str]:
        return _normalize_tags(value)


class DrawingAnnotationUpdateRequest(BaseModel):
    """Partial update payload for an annotation (creator or Content Admin only)."""

    annotation_type: AnnotationType | None = None
    label: str | None = Field(default=None, min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=2000)
    color: str | None = Field(default=None, pattern=_HEX_COLOR_PATTERN)
    coordinates: AnnotationCoordinates | None = None
    status: AnnotationStatus | None = None
    tags: list[str] | None = Field(default=None, max_length=10)

    @field_validator("label")
    @classmethod
    def strip_optional_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Annotation label cannot be blank.")
        return cleaned

    @field_validator("tags")
    @classmethod
    def clean_optional_tags(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _normalize_tags(value)


class DrawingAnnotationResponse(BaseModel):
    """Serialized non-destructive annotation enriched with document and author details."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    department_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    document_title: str
    revision_number: int
    created_by: uuid.UUID
    created_by_code: str
    created_by_name: str
    can_edit: bool
    annotation_type: AnnotationType
    label: str
    note: str
    color: str
    status: AnnotationStatus
    coordinates: AnnotationCoordinates
    tags: list[str]
    ai_generated: bool
    has_derivative: bool
    created_at: datetime
    updated_at: datetime


class DrawingAssetResponse(BaseModel):
    """Metadata for an image or PDF blueprint asset readable by the caller."""

    document_id: uuid.UUID
    document_version_id: uuid.UUID
    revision_number: int
    department_id: uuid.UUID
    department_code: str
    department_name: str
    title: str
    doc_type: str
    scope_key: str | None
    approval_status: str
    original_filename: str
    mime_type: str
    file_size_bytes: int
    is_image: bool
    image_width: int | None = None
    image_height: int | None = None
    preview_url: str
    download_url: str
    annotation_count: int
    created_at: datetime


class DrawingSuggestNotesRequest(BaseModel):
    """Optional focus prompt and limit for BYOK Claude annotation suggestions."""

    prompt: str | None = Field(default=None, max_length=500)
    page_number: int = Field(default=1, ge=1, le=5000)
    max_suggestions: int = Field(default=4, ge=1, le=8)


class DrawingNoteSuggestion(BaseModel):
    """Unsaved AI-suggested callout returned for human review before saving."""

    annotation_type: AnnotationType
    label: str
    note: str
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    page_number: int = Field(ge=1)
    confidence: ConfidenceLevel = "medium"


class DrawingSuggestNotesResponse(BaseModel):
    """Preview-only AI callout suggestions (saved=False enforces human-in-the-loop)."""

    document_id: uuid.UUID
    document_version_id: uuid.UUID
    analysis_mode: Literal["vision", "text_context"]
    model_used: str
    saved: bool = False
    suggestions: list[DrawingNoteSuggestion]
    usage: AgentUsage