"""Simplify org_admin_schema to 6 tables, role-based capabilities, and tenant quotas.

Revision ID: 0005_simplify_org_schema
Revises: 0004_citus_pgvector_feedback
Create Date: 2026-12-15
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005_simplify_org_schema"
down_revision: str | None = "0004_citus_pgvector_feedback"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Tenant-level daily and monthly token quotas + Super Admin update policy
    op.execute(
        """
        ALTER TABLE org_admin_schema.tenants
            ADD COLUMN daily_token_limit INTEGER NOT NULL DEFAULT 1000000,
            ADD COLUMN monthly_token_limit INTEGER NOT NULL DEFAULT 25000000;
        """
    )
    op.execute(
        """
        CREATE POLICY tenant_super_admin_update ON org_admin_schema.tenants
            FOR UPDATE
            USING (
                id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid
                AND COALESCE(current_setting('app.role_type', true), '') = 'super_admin'
            )
            WITH CHECK (
                id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid
                AND COALESCE(current_setting('app.role_type', true), '') = 'super_admin'
            );
        """
    )

    # 2. Condition-based role tiers and upload/download flags directly on roles
    op.execute(
        """
        ALTER TABLE org_admin_schema.roles
            ADD COLUMN role_tier VARCHAR(32) NOT NULL DEFAULT 'staff',
            ADD COLUMN can_upload BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN can_download BOOLEAN NOT NULL DEFAULT true;
        """
    )
    op.execute(
        """
        UPDATE org_admin_schema.roles r
        SET
            role_tier = CASE
                WHEN r.code = 'super_admin' THEN 'super_admin'
                WHEN r.code = 'content_admin' THEN 'content_admin'
                WHEN r.scope = 'tenant' THEN 'executive'
                WHEN EXISTS (
                    SELECT 1
                    FROM org_admin_schema.role_permissions rp
                    JOIN org_admin_schema.permissions p ON p.id = rp.permission_id
                    WHERE rp.role_id = r.id AND p.code = 'documents:upload'
                ) THEN 'lead'
                ELSE 'staff'
            END,
            can_upload = (
                r.code = 'content_admin'
                OR EXISTS (
                    SELECT 1
                    FROM org_admin_schema.role_permissions rp
                    JOIN org_admin_schema.permissions p ON p.id = rp.permission_id
                    WHERE rp.role_id = r.id AND p.code = 'documents:upload'
                )
            ),
            can_download = (
                r.code <> 'super_admin'
                AND (
                    r.code = 'content_admin'
                    OR EXISTS (
                        SELECT 1
                        FROM org_admin_schema.role_permissions rp
                        JOIN org_admin_schema.permissions p ON p.id = rp.permission_id
                        WHERE rp.role_id = r.id AND p.code = 'documents:download'
                    )
                )
            );
        """
    )

    # 3. Single home department_id and role_id directly on employees
    op.execute(
        """
        ALTER TABLE org_admin_schema.employees
            ADD COLUMN department_id UUID REFERENCES org_admin_schema.departments(id) ON DELETE SET NULL,
            ADD COLUMN role_id UUID REFERENCES org_admin_schema.roles(id) ON DELETE RESTRICT;
        """
    )
    op.execute(
        """
        UPDATE org_admin_schema.employees e
        SET
            department_id = sub.department_id,
            role_id = sub.role_id
        FROM (
            SELECT DISTINCT ON (ed.employee_id)
                ed.employee_id,
                ed.department_id,
                ed.role_id
            FROM org_admin_schema.employee_departments ed
            ORDER BY ed.employee_id, ed.is_primary DESC, ed.created_at ASC
        ) sub
        WHERE e.id = sub.employee_id;
        """
    )
    op.execute(
        """
        UPDATE org_admin_schema.employees e
        SET role_id = sub.role_id
        FROM (
            SELECT DISTINCT ON (tra.employee_id)
                tra.employee_id,
                tra.role_id
            FROM org_admin_schema.tenant_role_assignments tra
            ORDER BY tra.employee_id, tra.created_at ASC
        ) sub
        WHERE e.id = sub.employee_id AND e.role_id IS NULL;
        """
    )
    op.execute(
        """
        UPDATE org_admin_schema.employees e
        SET role_id = (
            SELECT r.id
            FROM org_admin_schema.roles r
            WHERE r.tenant_id = e.tenant_id AND r.role_tier = 'staff'
            LIMIT 1
        )
        WHERE e.role_id IS NULL;
        """
    )
    op.execute(
        """
        ALTER TABLE org_admin_schema.employees
            ALTER COLUMN role_id SET NOT NULL;
        """
    )

    # 4. Allow tenant-wide users (department_id IS NULL) to log token usage
    op.execute(
        """
        ALTER TABLE system_schema.quota_usage
            ALTER COLUMN department_id DROP NOT NULL;
        """
    )

    # 5. Drop unused and redundant org_admin_schema tables
    op.execute("DROP TABLE IF EXISTS org_admin_schema.tenant_api_keys CASCADE;")
    op.execute("DROP TABLE IF EXISTS org_admin_schema.department_quotas CASCADE;")
    op.execute("DROP TABLE IF EXISTS org_admin_schema.employee_departments CASCADE;")
    op.execute("DROP TABLE IF EXISTS org_admin_schema.tenant_role_assignments CASCADE;")
    op.execute("DROP TABLE IF EXISTS org_admin_schema.role_permissions CASCADE;")
    op.execute("DROP TABLE IF EXISTS org_admin_schema.permissions CASCADE;")


def downgrade() -> None:
    raise NotImplementedError("Downgrade from simplified 6-table org_admin_schema is not supported.")