"""platform_operator_functions_and_deactivate_tenant_super_admins

Revision ID: f38e305e1939
Revises: 0014_platform_operator_role
Create Date: 2026-12-21 12:22:02.395344
"""
from collections.abc import Sequence

from alembic import op

revision: str = 'f38e305e1939'
down_revision: str | Sequence[str] | None = '0014_platform_operator_role'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create platform operator SECURITY DEFINER functions and deactivate tenant super_admins."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.platform_list_tenants()
        RETURNS TABLE (
            id uuid,
            code text,
            name text,
            is_active boolean,
            employee_count integer,
            active_employee_count integer
        )
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, org_admin_schema
        AS $$
            SELECT
                t.id,
                t.code::text,
                t.name::text,
                t.is_active,
                COUNT(e.id)::integer AS employee_count,
                COUNT(e.id) FILTER (WHERE e.is_active)::integer AS active_employee_count
            FROM org_admin_schema.tenants t
            LEFT JOIN org_admin_schema.employees e
                ON e.tenant_id = t.id
            GROUP BY t.id, t.code, t.name, t.is_active
            ORDER BY t.code;
        $$
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.platform_create_tenant(
            p_id uuid,
            p_code text,
            p_name text
        )
        RETURNS TABLE (
            id uuid,
            code text,
            name text,
            is_active boolean,
            employee_count integer,
            active_employee_count integer
        )
        LANGUAGE sql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, org_admin_schema
        AS $$
            INSERT INTO org_admin_schema.tenants (id, code, name, is_active)
            VALUES (p_id, p_code, p_name, true)
            RETURNING id, code::text, name::text, is_active, 0::integer, 0::integer;
        $$
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.platform_set_tenant_active(
            p_tenant_id uuid,
            p_is_active boolean
        )
        RETURNS TABLE (
            id uuid,
            code text,
            name text,
            is_active boolean,
            employee_count integer,
            active_employee_count integer
        )
        LANGUAGE sql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, org_admin_schema
        AS $$
            UPDATE org_admin_schema.tenants t
            SET is_active = p_is_active
            WHERE t.id = p_tenant_id
            RETURNING
                t.id,
                t.code::text,
                t.name::text,
                t.is_active,
                (
                    SELECT COUNT(*)::integer
                    FROM org_admin_schema.employees e
                    WHERE e.tenant_id = t.id
                ) AS employee_count,
                (
                    SELECT COUNT(*)::integer
                    FROM org_admin_schema.employees e
                    WHERE e.tenant_id = t.id AND e.is_active
                ) AS active_employee_count;
        $$
        """
    )

    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.platform_list_tenants() FROM PUBLIC"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.platform_create_tenant(uuid, text, text) FROM PUBLIC"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.platform_set_tenant_active(uuid, boolean) FROM PUBLIC"
    )

    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.platform_list_tenants() TO rag_app_user"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.platform_create_tenant(uuid, text, text) TO rag_app_user"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.platform_set_tenant_active(uuid, boolean) TO rag_app_user"
    )

    op.execute(
        """
        UPDATE org_admin_schema.employees e
        SET is_active = false
        FROM org_admin_schema.roles r
        WHERE e.role_id = r.id
          AND r.role_tier = 'super_admin'
        """
    )


def downgrade() -> None:
    """Re-activate tenant super_admins and drop platform operator functions."""
    op.execute(
        """
        UPDATE org_admin_schema.employees e
        SET is_active = true
        FROM org_admin_schema.roles r
        WHERE e.role_id = r.id
          AND r.role_tier = 'super_admin'
        """
    )
    op.execute(
        "DROP FUNCTION IF EXISTS org_admin_schema.platform_set_tenant_active(uuid, boolean)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS org_admin_schema.platform_create_tenant(uuid, text, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS org_admin_schema.platform_list_tenants()"
    )