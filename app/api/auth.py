import logging
import uuid
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import or_, select, text

from app.auth.jwt_handler import create_access_token
from app.auth.password import verify_dummy_password, verify_password
from app.auth.rbac import CurrentSession, require_permission
from app.auth.session_store import (
    AuthSessionData,
    revoke_auth_session,
    save_auth_session,
    update_active_department_in_session,
)
from app.database.models import (
    Department,
    Employee,
    Role,
    RoleCrossDepartmentAccess,
    ScopedAccessAssignment,
    Tenant,
)
from app.database.session import DbSecurityContext, get_scoped_session
from app.schemas.auth import (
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


@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    """Authenticate an employee once and resolve role, home department, and scoped access."""
    session_factory = request.app.state.db_session_factory
    redis_client = request.app.state.redis_client

    async with session_factory() as lookup_db, lookup_db.begin():
        tenant_id = (
            await lookup_db.execute(
                text("SELECT org_admin_schema.resolve_tenant_id_by_code(:code)"),
                {"code": payload.tenant_code},
            )
        ).scalar_one_or_none()

    if tenant_id is None:
        verify_dummy_password(payload.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid tenant code, employee ID, or password.",
        )

    lookup_ctx = DbSecurityContext(
        tenant_id=tenant_id,
        employee_id=uuid.UUID(int=0),
        role_type="auth_lookup",
    )
    async for db in get_scoped_session(session_factory, lookup_ctx):
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        emp_row = (
            await db.execute(
                select(Employee, Role, Department)
                .join(Role, Role.id == Employee.role_id)
                .outerjoin(Department, Department.id == Employee.department_id)
                .where(
                    Employee.tenant_id == tenant_id,
                    Employee.employee_code == payload.employee_code.strip(),
                )
            )
        ).one_or_none()

        if tenant is None or not tenant.is_active or emp_row is None:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid tenant code, employee ID, or password.",
            )

        employee, role, dept = emp_row
        if not employee.is_active or not verify_password(payload.password, employee.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid tenant code, employee ID, or password.",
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
                    RoleCrossDepartmentAccess.tenant_id == tenant_id,
                    RoleCrossDepartmentAccess.source_role_id == role.id,
                    Department.is_active.is_(True),
                )
            )
        ).all()

        scope_rows = (
            await db.execute(
                select(ScopedAccessAssignment.scope_key).where(
                    ScopedAccessAssignment.tenant_id == tenant_id,
                    or_(
                        ScopedAccessAssignment.employee_id == employee.id,
                        ScopedAccessAssignment.role_id == role.id,
                    ),
                )
            )
        ).scalars().all()

    tier: RoleTier = (
        cast(RoleTier, role.role_tier) if role.role_tier in _VALID_TIERS else "staff"
    )
    role_type: RoleType
    if tier == "super_admin":
        role_type = "super_admin"
    elif tier == "content_admin":
        role_type = "content_admin"
    else:
        role_type = "employee"

    cross_grants: list[CrossDepartmentGrantInfo] = []
    scope_keys: list[str] = []

    if role_type != "super_admin":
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
            detail="Account has no active department or scoped assignments. Contact your Super Admin.",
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
    logger.info(
        "Authenticated employee=%s tenant=%s role_type=%s role_tier=%s",
        employee.employee_code,
        tenant.code,
        role_type,
        tier,
    )
    return TokenResponse(
        access_token=token,
        expires_in_seconds=expires_in,
        session=session_data.to_response(),
    )


@router.get("/me", response_model=AuthSessionResponse)
async def get_me(current_session: CurrentSession) -> AuthSessionResponse:
    """Return the authenticated employee's server-validated session and permissions."""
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
            detail="Super Admins cannot select a department workspace.",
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