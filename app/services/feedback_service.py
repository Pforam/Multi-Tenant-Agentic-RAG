import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, func, insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth.session_store import AuthSessionData
from app.database.models import (
    ApprovalRecord,
    AuditLog,
    Department,
    Document,
    Employee,
    Feedback,
)
from app.schemas.feedback import (
    FeedbackCreateRequest,
    FeedbackResponse,
    FeedbackReviewRequest,
    FeedbackStatsResponse,
)

GENESIS_AUDIT_HASH = "0" * 64
DEFAULT_FEEDBACK_EXPIRY_DAYS = 30


async def _append_feedback_audit_log(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    action: str,
    resource_id: str,
    details: dict[str, Any],
) -> None:
    """Append a tamper-evident audit entry without requiring SELECT on audit_logs."""
    prev_hash = (
        await db.execute(
            text("SELECT system_schema.get_latest_audit_hash(:tenant_id)"),
            {"tenant_id": session.tenant_id},
        )
    ).scalar_one_or_none() or GENESIS_AUDIT_HASH

    canonical = json.dumps(
        {
            "prev_hash": prev_hash,
            "tenant_id": str(session.tenant_id),
            "actor_employee_id": str(session.employee_id),
            "actor_role": session.role_type,
            "action": action,
            "resource_type": "feedback",
            "resource_id": resource_id,
            "details": details,
        },
        sort_keys=True,
        default=str,
    )
    entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    await db.execute(
        insert(AuditLog).values(
            tenant_id=session.tenant_id,
            actor_employee_id=session.employee_id,
            actor_role=session.role_type,
            action=action,
            resource_type="feedback",
            resource_id=resource_id,
            details=details,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
    )


def _row_to_response(
    fb: Feedback,
    dept: Department,
    submitter: Employee,
    reviewer: Employee | None,
    doc_title: str | None,
    now: datetime,
) -> FeedbackResponse:
    return FeedbackResponse(
        id=fb.id,
        tenant_id=fb.tenant_id,
        department_id=fb.department_id,
        department_code=dept.code,
        department_name=dept.name,
        submitted_by=fb.submitted_by,
        submitted_by_code=submitter.employee_code,
        submitted_by_name=submitter.full_name,
        document_id=fb.document_id,
        document_title=doc_title,
        feedback_type=fb.feedback_type,
        content=fb.content,
        has_attachment=bool(fb.attachment_rel_path),
        status=fb.status,
        is_expired=(fb.status == "pending" and fb.expires_at <= now),
        expires_at=fb.expires_at,
        reviewed_by=fb.reviewed_by,
        reviewed_by_code=reviewer.employee_code if reviewer else None,
        reviewed_by_name=reviewer.full_name if reviewer else None,
        reviewed_at=fb.reviewed_at,
        review_notes=fb.review_notes,
        created_at=fb.created_at,
    )


def _enriched_feedback_stmt():
    submitter = aliased(Employee, name="submitter")
    reviewer = aliased(Employee, name="reviewer")
    stmt = (
        select(Feedback, Department, submitter, reviewer, Document.title)
        .join(Department, Department.id == Feedback.department_id)
        .join(submitter, submitter.id == Feedback.submitted_by)
        .outerjoin(reviewer, reviewer.id == Feedback.reviewed_by)
        .outerjoin(Document, Document.id == Feedback.document_id)
    )
    return stmt


async def _fetch_feedback_response(
    db: AsyncSession,
    session: AuthSessionData,
    feedback_id: uuid.UUID,
) -> FeedbackResponse:
    stmt = _enriched_feedback_stmt().where(
        Feedback.tenant_id == session.tenant_id,
        Feedback.id == feedback_id,
    )
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Feedback not found.",
        )
    fb, dept, submitter, reviewer, doc_title = row
    return _row_to_response(fb, dept, submitter, reviewer, doc_title, datetime.now(UTC))


async def _verify_employee_department_scope(
    db: AsyncSession,
    session: AuthSessionData,
    department_id: uuid.UUID,
) -> None:
    """Confirm an employee has home, cross-department, or scoped read rights in department_id."""
    if session.role_type == "content_admin":
        return
    if session.department_id == department_id:
        return
    if any(g.target_department_id == department_id for g in session.cross_department_grants):
        return
    if session.authorized_scope_keys:
        scoped_doc = (
            await db.execute(
                select(Document.id)
                .where(
                    Document.tenant_id == session.tenant_id,
                    Document.department_id == department_id,
                    Document.status == "approved",
                    Document.scope_key.in_(session.authorized_scope_keys),
                )
                .limit(1)
            )
        ).first()
        if scoped_doc is not None:
            return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You do not have access to submit feedback for this department.",
    )


async def submit_feedback(
    db: AsyncSession,
    session: AuthSessionData,
    payload: FeedbackCreateRequest,
) -> FeedbackResponse:
    """Create a pending feedback note linked to an authorized document or department."""
    clean_content = payload.content.strip()
    if len(clean_content) < 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Feedback content must contain at least 3 non-whitespace characters.",
        )

    target_doc_id: uuid.UUID | None = None
    target_dept_id: uuid.UUID

    if payload.document_id is not None:
        # Query runs under documents_select_policy RLS so unauthorized/missing docs give uniform 404.
        doc = (
            await db.execute(
                select(Document).where(
                    Document.tenant_id == session.tenant_id,
                    Document.id == payload.document_id,
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document not found.",
            )
        if payload.department_id is not None and payload.department_id != doc.department_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Selected document does not belong to the specified department.",
            )
        target_doc_id = doc.id
        target_dept_id = doc.department_id
    else:
        if session.role_type == "content_admin":
            if payload.department_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Content Admins must specify department_id or document_id.",
                )
            target_dept_id = payload.department_id
        else:
            resolved = payload.department_id or session.department_id
            if resolved is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Specify a target department_id or document_id for this feedback.",
                )
            target_dept_id = resolved

        dept_exists = (
            await db.execute(
                select(Department.id).where(
                    Department.tenant_id == session.tenant_id,
                    Department.id == target_dept_id,
                    Department.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if dept_exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Target department not found or inactive.",
            )
        await _verify_employee_department_scope(db, session, target_dept_id)

    now = datetime.now(UTC)
    fb = Feedback(
        tenant_id=session.tenant_id,
        department_id=target_dept_id,
        submitted_by=session.employee_id,
        document_id=target_doc_id,
        feedback_type=payload.feedback_type,
        content=clean_content,
        status="pending",
        expires_at=now + timedelta(days=DEFAULT_FEEDBACK_EXPIRY_DAYS),
    )
    db.add(fb)
    await db.flush()

    await _append_feedback_audit_log(
        db,
        session,
        action="feedback.submitted",
        resource_id=str(fb.id),
        details={
            "department_id": str(target_dept_id),
            "document_id": str(target_doc_id) if target_doc_id else None,
            "feedback_type": fb.feedback_type,
            "expires_at": fb.expires_at.isoformat(),
        },
    )
    await db.flush()
    return await _fetch_feedback_response(db, session, fb.id)


async def list_feedback(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    status_filter: str | None = None,
    feedback_type: str | None = None,
    department_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    submitted_by: uuid.UUID | None = None,
    include_expired: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[FeedbackResponse]:
    """List feedback visible under RLS (own rows for employees, all tenant rows for admin)."""
    now = datetime.now(UTC)
    stmt = (
        _enriched_feedback_stmt()
        .where(Feedback.tenant_id == session.tenant_id)
        .order_by(Feedback.created_at.desc())
        .limit(max(1, min(limit, 200)))
        .offset(max(0, offset))
    )
    if status_filter is not None:
        stmt = stmt.where(Feedback.status == status_filter.strip().lower())
    if feedback_type is not None:
        stmt = stmt.where(Feedback.feedback_type == feedback_type.strip().lower())
    if department_id is not None:
        stmt = stmt.where(Feedback.department_id == department_id)
    if document_id is not None:
        stmt = stmt.where(Feedback.document_id == document_id)
    if submitted_by is not None:
        stmt = stmt.where(Feedback.submitted_by == submitted_by)
    if not include_expired:
        stmt = stmt.where(or_(Feedback.status != "pending", Feedback.expires_at > now))

    rows = (await db.execute(stmt)).all()
    return [
        _row_to_response(fb, dept, submitter, reviewer, doc_title, now)
        for fb, dept, submitter, reviewer, doc_title in rows
    ]


async def get_feedback_by_id(
    db: AsyncSession,
    session: AuthSessionData,
    feedback_id: uuid.UUID,
) -> FeedbackResponse:
    """Return one RLS-visible feedback item or raise uniform 404."""
    return await _fetch_feedback_response(db, session, feedback_id)


async def get_feedback_stats(
    db: AsyncSession,
    session: AuthSessionData,
) -> FeedbackStatsResponse:
    """Return aggregated feedback status counts scoped automatically by PostgreSQL RLS."""
    now = datetime.now(UTC)
    row = (
        await db.execute(
            select(
                func.count(Feedback.id).label("total"),
                func.count(Feedback.id)
                .filter(Feedback.status == "pending", Feedback.expires_at > now)
                .label("pending"),
                func.count(Feedback.id).filter(Feedback.status == "approved").label("approved"),
                func.count(Feedback.id).filter(Feedback.status == "denied").label("denied"),
                func.count(Feedback.id)
                .filter(Feedback.status == "pending", Feedback.expires_at <= now)
                .label("expired_pending"),
            ).where(Feedback.tenant_id == session.tenant_id)
        )
    ).mappings().one()
    return FeedbackStatsResponse(
        total=int(row["total"]),
        pending=int(row["pending"]),
        approved=int(row["approved"]),
        denied=int(row["denied"]),
        expired_pending=int(row["expired_pending"]),
    )


async def review_feedback(
    db: AsyncSession,
    session: AuthSessionData,
    feedback_id: uuid.UUID,
    payload: FeedbackReviewRequest,
) -> FeedbackResponse:
    """Approve or deny a pending feedback item and record compliance + audit history."""
    fb = (
        await db.execute(
            select(Feedback).where(
                Feedback.tenant_id == session.tenant_id,
                Feedback.id == feedback_id,
            )
        )
    ).scalar_one_or_none()
    if fb is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Feedback not found.",
        )
    if fb.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only pending feedback can be reviewed (current: '{fb.status}').",
        )

    clean_notes = payload.review_notes.strip() if payload.review_notes else None
    if not clean_notes:
        clean_notes = None

    fb.status = payload.decision
    fb.reviewed_by = session.employee_id
    fb.reviewed_at = datetime.now(UTC)
    fb.review_notes = clean_notes

    db.add(
        ApprovalRecord(
            tenant_id=session.tenant_id,
            department_id=fb.department_id,
            target_type="feedback",
            target_id=fb.id,
            action=payload.decision,
            decided_by=session.employee_id,
            reason=clean_notes or f"Feedback {payload.decision}",
        )
    )
    await _append_feedback_audit_log(
        db,
        session,
        action=f"feedback.{payload.decision}",
        resource_id=str(fb.id),
        details={
            "department_id": str(fb.department_id),
            "document_id": str(fb.document_id) if fb.document_id else None,
            "submitted_by": str(fb.submitted_by),
            "review_notes": clean_notes,
        },
    )
    await db.flush()
    return await _fetch_feedback_response(db, session, fb.id)


async def delete_feedback(
    db: AsyncSession,
    session: AuthSessionData,
    feedback_id: uuid.UUID,
) -> None:
    """Delete a feedback row (Content Admin only) and append a tamper-evident audit entry."""
    fb = (
        await db.execute(
            select(Feedback).where(
                Feedback.tenant_id == session.tenant_id,
                Feedback.id == feedback_id,
            )
        )
    ).scalar_one_or_none()
    if fb is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Feedback not found.",
        )

    details = {
        "department_id": str(fb.department_id),
        "document_id": str(fb.document_id) if fb.document_id else None,
        "submitted_by": str(fb.submitted_by),
        "previous_status": fb.status,
    }
    await db.delete(fb)
    await _append_feedback_audit_log(
        db,
        session,
        action="feedback.deleted",
        resource_id=str(feedback_id),
        details=details,
    )
    await db.flush()

async def purge_expired_pending_feedback(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID | None = None,
) -> int:
    """Physically delete pending feedback rows past their 30-day expiry."""
    now = datetime.now(UTC)
    stmt = delete(Feedback).where(
        Feedback.status == "pending",
        Feedback.expires_at <= now,
    )
    if tenant_id is not None:
        stmt = stmt.where(Feedback.tenant_id == tenant_id)
    result = await db.execute(stmt)
    await db.flush()
    return int(result.rowcount or 0)