"""Add per-employee RLS-protected memory table and drop legacy chat tables option.

Revision ID: 0020_employee_memories_rls
Revises: 0019_phase12_drawings_rls
Create Date: 2026-12-22 10:56:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020_employee_memories_rls"
down_revision: str | Sequence[str] | None = "0019_phase12_drawings_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create system_schema.employee_memories with strict per-employee RLS."""
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS system_schema.employee_memories (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id UUID NOT NULL,
            employee_id UUID NOT NULL,
            memory_key VARCHAR(120) NOT NULL,
            content TEXT NOT NULL,
            source_document_ids UUID[] NOT NULL DEFAULT '{}'::uuid[],
            source_feedback_id UUID NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NULL,
            UNIQUE (tenant_id, employee_id, memory_key)
        );
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_employee_memories_tenant_employee
            ON system_schema.employee_memories (tenant_id, employee_id);
        """
    )
    op.execute("ALTER TABLE system_schema.employee_memories ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE system_schema.employee_memories FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS employee_memories_isolation ON system_schema.employee_memories;")
    op.execute(
        """
        CREATE POLICY employee_memories_isolation ON system_schema.employee_memories
            USING (
                tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
                AND employee_id = NULLIF(current_setting('app.current_employee_id', true), '')::uuid
            )
            WITH CHECK (
                tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
                AND employee_id = NULLIF(current_setting('app.current_employee_id', true), '')::uuid
            );
        """
    )
    op.execute(
        """
        GRANT SELECT, INSERT, UPDATE, DELETE
            ON system_schema.employee_memories TO rag_app_user;
        """
    )


def downgrade() -> None:
    """Drop system_schema.employee_memories and its RLS policy."""
    op.execute("DROP POLICY IF EXISTS employee_memories_isolation ON system_schema.employee_memories;")
    op.execute("DROP TABLE IF EXISTS system_schema.employee_memories;")