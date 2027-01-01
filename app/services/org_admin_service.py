import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import redis.asyncio as aioredis
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.password import generate_one_time_code, hash_one_time_code
from app.auth.session_store import AuthSessionData, revoke_all_user_sessions
from app.database.models import (
    AuditLog,
    Department,
    Employee,
    Role,
    RoleCrossDepartmentAccess,
    ScopedAccessAssignment,
    Tenant,
)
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
    RoleCreateRequest,
    RoleResponse,
    RoleUpdateRequest,
    ScopedGrantCreateRequest,
    ScopedGrantResponse,
    TenantQuotaResponse,
    TenantQuotaUpdateRequest,
)

GENESIS_AUDIT_HASH = "0" * 64
ALLOWED_CUSTOM_TIERS = {"executive", "lead", "staff"}


async def _record_audit(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None,
    details: dict[str, Any],
) -> None:
    """Append a SHA-256 hash-chained audit log entry inside the current transaction."""
    prev_hash = (
        await db.execute(
            select(AuditLog.entry_hash)
            .where(AuditLog.tenant_id == session.tenant_id)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none() or GENESIS_AUDIT_HASH

    canonical_payload = json.dumps(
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
    entry_hash = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

    db.add(
        AuditLog(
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


async def _revoke_sessions_for_role(
    db: AsyncSession,
    redis_client: aioredis.Redis,
    tenant_id: uuid.UUID,
    role_id: uuid.UUID,
) -> None:
    """Purge active Redis sessions for every employee currently assigned to role_id."""
    emp_ids = (
        await db.execute(
            select(Employee.id).where(
                Employee.tenant_id == tenant_id,
                Employee.role_id == role_id,
            )
        )
    ).scalars().all()
    for emp_id in emp_ids:
        await revoke_all_user_sessions(redis_client, tenant_id, emp_id)


def _dept_to_response(dept: Department) -> DepartmentResponse:
    return DepartmentResponse(
        id=dept.id,
        tenant_id=dept.tenant_id,
        code=dept.code,
        name=dept.name,
        is_active=dept.is_active,
        created_at=dept.created_at,
        updated_at=dept.updated_at,
    )


def _role_to_response(role: Role) -> RoleResponse:
    return RoleResponse(
        id=role.id,
        tenant_id=role.tenant_id,
        department_id=role.department_id,
        scope=role.scope,
        code=role.code,
        name=role.name,
        description=role.description,
        role_tier=role.role_tier,
        can_upload=role.can_upload,
        can_download=role.can_download,
        is_system=role.is_system,
        is_active=role.is_active,
    )


async def list_departments(db: AsyncSession, session: AuthSessionData) -> list[DepartmentResponse]:
    """Return all departments in the Super Admin's tenant."""
    rows = (
        await db.execute(
            select(Department)
            .where(Department.tenant_id == session.tenant_id)
            .order_by(Department.name.asc())
        )
    ).scalars().all()
    return [_dept_to_response(d) for d in rows]


async def create_department(
    db: AsyncSession,
    session: AuthSessionData,
    payload: DepartmentCreateRequest,
) -> DepartmentResponse:
    """Create a new department within the Super Admin's tenant."""
    existing = (
        await db.execute(
            select(Department).where(
                Department.tenant_id == session.tenant_id,
                Department.code == payload.code,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Department code '{payload.code}' already exists in this organization.",
        )

    dept = Department(
        tenant_id=session.tenant_id,
        code=payload.code,
        name=payload.name.strip(),
        is_active=True,
    )
    db.add(dept)
    await db.flush()

    await _record_audit(
        db,
        session,
        action="department.created",
        resource_type="department",
        resource_id=str(dept.id),
        details={"code": dept.code, "name": dept.name},
    )
    await db.flush()
    await db.refresh(dept)
    return _dept_to_response(dept)


async def update_department(
    db: AsyncSession,
    session: AuthSessionData,
    department_id: uuid.UUID,
    payload: DepartmentUpdateRequest,
) -> DepartmentResponse:
    """Rename or toggle active status on an existing tenant department."""
    dept = (
        await db.execute(
            select(Department).where(
                Department.tenant_id == session.tenant_id,
                Department.id == department_id,
            )
        )
    ).scalar_one_or_none()
    if dept is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department not found.")

    changes: dict[str, Any] = {}
    if payload.name is not None:
        dept.name = payload.name.strip()
        changes["name"] = dept.name
    if payload.is_active is not None:
        dept.is_active = payload.is_active
        changes["is_active"] = dept.is_active

    if changes:
        await _record_audit(
            db,
            session,
            action="department.updated",
            resource_type="department",
            resource_id=str(dept.id),
            details=changes,
        )
        await db.flush()
        await db.refresh(dept)
    return _dept_to_response(dept)


async def list_roles(db: AsyncSession, session: AuthSessionData) -> list[RoleResponse]:
    """List global system roles and all custom roles within the Super Admin's tenant."""
    roles = (
        await db.execute(
            select(Role)
            .where((Role.tenant_id.is_(None)) | (Role.tenant_id == session.tenant_id))
            .order_by(Role.is_system.desc(), Role.scope.asc(), Role.name.asc())
        )
    ).scalars().all()
    return [_role_to_response(r) for r in roles]


def _validate_custom_tier(role_tier: str) -> None:
    if role_tier not in ALLOWED_CUSTOM_TIERS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Custom roles can only use role_tier 'executive', 'lead', or 'staff'.",
        )


async def create_role(
    db: AsyncSession,
    session: AuthSessionData,
    payload: RoleCreateRequest,
) -> RoleResponse:
    """Create a custom tenant-wide executive or department-specific role."""
    _validate_custom_tier(payload.role_tier)

    if payload.scope == "department":
        if payload.department_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="department_id is required when scope is 'department'.",
            )
        dept = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == session.tenant_id,
                    Department.id == payload.department_id,
                )
            )
        ).scalar_one_or_none()
        if dept is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department not found.")
    elif payload.department_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="department_id must be omitted when scope is 'tenant'.",
        )

    dept_filter = (
        Role.department_id.is_(None)
        if payload.department_id is None
        else Role.department_id == payload.department_id
    )
    duplicate = (
        await db.execute(
            select(Role).where(
                Role.tenant_id == session.tenant_id,
                dept_filter,
                Role.scope == payload.scope,
                Role.code == payload.code,
            )
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Role code '{payload.code}' already exists in this scope.",
        )

    role = Role(
        tenant_id=session.tenant_id,
        department_id=payload.department_id,
        scope=payload.scope,
        code=payload.code,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        role_tier=payload.role_tier,
        can_upload=payload.can_upload,
        can_download=payload.can_download,
        is_system=False,
        is_active=True,
    )
    db.add(role)
    await db.flush()

    await _record_audit(
        db,
        session,
        action="role.created",
        resource_type="role",
        resource_id=str(role.id),
        details={
            "code": role.code,
            "scope": role.scope,
            "role_tier": role.role_tier,
            "can_upload": role.can_upload,
            "can_download": role.can_download,
        },
    )
    await db.flush()
    await db.refresh(role)
    return _role_to_response(role)


async def update_role(
    db: AsyncSession,
    session: AuthSessionData,
    role_id: uuid.UUID,
    payload: RoleUpdateRequest,
    redis_client: aioredis.Redis,
) -> RoleResponse:
    """Update title, tier, status, or capability flags on a custom role and purge active sessions."""
    role = (
        await db.execute(
            select(Role).where(Role.tenant_id == session.tenant_id, Role.id == role_id)
        )
    ).scalar_one_or_none()
    if role is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Custom role not found.")
    if role.is_system:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Built-in system roles cannot be modified.",
        )

    changes: dict[str, Any] = {}
    if payload.name is not None:
        role.name = payload.name.strip()
        changes["name"] = role.name
    if payload.description is not None:
        role.description = payload.description.strip()
        changes["description"] = role.description
    if payload.role_tier is not None:
        _validate_custom_tier(payload.role_tier)
        role.role_tier = payload.role_tier
        changes["role_tier"] = role.role_tier
    if payload.can_upload is not None:
        role.can_upload = payload.can_upload
        changes["can_upload"] = role.can_upload
    if payload.can_download is not None:
        role.can_download = payload.can_download
        changes["can_download"] = role.can_download
    if payload.is_active is not None and payload.is_active != role.is_active:
        if not payload.is_active:
            active_emp_count = (
                await db.execute(
                    select(func.count(Employee.id)).where(
                        Employee.tenant_id == session.tenant_id,
                        Employee.role_id == role.id,
                        Employee.is_active.is_(True),
                    )
                )
            ).scalar_one()
            if active_emp_count > 0:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot deactivate role: {active_emp_count} active employee(s) hold it. Reassign them first.",
                )
        role.is_active = payload.is_active
        changes["is_active"] = role.is_active

    if changes:
        await _record_audit(
            db,
            session,
            action="role.updated",
            resource_type="role",
            resource_id=str(role.id),
            details=changes,
        )
        await db.flush()
        await db.refresh(role)
        await _revoke_sessions_for_role(db, redis_client, session.tenant_id, role.id)
    return _role_to_response(role)


async def list_cross_department_grants(
    db: AsyncSession, session: AuthSessionData
) -> list[CrossDepartmentGrantResponse]:
    """List all role-bound executive and cross-department read grants in the tenant."""
    rows = (
        await db.execute(
            select(RoleCrossDepartmentAccess)
            .where(RoleCrossDepartmentAccess.tenant_id == session.tenant_id)
            .order_by(RoleCrossDepartmentAccess.created_at.desc())
        )
    ).scalars().all()
    return [
        CrossDepartmentGrantResponse(
            id=g.id,
            tenant_id=g.tenant_id,
            source_role_id=g.source_role_id,
            grant_type=g.grant_type,
            target_department_id=g.target_department_id,
            allowed_doc_types=list(g.allowed_doc_types or []),
            can_download=g.can_download,
            can_search_rag=g.can_search_rag,
            created_at=g.created_at,
        )
        for g in rows
    ]


async def upsert_cross_department_grant(
    db: AsyncSession,
    session: AuthSessionData,
    payload: CrossDepartmentGrantRequest,
    redis_client: aioredis.Redis,
) -> CrossDepartmentGrantResponse:
    """Create or update a standing executive or cross-department rule on a role."""
    role = (
        await db.execute(
            select(Role).where(
                Role.tenant_id == session.tenant_id,
                Role.id == payload.source_role_id,
            )
        )
    ).scalar_one_or_none()
    if role is None or role.is_system:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source tenant or department role not found.",
        )

    target_dept = (
        await db.execute(
            select(Department).where(
                Department.tenant_id == session.tenant_id,
                Department.id == payload.target_department_id,
            )
        )
    ).scalar_one_or_none()
    if target_dept is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Target department not found."
        )

    if role.department_id == target_dept.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target department cannot be the role's own home department.",
        )

    doc_types = sorted(set(payload.allowed_doc_types))
    grant = (
        await db.execute(
            select(RoleCrossDepartmentAccess).where(
                RoleCrossDepartmentAccess.tenant_id == session.tenant_id,
                RoleCrossDepartmentAccess.source_role_id == role.id,
                RoleCrossDepartmentAccess.grant_type == payload.grant_type,
                RoleCrossDepartmentAccess.target_department_id == target_dept.id,
            )
        )
    ).scalar_one_or_none()

    if grant is None:
        grant = RoleCrossDepartmentAccess(
            tenant_id=session.tenant_id,
            source_role_id=role.id,
            grant_type=payload.grant_type,
            target_department_id=target_dept.id,
            allowed_doc_types=doc_types,
            can_download=payload.can_download,
            can_search_rag=payload.can_search_rag,
        )
        db.add(grant)
    else:
        grant.allowed_doc_types = doc_types
        grant.can_download = payload.can_download
        grant.can_search_rag = payload.can_search_rag

    await db.flush()
    await _record_audit(
        db,
        session,
        action="role_cross_department_grant.upserted",
        resource_type="role_cross_department_access",
        resource_id=str(grant.id),
        details={
            "source_role_id": str(role.id),
            "grant_type": grant.grant_type,
            "target_department_id": str(target_dept.id),
            "allowed_doc_types": doc_types,
            "can_download": grant.can_download,
            "can_search_rag": grant.can_search_rag,
        },
    )
    await db.flush()
    await db.refresh(grant)
    await _revoke_sessions_for_role(db, redis_client, session.tenant_id, role.id)

    return CrossDepartmentGrantResponse(
        id=grant.id,
        tenant_id=grant.tenant_id,
        source_role_id=grant.source_role_id,
        grant_type=grant.grant_type,
        target_department_id=grant.target_department_id,
        allowed_doc_types=list(grant.allowed_doc_types or []),
        can_download=grant.can_download,
        can_search_rag=grant.can_search_rag,
        created_at=grant.created_at,
    )


async def delete_cross_department_grant(
    db: AsyncSession,
    session: AuthSessionData,
    grant_id: uuid.UUID,
    redis_client: aioredis.Redis,
) -> None:
    """Remove a standing cross-department or executive grant."""
    grant = (
        await db.execute(
            select(RoleCrossDepartmentAccess).where(
                RoleCrossDepartmentAccess.tenant_id == session.tenant_id,
                RoleCrossDepartmentAccess.id == grant_id,
            )
        )
    ).scalar_one_or_none()
    if grant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Cross-department grant not found."
        )

    source_role_id = grant.source_role_id
    await db.delete(grant)
    await _record_audit(
        db,
        session,
        action="role_cross_department_grant.deleted",
        resource_type="role_cross_department_access",
        resource_id=str(grant_id),
        details={"source_role_id": str(source_role_id)},
    )
    await db.flush()
    await _revoke_sessions_for_role(db, redis_client, session.tenant_id, source_role_id)


async def list_scoped_grants(
    db: AsyncSession, session: AuthSessionData
) -> list[ScopedGrantResponse]:
    """List all CASE_OR_PROJECT_READ scoped assignments in the tenant."""
    rows = (
        await db.execute(
            select(ScopedAccessAssignment)
            .where(ScopedAccessAssignment.tenant_id == session.tenant_id)
            .order_by(ScopedAccessAssignment.created_at.desc())
        )
    ).scalars().all()
    return [
        ScopedGrantResponse(
            id=s.id,
            tenant_id=s.tenant_id,
            role_id=s.role_id,
            employee_id=s.employee_id,
            scope_key=s.scope_key,
            target_department_id=s.target_department_id,
            can_download=s.can_download,
            can_search_rag=s.can_search_rag,
            created_at=s.created_at,
        )
        for s in rows
    ]


async def create_scoped_grant(
    db: AsyncSession,
    session: AuthSessionData,
    payload: ScopedGrantCreateRequest,
    redis_client: aioredis.Redis,
) -> ScopedGrantResponse:
    """Bind a project, case, or patient scope_key to a role."""
    role = (
        await db.execute(
            select(Role).where(Role.tenant_id == session.tenant_id, Role.id == payload.role_id)
        )
    ).scalar_one_or_none()
    if role is None or role.is_system:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target tenant or department role not found.",
        )

    if payload.target_department_id is not None:
        dept = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == session.tenant_id,
                    Department.id == payload.target_department_id,
                )
            )
        ).scalar_one_or_none()
        if dept is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Target department not found."
            )

    existing = (
        await db.execute(
            select(ScopedAccessAssignment).where(
                ScopedAccessAssignment.tenant_id == session.tenant_id,
                ScopedAccessAssignment.role_id == role.id,
                ScopedAccessAssignment.scope_key == payload.scope_key,
            )
        )
    ).scalar_one_or_none()

    if existing is None:
        grant = ScopedAccessAssignment(
            tenant_id=session.tenant_id,
            role_id=role.id,
            employee_id=None,
            scope_key=payload.scope_key,
            target_department_id=payload.target_department_id,
            can_download=payload.can_download,
            can_search_rag=payload.can_search_rag,
        )
        db.add(grant)
    else:
        grant = existing
        grant.target_department_id = payload.target_department_id
        grant.can_download = payload.can_download
        grant.can_search_rag = payload.can_search_rag

    await db.flush()
    await _record_audit(
        db,
        session,
        action="scoped_grant.upserted",
        resource_type="scoped_access_assignment",
        resource_id=str(grant.id),
        details={"role_id": str(role.id), "scope_key": grant.scope_key},
    )
    await db.flush()
    await db.refresh(grant)
    await _revoke_sessions_for_role(db, redis_client, session.tenant_id, role.id)

    return ScopedGrantResponse(
        id=grant.id,
        tenant_id=grant.tenant_id,
        role_id=grant.role_id,
        employee_id=grant.employee_id,
        scope_key=grant.scope_key,
        target_department_id=grant.target_department_id,
        can_download=grant.can_download,
        can_search_rag=grant.can_search_rag,
        created_at=grant.created_at,
    )


async def delete_scoped_grant(
    db: AsyncSession,
    session: AuthSessionData,
    grant_id: uuid.UUID,
    redis_client: aioredis.Redis,
) -> None:
    """Remove a role-bound CASE_OR_PROJECT_READ grant."""
    grant = (
        await db.execute(
            select(ScopedAccessAssignment).where(
                ScopedAccessAssignment.tenant_id == session.tenant_id,
                ScopedAccessAssignment.id == grant_id,
            )
        )
    ).scalar_one_or_none()
    if grant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scoped grant not found.")

    role_id = grant.role_id
    employee_id = grant.employee_id
    await db.delete(grant)
    await _record_audit(
        db,
        session,
        action="scoped_grant.deleted",
        resource_type="scoped_access_assignment",
        resource_id=str(grant_id),
        details={"scope_key": grant.scope_key},
    )
    await db.flush()
    if role_id is not None:
        await _revoke_sessions_for_role(db, redis_client, session.tenant_id, role_id)
    if employee_id is not None:
        await revoke_all_user_sessions(redis_client, session.tenant_id, employee_id)


async def _validate_employee_role_and_department(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    role_id: uuid.UUID,
    department_id: uuid.UUID | None,
) -> tuple[Role, Department | None]:
    """Validate that the role belongs to this tenant (or content_admin) and matches department_id."""
    role = (
        await db.execute(
            select(Role).where(
                Role.id == role_id,
                (Role.tenant_id.is_(None)) | (Role.tenant_id == session.tenant_id),
            )
        )
    ).scalar_one_or_none()
    if role is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found.")
    if role.role_tier == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Additional Super Admin accounts cannot be created via employee onboarding.",
        )
    if not role.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot assign a deactivated role.",
        )

    if role.scope == "department":
        if department_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="department_id is required when assigning a department role.",
            )
        dept = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == session.tenant_id,
                    Department.id == department_id,
                )
            )
        ).scalar_one_or_none()
        if dept is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department not found.")
        if role.department_id != dept.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Selected role does not belong to the selected department.",
            )
        return role, dept

    if department_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="department_id must be omitted for tenant-wide roles.",
        )
    return role, None


def _employee_to_response(
    emp: Employee, role: Role, dept: Department | None
) -> EmployeeResponse:
    return EmployeeResponse(
        id=emp.id,
        tenant_id=emp.tenant_id,
        employee_code=emp.employee_code,
        full_name=emp.full_name,
        email=emp.email,
        is_active=emp.is_active,
        is_activated=emp.password_hash is not None,
        access_expires_at=emp.access_expires_at,
        department_id=dept.id if dept else None,
        department_code=dept.code if dept else None,
        department_name=dept.name if dept else None,
        role_id=role.id,
        role_code=role.code,
        role_name=role.name,
        role_tier=role.role_tier,
        created_at=emp.created_at,
    )


async def list_employees(db: AsyncSession, session: AuthSessionData) -> list[EmployeeResponse]:
    """List all employees in the Super Admin's tenant with their single role and department."""
    rows = (
        await db.execute(
            select(Employee, Role, Department)
            .join(Role, Role.id == Employee.role_id)
            .outerjoin(Department, Department.id == Employee.department_id)
            .where(Employee.tenant_id == session.tenant_id)
            .order_by(Employee.employee_code.asc())
        )
    ).all()
    return [_employee_to_response(emp, role, dept) for emp, role, dept in rows]


async def create_employee(
    db: AsyncSession,
    session: AuthSessionData,
    payload: EmployeeCreateRequest,
) -> EmployeeOnboardingResponse:
    """Onboard a new employee with a one-time activation code (no admin-set password)."""
    normalized_email = payload.email.strip().lower()

    duplicate_code = (
        await db.execute(
            select(Employee).where(
                Employee.tenant_id == session.tenant_id,
                Employee.employee_code == payload.employee_code,
            )
        )
    ).scalar_one_or_none()
    if duplicate_code is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Employee code '{payload.employee_code}' already exists in this organization.",
        )

    duplicate_email = (
        await db.execute(
            select(Employee).where(
                Employee.tenant_id == session.tenant_id,
                func.lower(Employee.email) == normalized_email,
            )
        )
    ).scalar_one_or_none()
    if duplicate_email is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Email '{normalized_email}' is already registered in this organization.",
        )

    role, dept = await _validate_employee_role_and_department(
        db,
        session,
        role_id=payload.role_id,
        department_id=payload.department_id,
    )

    plain_code = generate_one_time_code()
    expires_at = datetime.now(UTC) + timedelta(hours=payload.activation_ttl_hours)

    emp = Employee(
        tenant_id=session.tenant_id,
        department_id=dept.id if dept else None,
        role_id=role.id,
        employee_code=payload.employee_code,
        full_name=payload.full_name.strip(),
        email=normalized_email,
        password_hash=None,
        activation_code_hash=hash_one_time_code(plain_code),
        activation_expires_at=expires_at,
        activation_attempts=0,
        access_expires_at=payload.access_expires_at,
        is_active=True,
    )
    db.add(emp)
    await db.flush()

    await _record_audit(
        db,
        session,
        action="employee.created",
        resource_type="employee",
        resource_id=str(emp.id),
        details={
            "employee_code": emp.employee_code,
            "email": emp.email,
            "role_code": role.code,
            "department_id": str(dept.id) if dept else None,
            "activation_expires_at": expires_at.isoformat(),
        },
    )
    await db.flush()
    await db.refresh(emp)
    base = _employee_to_response(emp, role, dept)
    return EmployeeOnboardingResponse(
        **base.model_dump(),
        activation_code=plain_code,
        activation_expires_at=expires_at,
    )


async def issue_employee_reset_code(
    db: AsyncSession,
    session: AuthSessionData,
    employee_id: uuid.UUID,
    ttl_hours: int,
    redis_client: aioredis.Redis,
) -> EmployeeOnboardingResponse:
    """Clear an employee's forgotten password, revoke live sessions, and issue a one-time reset code."""
    row = (
        await db.execute(
            select(Employee, Role, Department)
            .join(Role, Role.id == Employee.role_id)
            .outerjoin(Department, Department.id == Employee.department_id)
            .where(Employee.tenant_id == session.tenant_id, Employee.id == employee_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found.")

    emp, role, dept = row

    if emp.id == session.employee_id or role.role_tier == "content_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Content Admin password resets are managed by the Platform Operator.",
        )

    if not emp.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot issue a reset code for an inactive employee.",
        )

    plain_code = generate_one_time_code()
    expires_at = datetime.now(UTC) + timedelta(hours=ttl_hours)

    emp.password_hash = None
    emp.activation_code_hash = hash_one_time_code(plain_code)
    emp.activation_expires_at = expires_at
    emp.activation_attempts = 0

    await _record_audit(
        db,
        session,
        action="employee.reset_code_issued",
        resource_type="employee",
        resource_id=str(emp.id),
        details={
            "employee_code": emp.employee_code,
            "activation_expires_at": expires_at.isoformat(),
        },
    )
    await db.flush()
    await db.refresh(emp)
    await revoke_all_user_sessions(redis_client, session.tenant_id, emp.id)

    base = _employee_to_response(emp, role, dept)
    return EmployeeOnboardingResponse(
        **base.model_dump(),
        activation_code=plain_code,
        activation_expires_at=expires_at,
    )


async def update_employee(
    db: AsyncSession,
    session: AuthSessionData,
    employee_id: uuid.UUID,
    payload: EmployeeUpdateRequest,
    redis_client: aioredis.Redis,
) -> EmployeeResponse:
    """Update an employee's profile, email, status, role, or department and purge stale Redis sessions."""
    row = (
        await db.execute(
            select(Employee, Role, Department)
            .join(Role, Role.id == Employee.role_id)
            .outerjoin(Department, Department.id == Employee.department_id)
            .where(Employee.tenant_id == session.tenant_id, Employee.id == employee_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found.")

    emp, current_role, current_dept = row

    if emp.id == session.employee_id:
        if payload.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot deactivate your own Super Admin account.",
            )
        if payload.role_id is not None and payload.role_id != current_role.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot change your own Super Admin role.",
            )

    security_changed = False

    if payload.full_name is not None:
        emp.full_name = payload.full_name.strip()
    if payload.email is not None:
        normalized_email = payload.email.strip().lower()
        if normalized_email != emp.email:
            duplicate_email = (
                await db.execute(
                    select(Employee).where(
                        Employee.tenant_id == session.tenant_id,
                        func.lower(Employee.email) == normalized_email,
                        Employee.id != emp.id,
                    )
                )
            ).scalar_one_or_none()
            if duplicate_email is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Email '{normalized_email}' is already registered in this organization.",
                )
            emp.email = normalized_email
            security_changed = True
    if payload.is_active is not None and payload.is_active != emp.is_active:
        emp.is_active = payload.is_active
        security_changed = True
    if payload.clear_access_expiry:
        emp.access_expires_at = None
        security_changed = True
    elif payload.access_expires_at is not None:
        emp.access_expires_at = payload.access_expires_at
        security_changed = True

    target_role_id = payload.role_id if payload.role_id is not None else current_role.id
    if payload.clear_department:
        target_dept_id: uuid.UUID | None = None
    elif payload.department_id is not None:
        target_dept_id = payload.department_id
    else:
        target_dept_id = current_dept.id if current_dept else None

    if payload.role_id is not None or payload.department_id is not None or payload.clear_department:
        new_role, new_dept = await _validate_employee_role_and_department(
            db,
            session,
            role_id=target_role_id,
            department_id=target_dept_id,
        )
        if new_role.id != emp.role_id or (new_dept.id if new_dept else None) != emp.department_id:
            security_changed = True
        emp.role_id = new_role.id
        emp.department_id = new_dept.id if new_dept else None
    else:
        new_role, new_dept = current_role, current_dept

    await _record_audit(
        db,
        session,
        action="employee.updated",
        resource_type="employee",
        resource_id=str(emp.id),
        details={
            "employee_code": emp.employee_code,
            "email": emp.email,
            "is_active": emp.is_active,
            "role_code": new_role.code,
            "department_id": str(new_dept.id) if new_dept else None,
            "access_expires_at": emp.access_expires_at.isoformat() if emp.access_expires_at else None,
        },
    )
    await db.flush()
    await db.refresh(emp)

    if security_changed:
        await revoke_all_user_sessions(redis_client, session.tenant_id, emp.id)

    return _employee_to_response(emp, new_role, new_dept)


async def get_tenant_quota(db: AsyncSession, session: AuthSessionData) -> TenantQuotaResponse:
    """Return the daily and monthly AI token budget for the Super Admin's organization."""
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == session.tenant_id))
    ).scalar_one()
    return TenantQuotaResponse(
        tenant_id=tenant.id,
        tenant_code=tenant.code,
        tenant_name=tenant.name,
        daily_token_limit=tenant.daily_token_limit,
        monthly_token_limit=tenant.monthly_token_limit,
        updated_at=tenant.updated_at,
    )


async def update_tenant_quota(
    db: AsyncSession,
    session: AuthSessionData,
    payload: TenantQuotaUpdateRequest,
) -> TenantQuotaResponse:
    """Update the tenant-wide daily and monthly AI token limits."""
    if payload.monthly_token_limit < payload.daily_token_limit:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="monthly_token_limit cannot be less than daily_token_limit.",
        )

    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == session.tenant_id))
    ).scalar_one()
    tenant.daily_token_limit = payload.daily_token_limit
    tenant.monthly_token_limit = payload.monthly_token_limit

    await _record_audit(
        db,
        session,
        action="tenant_quota.updated",
        resource_type="tenant",
        resource_id=str(tenant.id),
        details={
            "tenant_code": tenant.code,
            "daily_token_limit": tenant.daily_token_limit,
            "monthly_token_limit": tenant.monthly_token_limit,
        },
    )
    await db.flush()
    await db.refresh(tenant)

    return TenantQuotaResponse(
        tenant_id=tenant.id,
        tenant_code=tenant.code,
        tenant_name=tenant.name,
        daily_token_limit=tenant.daily_token_limit,
        monthly_token_limit=tenant.monthly_token_limit,
        updated_at=tenant.updated_at,
    )


async def list_audit_logs(
    db: AsyncSession, session: AuthSessionData, limit: int = 100
) -> list[AuditLogResponse]:
    """Return recent tamper-evident audit entries for the Super Admin's tenant."""
    capped_limit = max(1, min(limit, 500))
    rows = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.tenant_id == session.tenant_id)
            .order_by(AuditLog.created_at.desc())
            .limit(capped_limit)
        )
    ).scalars().all()
    return [
        AuditLogResponse(
            id=log.id,
            tenant_id=log.tenant_id,
            actor_employee_id=log.actor_employee_id,
            actor_role=log.actor_role,
            action=log.action,
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            details=dict(log.details or {}),
            prev_hash=log.prev_hash,
            entry_hash=log.entry_hash,
            created_at=log.created_at,
        )
        for log in rows
    ]