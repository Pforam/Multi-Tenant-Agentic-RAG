import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.auth.rbac import (
    CurrentSession,
    ScopedDbSession,
    forbid_super_admin,
    require_permission,
)
from app.auth.session_store import AuthSessionData
from app.schemas.drawings import (
    AnnotationStatus,
    DrawingAnnotationCreateRequest,
    DrawingAnnotationResponse,
    DrawingAnnotationUpdateRequest,
    DrawingAssetResponse,
    DrawingSuggestNotesRequest,
    DrawingSuggestNotesResponse,
)
from app.services import drawing_service

router = APIRouter(
    prefix="/api/drawings",
    tags=["Drawings & Annotations"],
    dependencies=[Depends(forbid_super_admin)],
)

# Reuse documents:upload so read-only roles cannot mutate pins via direct API calls.
AnnotateSession = Annotated[AuthSessionData, Depends(require_permission("documents:upload"))]


@router.get("/assets", response_model=list[DrawingAssetResponse])
async def get_drawing_assets(
    session: CurrentSession,
    db: ScopedDbSession,
    department_id: uuid.UUID | None = None,
    doc_type: str | None = None,
    only_images: bool = False,
    include_all_revisions: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DrawingAssetResponse]:
    """List RLS-authorized image and PDF blueprint assets with dimensions and annotation counts."""
    return await drawing_service.list_visual_assets(
        db,
        session,
        department_id=department_id,
        doc_type=doc_type,
        only_images=only_images,
        include_all_revisions=include_all_revisions,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/versions/{version_id}/asset",
    response_model=DrawingAssetResponse,
)
async def get_drawing_asset_by_version(
    version_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
) -> DrawingAssetResponse:
    """Return metadata and dimensions for one authorized blueprint/image version."""
    return await drawing_service.get_visual_asset_detail(
        db,
        session,
        document_version_id=version_id,
    )


@router.get(
    "/versions/{version_id}/annotations",
    response_model=list[DrawingAnnotationResponse],
)
async def get_version_annotations(
    version_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
    page_number: Annotated[int | None, Query(ge=1)] = None,
    status_filter: Annotated[AnnotationStatus | None, Query(alias="status")] = None,
) -> list[DrawingAnnotationResponse]:
    """List annotations attached to an authorized document version ordered oldest-first."""
    return await drawing_service.list_annotations(
        db,
        session,
        document_version_id=version_id,
        page_number=page_number,
        status_filter=status_filter,
    )


@router.post(
    "/versions/{version_id}/annotations",
    response_model=DrawingAnnotationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_create_annotation(
    version_id: uuid.UUID,
    payload: DrawingAnnotationCreateRequest,
    session: AnnotateSession,
    db: ScopedDbSession,
) -> DrawingAnnotationResponse:
    """Attach a non-destructive JSONB annotation overlay to an authorized document version."""
    return await drawing_service.create_annotation(
        db,
        session,
        document_version_id=version_id,
        payload=payload,
    )


@router.get(
    "/annotations/{annotation_id}",
    response_model=DrawingAnnotationResponse,
)
async def get_annotation_by_id(
    annotation_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
) -> DrawingAnnotationResponse:
    """Return one RLS-visible annotation or uniform 404."""
    return await drawing_service.get_annotation_by_id(
        db,
        session,
        annotation_id=annotation_id,
    )


@router.patch(
    "/annotations/{annotation_id}",
    response_model=DrawingAnnotationResponse,
)
async def patch_update_annotation(
    annotation_id: uuid.UUID,
    payload: DrawingAnnotationUpdateRequest,
    session: AnnotateSession,
    db: ScopedDbSession,
) -> DrawingAnnotationResponse:
    """Update an annotation (allowed strictly for the creator or a Content Admin)."""
    return await drawing_service.update_annotation(
        db,
        session,
        annotation_id=annotation_id,
        payload=payload,
    )


@router.delete(
    "/annotations/{annotation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_annotation(
    annotation_id: uuid.UUID,
    session: AnnotateSession,
    db: ScopedDbSession,
) -> None:
    """Delete an annotation (allowed strictly for the creator or a Content Admin)."""
    await drawing_service.delete_annotation(
        db,
        session,
        annotation_id=annotation_id,
    )


@router.post(
    "/versions/{version_id}/suggest-notes",
    response_model=DrawingSuggestNotesResponse,
)
async def post_suggest_drawing_notes(
    version_id: uuid.UUID,
    payload: DrawingSuggestNotesRequest,
    session: AnnotateSession,
    db: ScopedDbSession,
) -> DrawingSuggestNotesResponse:
    """Use the tenant's BYOK Claude key to suggest preview-only callout notes for a drawing."""
    return await drawing_service.suggest_drawing_notes(
        db,
        session,
        document_version_id=version_id,
        payload=payload,
    )


@router.get("/versions/{version_id}/overlay.svg")
async def get_version_overlay_svg(
    version_id: uuid.UUID,
    session: CurrentSession,
    db: ScopedDbSession,
    page_number: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    """Render and download an XSS-escaped non-destructive SVG overlay for one drawing page."""
    svg_bytes, filename = await drawing_service.build_svg_overlay(
        db,
        session,
        document_version_id=version_id,
        page_number=page_number,
    )
    return Response(
        content=svg_bytes,
        media_type="image/svg+xml",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )