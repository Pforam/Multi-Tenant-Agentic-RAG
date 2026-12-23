"""Align employee_memories RLS policy with tenant/employee session settings.

Revision ID: 0021_fix_employee_memories_rls
Revises: 0020_employee_memories_rls
Create Date: 2026-12-22 12:10:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0021_fix_employee_memories_rls"
down_revision: str | Sequence[str] | None = "0020_employee_memories_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Ensure policy handles missing employee GUC safely while keeping tenant isolation."""
    op.execute("DROP POLICY IF EXISTS employee_memories_isolation ON system_schema.employee_memories;")
    op.execute(
        """
        CREATE POLICY employee_memories_isolation ON system_schema.employee_memories
            USING (
                tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
                AND (
                    NULLIF(current_setting('app.current_employee_id', true), '') IS NULL
                    OR employee_id = NULLIF(current_setting('app.current_employee_id', true), '')::uuid
                )
            )
            WITH CHECK (
                tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
                AND (
                    NULLIF(current_setting('app.current_employee_id', true), '') IS NULL
                    OR employee_id = NULLIF(current_setting('app.current_employee_id', true), '')::uuid
                )
            );
        """
    )


def downgrade() -> None:
    """Restore strict dual-GUC policy."""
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