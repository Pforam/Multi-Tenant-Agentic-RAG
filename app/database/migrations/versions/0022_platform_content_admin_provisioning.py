"""platform_content_admin_provisioning

Revision ID: 0022_platform_content_admin
Revises: <paste the exact revision = "..." from your 0021 file>
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0022_platform_content_admin"
down_revision: str | Sequence[str] | None = "0021_fix_employee_memories_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add SECURITY DEFINER functions for starter Content Admin provisioning and reset codes."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.platform_create_tenant_with_admin(
            p_tenant_id uuid,
            p_tenant_code text,
            p_tenant_name text,
            p_admin_id uuid,
            p_admin_code text,
            p_admin_full_name text,
            p_admin_email text,
            p_activation_code_hash text,
            p_activation_expires_at timestamptz
        )
        RETURNS TABLE (
            tenant_id uuid,
            tenant_code text,
            tenant_name text,
            is_active boolean,
            employee_count integer,
            active_employee_count integer,
            admin_id uuid,
            admin_code text,
            admin_full_name text,
            admin_email text
        )
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, org_admin_schema
        AS $$
        DECLARE
            v_role_id uuid;
        BEGIN
            SELECT r.id INTO v_role_id
            FROM org_admin_schema.roles r
            WHERE r.role_tier = 'content_admin'
              AND (r.tenant_id IS NULL OR r.tenant_id = p_tenant_id)
            ORDER BY r.tenant_id NULLS LAST
            LIMIT 1;

            IF v_role_id IS NULL THEN
                RAISE EXCEPTION 'content_admin system role not found';
            END IF;

            INSERT INTO org_admin_schema.tenants (id, code, name, is_active)
            VALUES (p_tenant_id, p_tenant_code, p_tenant_name, true);

            INSERT INTO org_admin_schema.employees (
                id,
                tenant_id,
                department_id,
                role_id,
                employee_code,
                full_name,
                email,
                password_hash,
                activation_code_hash,
                activation_expires_at,
                activation_attempts,
                is_active
            )
            VALUES (
                p_admin_id,
                p_tenant_id,
                NULL,
                v_role_id,
                p_admin_code,
                p_admin_full_name,
                LOWER(p_admin_email),
                NULL,
                p_activation_code_hash,
                p_activation_expires_at,
                0,
                true
            );

            RETURN QUERY
            SELECT
                p_tenant_id,
                p_tenant_code,
                p_tenant_name,
                true,
                1::integer,
                1::integer,
                p_admin_id,
                p_admin_code,
                p_admin_full_name,
                LOWER(p_admin_email);
        END;
        $$
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.platform_reset_content_admin_code(
            p_tenant_id uuid,
            p_activation_code_hash text,
            p_activation_expires_at timestamptz
        )
        RETURNS TABLE (
            tenant_id uuid,
            tenant_code text,
            tenant_name text,
            admin_id uuid,
            admin_code text,
            admin_full_name text,
            admin_email text
        )
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, org_admin_schema
        AS $$
        BEGIN
            RETURN QUERY
            UPDATE org_admin_schema.employees e
            SET
                password_hash = NULL,
                activation_code_hash = p_activation_code_hash,
                activation_expires_at = p_activation_expires_at,
                activation_attempts = 0,
                updated_at = now()
            FROM org_admin_schema.tenants t, org_admin_schema.roles r
            WHERE e.tenant_id = p_tenant_id
              AND t.id = p_tenant_id
              AND e.role_id = r.id
              AND r.role_tier = 'content_admin'
              AND e.is_active = true
              AND e.id = (
                  SELECT e2.id
                  FROM org_admin_schema.employees e2
                  JOIN org_admin_schema.roles r2 ON r2.id = e2.role_id
                  WHERE e2.tenant_id = p_tenant_id
                    AND r2.role_tier = 'content_admin'
                    AND e2.is_active = true
                  ORDER BY e2.created_at ASC
                  LIMIT 1
              )
            RETURNING
                t.id,
                t.code::text,
                t.name::text,
                e.id,
                e.employee_code::text,
                e.full_name::text,
                e.email::text;
        END;
        $$
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION org_admin_schema.platform_list_tenant_employee_ids(
            p_tenant_id uuid
        )
        RETURNS TABLE (employee_id uuid)
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, org_admin_schema
        AS $$
            SELECT e.id
            FROM org_admin_schema.employees e
            WHERE e.tenant_id = p_tenant_id;
        $$
        """
    )

    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.platform_create_tenant_with_admin("
        "uuid, text, text, uuid, text, text, text, text, timestamptz) FROM PUBLIC"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.platform_reset_content_admin_code("
        "uuid, text, timestamptz) FROM PUBLIC"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION org_admin_schema.platform_list_tenant_employee_ids(uuid) FROM PUBLIC"
    )

    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.platform_create_tenant_with_admin("
        "uuid, text, text, uuid, text, text, text, text, timestamptz) TO rag_app_user"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.platform_reset_content_admin_code("
        "uuid, text, timestamptz) TO rag_app_user"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION org_admin_schema.platform_list_tenant_employee_ids(uuid) "
        "TO rag_app_user"
    )


def downgrade() -> None:
    """Drop Content Admin provisioning and reset-code helper functions."""
    op.execute(
        "DROP FUNCTION IF EXISTS org_admin_schema.platform_list_tenant_employee_ids(uuid)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS org_admin_schema.platform_reset_content_admin_code("
        "uuid, text, timestamptz)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS org_admin_schema.platform_create_tenant_with_admin("
        "uuid, text, text, uuid, text, text, text, text, timestamptz)"
    )