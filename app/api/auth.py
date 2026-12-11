import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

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
    EmployeeDepartment,
    Permission,
    Role,
    RoleCrossDepartmentAccess,
    RolePermission,
    ScopedAccessAssignment,
    Tenant,
    TenantRoleAssignment,
)
from app.database.session import DbSecurityContext, get_scoped_session
from app.schemas.auth import (
    AuthSessionResponse,
    CrossDepartmentGrantInfo,
    DepartmentMembershipInfo,
    LoginRequest,
    SwitchDepartmentRequest,
    TokenResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["Authentication"])


async def _load_role_permissions(
    session: AsyncSession, role_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """Return mapping of role_id -> list of permission codes."""
    if not role_ids:
        return {}
    stmt = (
        select(RolePermission.role_id, Permission.code)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(RolePermission.role_id.in_(role_ids))
    )
    rows = (await session.execute(stmt)).all()
    mapping: dict[uuid.UUID, list[str]] = {rid: [] for rid in role_ids}
    for role_id, perm_code in rows:
        mapping[role_id].append(perm_code)
    return mapping


@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    """Authenticate an employee once and resolve home, cross-department, and scoped access."""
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
        employee = (
            await db.execute(
                select(Employee).where(
                    Employee.tenant_id == tenant_id,
                    Employee.employee_code == payload.employee_code.strip(),
                )
            )
        ).scalar_one_or_none()

        if tenant is None or not tenant.is_active or employee is None or not employee.is_active:
            verify_dummy_password(payload.password)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid tenant code, employee ID, or password.",
            )

        if not verify_password(payload.password, employee.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid tenant code, employee ID, or password.",
            )

        tenant_role_rows = (
            await db.execute(
                select(Role)
                .join(TenantRoleAssignment, TenantRoleAssignment.role_id == Role.id)
                .where(
                    TenantRoleAssignment.tenant_id == tenant_id,
                    TenantRoleAssignment.employee_id == employee.id,
                )
            )
        ).scalars().all()

        dept_rows = (
            await db.execute(
                select(EmployeeDepartment, Department, Role)
                .join(Department, Department.id == EmployeeDepartment.department_id)
                .join(Role, Role.id == EmployeeDepartment.role_id)
                .where(
                    EmployeeDepartment.tenant_id == tenant_id,
                    EmployeeDepartment.employee_id == employee.id,
                    Department.is_active.is_(True),
                )
                .order_by(EmployeeDepartment.is_primary.desc(), Department.name.asc())
            )
        ).all()

        all_role_ids = list({r.id for r in tenant_role_rows} | {r.id for _, _, r in dept_rows})
        role_perms = await _load_role_permissions(db, all_role_ids)

        cross_rows = []
        if all_role_ids:
            cross_rows = (
                await db.execute(
                    select(RoleCrossDepartmentAccess, Department)
                    .join(
                        Department,
                        Department.id == RoleCrossDepartmentAccess.target_department_id,
                    )
                    .where(
                        RoleCrossDepartmentAccess.tenant_id == tenant_id,
                        RoleCrossDepartmentAccess.source_role_id.in_(all_role_ids),
                        Department.is_active.is_(True),
                    )
                )
            ).all()

        scope_filters = [ScopedAccessAssignment.employee_id == employee.id]
        if all_role_ids:
            scope_filters.append(ScopedAccessAssignment.role_id.in_(all_role_ids))

        scope_rows = (
            await db.execute(
                select(ScopedAccessAssignment.scope_key).where(
                    ScopedAccessAssignment.tenant_id == tenant_id,
                    or_(*scope_filters),
                )
            )
        ).scalars().all()

    tenant_role_codes = {r.code for r in tenant_role_rows}
    role_type: Literal["super_admin", "content_admin", "employee"]
    if "super_admin" in tenant_role_codes:
        role_type = "super_admin"
    elif "content_admin" in tenant_role_codes:
        role_type = "content_admin"
    else:
        role_type = "employee"

    tenant_permissions: list[str] = []
    for r in tenant_role_rows:
        tenant_permissions.extend(role_perms.get(r.id, []))

    departments: list[DepartmentMembershipInfo] = []
    cross_grants: list[CrossDepartmentGrantInfo] = []
    scope_keys: list[str] = []

    if role_type != "super_admin":
        for membership, dept, dept_role in dept_rows:
            departments.append(
                DepartmentMembershipInfo(
                    department_id=dept.id,
                    department_code=dept.code,
                    department_name=dept.name,
                    role_id=dept_role.id,
                    role_code=dept_role.code,
                    role_name=dept_role.name,
                    is_primary=membership.is_primary,
                    permissions=sorted(role_perms.get(dept_role.id, [])),
                )
            )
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

    if role_type == "employee" and not (departments or cross_grants or scope_keys):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account has no active department or scoped assignments. Contact your Super Admin.",
        )

    default_dept_id = departments[0].department_id if departments else None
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
        active_department_id=default_dept_id,
        active_role_ids=all_role_ids,
        departments=departments,
        cross_department_grants=cross_grants,
        authorized_scope_keys=scope_keys,
        tenant_permissions=sorted(set(tenant_permissions)),
    )
    await save_auth_session(redis_client, session_data, expires_in)
    logger.info(
        "Authenticated employee=%s tenant=%s role_type=%s",
        employee.employee_code,
        tenant.code,
        role_type,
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
    """Validate department membership in PostgreSQL and update active department in Redis."""
    if current_session.role_type == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admins cannot select a department workspace.",
        )

    session_factory = request.app.state.db_session_factory
    redis_client = request.app.state.redis_client

    ctx = DbSecurityContext(
        tenant_id=current_session.tenant_id,
        employee_id=current_session.employee_id,
        role_type=current_session.role_type,
        authorized_department_ids=current_session.authorized_department_ids(),
        active_role_ids=current_session.active_role_ids,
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

        if current_session.role_type == "employee":
            membership = (
                await db.execute(
                    select(EmployeeDepartment).where(
                        EmployeeDepartment.tenant_id == current_session.tenant_id,
                        EmployeeDepartment.employee_id == current_session.employee_id,
                        EmployeeDepartment.department_id == payload.department_id,
                    )
                )
            ).scalar_one_or_none()
            if membership is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not assigned to the requested department.",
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
    """Verification endpoint requiring active-department document upload permissions."""
    return {
        "status": "authorized",
        "employee_code": current_session.employee_code,
        "active_department_id": str(current_session.active_department_id),
    }