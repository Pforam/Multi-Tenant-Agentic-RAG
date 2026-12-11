"""Add narrow tenant lookup helper for login

Revision ID: 0002_auth_lookup
Revises: 0001_initial
Create Date: 2026-12-10
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_auth_lookup"
down_revision: str | Sequence[str] | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.resolve_tenant_id_by_code(p_code TEXT)
        RETURNS UUID
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = org_admin_schema, pg_temp
        AS $$
            SELECT id
            FROM org_admin_schema.tenants
            WHERE UPPER(code) = UPPER(TRIM(p_code))
              AND is_active = TRUE
            LIMIT 1;
        $$;
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.resolve_tenant_id_by_code(TEXT) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.resolve_tenant_id_by_code(TEXT) TO rag_app_user"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS org_admin_schema.resolve_tenant_id_by_code(TEXT)")