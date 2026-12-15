from collections.abc import AsyncGenerator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt_handler import AuthenticationError, decode_access_token
from app.auth.session_store import AuthSessionData, get_auth_session
from app.database.session import DbSecurityContext, get_scoped_session

_BEARER_SCHEME = HTTPBearer(auto_error=False)


async def get_current_session(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER_SCHEME)],
) -> AuthSessionData:
    """Authenticate Bearer JWT and retrieve the live server-validated Redis session."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token.",
        )
    try:
        claims = decode_access_token(credentials.credentials)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    session_data = await get_auth_session(request.app.state.redis_client, claims.jti)
    if session_data is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired or been revoked.",
        )
    return session_data


CurrentSession = Annotated[AuthSessionData, Depends(get_current_session)]


async def get_db_session(
    request: Request,
    current_session: CurrentSession,
) -> AsyncGenerator[AsyncSession]:
    """Provide an RLS-enforced database session bound to the authenticated user."""
    ctx = DbSecurityContext(
        tenant_id=current_session.tenant_id,
        employee_id=current_session.employee_id,
        role_type=current_session.role_type,
        active_department_id=current_session.active_department_id,
        authorized_department_ids=current_session.authorized_department_ids(),
        active_role_ids=current_session.active_role_ids(),
        authorized_scope_keys=current_session.authorized_scope_keys,
    )
    async for db in get_scoped_session(request.app.state.db_session_factory, ctx):
        yield db


ScopedDbSession = Annotated[AsyncSession, Depends(get_db_session)]


def require_permission(
    permission_code: str,
) -> Callable[..., Coroutine[Any, Any, AuthSessionData]]:
    """FastAPI dependency enforcing a condition-derived capability or admin permission."""

    async def _checker(current_session: CurrentSession) -> AuthSessionData:
        if permission_code not in current_session.effective_permissions():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permission: {permission_code}",
            )
        return current_session

    return _checker


def forbid_super_admin(current_session: CurrentSession) -> AuthSessionData:
    """Explicit guard blocking Tenant Super Admins from all department content routes."""
    if current_session.role_type == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant Super Admins are prohibited from accessing departmental content.",
        )
    return current_session