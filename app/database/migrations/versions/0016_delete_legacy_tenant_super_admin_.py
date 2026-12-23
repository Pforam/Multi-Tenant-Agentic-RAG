"""delete_legacy_tenant_super_admin_employees

Revision ID: 4d1aea9042b8
Revises: f38e305e1939
Create Date: 2026-12-21 13:09:52.960738
"""
from collections.abc import Sequence

from alembic import op

revision: str = '4d1aea9042b8'
down_revision: str | Sequence[str] | None = 'f38e305e1939'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Hard-delete legacy per-tenant super_admin employee rows (0 FK refs; audit logs kept)."""
    op.execute(
        """
        DELETE FROM org_admin_schema.employees e
        USING org_admin_schema.roles r
        WHERE e.role_id = r.id
          AND r.role_tier = 'super_admin'
          AND e.is_active = false
          AND e.employee_code IN ('KOVA_ADMIN', 'NAV_ADMIN', 'AST_ADMIN')
        """
    )


def downgrade() -> None:
    """Irreversible hard delete; restore from backup or seed script if legacy rows are needed."""
