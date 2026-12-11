"""Add department-linked roles, cross-department grants, and scoped access RLS

Revision ID: 0003_cross_dept_rbac
Revises: 0002_auth_lookup
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_cross_dept_rbac"
down_revision: str | Sequence[str] | None = "0002_auth_lookup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_READ_PERMISSIONS: list[tuple[str, str, str]] = [
    (
        "documents:home_department_read",
        "documents",
        "View approved files in the user's home department",
    ),
    (
        "documents:executive_scope_read",
        "documents",
        "View approved files in explicitly assigned executive departments and categories",
    ),
    (
        "documents:cross_department_read",
        "documents",
        "View approved files in explicitly granted departments and categories",
    ),
    (
        "documents:case_or_project_read",
        "documents",
        "View files connected to a particular patient, case, project, audit, plant, or incident",
    ),
]


def upgrade() -> None:
    # 1. Link department-scoped roles directly to their department (no hierarchy column)
    op.add_column(
        "roles",
        sa.Column(
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=True,
        ),
        schema="org_admin_schema",
    )
    op.create_index("ix_roles_department_id", "roles", ["department_id"], schema="org_admin_schema")
    op.drop_constraint(
        "uq_roles_tenant_scope_code",
        "roles",
        schema="org_admin_schema",
        type_="unique",
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_roles_tenant_dept_scope_code
        ON org_admin_schema.roles (
            COALESCE(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid),
            COALESCE(department_id, '00000000-0000-0000-0000-000000000000'::uuid),
            scope,
            code
        );
        """
    )

    # 2. Standing EXECUTIVE_SCOPE_READ and CROSS_DEPARTMENT_READ rules
    op.create_table(
        "role_cross_department_access",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "source_role_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.roles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("grant_type", sa.String(32), nullable=False),
        sa.Column(
            "target_department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "allowed_doc_types",
            postgresql.ARRAY(sa.String(32)),
            nullable=False,
            server_default=sa.text("ARRAY[]::varchar[]"),
        ),
        sa.Column("can_download", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("can_search_rag", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "source_role_id",
            "grant_type",
            "target_department_id",
            name="uq_role_cross_dept_grant",
        ),
        schema="org_admin_schema",
    )
    op.create_index(
        "ix_role_cross_dept_tenant_role",
        "role_cross_department_access",
        ["tenant_id", "source_role_id"],
        schema="org_admin_schema",
    )

    # 3. Scoped CASE_OR_PROJECT_READ assignments
    op.create_table(
        "scoped_access_assignments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope_key", sa.String(120), nullable=False),
        sa.Column(
            "employee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "role_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.roles.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "target_department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("can_download", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("can_search_rag", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "(employee_id IS NOT NULL OR role_id IS NOT NULL)",
            name="ck_scoped_access_subject",
        ),
        schema="org_admin_schema",
    )
    op.create_index(
        "ix_scoped_access_tenant_scope",
        "scoped_access_assignments",
        ["tenant_id", "scope_key"],
        schema="org_admin_schema",
    )

    # 4. Add optional scope_key on documents
    op.add_column(
        "documents",
        sa.Column("scope_key", sa.String(120), nullable=True),
        schema="knowledge_admin_schema",
    )
    op.create_index(
        "ix_documents_tenant_scope_key",
        "documents",
        ["tenant_id", "scope_key"],
        schema="knowledge_admin_schema",
    )

    # 5. Seed the 4 explicit read permissions and retire broad view_tenant_files
    for code, category, description in NEW_READ_PERMISSIONS:
        op.execute(
            sa.text(
                """
                INSERT INTO org_admin_schema.permissions (code, category, description)
                VALUES (:code, :category, :description)
                ON CONFLICT (code) DO NOTHING
                """
            ).bindparams(code=code, category=category, description=description)
        )

    op.execute(
        """
        INSERT INTO org_admin_schema.role_permissions (role_id, permission_id)
        SELECT rp.role_id, p_new.id
        FROM org_admin_schema.role_permissions rp
        JOIN org_admin_schema.permissions p_old ON p_old.id = rp.permission_id
        CROSS JOIN org_admin_schema.permissions p_new
        WHERE p_old.code = 'documents:view_tenant_files'
          AND p_new.code = 'documents:home_department_read'
        ON CONFLICT DO NOTHING;
        """
    )
    op.execute(
        "DELETE FROM org_admin_schema.permissions WHERE code = 'documents:view_tenant_files'"
    )

    # 6. Runtime grants & RLS on the two new tables
    op.execute(
        """
        GRANT SELECT, INSERT, UPDATE, DELETE
        ON org_admin_schema.role_cross_department_access, org_admin_schema.scoped_access_assignments
        TO rag_app_user
        """
    )
    cur_tenant = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    for tbl in [
        "org_admin_schema.role_cross_department_access",
        "org_admin_schema.scoped_access_assignments",
    ]:
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_all ON {tbl}
            FOR ALL
            USING (tenant_id = {cur_tenant})
            WITH CHECK (tenant_id = {cur_tenant});
            """
        )

    # 7. Update documents and document_versions SELECT policies for the 4 read tiers
    cur_emp = "NULLIF(current_setting('app.employee_id', true), '')::uuid"
    cur_role = "COALESCE(current_setting('app.role_type', true), '')"
    auth_depts = (
        "COALESCE(string_to_array(NULLIF(current_setting('app.authorized_department_ids', true), ''), ',')::uuid[], ARRAY[]::uuid[])"
    )
    active_roles = (
        "COALESCE(string_to_array(NULLIF(current_setting('app.active_role_ids', true), ''), ',')::uuid[], ARRAY[]::uuid[])"
    )
    auth_scopes = (
        "COALESCE(string_to_array(NULLIF(current_setting('app.authorized_scope_keys', true), ''), ','), ARRAY[]::text[])"
    )

    op.execute("DROP POLICY IF EXISTS documents_select_policy ON knowledge_admin_schema.documents")
    op.execute(
        f"""
        CREATE POLICY documents_select_policy ON knowledge_admin_schema.documents
        FOR SELECT
        USING (
            tenant_id = {cur_tenant}
            AND (
                {cur_role} = 'content_admin'
                OR (
                    {cur_role} = 'employee'
                    AND (
                        (
                            department_id = ANY({auth_depts})
                            AND (status = 'approved' OR uploaded_by = {cur_emp})
                        )
                        OR (
                            status = 'approved'
                            AND EXISTS (
                                SELECT 1
                                FROM org_admin_schema.role_cross_department_access rca
                                WHERE rca.tenant_id = documents.tenant_id
                                  AND rca.source_role_id = ANY({active_roles})
                                  AND rca.target_department_id = documents.department_id
                                  AND (
                                      cardinality(rca.allowed_doc_types) = 0
                                      OR documents.doc_type::varchar = ANY(rca.allowed_doc_types)
                                  )
                            )
                        )
                        OR (
                            status = 'approved'
                            AND documents.scope_key IS NOT NULL
                            AND documents.scope_key::text = ANY({auth_scopes})
                        )
                    )
                )
            )
        );
        """
    )

    op.execute(
        "DROP POLICY IF EXISTS doc_versions_select_policy ON knowledge_admin_schema.document_versions"
    )
    op.execute(
        f"""
        CREATE POLICY doc_versions_select_policy ON knowledge_admin_schema.document_versions
        FOR SELECT
        USING (
            tenant_id = {cur_tenant}
            AND EXISTS (
                SELECT 1
                FROM knowledge_admin_schema.documents d
                WHERE d.id = document_versions.document_id
            )
        );
        """
    )


def downgrade() -> None:
    op.drop_column("documents", "scope_key", schema="knowledge_admin_schema")
    op.drop_table("scoped_access_assignments", schema="org_admin_schema")
    op.drop_table("role_cross_department_access", schema="org_admin_schema")
    op.drop_index("uq_roles_tenant_dept_scope_code", table_name="roles", schema="org_admin_schema")
    op.drop_column("roles", "department_id", schema="org_admin_schema")