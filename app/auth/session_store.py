import uuid

import redis.asyncio as aioredis
from pydantic import BaseModel

from app.config import get_settings
from app.schemas.auth import (
    AuthSessionResponse,
    CrossDepartmentGrantInfo,
    RoleTier,
    RoleType,
)

SESSION_KEY_PREFIX = "auth:session:"
USER_SESSIONS_KEY_PREFIX = "auth:user_sessions:"
# Nil UUID used only by the single Platform Operator (never matches any tenant or employee row).
PLATFORM_SENTINEL_ID = uuid.UUID(int=0)


class AuthSessionData(BaseModel):
    """Server-side session state stored in Redis and keyed by JWT jti."""

    jti: str
    tenant_id: uuid.UUID
    tenant_code: str
    tenant_name: str
    employee_id: uuid.UUID
    employee_code: str
    full_name: str
    role_type: RoleType
    role_tier: RoleTier
    role_id: uuid.UUID
    role_code: str
    role_name: str
    can_upload: bool
    can_download: bool
    department_id: uuid.UUID | None
    department_code: str | None
    department_name: str | None
    active_department_id: uuid.UUID | None
    cross_department_grants: list[CrossDepartmentGrantInfo]
    authorized_scope_keys: list[str]

    def authorized_department_ids(self) -> list[uuid.UUID]:
        """Return the employee's home department ID if assigned."""
        return [self.department_id] if self.department_id is not None else []

    def active_role_ids(self) -> list[uuid.UUID]:
        """Return the employee's assigned role ID for RLS cross-department lookups."""
        return [self.role_id]

    def effective_permissions(self) -> set[str]:
        """Derive effective permissions directly from role tier, capability flags, and grants."""
        if self.role_type == "super_admin":
            return {"platform:manage_tenants"}

        if self.role_type == "content_admin":
            return {
                "org:manage_departments",
                "org:manage_roles",
                "org:manage_employees",
                "org:manage_quotas",
                "documents:manage",
                "documents:upload",
                "documents:download",
                "feedback:moderate",
                "feedback:submit",
            }

        perms: set[str] = {"feedback:submit"}
        if self.department_id is not None:
            perms.add("documents:home_department_read")
        if self.can_upload:
            perms.add("documents:upload")
        if self.can_download:
            perms.add("documents:download")
        if any(g.grant_type == "executive_scope" for g in self.cross_department_grants):
            perms.add("documents:executive_scope_read")
        if any(g.grant_type == "cross_department" for g in self.cross_department_grants):
            perms.add("documents:cross_department_read")
        if self.authorized_scope_keys:
            perms.add("documents:case_or_project_read")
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
            role_tier=self.role_tier,
            role_id=self.role_id,
            role_code=self.role_code,
            role_name=self.role_name,
            department_id=self.department_id,
            department_code=self.department_code,
            department_name=self.department_name,
            active_department_id=self.active_department_id,
            cross_department_grants=self.cross_department_grants,
            authorized_scope_keys=self.authorized_scope_keys,
            effective_permissions=sorted(self.effective_permissions()),
            workspace_route=self.workspace_route(),
        )


def _session_key(jti: str) -> str:
    return f"{SESSION_KEY_PREFIX}{jti}"


def _user_sessions_key(tenant_id: uuid.UUID, employee_id: uuid.UUID) -> str:
    return f"{USER_SESSIONS_KEY_PREFIX}{tenant_id}:{employee_id}"


def _effective_idle_ttl(max_ttl_seconds: int) -> int:
    settings = get_settings()
    idle_seconds = max(60, settings.session_idle_timeout_minutes * 60)
    return min(max_ttl_seconds, idle_seconds)


async def save_auth_session(
    redis_client: aioredis.Redis,
    session_data: AuthSessionData,
    ttl_seconds: int,
) -> None:
    """Persist a new server-validated session in Redis and index it under the user."""
    idle_ttl = _effective_idle_ttl(ttl_seconds)
    user_set_key = _user_sessions_key(session_data.tenant_id, session_data.employee_id)
    pipe = redis_client.pipeline()
    pipe.set(_session_key(session_data.jti), session_data.model_dump_json(), ex=idle_ttl)
    pipe.sadd(user_set_key, session_data.jti)
    pipe.expire(user_set_key, max(ttl_seconds, idle_ttl))
    await pipe.execute()


async def get_auth_session(
    redis_client: aioredis.Redis,
    jti: str,
    *,
    refresh_idle_ttl: bool = True,
) -> AuthSessionData | None:
    """Load an active session from Redis and slide its idle expiration forward."""
    key = _session_key(jti)
    raw = await redis_client.get(key)
    if raw is None:
        return None
    session_data = AuthSessionData.model_validate_json(raw)
    if refresh_idle_ttl:
        settings = get_settings()
        idle_seconds = max(60, settings.session_idle_timeout_minutes * 60)
        await redis_client.expire(key, idle_seconds)
    return session_data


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
        ex=ttl if ttl and ttl > 0 else 1800,
    )
    return updated


async def revoke_auth_session(redis_client: aioredis.Redis, jti: str) -> None:
    """Immediately invalidate a single session on logout."""
    key = _session_key(jti)
    raw = await redis_client.get(key)
    pipe = redis_client.pipeline()
    pipe.delete(key)
    if raw is not None:
        session_data = AuthSessionData.model_validate_json(raw)
        pipe.srem(_user_sessions_key(session_data.tenant_id, session_data.employee_id), jti)
    await pipe.execute()


async def revoke_all_user_sessions(
    redis_client: aioredis.Redis,
    tenant_id: uuid.UUID,
    employee_id: uuid.UUID,
) -> int:
    """Immediately invalidate every active session belonging to an employee."""
    user_set_key = _user_sessions_key(tenant_id, employee_id)
    jtis = await redis_client.smembers(user_set_key)
    pipe = redis_client.pipeline()
    for jti in jtis:
        pipe.delete(_session_key(jti))
    pipe.delete(user_set_key)
    await pipe.execute()
    return len(jtis)