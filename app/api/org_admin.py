import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status

from app.auth.rbac import ScopedDbSession, require_permission
from app.auth.session_store import AuthSessionData
from app.schemas.org_admin import (
    AuditLogResponse,
    CrossDepartmentGrantRequest,
    CrossDepartmentGrantResponse,
    DepartmentCreateRequest,
    DepartmentResponse,
    DepartmentUpdateRequest,
    EmployeeCreateRequest,
    EmployeeOnboardingResponse,
    EmployeeResponse,
    EmployeeUpdateRequest,
    ResetCodeRequest,
    RoleCreateRequest,
    RoleResponse,
    RoleUpdateRequest,
    ScopedGrantCreateRequest,
    ScopedGrantResponse,
    TenantQuotaResponse,
    TenantQuotaUpdateRequest,
)
from app.services import org_admin_service

router = APIRouter(prefix="/api/org", tags=["Organization Management"])

ManageDeptsSession = Annotated[AuthSessionData, Depends(require_permission("org:manage_departments"))]
ManageRolesSession = Annotated[AuthSessionData, Depends(require_permission("org:manage_roles"))]
ManageEmployeesSession = Annotated[
    AuthSessionData, Depends(require_permission("org:manage_employees"))
]
ManageQuotasSession = Annotated[AuthSessionData, Depends(require_permission("org:manage_quotas"))]


# --- Departments ---


@router.get("/departments", response_model=list[DepartmentResponse])
async def get_departments(
    session: ManageDeptsSession,
    db: ScopedDbSession,
) -> list[DepartmentResponse]:
    """List all departments in the authenticated Super Admin's organization."""
    return await org_admin_service.list_departments(db, session)


@router.post(
    "/departments",
    response_model=DepartmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_department(
    payload: DepartmentCreateRequest,
    session: ManageDeptsSession,
    db: ScopedDbSession,
) -> DepartmentResponse:
    """Create a new department."""
    return await org_admin_service.create_department(db, session, payload)


@router.patch("/departments/{department_id}", response_model=DepartmentResponse)
async def patch_department(
    department_id: uuid.UUID,
    payload: DepartmentUpdateRequest,
    session: ManageDeptsSession,
    db: ScopedDbSession,
) -> DepartmentResponse:
    """Rename or toggle active status for a department."""
    return await org_admin_service.update_department(db, session, department_id, payload)


# --- Roles & Condition-Based Capabilities ---


@router.get("/roles", response_model=list[RoleResponse])
async def get_roles(
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> list[RoleResponse]:
    """List global system roles and custom roles in the Super Admin's organization."""
    return await org_admin_service.list_roles(db, session)


@router.post("/roles", response_model=RoleResponse, status_code=status.HTTP_201_CREATED)
async def post_role(
    payload: RoleCreateRequest,
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> RoleResponse:
    """Create a custom tenant-wide executive role or department-specific role."""
    return await org_admin_service.create_role(db, session, payload)


@router.patch("/roles/{role_id}", response_model=RoleResponse)
async def patch_role(
    role_id: uuid.UUID,
    payload: RoleUpdateRequest,
    request: Request,
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> RoleResponse:
    """Update title, tier, or capability flags on a custom role."""
    return await org_admin_service.update_role(
        db, session, role_id, payload, request.app.state.redis_client
    )


# --- Role-Bound Cross-Department & Scoped Access ---


@router.get("/cross-department-grants", response_model=list[CrossDepartmentGrantResponse])
async def get_cross_department_grants(
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> list[CrossDepartmentGrantResponse]:
    """List standing executive and cross-department read grants bound to roles."""
    return await org_admin_service.list_cross_department_grants(db, session)


@router.post(
    "/cross-department-grants",
    response_model=CrossDepartmentGrantResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_cross_department_grant(
    payload: CrossDepartmentGrantRequest,
    request: Request,
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> CrossDepartmentGrantResponse:
    """Create or update a standing executive or cross-department rule on a role."""
    return await org_admin_service.upsert_cross_department_grant(
        db, session, payload, request.app.state.redis_client
    )


@router.delete(
    "/cross-department-grants/{grant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_cross_department_grant(
    grant_id: uuid.UUID,
    request: Request,
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> None:
    """Remove a standing cross-department or executive read grant."""
    await org_admin_service.delete_cross_department_grant(
        db, session, grant_id, request.app.state.redis_client
    )


@router.get("/scoped-grants", response_model=list[ScopedGrantResponse])
async def get_scoped_grants(
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> list[ScopedGrantResponse]:
    """List CASE_OR_PROJECT_READ scoped access grants."""
    return await org_admin_service.list_scoped_grants(db, session)


@router.post(
    "/scoped-grants",
    response_model=ScopedGrantResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_scoped_grant(
    payload: ScopedGrantCreateRequest,
    request: Request,
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> ScopedGrantResponse:
    """Bind a project, case, or patient scope_key to a role."""
    return await org_admin_service.create_scoped_grant(
        db, session, payload, request.app.state.redis_client
    )


@router.delete("/scoped-grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_scoped_grant(
    grant_id: uuid.UUID,
    request: Request,
    session: ManageRolesSession,
    db: ScopedDbSession,
) -> None:
    """Remove a scoped access grant."""
    await org_admin_service.delete_scoped_grant(
        db, session, grant_id, request.app.state.redis_client
    )


# --- Employees (Passwordless Onboarding & Reset Codes) ---


@router.get("/employees", response_model=list[EmployeeResponse])
async def get_employees(
    session: ManageEmployeesSession,
    db: ScopedDbSession,
) -> list[EmployeeResponse]:
    """List all employees in the Super Admin's organization."""
    return await org_admin_service.list_employees(db, session)


@router.post(
    "/employees",
    response_model=EmployeeOnboardingResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_employee(
    payload: EmployeeCreateRequest,
    session: ManageEmployeesSession,
    db: ScopedDbSession,
) -> EmployeeOnboardingResponse:
    """Onboard a new employee and return their one-time activation code."""
    return await org_admin_service.create_employee(db, session, payload)


@router.post(
    "/employees/{employee_id}/reset-code",
    response_model=EmployeeOnboardingResponse,
)
async def post_employee_reset_code(
    employee_id: uuid.UUID,
    request: Request,
    session: ManageEmployeesSession,
    db: ScopedDbSession,
    payload: ResetCodeRequest | None = None,
) -> EmployeeOnboardingResponse:
    """Clear an employee's forgotten password, revoke live sessions, and issue a reset code."""
    ttl = payload.activation_ttl_hours if payload is not None else 24
    return await org_admin_service.issue_employee_reset_code(
        db, session, employee_id, ttl, request.app.state.redis_client
    )


@router.patch("/employees/{employee_id}", response_model=EmployeeResponse)
async def patch_employee(
    employee_id: uuid.UUID,
    payload: EmployeeUpdateRequest,
    request: Request,
    session: ManageEmployeesSession,
    db: ScopedDbSession,
) -> EmployeeResponse:
    """Update an employee's active status, role, or home department."""
    return await org_admin_service.update_employee(
        db, session, employee_id, payload, request.app.state.redis_client
    )


# --- Tenant Token Quota & Audit Logs ---


@router.get("/quota", response_model=TenantQuotaResponse)
async def get_quota(
    session: ManageQuotasSession,
    db: ScopedDbSession,
) -> TenantQuotaResponse:
    """Return the daily and monthly AI token limits for the Super Admin's organization."""
    return await org_admin_service.get_tenant_quota(db, session)


@router.put("/quota", response_model=TenantQuotaResponse)
async def put_quota(
    payload: TenantQuotaUpdateRequest,
    session: ManageQuotasSession,
    db: ScopedDbSession,
) -> TenantQuotaResponse:
    """Update the daily and monthly AI token limits for the organization."""
    return await org_admin_service.update_tenant_quota(db, session, payload)


@router.get("/audit-logs", response_model=list[AuditLogResponse])
async def get_audit_logs(
    session: ManageDeptsSession,
    db: ScopedDbSession,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AuditLogResponse]:
    """List recent governance and security audit entries for the organization."""
    return await org_admin_service.list_audit_logs(db, session, limit=limit)