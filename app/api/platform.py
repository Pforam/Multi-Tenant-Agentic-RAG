import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.auth.password import generate_one_time_code, hash_one_time_code
from app.auth.rbac import CurrentSession
from app.auth.session_store import (
    PLATFORM_SENTINEL_ID,
    AuthSessionData,
    revoke_all_user_sessions,
)

router = APIRouter(prefix="/api/platform", tags=["Platform Operator (Super Admin)"])


def require_platform_operator(current_session: CurrentSession) -> AuthSessionData:
    """Allow only the single Platform Operator session (reject any tenant-bound session)."""
    has_permission = "platform:manage_tenants" in current_session.effective_permissions()
    is_platform_identity = (
        current_session.role_type == "super_admin"
        and current_session.tenant_id == PLATFORM_SENTINEL_ID
    )
    if not (has_permission and is_platform_identity):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the Platform Operator can access tenant management routes.",
        )
    return current_session


PlatformAdminSession = Annotated[AuthSessionData, Depends(require_platform_operator)]


class TenantSummaryResponse(BaseModel):
    """High-level tenant row visible to the Platform Operator (no tenant content)."""

    id: uuid.UUID
    code: str
    name: str
    is_active: bool
    employee_count: int
    active_employee_count: int


class ContentAdminBrief(BaseModel):
    """Starter Content Admin metadata returned on provisioning or reset-code issuance."""

    id: uuid.UUID
    employee_code: str
    full_name: str
    email: str


class TenantCreateRequest(BaseModel):
    """Create a new tenant company along with its first Content Admin."""

    code: str = Field(..., min_length=2, max_length=32, pattern=r"^[A-Z0-9_-]+$")
    name: str = Field(..., min_length=2, max_length=255)
    admin_employee_code: str = Field(..., min_length=2, max_length=64, pattern=r"^[A-Z0-9_-]+$")
    admin_full_name: str = Field(..., min_length=2, max_length=200)
    admin_email: str = Field(
        ..., min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    )
    activation_ttl_hours: int = Field(default=48, ge=1, le=168)


class TenantCreateResponse(TenantSummaryResponse):
    """Returned once when a tenant is created with its first Content Admin's one-time code."""

    content_admin: ContentAdminBrief
    activation_code: str
    activation_expires_at: datetime


class ContentAdminResetRequest(BaseModel):
    """Optional TTL override when resetting a locked-out Content Admin."""

    activation_ttl_hours: int = Field(default=24, ge=1, le=168)


class ContentAdminResetResponse(BaseModel):
    """Returned once when issuing a lockout-recovery reset code to a tenant's Content Admin."""

    tenant_id: uuid.UUID
    tenant_code: str
    tenant_name: str
    content_admin: ContentAdminBrief
    activation_code: str
    activation_expires_at: datetime


class TenantStatusUpdateRequest(BaseModel):
    """Activate or deactivate a tenant."""

    is_active: bool


@router.get("/tenants", response_model=list[TenantSummaryResponse])
async def list_tenants(
    request: Request,
    _: PlatformAdminSession,
) -> list[TenantSummaryResponse]:
    """List all tenants with total and active employee counts."""
    async with request.app.state.db_session_factory() as db, db.begin():
        rows = (
            await db.execute(text("SELECT * FROM org_admin_schema.platform_list_tenants()"))
        ).mappings().all()
    return [TenantSummaryResponse(**row) for row in rows]


@router.post(
    "/tenants",
    response_model=TenantCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_tenant(
    payload: TenantCreateRequest,
    request: Request,
    _: PlatformAdminSession,
) -> TenantCreateResponse:
    """Create a new active tenant company and provision its first Content Admin with an OTP."""
    tenant_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    plain_code = generate_one_time_code()
    code_hash = await asyncio.to_thread(hash_one_time_code, plain_code)
    expires_at = datetime.now(UTC) + timedelta(hours=payload.activation_ttl_hours)

    try:
        async with request.app.state.db_session_factory() as db, db.begin():
            row = (
                await db.execute(
                    text(
                        "SELECT * FROM org_admin_schema.platform_create_tenant_with_admin("
                        ":tenant_id, :tenant_code, :tenant_name, "
                        ":admin_id, :admin_code, :admin_full_name, :admin_email, "
                        ":code_hash, :expires_at)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "tenant_code": payload.code,
                        "tenant_name": payload.name.strip(),
                        "admin_id": admin_id,
                        "admin_code": payload.admin_employee_code,
                        "admin_full_name": payload.admin_full_name.strip(),
                        "admin_email": payload.admin_email.strip().lower(),
                        "code_hash": code_hash,
                        "expires_at": expires_at,
                    },
                )
            ).mappings().one()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Tenant code '{payload.code}' or admin email/code already exists.",
        ) from exc

    return TenantCreateResponse(
        id=row["tenant_id"],
        code=row["tenant_code"],
        name=row["tenant_name"],
        is_active=row["is_active"],
        employee_count=row["employee_count"],
        active_employee_count=row["active_employee_count"],
        content_admin=ContentAdminBrief(
            id=row["admin_id"],
            employee_code=row["admin_code"],
            full_name=row["admin_full_name"],
            email=row["admin_email"],
        ),
        activation_code=plain_code,
        activation_expires_at=expires_at,
    )


@router.post(
    "/tenants/{tenant_id}/content-admin/reset-code",
    response_model=ContentAdminResetResponse,
)
async def reset_content_admin_code(
    tenant_id: uuid.UUID,
    request: Request,
    _: PlatformAdminSession,
    payload: ContentAdminResetRequest | None = None,
) -> ContentAdminResetResponse:
    """Clear a tenant Content Admin's password, revoke live sessions, and issue a reset code."""
    ttl_hours = payload.activation_ttl_hours if payload is not None else 24
    plain_code = generate_one_time_code()
    code_hash = await asyncio.to_thread(hash_one_time_code, plain_code)
    expires_at = datetime.now(UTC) + timedelta(hours=ttl_hours)

    async with request.app.state.db_session_factory() as db, db.begin():
        row = (
            await db.execute(
                text(
                    "SELECT * FROM org_admin_schema.platform_reset_content_admin_code("
                    ":tenant_id, :code_hash, :expires_at)"
                ),
                {
                    "tenant_id": tenant_id,
                    "code_hash": code_hash,
                    "expires_at": expires_at,
                },
            )
        ).mappings().first()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active Content Admin not found for this tenant.",
        )

    await revoke_all_user_sessions(
        request.app.state.redis_client,
        tenant_id,
        row["admin_id"],
    )

    return ContentAdminResetResponse(
        tenant_id=row["tenant_id"],
        tenant_code=row["tenant_code"],
        tenant_name=row["tenant_name"],
        content_admin=ContentAdminBrief(
            id=row["admin_id"],
            employee_code=row["admin_code"],
            full_name=row["admin_full_name"],
            email=row["admin_email"],
        ),
        activation_code=plain_code,
        activation_expires_at=expires_at,
    )


@router.patch("/tenants/{tenant_id}", response_model=TenantSummaryResponse)
async def update_tenant_status(
    tenant_id: uuid.UUID,
    payload: TenantStatusUpdateRequest,
    request: Request,
    _: PlatformAdminSession,
) -> TenantSummaryResponse:
    """Activate or deactivate a tenant (and revoke all active sessions when deactivating)."""
    emp_ids: list[uuid.UUID] = []
    async with request.app.state.db_session_factory() as db, db.begin():
        row = (
            await db.execute(
                text(
                    "SELECT * FROM org_admin_schema.platform_set_tenant_active(:tenant_id, :active)"
                ),
                {"tenant_id": tenant_id, "active": payload.is_active},
            )
        ).mappings().first()
        if row is not None and not payload.is_active:
            emp_ids = list(
                (
                    await db.execute(
                        text(
                            "SELECT employee_id FROM "
                            "org_admin_schema.platform_list_tenant_employee_ids(:tenant_id)"
                        ),
                        {"tenant_id": tenant_id},
                    )
                ).scalars().all()
            )

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tenant not found.",
        )

    for emp_id in emp_ids:
        await revoke_all_user_sessions(request.app.state.redis_client, tenant_id, emp_id)

    return TenantSummaryResponse(**row)