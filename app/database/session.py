import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings


@dataclass(frozen=True)
class DbSecurityContext:
    """Server-validated security context injected into PostgreSQL transactions."""

    tenant_id: uuid.UUID
    employee_id: uuid.UUID
    role_type: str  # "super_admin", "content_admin", "employee", or "auth_lookup"
    active_department_id: uuid.UUID | None = None
    authorized_department_ids: Sequence[uuid.UUID] = ()
    active_role_ids: Sequence[uuid.UUID] = ()
    authorized_scope_keys: Sequence[str] = ()


def create_engine_and_sessionmaker(
    database_url: str | None = None,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Build an async SQLAlchemy engine and session factory."""
    url = database_url or get_settings().database_url
    engine = create_async_engine(url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, session_factory


async def set_db_security_context(session: AsyncSession, ctx: DbSecurityContext) -> None:
    """Set transaction-local PostgreSQL settings evaluated by Row-Level Security policies."""
    dept_csv = ",".join(str(dept_id) for dept_id in ctx.authorized_department_ids)
    role_csv = ",".join(str(role_id) for role_id in ctx.active_role_ids)
    scope_csv = ",".join(ctx.authorized_scope_keys)
    active_dept = str(ctx.active_department_id) if ctx.active_department_id else ""
    await session.execute(
        text(
            """
            SELECT
                set_config('app.tenant_id', :tenant_id, true),
                set_config('app.employee_id', :employee_id, true),
                set_config('app.role_type', :role_type, true),
                set_config('app.active_department_id', :active_department_id, true),
                set_config('app.authorized_department_ids', :authorized_department_ids, true),
                set_config('app.active_role_ids', :active_role_ids, true),
                set_config('app.authorized_scope_keys', :authorized_scope_keys, true)
            """
        ),
        {
            "tenant_id": str(ctx.tenant_id),
            "employee_id": str(ctx.employee_id),
            "role_type": ctx.role_type,
            "active_department_id": active_dept,
            "authorized_department_ids": dept_csv,
            "active_role_ids": role_csv,
            "authorized_scope_keys": scope_csv,
        },
    )


async def get_scoped_session(
    session_factory: async_sessionmaker[AsyncSession],
    ctx: DbSecurityContext,
) -> AsyncGenerator[AsyncSession]:
    """Yield a transactional database session bound to a verified tenant/role context."""
    async with session_factory() as session, session.begin():
        await set_db_security_context(session, ctx)
        yield session