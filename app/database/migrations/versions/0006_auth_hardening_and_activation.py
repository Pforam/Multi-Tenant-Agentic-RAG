"""Add one-time activation/reset codes, access expiry, and tenant-scoped email uniqueness.

Revision ID: 0006_auth_hardening
Revises: 0005_simplify_org_schema
Create Date: 2026-12-16
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006_auth_hardening"
down_revision: str | None = "0005_simplify_org_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE org_admin_schema.employees
            ALTER COLUMN password_hash DROP NOT NULL,
            ADD COLUMN activation_code_hash TEXT NULL,
            ADD COLUMN activation_expires_at TIMESTAMPTZ NULL,
            ADD COLUMN activation_attempts INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN access_expires_at TIMESTAMPTZ NULL;
        """
    )
    op.execute(
        """
        UPDATE org_admin_schema.employees
        SET email = LOWER(TRIM(email));
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_employees_tenant_email_lower
        ON org_admin_schema.employees (tenant_id, LOWER(email));
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS org_admin_schema.uq_employees_tenant_email_lower;")
    op.execute(
        """
        ALTER TABLE org_admin_schema.employees
            DROP COLUMN IF EXISTS access_expires_at,
            DROP COLUMN IF EXISTS activation_attempts,
            DROP COLUMN IF EXISTS activation_expires_at,
            DROP COLUMN IF EXISTS activation_code_hash;
        """
    )