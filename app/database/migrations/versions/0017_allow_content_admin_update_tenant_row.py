"""allow_content_admin_update_tenant_row

Revision ID: 1f094e3aa94a
Revises: 4d1aea9042b8
Create Date: 2026-12-21 16:28:15.396779
"""
from collections.abc import Sequence

from alembic import op

revision: str = '1f094e3aa94a'
down_revision: str | Sequence[str] | None = '4d1aea9042b8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Allow Content Admins (not Platform Operator) to update their own tenant row."""
    op.execute(
        "DROP POLICY IF EXISTS tenant_super_admin_update ON org_admin_schema.tenants"
    )
    op.execute(
        """
        CREATE POLICY tenant_content_admin_update
        ON org_admin_schema.tenants
        FOR UPDATE
        USING (
            (id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid)
            AND (COALESCE(current_setting('app.role_type', true), '') = 'content_admin')
        )
        WITH CHECK (
            (id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid)
            AND (COALESCE(current_setting('app.role_type', true), '') = 'content_admin')
        )
        """
    )


def downgrade() -> None:
    """Restore the previous super_admin-only UPDATE policy on tenants."""
    op.execute(
        "DROP POLICY IF EXISTS tenant_content_admin_update ON org_admin_schema.tenants"
    )
    op.execute(
        """
        CREATE POLICY tenant_super_admin_update
        ON org_admin_schema.tenants
        FOR UPDATE
        USING (
            (id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid)
            AND (COALESCE(current_setting('app.role_type', true), '') = 'super_admin')
        )
        WITH CHECK (
            (id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid)
            AND (COALESCE(current_setting('app.role_type', true), '') = 'super_admin')
        )
        """
    )