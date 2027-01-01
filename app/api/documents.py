import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import FileResponse

from app.auth.rbac import (
    CurrentSession,
    ScopedDbSession,
    forbid_super_admin,
    require_permission,
)
from app.auth.session_store import AuthSessionData
from app.schemas.documents import (
    DocumentChunkPreviewResponse,
    DocumentDetailResponse,
    DocumentIndexResponse,
    DocumentResponse,
    DocumentScopeUpdateRequest,
    DocumentSearchRequest,
    DocumentSearchResponse,
    DocumentUploadResponse,
    PendingRevisionResponse,
    RevisionActionResponse,
    RevisionDecisionRequest,
    RevisionRejectRequest,
)
from app.services import document_service

router = APIRouter(
    prefix="/api/documents",
    tags=["Documents & Storage"],
    dependencies=[Depends(forbid_super_admin)],
)

UploadSession = Annotated[AuthSessionData, Depends(require_permission("documents:upload"))]
DownloadSession = Annotated[AuthSessionData, Depends(require_permission("documents:download"))]
ManageDocsSession = Annotated[AuthSessionData, Depends(require_permission("documents:manage"))]


@router.post(
    "/upload",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_upload_document(
    session: UploadSession,
    db: ScopedDbSession,
    file: Annotated[UploadFile, File(...)],
    title: Annotated[str, Form(...)],
    doc_type: Annotated[str, Form()] = "other",
    department_id: Annotated[uuid.UUID | None, Form()] = None,
    scope_key: Annotated[str | None, Form()] = None,
    change_notes: Annotated[str | None, Form()] = None,
) -> DocumentUploadResponse:
    """Upload a document into tenant-isolated storage (pending for leads, approved for admin)."""
    return await document_service.upload_document(
        db,
        session,
        file=file,
        title=title,
        doc_type=doc_type,
        department_id=department_id,
        scope_key=scope_key,
        change_notes=change_notes,
    )


@router.post("/search", response_model=DocumentSearchResponse)
async def post_search_documents(
    payload: DocumentSearchRequest,
    session: CurrentSession,
    db: ScopedDbSession,
) -> DocumentSearchResponse:
    """Search approved document chunks visible to the caller via pgvector cosine similarity."""
    return await document_service.search_approved_chunks(db, session, payload)


@router.get("/pending", response_model=list[PendingRevisionResponse])
async def get_pending_revisions(
    session: ManageDocsSession,
    db: ScopedDbSession,
    department_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[PendingRevisionResponse]:
    """List pending new documents and revisions awaiting Content Admin review."""
    return await document_service.list_pending_revisions(
        db,
        session,
        department_id=department_id,
        limit=limit,
    )


@router.get("", response_model=list[DocumentResponse])
async def get_documents(
    session: CurrentSession,
    db: ScopedDbSession,
    department_id: uuid.UUID | None = None,
    doc_type: str | None = None,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    scope_key: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DocumentResponse]:
    """List documents visible to the authenticated user under PostgreSQL RLS."""
    return await document_service.list_accessible_documents(
        db,
        session,
        department_id=department_id,
        doc_type=doc_type,
        status_filter=status_filter,
        scope_key=scope_key,
        limit=limit,
        offset=offset,
    )


@router.get("/{document_id}", response_model=DocumentDetailResponse)
async def get_document_by_id(
    document_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
) -> DocumentDetailResponse:
    """Return document metadata and visible revisions, or uniform 404 if missing/unauthorized."""
    return await document_service.get_document_detail(db, session, document_id)


@router.patch("/{document_id}/scope", response_model=DocumentResponse)
async def patch_document_scope(
    document_id: uuid.UUID,
    payload: DocumentScopeUpdateRequest,
    session: CurrentSession,
    db: ScopedDbSession,
) -> DocumentResponse:
    """Update a document's scope_key (pending: uploader or admin; approved: admin only)."""
    return await document_service.update_document_scope_key(
        db,
        session,
        document_id=document_id,
        scope_key=payload.scope_key,
    )


@router.post(
    "/{document_id}/revisions",
    response_model=RevisionActionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_upload_revision(
    document_id: uuid.UUID,
    session: UploadSession,
    db: ScopedDbSession,
    file: Annotated[UploadFile, File(...)],
    change_notes: Annotated[str | None, Form()] = None,
) -> RevisionActionResponse:
    """Upload a new revision (pending for leads, auto-approved and indexed for Content Admin)."""
    return await document_service.upload_revision(
        db,
        session,
        document_id=document_id,
        file=file,
        change_notes=change_notes,
    )


@router.post(
    "/{document_id}/versions/{version_id}/approve",
    response_model=RevisionActionResponse,
)
async def post_approve_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    session: ManageDocsSession,
    db: ScopedDbSession,
    payload: RevisionDecisionRequest | None = None,
) -> RevisionActionResponse:
    """Approve a pending revision, supersede prior versions, and index into pgvector."""
    reason = payload.reason if payload is not None else None
    return await document_service.approve_document_version(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
        reason=reason,
    )


@router.post(
    "/{document_id}/versions/{version_id}/reject",
    response_model=RevisionActionResponse,
)
async def post_reject_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    payload: RevisionRejectRequest,
    session: ManageDocsSession,
    db: ScopedDbSession,
) -> RevisionActionResponse:
    """Reject a pending revision with a required rationale (Content Admin)."""
    return await document_service.reject_document_version(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
        reason=payload.reason,
    )


@router.post(
    "/{document_id}/versions/{version_id}/restore",
    response_model=RevisionActionResponse,
)
async def post_restore_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    session: ManageDocsSession,
    db: ScopedDbSession,
    payload: RevisionDecisionRequest | None = None,
) -> RevisionActionResponse:
    """Restore a superseded revision back to active approved status and re-index it."""
    reason = payload.reason if payload is not None else None
    return await document_service.restore_document_version(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
        reason=reason,
    )

@router.post(
    "/{document_id}/versions/{version_id}/deactivate",
    response_model=RevisionActionResponse,
)
async def post_deactivate_version(
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    session: ManageDocsSession,
    db: ScopedDbSession,
    payload: RevisionDecisionRequest | None = None,
) -> RevisionActionResponse:
    """Deactivate an approved revision (mark superseded) and remove its pgvector chunks."""
    reason = payload.reason if payload is not None else None
    return await document_service.deactivate_document_version(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
        reason=reason,
    )

@router.get("/{document_id}/chunks/preview", response_model=DocumentChunkPreviewResponse)
async def get_document_chunks_preview(
    document_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
    version_id: uuid.UUID | None = None,
) -> DocumentChunkPreviewResponse:
    """Extract and chunk an accessible document revision for view-only or download roles."""
    return await document_service.preview_document_chunks(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
    )


@router.post("/{document_id}/index", response_model=DocumentIndexResponse)
async def post_index_document(
    document_id: uuid.UUID,
    session: ManageDocsSession,
    db: ScopedDbSession,
    version_id: uuid.UUID | None = None,
) -> DocumentIndexResponse:
    """Extract, embed, and index an approved document revision into pgvector (Content Admin)."""
    return await document_service.index_document_version(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
    )


@router.get("/{document_id}/download")
async def download_document(
    document_id: uuid.UUID,
    session: DownloadSession,
    db: ScopedDbSession,
    version_id: uuid.UUID | None = None,
) -> FileResponse:
    """Stream an authorized document revision as a file attachment."""
    file_path, version = await document_service.resolve_document_file_for_delivery(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
        inline_preview=False,
    )
    return FileResponse(
        path=file_path,
        media_type=version.mime_type,
        filename=version.original_filename,
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/{document_id}/preview")
async def preview_document(
    document_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
    version_id: uuid.UUID | None = None,
) -> FileResponse:
    """Stream a browser-previewable PDF, image, or text file inline for authorized users."""
    file_path, version = await document_service.resolve_document_file_for_delivery(
        db,
        session,
        document_id=document_id,
        version_id=version_id,
        inline_preview=True,
    )
    return FileResponse(
        path=file_path,
        media_type=version.mime_type,
        filename=version.original_filename,
        content_disposition_type="inline",
        headers={"X-Content-Type-Options": "nosniff"},
    )