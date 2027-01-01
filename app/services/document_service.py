import hashlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import delete, func, insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.session_store import AuthSessionData
from app.config import get_settings
from app.database.models import (
    ApprovalRecord,
    AuditLog,
    Department,
    Document,
    DocumentChunk,
    DocumentVersion,
    KnowledgeMetadata,
    ScopedAccessAssignment,
)
from app.schemas.documents import (
    DocumentChunkPreviewResponse,
    DocumentDetailResponse,
    DocumentIndexResponse,
    DocumentResponse,
    DocumentSearchHit,
    DocumentSearchRequest,
    DocumentSearchResponse,
    DocumentUploadResponse,
    DocumentVersionResponse,
    ExtractedChunkResponse,
    MatchSource,
    PendingRevisionResponse,
    RevisionActionResponse,
)
from app.services.chunking_service import extract_and_chunk_file
from app.services.embedding_service import embed_texts
from app.services.storage_service import (
    INLINE_PREVIEW_MIMES,
    delete_stored_file,
    resolve_storage_path,
    save_tenant_file,
)

logger = logging.getLogger(__name__)

ALLOWED_DOC_TYPES: set[str] = {
    "sop",
    "drawing",
    "manual",
    "specification",
    "report",
    "clinical_record",
    "policy",
    "other",
}
COMPANY_WIDE_SCOPE_KEY = "policy:company_wide"
_SCOPE_KEY_RE = re.compile(r"^[a-z0-9:_-]{3,120}$")
_LEXICAL_TOKEN_RE = re.compile(r"[a-z0-9]+")
_LEXICAL_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
    }
)
RRF_K = 60
GENESIS_AUDIT_HASH = "0" * 64
PGVECTOR_COLLECTION_NAME = "pgvector_document_chunks"


async def _append_audit_log(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    details: dict[str, Any],
) -> None:
    """Append a SHA-256 hash-chained audit entry compatible with both employee and admin RLS."""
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
            "resource_type": resource_type,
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
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
    )


def _doc_to_response(doc: Document, dept: Department) -> DocumentResponse:
    return DocumentResponse(
        id=doc.id,
        tenant_id=doc.tenant_id,
        department_id=doc.department_id,
        department_code=dept.code,
        department_name=dept.name,
        title=doc.title,
        doc_type=doc.doc_type,
        scope_key=doc.scope_key,
        current_revision_number=doc.current_revision_number,
        status=doc.status,
        uploaded_by=doc.uploaded_by,
        created_at=doc.created_at,
        updated_at=doc.updated_at,
    )


def _version_to_response(ver: DocumentVersion) -> DocumentVersionResponse:
    return DocumentVersionResponse(
        id=ver.id,
        document_id=ver.document_id,
        revision_number=ver.revision_number,
        original_filename=ver.original_filename,
        mime_type=ver.mime_type,
        file_size_bytes=ver.file_size_bytes,
        sha256_checksum=ver.sha256_checksum,
        approval_status=ver.approval_status,
        uploaded_by=ver.uploaded_by,
        approved_by=ver.approved_by,
        approved_at=ver.approved_at,
        change_notes=ver.change_notes,
        created_at=ver.created_at,
    )


async def _enforce_pending_queue_cap(db: AsyncSession, session: AuthSessionData) -> None:
    """Limit total unreviewed new docs and pending revisions queued per standard uploader."""
    if session.role_type == "content_admin":
        return
    settings = get_settings()
    pending_count = (
        await db.execute(
            select(func.count(DocumentVersion.id)).where(
                DocumentVersion.tenant_id == session.tenant_id,
                DocumentVersion.uploaded_by == session.employee_id,
                DocumentVersion.approval_status == "pending",
            )
        )
    ).scalar_one()
    if pending_count >= settings.max_pending_uploads_per_user:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Pending approval queue cap ({settings.max_pending_uploads_per_user} files) "
                "reached. Wait for Content Admin review before uploading more."
            ),
        )


async def _reject_if_duplicate_checksum(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    sha256_checksum: str,
    storage_rel_path: str,
    storage_root: Path | None = None,
) -> None:
    """Block duplicate binaries within a tenant without disclosing restricted doc metadata."""
    existing = (
        await db.execute(
            select(DocumentVersion.id).where(
                DocumentVersion.tenant_id == session.tenant_id,
                DocumentVersion.sha256_checksum == sha256_checksum,
                DocumentVersion.approval_status != "rejected",
            )
        )
    ).first()
    if existing is not None:
        await delete_stored_file(storage_rel_path, storage_root=storage_root)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This exact file (matching SHA-256 checksum) already exists in your organization.",
        )


async def _supersede_active_versions(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    doc: Document,
    exclude_version_id: uuid.UUID,
    reason: str,
) -> list[uuid.UUID]:
    """Mark prior approved revisions superseded and purge their chunks and index metadata."""
    prior_versions = (
        await db.execute(
            select(DocumentVersion).where(
                DocumentVersion.tenant_id == session.tenant_id,
                DocumentVersion.document_id == doc.id,
                DocumentVersion.approval_status == "approved",
                DocumentVersion.id != exclude_version_id,
            )
        )
    ).scalars().all()

    superseded_ids: list[uuid.UUID] = []
    for old_ver in prior_versions:
        old_ver.approval_status = "superseded"
        superseded_ids.append(old_ver.id)
        await db.execute(
            delete(DocumentChunk).where(DocumentChunk.document_version_id == old_ver.id)
        )
        await db.execute(
            delete(KnowledgeMetadata).where(KnowledgeMetadata.document_version_id == old_ver.id)
        )
        db.add(
            ApprovalRecord(
                tenant_id=session.tenant_id,
                department_id=doc.department_id,
                target_type="document_version",
                target_id=old_ver.id,
                action="superseded",
                decided_by=session.employee_id,
                reason=reason,
            )
        )
    return superseded_ids


async def _fetch_doc_version_for_read(
    db: AsyncSession,
    session: AuthSessionData,
    document_id: uuid.UUID,
    version_id: uuid.UUID | None,
) -> tuple[Document, Department, DocumentVersion]:
    """Load an RLS-visible document, its department, and target revision or raise uniform 404."""
    row = (
        await db.execute(
            select(Document, Department)
            .join(Department, Department.id == Document.department_id)
            .where(
                Document.tenant_id == session.tenant_id,
                Document.id == document_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    doc, dept = row
    ver_stmt = select(DocumentVersion).where(
        DocumentVersion.tenant_id == session.tenant_id,
        DocumentVersion.document_id == doc.id,
    )
    if session.role_type != "content_admin":
        ver_stmt = ver_stmt.where(
            or_(
                DocumentVersion.approval_status == "approved",
                DocumentVersion.uploaded_by == session.employee_id,
            )
        )
    if version_id is not None:
        ver_stmt = ver_stmt.where(DocumentVersion.id == version_id)
    else:
        ver_stmt = ver_stmt.where(
            DocumentVersion.revision_number == doc.current_revision_number
        )

    version = (await db.execute(ver_stmt)).scalar_one_or_none()
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    return doc, dept, version


async def upload_document(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    file: UploadFile,
    title: str,
    doc_type: str = "other",
    department_id: uuid.UUID | None = None,
    scope_key: str | None = None,
    change_notes: str | None = None,
    storage_root: Path | None = None,
) -> DocumentUploadResponse:
    """Validate permissions, queue limits, and binary payload; store file and DB metadata."""
    clean_title = title.strip()
    if len(clean_title) < 2 or len(clean_title) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Document title must be between 2 and 255 characters.",
        )

    normalized_doc_type = doc_type.strip().lower()
    if normalized_doc_type not in ALLOWED_DOC_TYPES:
        allowed_list = ", ".join(sorted(ALLOWED_DOC_TYPES))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid doc_type '{doc_type}'. Allowed: {allowed_list}.",
        )

    clean_scope_key: str | None = None
    if scope_key is not None and scope_key.strip():
        clean_scope_key = scope_key.strip().lower()
        if not _SCOPE_KEY_RE.fullmatch(clean_scope_key):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="scope_key must be 3-120 lowercase alphanumeric chars, ':', '_', or '-'.",
            )

    if session.role_type == "content_admin":
        target_dept_id = department_id or session.active_department_id or session.department_id
        if target_dept_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Content Admins must specify a target department_id when uploading.",
            )
    else:
        if session.department_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Employees without an assigned home department cannot upload files.",
            )
        if department_id is not None and department_id != session.department_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Employees can only upload documents into their own home department.",
            )
        target_dept_id = session.department_id

    dept = (
        await db.execute(
            select(Department).where(
                Department.tenant_id == session.tenant_id,
                Department.id == target_dept_id,
                Department.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if dept is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target department not found or inactive.",
        )

    await _enforce_pending_queue_cap(db, session)

    doc_id = uuid.uuid4()
    stored = await save_tenant_file(
        upload=file,
        tenant_code=session.tenant_code,
        department_code=dept.code,
        document_id=doc_id,
        revision_number=1,
        storage_root=storage_root,
    )
    await _reject_if_duplicate_checksum(
        db,
        session,
        sha256_checksum=stored.sha256_checksum,
        storage_rel_path=stored.storage_rel_path,
        storage_root=storage_root,
    )

    is_direct_approve = session.role_type == "content_admin"
    initial_status = "approved" if is_direct_approve else "pending"
    approved_by = session.employee_id if is_direct_approve else None
    approved_at = datetime.now(UTC) if is_direct_approve else None
    clean_notes = change_notes.strip() if change_notes and change_notes.strip() else None

    try:
        doc = Document(
            id=doc_id,
            tenant_id=session.tenant_id,
            department_id=dept.id,
            title=clean_title,
            doc_type=normalized_doc_type,
            scope_key=clean_scope_key,
            current_revision_number=1,
            status=initial_status,
            uploaded_by=session.employee_id,
        )
        version = DocumentVersion(
            tenant_id=session.tenant_id,
            department_id=dept.id,
            document_id=doc_id,
            revision_number=1,
            storage_rel_path=stored.storage_rel_path,
            original_filename=stored.original_filename,
            mime_type=stored.mime_type,
            file_size_bytes=stored.file_size_bytes,
            sha256_checksum=stored.sha256_checksum,
            approval_status=initial_status,
            uploaded_by=session.employee_id,
            approved_by=approved_by,
            approved_at=approved_at,
            change_notes=clean_notes,
        )
        db.add(doc)
        db.add(version)
        await db.flush()

        if is_direct_approve:
            db.add(
                ApprovalRecord(
                    tenant_id=session.tenant_id,
                    department_id=dept.id,
                    target_type="document_version",
                    target_id=version.id,
                    action="approved",
                    decided_by=session.employee_id,
                    reason="Direct Content Admin upload",
                )
            )

        await _append_audit_log(
            db,
            session,
            action="document.uploaded",
            resource_type="document",
            resource_id=str(doc.id),
            details={
                "title": doc.title,
                "doc_type": doc.doc_type,
                "department_code": dept.code,
                "status": initial_status,
                "sha256_checksum": stored.sha256_checksum,
                "file_size_bytes": stored.file_size_bytes,
            },
        )
        await db.flush()
        await db.refresh(doc)
        await db.refresh(version)
    except Exception:
        await delete_stored_file(stored.storage_rel_path, storage_root=storage_root)
        raise

    return DocumentUploadResponse(
        document=_doc_to_response(doc, dept),
        version=_version_to_response(version),
    )


async def upload_revision(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    file: UploadFile,
    change_notes: str | None = None,
    storage_root: Path | None = None,
) -> RevisionActionResponse:
    """Attach a new immutable revision (pending for leads, auto-approved & indexed for admin)."""
    row = (
        await db.execute(
            select(Document, Department)
            .join(Department, Department.id == Document.department_id)
            .where(
                Document.tenant_id == session.tenant_id,
                Document.id == document_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    doc, dept = row
    if session.role_type != "content_admin" and doc.department_id != session.department_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    await _enforce_pending_queue_cap(db, session)

    max_rev = (
        await db.execute(
            select(func.coalesce(func.max(DocumentVersion.revision_number), 0)).where(
                DocumentVersion.tenant_id == session.tenant_id,
                DocumentVersion.document_id == doc.id,
            )
        )
    ).scalar_one()
    next_rev = int(max_rev) + 1

    stored = await save_tenant_file(
        upload=file,
        tenant_code=session.tenant_code,
        department_code=dept.code,
        document_id=doc.id,
        revision_number=next_rev,
        storage_root=storage_root,
    )
    await _reject_if_duplicate_checksum(
        db,
        session,
        sha256_checksum=stored.sha256_checksum,
        storage_rel_path=stored.storage_rel_path,
        storage_root=storage_root,
    )

    is_direct_approve = session.role_type == "content_admin"
    clean_notes = change_notes.strip() if change_notes and change_notes.strip() else None
    now = datetime.now(UTC)
    superseded_ids: list[uuid.UUID] = []
    index_result: DocumentIndexResponse | None = None

    try:
        version = DocumentVersion(
            tenant_id=session.tenant_id,
            department_id=dept.id,
            document_id=doc.id,
            revision_number=next_rev,
            storage_rel_path=stored.storage_rel_path,
            original_filename=stored.original_filename,
            mime_type=stored.mime_type,
            file_size_bytes=stored.file_size_bytes,
            sha256_checksum=stored.sha256_checksum,
            approval_status="approved" if is_direct_approve else "pending",
            uploaded_by=session.employee_id,
            approved_by=session.employee_id if is_direct_approve else None,
            approved_at=now if is_direct_approve else None,
            change_notes=clean_notes,
        )
        db.add(version)
        await db.flush()

        if is_direct_approve:
            superseded_ids = await _supersede_active_versions(
                db,
                session,
                doc=doc,
                exclude_version_id=version.id,
                reason=f"Superseded by revision {next_rev}",
            )
            doc.current_revision_number = next_rev
            doc.status = "approved"
            db.add(
                ApprovalRecord(
                    tenant_id=session.tenant_id,
                    department_id=dept.id,
                    target_type="document_version",
                    target_id=version.id,
                    action="approved",
                    decided_by=session.employee_id,
                    reason=clean_notes or f"Direct Content Admin revision {next_rev}",
                )
            )
            await db.flush()
            index_result = await index_document_version(
                db,
                session,
                document_id=doc.id,
                version_id=version.id,
                storage_root=storage_root,
            )

        await _append_audit_log(
            db,
            session,
            action="document_version.uploaded",
            resource_type="document_version",
            resource_id=str(version.id),
            details={
                "document_id": str(doc.id),
                "revision_number": next_rev,
                "status": version.approval_status,
                "sha256_checksum": stored.sha256_checksum,
                "superseded_count": len(superseded_ids),
            },
        )
        await db.flush()
        await db.refresh(doc)
        await db.refresh(version)
    except Exception:
        await delete_stored_file(stored.storage_rel_path, storage_root=storage_root)
        raise

    return RevisionActionResponse(
        document=_doc_to_response(doc, dept),
        version=_version_to_response(version),
        superseded_version_ids=superseded_ids,
        index_status=index_result.status if index_result else None,
        indexed_chunks=index_result.indexed_chunks if index_result else None,
    )


async def list_pending_revisions(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    department_id: uuid.UUID | None = None,
    limit: int = 100,
) -> list[PendingRevisionResponse]:
    """List pending documents and revisions oldest-first for Content Admin moderation."""
    stmt = (
        select(DocumentVersion, Document, Department)
        .join(Document, Document.id == DocumentVersion.document_id)
        .join(Department, Department.id == Document.department_id)
        .where(
            DocumentVersion.tenant_id == session.tenant_id,
            DocumentVersion.approval_status == "pending",
        )
        .order_by(DocumentVersion.created_at.asc())
        .limit(max(1, min(limit, 200)))
    )
    if department_id is not None:
        stmt = stmt.where(Document.department_id == department_id)

    rows = (await db.execute(stmt)).all()
    return [
        PendingRevisionResponse(
            document_id=doc.id,
            version_id=ver.id,
            department_id=dept.id,
            department_code=dept.code,
            department_name=dept.name,
            title=doc.title,
            doc_type=doc.doc_type,
            scope_key=doc.scope_key,
            revision_number=ver.revision_number,
            current_revision_number=doc.current_revision_number,
            document_status=doc.status,
            original_filename=ver.original_filename,
            mime_type=ver.mime_type,
            file_size_bytes=ver.file_size_bytes,
            sha256_checksum=ver.sha256_checksum,
            uploaded_by=ver.uploaded_by,
            change_notes=ver.change_notes,
            created_at=ver.created_at,
        )
        for ver, doc, dept in rows
    ]


async def approve_document_version(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    reason: str | None = None,
    storage_root: Path | None = None,
) -> RevisionActionResponse:
    """Approve a pending revision, supersede prior active versions, and index into pgvector."""
    doc, dept, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)
    if version.approval_status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only pending revisions can be approved (current: '{version.approval_status}').",
        )

    superseded_ids = await _supersede_active_versions(
        db,
        session,
        doc=doc,
        exclude_version_id=version.id,
        reason=f"Superseded by approved revision {version.revision_number}",
    )

    version.approval_status = "approved"
    version.approved_by = session.employee_id
    version.approved_at = datetime.now(UTC)
    doc.current_revision_number = version.revision_number
    doc.status = "approved"

    clean_reason = reason.strip() if reason and reason.strip() else "Approved for knowledge base"
    db.add(
        ApprovalRecord(
            tenant_id=session.tenant_id,
            department_id=doc.department_id,
            target_type="document_version",
            target_id=version.id,
            action="approved",
            decided_by=session.employee_id,
            reason=clean_reason,
        )
    )
    await db.flush()

    index_result = await index_document_version(
        db,
        session,
        document_id=doc.id,
        version_id=version.id,
        storage_root=storage_root,
    )
    await _append_audit_log(
        db,
        session,
        action="document_version.approved",
        resource_type="document_version",
        resource_id=str(version.id),
        details={
            "document_id": str(doc.id),
            "revision_number": version.revision_number,
            "reason": clean_reason,
            "superseded_count": len(superseded_ids),
            "index_status": index_result.status,
        },
    )
    await db.flush()
    await db.refresh(doc)
    await db.refresh(version)

    return RevisionActionResponse(
        document=_doc_to_response(doc, dept),
        version=_version_to_response(version),
        superseded_version_ids=superseded_ids,
        index_status=index_result.status,
        indexed_chunks=index_result.indexed_chunks,
    )


async def reject_document_version(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    reason: str,
) -> RevisionActionResponse:
    """Reject a pending revision while keeping any existing approved revision active."""
    doc, dept, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)
    if version.approval_status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only pending revisions can be rejected (current: '{version.approval_status}').",
        )

    clean_reason = reason.strip()
    version.approval_status = "rejected"
    version.approved_by = session.employee_id
    version.approved_at = datetime.now(UTC)

    approved_exists = (
        await db.execute(
            select(DocumentVersion.id).where(
                DocumentVersion.tenant_id == session.tenant_id,
                DocumentVersion.document_id == doc.id,
                DocumentVersion.approval_status == "approved",
            )
        )
    ).first()
    if approved_exists is None and doc.status == "pending":
        doc.status = "rejected"

    db.add(
        ApprovalRecord(
            tenant_id=session.tenant_id,
            department_id=doc.department_id,
            target_type="document_version",
            target_id=version.id,
            action="rejected",
            decided_by=session.employee_id,
            reason=clean_reason,
        )
    )
    await _append_audit_log(
        db,
        session,
        action="document_version.rejected",
        resource_type="document_version",
        resource_id=str(version.id),
        details={
            "document_id": str(doc.id),
            "revision_number": version.revision_number,
            "reason": clean_reason,
            "document_status": doc.status,
        },
    )
    await db.flush()
    await db.refresh(doc)
    await db.refresh(version)

    return RevisionActionResponse(
        document=_doc_to_response(doc, dept),
        version=_version_to_response(version),
    )


async def restore_document_version(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    reason: str | None = None,
    storage_root: Path | None = None,
) -> RevisionActionResponse:
    """Restore a superseded revision back to active approved status and re-index it."""
    doc, dept, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)
    if version.approval_status != "superseded":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Only superseded revisions can be restored "
                f"(current: '{version.approval_status}')."
            ),
        )

    superseded_ids = await _supersede_active_versions(
        db,
        session,
        doc=doc,
        exclude_version_id=version.id,
        reason=f"Replaced by restored revision {version.revision_number}",
    )

    version.approval_status = "approved"
    version.approved_by = session.employee_id
    version.approved_at = datetime.now(UTC)
    doc.current_revision_number = version.revision_number
    doc.status = "approved"

    clean_reason = (
        reason.strip() if reason and reason.strip() else f"Restored revision {version.revision_number}"
    )
    db.add(
        ApprovalRecord(
            tenant_id=session.tenant_id,
            department_id=doc.department_id,
            target_type="document_version",
            target_id=version.id,
            action="restored",
            decided_by=session.employee_id,
            reason=clean_reason,
        )
    )
    await db.flush()

    index_result = await index_document_version(
        db,
        session,
        document_id=doc.id,
        version_id=version.id,
        storage_root=storage_root,
    )
    await _append_audit_log(
        db,
        session,
        action="document_version.restored",
        resource_type="document_version",
        resource_id=str(version.id),
        details={
            "document_id": str(doc.id),
            "revision_number": version.revision_number,
            "reason": clean_reason,
            "superseded_count": len(superseded_ids),
            "index_status": index_result.status,
        },
    )
    await db.flush()
    await db.refresh(doc)
    await db.refresh(version)

    return RevisionActionResponse(
        document=_doc_to_response(doc, dept),
        version=_version_to_response(version),
        superseded_version_ids=superseded_ids,
        index_status=index_result.status,
        indexed_chunks=index_result.indexed_chunks,
    )

async def deactivate_document_version(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    reason: str | None = None,
) -> RevisionActionResponse:
    """Deactivate (supersede) an approved revision and purge its chunks from pgvector."""
    doc, dept, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)
    if version.approval_status != "approved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Only approved revisions can be deactivated "
                f"(current: '{version.approval_status}')."
            ),
        )

    clean_reason = (
        reason.strip() if reason and reason.strip() else "Deactivated via Content Admin Studio"
    )
    version.approval_status = "superseded"
    await db.execute(
        delete(DocumentChunk).where(DocumentChunk.document_version_id == version.id)
    )
    await db.execute(
        delete(KnowledgeMetadata).where(KnowledgeMetadata.document_version_id == version.id)
    )
    db.add(
        ApprovalRecord(
            tenant_id=session.tenant_id,
            department_id=doc.department_id,
            target_type="document_version",
            target_id=version.id,
            action="superseded",
            decided_by=session.employee_id,
            reason=clean_reason,
        )
    )

    # If the deactivated revision was the current one, fall back to the latest remaining approved revision.
    if doc.current_revision_number == version.revision_number:
        next_active = (
            await db.execute(
                select(DocumentVersion)
                .where(
                    DocumentVersion.tenant_id == session.tenant_id,
                    DocumentVersion.document_id == doc.id,
                    DocumentVersion.approval_status == "approved",
                    DocumentVersion.id != version.id,
                )
                .order_by(DocumentVersion.revision_number.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if next_active is not None:
            doc.current_revision_number = next_active.revision_number
            doc.status = "approved"
        else:
            doc.status = "archived"

    await _append_audit_log(
        db,
        session,
        action="document_version.deactivated",
        resource_type="document_version",
        resource_id=str(version.id),
        details={
            "document_id": str(doc.id),
            "revision_number": version.revision_number,
            "reason": clean_reason,
            "document_status": doc.status,
        },
    )
    await db.flush()
    await db.refresh(doc)
    await db.refresh(version)

    return RevisionActionResponse(
        document=_doc_to_response(doc, dept),
        version=_version_to_response(version),
    )

async def list_accessible_documents(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    department_id: uuid.UUID | None = None,
    doc_type: str | None = None,
    status_filter: str | None = None,
    scope_key: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[DocumentResponse]:
    """List documents visible to the caller under PostgreSQL Row-Level Security."""
    stmt = (
        select(Document, Department)
        .join(Department, Department.id == Document.department_id)
        .where(Document.tenant_id == session.tenant_id)
        .order_by(Document.updated_at.desc(), Document.created_at.desc())
        .limit(max(1, min(limit, 200)))
        .offset(max(0, offset))
    )
    if department_id is not None:
        stmt = stmt.where(Document.department_id == department_id)
    if doc_type is not None:
        stmt = stmt.where(Document.doc_type == doc_type.strip().lower())
    if status_filter is not None:
        stmt = stmt.where(Document.status == status_filter.strip().lower())
    if scope_key is not None:
        stmt = stmt.where(Document.scope_key == scope_key.strip().lower())

    rows = (await db.execute(stmt)).all()
    return [_doc_to_response(doc, dept) for doc, dept in rows]


async def get_document_detail(
    db: AsyncSession,
    session: AuthSessionData,
    document_id: uuid.UUID,
) -> DocumentDetailResponse:
    """Return document metadata and visible revisions, or uniform 404 if missing/unauthorized."""
    row = (
        await db.execute(
            select(Document, Department)
            .join(Department, Department.id == Document.department_id)
            .where(
                Document.tenant_id == session.tenant_id,
                Document.id == document_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    doc, dept = row
    ver_stmt = select(DocumentVersion).where(
        DocumentVersion.tenant_id == session.tenant_id,
        DocumentVersion.document_id == doc.id,
    )
    if session.role_type != "content_admin":
        ver_stmt = ver_stmt.where(
            or_(
                DocumentVersion.approval_status == "approved",
                DocumentVersion.uploaded_by == session.employee_id,
            )
        )
    versions = (
        await db.execute(ver_stmt.order_by(DocumentVersion.revision_number.desc()))
    ).scalars().all()

    base = _doc_to_response(doc, dept)
    return DocumentDetailResponse(
        **base.model_dump(),
        versions=[_version_to_response(v) for v in versions],
    )


async def _verify_download_permission(
    db: AsyncSession,
    session: AuthSessionData,
    doc: Document,
) -> None:
    """Confirm the caller holds download rights for the resolved document."""
    if session.role_type == "content_admin":
        return

    if doc.department_id == session.department_id:
        if not session.can_download:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your role does not permit downloading files.",
            )
        return

    for grant in session.cross_department_grants:
        if grant.target_department_id != doc.department_id:
            continue
        type_ok = not grant.allowed_doc_types or doc.doc_type in grant.allowed_doc_types
        if type_ok and grant.can_download:
            return

    if doc.scope_key and doc.scope_key in session.authorized_scope_keys:
        scoped_download = (
            await db.execute(
                select(ScopedAccessAssignment.can_download).where(
                    ScopedAccessAssignment.tenant_id == session.tenant_id,
                    ScopedAccessAssignment.scope_key == doc.scope_key,
                    or_(
                        ScopedAccessAssignment.employee_id == session.employee_id,
                        ScopedAccessAssignment.role_id == session.role_id,
                    ),
                )
            )
        ).scalars().all()
        if any(scoped_download):
            return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Your role does not permit downloading this document.",
    )


async def resolve_document_file_for_delivery(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
    inline_preview: bool = False,
    storage_root: Path | None = None,
) -> tuple[Path, DocumentVersion]:
    """Locate an RLS-authorized document revision on disk or raise uniform 404."""
    doc, _, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)
    if not inline_preview:
        await _verify_download_permission(db, session, doc)

    if inline_preview and version.mime_type not in INLINE_PREVIEW_MIMES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                f"Inline browser preview is not supported for '{version.mime_type}'. "
                "Use the download endpoint instead."
            ),
        )

    file_path = resolve_storage_path(version.storage_rel_path, storage_root=storage_root)
    if not file_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Stored file binary not found.",
        )

    return file_path, version


async def preview_document_chunks(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
    storage_root: Path | None = None,
) -> DocumentChunkPreviewResponse:
    """Extract and chunk an RLS-authorized document version without storing embeddings."""
    doc, dept, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)

    file_path = resolve_storage_path(version.storage_rel_path, storage_root=storage_root)
    if not file_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Stored file binary not found.",
        )

    chunks = await extract_and_chunk_file(
        file_path=file_path,
        mime_type=version.mime_type,
        tenant_id=doc.tenant_id,
        tenant_code=session.tenant_code,
        department_id=dept.id,
        department_code=dept.code,
        document_id=doc.id,
        document_version_id=version.id,
        revision_number=version.revision_number,
        title=doc.title,
        doc_type=doc.doc_type,
        scope_key=doc.scope_key,
        change_notes=version.change_notes,
    )

    return DocumentChunkPreviewResponse(
        document_id=doc.id,
        document_version_id=version.id,
        revision_number=version.revision_number,
        title=doc.title,
        doc_type=doc.doc_type,
        scope_key=doc.scope_key,
        total_chunks=len(chunks),
        chunks=[
            ExtractedChunkResponse(
                chunk_index=c.chunk_index,
                content=c.content,
                char_count=c.char_count,
                metadata=c.metadata,
            )
            for c in chunks
        ],
    )


async def index_document_version(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
    storage_root: Path | None = None,
) -> DocumentIndexResponse:
    """Idempotently extract, embed, and store an approved document version in pgvector."""
    doc, dept, version = await _fetch_doc_version_for_read(db, session, document_id, version_id)
    if doc.status != "approved" or version.approval_status != "approved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only approved document revisions can be indexed into the knowledge base.",
        )

    file_path = resolve_storage_path(version.storage_rel_path, storage_root=storage_root)
    if not file_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Stored file binary not found.",
        )

    settings = get_settings()
    chunks = await extract_and_chunk_file(
        file_path=file_path,
        mime_type=version.mime_type,
        tenant_id=doc.tenant_id,
        tenant_code=session.tenant_code,
        department_id=dept.id,
        department_code=dept.code,
        document_id=doc.id,
        document_version_id=version.id,
        revision_number=version.revision_number,
        title=doc.title,
        doc_type=doc.doc_type,
        scope_key=doc.scope_key,
        change_notes=version.change_notes,
    )

    await db.execute(delete(DocumentChunk).where(DocumentChunk.document_version_id == version.id))
    indexed_at = datetime.now(UTC)

    if chunks:
        vectors = await embed_texts([c.content for c in chunks])
        db.add_all(
            [
                DocumentChunk(
                    tenant_id=doc.tenant_id,
                    department_id=doc.department_id,
                    document_id=doc.id,
                    document_version_id=version.id,
                    chunk_index=c.chunk_index,
                    content=c.content,
                    chunk_metadata=c.metadata,
                    embedding=vec,
                )
                for c, vec in zip(chunks, vectors, strict=True)
            ]
        )
        index_status = "indexed"
    else:
        logger.warning(
            "Skipped embedding for document=%s rev=%s (no selectable text extracted).",
            doc.id,
            version.revision_number,
        )
        index_status = "skipped_no_text"

    meta = (
        await db.execute(
            select(KnowledgeMetadata).where(
                KnowledgeMetadata.document_version_id == version.id
            )
        )
    ).scalar_one_or_none()
    if meta is None:
        db.add(
            KnowledgeMetadata(
                tenant_id=doc.tenant_id,
                department_id=doc.department_id,
                document_version_id=version.id,
                qdrant_collection=PGVECTOR_COLLECTION_NAME,
                chunk_count=len(chunks),
                embedding_model=settings.embedding_model_name,
                indexed_at=indexed_at,
            )
        )
    else:
        meta.qdrant_collection = PGVECTOR_COLLECTION_NAME
        meta.chunk_count = len(chunks)
        meta.embedding_model = settings.embedding_model_name
        meta.indexed_at = indexed_at

    await _append_audit_log(
        db,
        session,
        action="document.indexed",
        resource_type="document",
        resource_id=str(doc.id),
        details={
            "document_version_id": str(version.id),
            "revision_number": version.revision_number,
            "status": index_status,
            "chunk_count": len(chunks),
            "embedding_model": settings.embedding_model_name,
        },
    )
    await db.flush()

    return DocumentIndexResponse(
        document_id=doc.id,
        document_version_id=version.id,
        revision_number=version.revision_number,
        status=index_status,
        indexed_chunks=len(chunks),
        embedding_model=settings.embedding_model_name,
        indexed_at=indexed_at,
    )


def _is_chunk_searchable(
    session: AuthSessionData,
    doc: Document,
    searchable_scope_keys: set[str],
) -> bool:
    """Confirm cross-department or scoped grants permit RAG search on the resolved document."""
    if session.role_type == "content_admin":
        return True
    if doc.department_id == session.department_id:
        return True
    if doc.scope_key == COMPANY_WIDE_SCOPE_KEY:
        return True
    for grant in session.cross_department_grants:
        if grant.target_department_id != doc.department_id:
            continue
        type_ok = not grant.allowed_doc_types or doc.doc_type in grant.allowed_doc_types
        if type_ok and grant.can_search_rag:
            return True
    return bool(doc.scope_key and doc.scope_key in searchable_scope_keys)


def _build_lexical_or_query(raw_query: str, *, max_terms: int = 24) -> str:
    """Convert raw user text into a safe, deduplicated OR-joined tsquery string."""
    tokens: list[str] = []
    seen: set[str] = set()
    for token in _LEXICAL_TOKEN_RE.findall(raw_query.lower()):
        if len(token) < 2 and not token.isdigit():
            continue
        if token in _LEXICAL_STOP_WORDS or token in seen:
            continue
        seen.add(token)
        tokens.append(token)
        if len(tokens) >= max_terms:
            break
    return " | ".join(tokens)


def _apply_search_filters(
    stmt,
    session: AuthSessionData,
    payload: DocumentSearchRequest,
):
    """Apply tenant, approval, current-revision, and optional caller filters."""
    stmt = (
        stmt.join(Document, Document.id == DocumentChunk.document_id)
        .join(
            DocumentVersion,
            (DocumentVersion.id == DocumentChunk.document_version_id)
            & (DocumentVersion.revision_number == Document.current_revision_number),
        )
        .join(Department, Department.id == Document.department_id)
        .where(
            DocumentChunk.tenant_id == session.tenant_id,
            Document.status == "approved",
            DocumentVersion.approval_status == "approved",
        )
    )
    if payload.department_id is not None:
        stmt = stmt.where(Document.department_id == payload.department_id)
    if payload.doc_type is not None:
        stmt = stmt.where(Document.doc_type == payload.doc_type.strip().lower())
    if payload.scope_key is not None:
        stmt = stmt.where(Document.scope_key == payload.scope_key.strip().lower())
    return stmt


def _build_search_hit(
    chunk: DocumentChunk,
    doc: Document,
    dept: Department,
    rev_num: int,
    *,
    similarity_score: float,
    keyword_score: float = 0.0,
    rrf_score: float = 0.0,
    match_source: MatchSource = "semantic",
) -> DocumentSearchHit:
    return DocumentSearchHit(
        chunk_id=chunk.id,
        document_id=doc.id,
        document_version_id=chunk.document_version_id,
        revision_number=rev_num,
        department_id=dept.id,
        department_code=dept.code,
        department_name=dept.name,
        title=doc.title,
        doc_type=doc.doc_type,
        scope_key=doc.scope_key,
        chunk_index=chunk.chunk_index,
        content=chunk.content,
        similarity_score=similarity_score,
        keyword_score=keyword_score,
        rrf_score=rrf_score,
        match_source=match_source,
        metadata=dict(chunk.chunk_metadata or {}),
    )


def _fuse_rrf_hits(
    semantic_hits: list[DocumentSearchHit],
    keyword_hits: list[DocumentSearchHit],
    *,
    top_k: int,
    rrf_k: int = RRF_K,
) -> list[DocumentSearchHit]:
    """Merge ranked semantic and lexical hit lists via Reciprocal Rank Fusion."""
    merged: dict[uuid.UUID, DocumentSearchHit] = {}
    scores: dict[uuid.UUID, float] = {}
    sources: dict[uuid.UUID, MatchSource] = {}

    for rank, hit in enumerate(semantic_hits, start=1):
        merged[hit.chunk_id] = hit
        scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (rrf_k + rank)
        sources[hit.chunk_id] = "semantic"

    for rank, hit in enumerate(keyword_hits, start=1):
        cid = hit.chunk_id
        if cid in merged:
            merged[cid] = merged[cid].model_copy(update={"keyword_score": hit.keyword_score})
            sources[cid] = "hybrid"
        else:
            merged[cid] = hit
            sources[cid] = "keyword"
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank)

    ordered_ids = sorted(
        scores.keys(),
        key=lambda cid: (
            -scores[cid],
            -merged[cid].similarity_score,
            -merged[cid].keyword_score,
        ),
    )
    return [
        merged[cid].model_copy(
            update={
                "rrf_score": round(scores[cid], 6),
                "match_source": sources[cid],
            }
        )
        for cid in ordered_ids[:top_k]
    ]


async def search_approved_chunks(
    db: AsyncSession,
    session: AuthSessionData,
    payload: DocumentSearchRequest,
) -> DocumentSearchResponse:
    """Run hybrid (pgvector + tsvector/RRF), semantic, or keyword search under caller RLS."""
    clean_query = payload.query.strip()
    mode = payload.search_mode

    searchable_scope_keys: set[str] = set()
    if session.role_type == "employee" and session.authorized_scope_keys:
        scope_rows = (
            await db.execute(
                select(ScopedAccessAssignment.scope_key).where(
                    ScopedAccessAssignment.tenant_id == session.tenant_id,
                    ScopedAccessAssignment.can_search_rag.is_(True),
                    or_(
                        ScopedAccessAssignment.employee_id == session.employee_id,
                        ScopedAccessAssignment.role_id == session.role_id,
                    ),
                )
            )
        ).scalars().all()
        searchable_scope_keys = set(scope_rows)

    candidate_limit = min(max(payload.top_k * 4, 20), 80)
    query_vec: list[float] | None = None
    semantic_hits: list[DocumentSearchHit] = []
    keyword_hits: list[DocumentSearchHit] = []

    if mode in {"hybrid", "semantic"}:
        query_vec = (await embed_texts([clean_query]))[0]
        distance = DocumentChunk.embedding.cosine_distance(query_vec)
        sem_stmt = (
            _apply_search_filters(
                select(
                    DocumentChunk,
                    Document,
                    Department,
                    DocumentVersion.revision_number,
                    distance.label("distance"),
                ),
                session,
                payload,
            )
            .order_by(distance.asc())
            .limit(candidate_limit)
        )
        sem_rows = (await db.execute(sem_stmt)).all()
        for chunk, doc, dept, rev_num, dist in sem_rows:
            if not _is_chunk_searchable(session, doc, searchable_scope_keys):
                continue
            similarity = round(max(0.0, min(1.0, 1.0 - float(dist))), 4)
            semantic_hits.append(
                _build_search_hit(
                    chunk,
                    doc,
                    dept,
                    rev_num,
                    similarity_score=similarity,
                    match_source="semantic",
                )
            )
            if len(semantic_hits) >= candidate_limit:
                break

    if mode in {"hybrid", "keyword"}:
        or_query = _build_lexical_or_query(clean_query)
        if or_query:
            strict_q = func.websearch_to_tsquery("english", clean_query)
            broad_q = func.to_tsquery("english", or_query)
            # Flag 32 applies length normalization (rank / (rank + 1)) for BM25-like damping.
            lexical_rank = (
                func.ts_rank_cd(DocumentChunk.content_tsv, strict_q, 32) * 2.0
                + func.ts_rank_cd(DocumentChunk.content_tsv, broad_q, 32)
            )
            if query_vec is not None:
                kw_distance = DocumentChunk.embedding.cosine_distance(query_vec)
                kw_stmt = (
                    _apply_search_filters(
                        select(
                            DocumentChunk,
                            Document,
                            Department,
                            DocumentVersion.revision_number,
                            lexical_rank.label("kw_score"),
                            kw_distance.label("distance"),
                        ),
                        session,
                        payload,
                    )
                    .where(DocumentChunk.content_tsv.op("@@")(broad_q))
                    .order_by(lexical_rank.desc(), kw_distance.asc())
                    .limit(candidate_limit)
                )
                kw_rows = (await db.execute(kw_stmt)).all()
                for chunk, doc, dept, rev_num, kw_score, dist in kw_rows:
                    if not _is_chunk_searchable(session, doc, searchable_scope_keys):
                        continue
                    similarity = round(max(0.0, min(1.0, 1.0 - float(dist))), 4)
                    keyword_hits.append(
                        _build_search_hit(
                            chunk,
                            doc,
                            dept,
                            rev_num,
                            similarity_score=similarity,
                            keyword_score=round(max(0.0, float(kw_score)), 4),
                            match_source="keyword",
                        )
                    )
                    if len(keyword_hits) >= candidate_limit:
                        break
            else:
                kw_stmt = (
                    _apply_search_filters(
                        select(
                            DocumentChunk,
                            Document,
                            Department,
                            DocumentVersion.revision_number,
                            lexical_rank.label("kw_score"),
                        ),
                        session,
                        payload,
                    )
                    .where(DocumentChunk.content_tsv.op("@@")(broad_q))
                    .order_by(lexical_rank.desc())
                    .limit(candidate_limit)
                )
                kw_rows = (await db.execute(kw_stmt)).all()
                for chunk, doc, dept, rev_num, kw_score in kw_rows:
                    if not _is_chunk_searchable(session, doc, searchable_scope_keys):
                        continue
                    keyword_hits.append(
                        _build_search_hit(
                            chunk,
                            doc,
                            dept,
                            rev_num,
                            similarity_score=0.0,
                            keyword_score=round(max(0.0, float(kw_score)), 4),
                            match_source="keyword",
                        )
                    )
                    if len(keyword_hits) >= candidate_limit:
                        break

    if mode == "semantic":
        final_hits = semantic_hits[: payload.top_k]
    elif mode == "keyword":
        final_hits = keyword_hits[: payload.top_k]
    else:
        final_hits = _fuse_rrf_hits(semantic_hits, keyword_hits, top_k=payload.top_k)

    return DocumentSearchResponse(
        query=payload.query,
        search_mode=mode,
        total_hits=len(final_hits),
        hits=final_hits,
    )


async def update_document_scope_key(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    document_id: uuid.UUID,
    scope_key: str | None,
) -> DocumentResponse:
    """Update a document's scope_key (or clear it to None) and sync chunk_metadata in pgvector."""
    clean_scope_key: str | None = None
    if scope_key is not None and scope_key.strip():
        clean_scope_key = scope_key.strip().lower()
        if not _SCOPE_KEY_RE.fullmatch(clean_scope_key):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="scope_key must be 3-120 lowercase alphanumeric chars, ':', '_', or '-'.",
            )

    row = (
        await db.execute(
            select(Document, Department)
            .join(Department, Department.id == Document.department_id)
            .where(
                Document.tenant_id == session.tenant_id,
                Document.id == document_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    doc, dept = row
    is_admin = session.role_type == "content_admin"
    is_uploader = doc.uploaded_by == session.employee_id

    if doc.status == "pending":
        if not (is_admin or is_uploader):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the uploader or a Content Admin can edit scope_key while pending.",
            )
    elif not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a Content Admin can edit scope_key after a document is approved.",
        )

    old_scope_key = doc.scope_key
    doc.scope_key = clean_scope_key

    # Sync chunk_metadata JSONB for already-indexed chunks (no re-embedding needed).
    await db.execute(
        text(
            """
            UPDATE knowledge_admin_schema.document_chunks
            SET chunk_metadata = jsonb_set(
                COALESCE(chunk_metadata, '{}'::jsonb),
                '{scope_key}',
                CAST(:scope_json AS jsonb),
                true
            )
            WHERE tenant_id = :tenant_id
              AND document_id = :document_id
            """
        ),
        {
            "scope_json": json.dumps(clean_scope_key),
            "tenant_id": session.tenant_id,
            "document_id": doc.id,
        },
    )

    await _append_audit_log(
        db,
        session,
        action="document.scope_key_updated",
        resource_type="document",
        resource_id=str(doc.id),
        details={
            "old_scope_key": old_scope_key,
            "new_scope_key": clean_scope_key,
            "document_status": doc.status,
        },
    )
    await db.flush()
    await db.refresh(doc)
    return _doc_to_response(doc, dept)