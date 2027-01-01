import hashlib
import json
import logging
import secrets
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal, cast

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt_handler import create_access_token
from app.auth.password import (
    hash_password,
    verify_dummy_password,
    verify_one_time_code,
    verify_password,
)
from app.auth.rbac import CurrentSession, require_permission
from app.auth.session_store import (
    PLATFORM_SENTINEL_ID,
    AuthSessionData,
    revoke_all_user_sessions,
    revoke_auth_session,
    save_auth_session,
    update_active_department_in_session,
)
from app.config import get_settings
from app.database.models import (
    AuditLog,
    Department,
    Employee,
    Role,
    RoleCrossDepartmentAccess,
    ScopedAccessAssignment,
    Tenant,
)
from app.database.session import DbSecurityContext, get_scoped_session
from app.schemas.auth import (
    ActivatePasswordRequest,
    AuthSessionResponse,
    CrossDepartmentGrantInfo,
    LoginRequest,
    RoleTier,
    RoleType,
    SwitchDepartmentRequest,
    TokenResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["Authentication"])

_VALID_TIERS: set[str] = {"super_admin", "content_admin", "executive", "lead", "staff"}
MAX_ACTIVATION_ATTEMPTS = 5
GENESIS_AUDIT_HASH = "0" * 64


async def _resolve_tenant_id(session_factory: object, tenant_code: str) -> uuid.UUID | None:
    """Resolve an active tenant's UUID by code using the narrow SECURITY DEFINER helper."""
    async with session_factory() as lookup_db, lookup_db.begin():  # type: ignore[operator]
        return (
            await lookup_db.execute(
                text("SELECT org_admin_schema.resolve_tenant_id_by_code(:code)"),
                {"code": tenant_code},
            )
        ).scalar_one_or_none()


async def _login_platform_operator(
    payload: LoginRequest,
    redis_client: aioredis.Redis,
) -> TokenResponse:
    """Authenticate the single platform-wide Super Admin configured in environment variables."""
    settings = get_settings()
    if not settings.platform_admin_password:
        logger.warning("Platform Operator login attempted while PLATFORM_ADMIN_PASSWORD is unset.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Platform Operator login is not configured. Set PLATFORM_ADMIN_PASSWORD in .env.",
        )

    emp_code = payload.employee_code.strip()
    code_matches = secrets.compare_digest(
        emp_code.encode("utf-8"),
        settings.platform_admin_code.strip().encode("utf-8"),
    )
    password_matches = secrets.compare_digest(
        payload.password.encode("utf-8"),
        settings.platform_admin_password.encode("utf-8"),
    )
    if not code_matches:
        verify_dummy_password(payload.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"No Platform Operator account matches '{emp_code}'.",
        )
    if not password_matches:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Password entered for '{emp_code}' is wrong.",
        )

    token, jti, expires_in = create_access_token(
        tenant_id=PLATFORM_SENTINEL_ID,
        employee_id=PLATFORM_SENTINEL_ID,
        role_type="super_admin",
    )
    session_data = AuthSessionData(
        jti=jti,
        tenant_id=PLATFORM_SENTINEL_ID,
        tenant_code="PLATFORM",
        tenant_name="Platform Operator",
        employee_id=PLATFORM_SENTINEL_ID,
        employee_code=settings.platform_admin_code.strip(),
        full_name=settings.platform_admin_name.strip(),
        role_type="super_admin",
        role_tier="super_admin",
        role_id=PLATFORM_SENTINEL_ID,
        role_code="platform_super_admin",
        role_name="Platform Super Admin",
        can_upload=False,
        can_download=False,
        department_id=None,
        department_code=None,
        department_name=None,
        active_department_id=None,
        cross_department_grants=[],
        authorized_scope_keys=[],
    )
    await save_auth_session(redis_client, session_data, expires_in)
    logger.info("Authenticated Platform Operator=%s", session_data.employee_code)
    return TokenResponse(
        access_token=token,
        expires_in_seconds=expires_in,
        session=session_data.to_response(),
    )


async def _record_self_service_audit(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    employee_id: uuid.UUID,
    role_type: str,
    action: str,
    details: dict[str, str],
) -> None:
    """Append a tamper-evident audit record without requiring SELECT privileges on audit_logs."""
    prev_hash = (
        await db.execute(
            text("SELECT system_schema.get_latest_audit_hash(:tenant_id)"),
            {"tenant_id": tenant_id},
        )
    ).scalar_one_or_none() or GENESIS_AUDIT_HASH

    canonical = json.dumps(
        {
            "prev_hash": prev_hash,
            "tenant_id": str(tenant_id),
            "actor_employee_id": str(employee_id),
            "actor_role": role_type,
            "action": action,
            "resource_type": "employee",
            "resource_id": str(employee_id),
            "details": details,
        },
        sort_keys=True,
    )
    entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    await db.execute(
        insert(AuditLog).values(
            tenant_id=tenant_id,
            actor_employee_id=employee_id,
            actor_role=role_type,
            action=action,
            resource_type="employee",
            resource_id=str(employee_id),
            details=details,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
    )


async def _issue_session_token(
    db: AsyncSession,
    redis_client: aioredis.Redis,
    *,
    tenant: Tenant,
    employee: Employee,
    role: Role,
    dept: Department | None,
) -> TokenResponse:
    """Resolve effective role grants, save Redis session, and issue a signed JWT."""
    tier: RoleTier = (
        cast(RoleTier, role.role_tier) if role.role_tier in _VALID_TIERS else "staff"
    )
    if tier == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Per-tenant super_admin accounts are disabled. Use the Platform Operator login.",
        )

    active_dept = dept if (dept is not None and dept.is_active) else None

    cross_rows = (
        await db.execute(
            select(RoleCrossDepartmentAccess, Department)
            .join(
                Department,
                Department.id == RoleCrossDepartmentAccess.target_department_id,
            )
            .where(
                RoleCrossDepartmentAccess.tenant_id == tenant.id,
                RoleCrossDepartmentAccess.source_role_id == role.id,
                Department.is_active.is_(True),
            )
        )
    ).all()

    scope_rows = (
        await db.execute(
            select(ScopedAccessAssignment.scope_key).where(
                ScopedAccessAssignment.tenant_id == tenant.id,
                or_(
                    ScopedAccessAssignment.employee_id == employee.id,
                    ScopedAccessAssignment.role_id == role.id,
                ),
            )
        )
    ).scalars().all()

    role_type: RoleType = "content_admin" if tier == "content_admin" else "employee"

    cross_grants: list[CrossDepartmentGrantInfo] = []
    for grant, target_dept in cross_rows:
        grant_literal: Literal["executive_scope", "cross_department"] = (
            "executive_scope"
            if grant.grant_type == "executive_scope"
            else "cross_department"
        )
        cross_grants.append(
            CrossDepartmentGrantInfo(
                grant_type=grant_literal,
                target_department_id=target_dept.id,
                target_department_code=target_dept.code,
                target_department_name=target_dept.name,
                allowed_doc_types=list(grant.allowed_doc_types or []),
                can_download=grant.can_download,
                can_search_rag=grant.can_search_rag,
            )
        )
    scope_keys = sorted(set(scope_rows))

    if role_type == "employee" and not (active_dept or cross_grants or scope_keys):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account has no active department or scoped assignments. Contact your Content Admin.",
        )

    default_dept_id = active_dept.id if active_dept is not None else None
    token, jti, expires_in = create_access_token(
        tenant_id=tenant.id,
        employee_id=employee.id,
        role_type=role_type,
    )

    session_data = AuthSessionData(
        jti=jti,
        tenant_id=tenant.id,
        tenant_code=tenant.code,
        tenant_name=tenant.name,
        employee_id=employee.id,
        employee_code=employee.employee_code,
        full_name=employee.full_name,
        role_type=role_type,
        role_tier=tier,
        role_id=role.id,
        role_code=role.code,
        role_name=role.name,
        can_upload=role.can_upload,
        can_download=role.can_download,
        department_id=active_dept.id if active_dept else None,
        department_code=active_dept.code if active_dept else None,
        department_name=active_dept.name if active_dept else None,
        active_department_id=default_dept_id,
        cross_department_grants=cross_grants,
        authorized_scope_keys=scope_keys,
    )
    await save_auth_session(redis_client, session_data, expires_in)
    return TokenResponse(
        access_token=token,
        expires_in_seconds=expires_in,
        session=session_data.to_response(),
    )


@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    """Authenticate either the Platform Operator (no tenant_code) or a tenant employee."""
    session_factory = request.app.state.db_session_factory
    redis_client = request.app.state.redis_client

    if payload.tenant_code is None:
        return await _login_platform_operator(payload, redis_client)

    emp_code = payload.employee_code.strip()
    tenant_id = await _resolve_tenant_id(session_factory, payload.tenant_code)
    if tenant_id is None:
        verify_dummy_password(payload.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Tenant code '{payload.tenant_code}' was not found or is inactive.",
        )

    lookup_ctx = DbSecurityContext(
        tenant_id=tenant_id,
        employee_id=PLATFORM_SENTINEL_ID,
        role_type="auth_lookup",
    )
    now = datetime.now(UTC)
    async for db in get_scoped_session(session_factory, lookup_ctx):
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        if tenant is None or not tenant.is_active:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Tenant code '{payload.tenant_code}' is currently inactive.",
            )

        emp_row = (
            await db.execute(
                select(Employee, Role, Department)
                .join(Role, Role.id == Employee.role_id)
                .outerjoin(Department, Department.id == Employee.department_id)
                .where(
                    Employee.tenant_id == tenant_id,
                    Employee.employee_code == emp_code,
                )
            )
        ).one_or_none()

        if emp_row is None:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Employee ID '{emp_code}' was not found in tenant '{payload.tenant_code}'.",
            )

        employee, role, dept = emp_row
        if not employee.is_active:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Account '{emp_code}' is deactivated. Contact your Content Admin.",
            )
        if employee.access_expires_at is not None and employee.access_expires_at <= now:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Access for Employee ID '{emp_code}' has expired.",
            )
        if employee.password_hash is None:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Account '{emp_code}' is not activated yet. Use Activate / Reset with your one-time code.",
            )

        if not verify_password(payload.password, employee.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Password entered for Employee ID '{emp_code}' is wrong.",
            )

        token_response = await _issue_session_token(
            db,
            redis_client,
            tenant=tenant,
            employee=employee,
            role=role,
            dept=dept,
        )

    logger.info(
        "Authenticated employee=%s tenant=%s role_type=%s",
        token_response.session.employee_code,
        token_response.session.tenant_code,
        token_response.session.role_type,
    )
    return token_response


@router.post("/activate", response_model=TokenResponse)
async def activate_password(payload: ActivatePasswordRequest, request: Request) -> TokenResponse:
    """Set a private password using a single-use Content Admin activation or reset code."""
    session_factory = request.app.state.db_session_factory
    redis_client = request.app.state.redis_client

    emp_code = payload.employee_code.strip()
    tenant_id = await _resolve_tenant_id(session_factory, payload.tenant_code)
    if tenant_id is None:
        verify_dummy_password(payload.activation_code)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Tenant code '{payload.tenant_code}' was not found or is inactive.",
        )

    lookup_ctx = DbSecurityContext(
        tenant_id=tenant_id,
        employee_id=PLATFORM_SENTINEL_ID,
        role_type="auth_lookup",
    )
    now = datetime.now(UTC)

    async for db in get_scoped_session(session_factory, lookup_ctx):
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        if tenant is None or not tenant.is_active:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Tenant code '{payload.tenant_code}' is currently inactive.",
            )

        emp_row = (
            await db.execute(
                select(Employee, Role, Department)
                .join(Role, Role.id == Employee.role_id)
                .outerjoin(Department, Department.id == Employee.department_id)
                .where(
                    Employee.tenant_id == tenant_id,
                    Employee.employee_code == emp_code,
                )
            )
        ).one_or_none()

        if emp_row is None:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Employee ID '{emp_code}' was not found in tenant '{payload.tenant_code}'.",
            )

        employee, role, dept = emp_row
        if not employee.is_active:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Account '{emp_code}' is deactivated. Contact your Content Admin.",
            )
        if employee.access_expires_at is not None and employee.access_expires_at <= now:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Access for Employee ID '{emp_code}' has expired.",
            )
        if employee.activation_code_hash is None:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"No active one-time code exists for '{emp_code}'. Request a new reset code.",
            )
        if employee.activation_attempts >= MAX_ACTIVATION_ATTEMPTS:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Too many failed attempts. Request a new one-time code.",
            )
        if employee.activation_expires_at is None or employee.activation_expires_at <= now:
            verify_dummy_password(payload.activation_code)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"The one-time code for '{emp_code}' has expired. Request a new one.",
            )

        if not verify_one_time_code(payload.activation_code, employee.activation_code_hash):
            employee.activation_attempts += 1
            remaining = MAX_ACTIVATION_ATTEMPTS - employee.activation_attempts
            if remaining <= 0:
                employee.activation_code_hash = None
                employee.activation_expires_at = None
            await db.commit()
            msg = (
                f"One-time code for '{emp_code}' is wrong ({remaining} attempt(s) left)."
                if remaining > 0
                else "One-time code locked after too many wrong attempts. Request a new one."
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=msg,
            )

        employee.password_hash = hash_password(payload.new_password)
        employee.activation_code_hash = None
        employee.activation_expires_at = None
        employee.activation_attempts = 0

        await revoke_all_user_sessions(redis_client, tenant.id, employee.id)
        await _record_self_service_audit(
            db,
            tenant_id=tenant.id,
            employee_id=employee.id,
            role_type=role.role_tier,
            action="employee.password_activated",
            details={"employee_code": employee.employee_code},
        )
        token_response = await _issue_session_token(
            db,
            redis_client,
            tenant=tenant,
            employee=employee,
            role=role,
            dept=dept,
        )

    logger.info(
        "Activated private password for employee=%s tenant=%s",
        token_response.session.employee_code,
        token_response.session.tenant_code,
    )
    return token_response


@router.get("/me", response_model=AuthSessionResponse)
async def get_me(current_session: CurrentSession) -> AuthSessionResponse:
    """Return the authenticated user's server-validated session and permissions."""
    return current_session.to_response()


@router.post("/active-department", response_model=AuthSessionResponse)
async def switch_active_department(
    payload: SwitchDepartmentRequest,
    request: Request,
    current_session: CurrentSession,
) -> AuthSessionResponse:
    """Validate department access and update active department in Redis."""
    if current_session.role_type == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform Operator cannot select a department workspace.",
        )

    if (
        current_session.role_type == "employee"
        and current_session.department_id != payload.department_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not assigned to the requested department.",
        )

    session_factory = request.app.state.db_session_factory
    redis_client = request.app.state.redis_client
    ctx = DbSecurityContext(
        tenant_id=current_session.tenant_id,
        employee_id=current_session.employee_id,
        role_type=current_session.role_type,
        authorized_department_ids=current_session.authorized_department_ids(),
        active_role_ids=current_session.active_role_ids(),
        authorized_scope_keys=current_session.authorized_scope_keys,
    )
    async for db in get_scoped_session(session_factory, ctx):
        dept = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == current_session.tenant_id,
                    Department.id == payload.department_id,
                    Department.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if dept is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Department not found or inactive.",
            )

    updated_session = await update_active_department_in_session(
        redis_client,
        current_session,
        payload.department_id,
    )
    return updated_session.to_response()


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, current_session: CurrentSession) -> None:
    """Revoke the active server-side session in Redis immediately."""
    await revoke_auth_session(request.app.state.redis_client, current_session.jti)


@router.get("/check/org-admin")
async def check_org_admin_access(
    current_session: Annotated[AuthSessionData, Depends(require_permission("org:manage_employees"))],
) -> dict[str, str]:
    """Verification endpoint requiring organization admin permissions."""
    return {"status": "authorized", "employee_code": current_session.employee_code}


@router.get("/check/document-upload")
async def check_document_upload_access(
    current_session: Annotated[AuthSessionData, Depends(require_permission("documents:upload"))],
) -> dict[str, str]:
    """Verification endpoint requiring document upload capability."""
    return {
        "status": "authorized",
        "employee_code": current_session.employee_code,
        "active_department_id": str(current_session.active_department_id),
    }