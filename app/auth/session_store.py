import uuid
from typing import Literal

import redis.asyncio as aioredis
from pydantic import BaseModel

from app.schemas.auth import (
    AuthSessionResponse,
    CrossDepartmentGrantInfo,
    DepartmentMembershipInfo,
)

SESSION_KEY_PREFIX = "auth:session:"


class AuthSessionData(BaseModel):
    """Server-side session state stored in Redis and keyed by JWT jti."""

    jti: str
    tenant_id: uuid.UUID
    tenant_code: str
    tenant_name: str
    employee_id: uuid.UUID
    employee_code: str
    full_name: str
    role_type: Literal["super_admin", "content_admin", "employee"]
    active_department_id: uuid.UUID | None
    active_role_ids: list[uuid.UUID]
    departments: list[DepartmentMembershipInfo]
    cross_department_grants: list[CrossDepartmentGrantInfo]
    authorized_scope_keys: list[str]
    tenant_permissions: list[str]

    def authorized_department_ids(self) -> list[uuid.UUID]:
        """Return all home department IDs this user belongs to."""
        return [dept.department_id for dept in self.departments]

    def active_department(self) -> DepartmentMembershipInfo | None:
        """Return the active department membership record if one is selected."""
        if self.active_department_id is None:
            return None
        for dept in self.departments:
            if dept.department_id == self.active_department_id:
                return dept
        return None

    def effective_permissions(self) -> set[str]:
        """Compute exact permissions for the user's current server-validated context."""
        if self.role_type == "super_admin":
            return set(self.tenant_permissions)

        if self.role_type == "content_admin":
            perms = set(self.tenant_permissions)
            perms.add("feedback:submit")
            return perms

        # All operational users (employees, leads, and CXOs) can submit feedback
        standing_allowed = {
            "documents:home_department_read",
            "documents:download",
        }
        perms = set(self.tenant_permissions)
        perms.add("feedback:submit")

        for dept in self.departments:
            perms.update(p for p in dept.permissions if p in standing_allowed)

        if any(g.grant_type == "executive_scope" for g in self.cross_department_grants):
            perms.add("documents:executive_scope_read")
        if any(g.grant_type == "cross_department" for g in self.cross_department_grants):
            perms.add("documents:cross_department_read")
        if self.authorized_scope_keys:
            perms.add("documents:case_or_project_read")

        current_dept = self.active_department()
        if current_dept is not None:
            perms.update(current_dept.permissions)
        return perms

    def workspace_route(self) -> str:
        """Return the authorized UI landing route for this role."""
        if self.role_type == "super_admin":
            return "/super-admin"
        if self.role_type == "content_admin":
            return "/content-admin"
        return "/workspace"

    def to_response(self) -> AuthSessionResponse:
        """Serialize session data for API responses."""
        return AuthSessionResponse(
            tenant_id=self.tenant_id,
            tenant_code=self.tenant_code,
            tenant_name=self.tenant_name,
            employee_id=self.employee_id,
            employee_code=self.employee_code,
            full_name=self.full_name,
            role_type=self.role_type,
            active_department_id=self.active_department_id,
            departments=self.departments,
            cross_department_grants=self.cross_department_grants,
            authorized_scope_keys=self.authorized_scope_keys,
            effective_permissions=sorted(self.effective_permissions()),
            workspace_route=self.workspace_route(),
        )


def _session_key(jti: str) -> str:
    return f"{SESSION_KEY_PREFIX}{jti}"


async def save_auth_session(
    redis_client: aioredis.Redis,
    session_data: AuthSessionData,
    ttl_seconds: int,
) -> None:
    """Persist a new server-validated session in Redis."""
    await redis_client.set(
        _session_key(session_data.jti),
        session_data.model_dump_json(),
        ex=ttl_seconds,
    )


async def get_auth_session(
    redis_client: aioredis.Redis,
    jti: str,
) -> AuthSessionData | None:
    """Load an active session from Redis; returns None if expired or revoked."""
    raw = await redis_client.get(_session_key(jti))
    if raw is None:
        return None
    return AuthSessionData.model_validate_json(raw)


async def update_active_department_in_session(
    redis_client: aioredis.Redis,
    session_data: AuthSessionData,
    new_department_id: uuid.UUID,
) -> AuthSessionData:
    """Update active_department_id in Redis while preserving remaining TTL."""
    key = _session_key(session_data.jti)
    ttl = await redis_client.ttl(key)
    updated = session_data.model_copy(update={"active_department_id": new_department_id})
    await redis_client.set(
        key,
        updated.model_dump_json(),
        ex=ttl if ttl and ttl > 0 else 3600,
    )
    return updated


async def revoke_auth_session(redis_client: aioredis.Redis, jti: str) -> None:
    """Immediately invalidate a session on logout or privilege revocation."""
    await redis_client.delete(_session_key(jti))