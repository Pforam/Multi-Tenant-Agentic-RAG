"""Add narrow SECURITY DEFINER helper to fetch latest tenant audit hash.

Revision ID: 0007_audit_hash_lookup
Revises: 0006_auth_hardening
Create Date: 2026-12-16
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007_audit_hash_lookup"
down_revision: str | None = "0006_auth_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION system_schema.get_latest_audit_hash(p_tenant_id UUID)
        RETURNS VARCHAR(64)
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = system_schema, pg_temp
        AS $$
            SELECT COALESCE(
                (
                    SELECT entry_hash
                    FROM system_schema.audit_logs
                    WHERE tenant_id = p_tenant_id
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                ),
                repeat('0', 64)
            );
        $$;
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION system_schema.get_latest_audit_hash(UUID) FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION system_schema.get_latest_audit_hash(UUID) TO rag_app_user;"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS system_schema.get_latest_audit_hash(UUID);")