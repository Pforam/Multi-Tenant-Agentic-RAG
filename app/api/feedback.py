import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.auth.rbac import ScopedDbSession, forbid_super_admin, require_permission
from app.auth.session_store import AuthSessionData
from app.schemas.feedback import (
    FeedbackCreateRequest,
    FeedbackResponse,
    FeedbackReviewRequest,
    FeedbackStatsResponse,
    FeedbackStatus,
    FeedbackType,
)
from app.services import feedback_service

router = APIRouter(
    prefix="/api/feedback",
    tags=["Feedback & Moderation"],
    dependencies=[Depends(forbid_super_admin)],
)

SubmitSession = Annotated[AuthSessionData, Depends(require_permission("feedback:submit"))]
ModerateSession = Annotated[AuthSessionData, Depends(require_permission("feedback:moderate"))]


@router.post("", response_model=FeedbackResponse, status_code=status.HTTP_201_CREATED)
async def post_submit_feedback(
    payload: FeedbackCreateRequest,
    session: SubmitSession,
    db: ScopedDbSession,
) -> FeedbackResponse:
    """Submit a pending feedback note on an authorized document or department."""
    return await feedback_service.submit_feedback(db, session, payload)


@router.get("/stats", response_model=FeedbackStatsResponse)
async def get_feedback_stats(
    session: SubmitSession,
    db: ScopedDbSession,
) -> FeedbackStatsResponse:
    """Return status counts (own items for employees, tenant-wide for Content Admins)."""
    return await feedback_service.get_feedback_stats(db, session)


@router.get("", response_model=list[FeedbackResponse])
async def get_feedback_list(
    session: SubmitSession,
    db: ScopedDbSession,
    status_filter: Annotated[FeedbackStatus | None, Query(alias="status")] = None,
    feedback_type: FeedbackType | None = None,
    department_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    submitted_by: uuid.UUID | None = None,
    include_expired: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[FeedbackResponse]:
    """List feedback entries visible under PostgreSQL Row-Level Security."""
    return await feedback_service.list_feedback(
        db,
        session,
        status_filter=status_filter,
        feedback_type=feedback_type,
        department_id=department_id,
        document_id=document_id,
        submitted_by=submitted_by,
        include_expired=include_expired,
        limit=limit,
        offset=offset,
    )


@router.get("/{feedback_id}", response_model=FeedbackResponse)
async def get_feedback_by_id(
    feedback_id: uuid.UUID,
    session: SubmitSession,
    db: ScopedDbSession,
) -> FeedbackResponse:
    """Return one visible feedback record or uniform 404."""
    return await feedback_service.get_feedback_by_id(db, session, feedback_id)


@router.patch("/{feedback_id}/review", response_model=FeedbackResponse)
async def patch_review_feedback(
    feedback_id: uuid.UUID,
    payload: FeedbackReviewRequest,
    session: ModerateSession,
    db: ScopedDbSession,
) -> FeedbackResponse:
    """Approve or deny a pending feedback entry (Content Admin only)."""
    return await feedback_service.review_feedback(db, session, feedback_id, payload)


@router.delete("/{feedback_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_feedback_by_id(
    feedback_id: uuid.UUID,
    session: ModerateSession,
    db: ScopedDbSession,
) -> Response:
    """Delete a feedback entry (Content Admin only)."""
    await feedback_service.delete_feedback(db, session, feedback_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)