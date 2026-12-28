"""company_wide_policy_rls

Revision ID: 0023_company_wide_policy_rls
Revises: 0022_platform_content_admin
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0023_company_wide_policy_rls"
down_revision: str | Sequence[str] | None = "0022_platform_content_admin"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Allow approved tenant-local documents tagged policy:company_wide under RLS."""
    op.execute(
        """
        ALTER POLICY documents_select_policy
        ON knowledge_admin_schema.documents
        USING (
            (tenant_id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid)
            AND (
                COALESCE(current_setting('app.role_type', true), '') = 'content_admin'
                OR (
                    COALESCE(current_setting('app.role_type', true), '') = 'employee'
                    AND (
                        (
                            department_id = ANY (
                                COALESCE(
                                    (string_to_array(NULLIF(current_setting('app.authorized_department_ids', true), ''), ','))::uuid[],
                                    ARRAY[]::uuid[]
                                )
                            )
                            AND (
                                status::text = 'approved'
                                OR uploaded_by = (NULLIF(current_setting('app.employee_id', true), ''))::uuid
                            )
                        )
                        OR (
                            status::text = 'approved'
                            AND EXISTS (
                                SELECT 1
                                FROM org_admin_schema.role_cross_department_access rca
                                WHERE rca.tenant_id = documents.tenant_id
                                  AND rca.source_role_id = ANY (
                                      COALESCE(
                                          (string_to_array(NULLIF(current_setting('app.active_role_ids', true), ''), ','))::uuid[],
                                          ARRAY[]::uuid[]
                                      )
                                  )
                                  AND rca.target_department_id = documents.department_id
                                  AND (
                                      cardinality(rca.allowed_doc_types) = 0
                                      OR documents.doc_type::text = ANY (rca.allowed_doc_types::text[])
                                  )
                            )
                        )
                        OR (
                            status::text = 'approved'
                            AND scope_key IS NOT NULL
                            AND scope_key::text = ANY (
                                COALESCE(
                                    string_to_array(NULLIF(current_setting('app.authorized_scope_keys', true), ''), ','),
                                    ARRAY[]::text[]
                                )
                            )
                        )
                        OR (
                            status::text = 'approved'
                            AND scope_key::text = 'policy:company_wide'
                        )
                    )
                )
            )
        )
        """
    )


def downgrade() -> None:
    """Restore original documents_select_policy without policy:company_wide."""
    op.execute(
        """
        ALTER POLICY documents_select_policy
        ON knowledge_admin_schema.documents
        USING (
            (tenant_id = (NULLIF(current_setting('app.tenant_id', true), ''))::uuid)
            AND (
                COALESCE(current_setting('app.role_type', true), '') = 'content_admin'
                OR (
                    COALESCE(current_setting('app.role_type', true), '') = 'employee'
                    AND (
                        (
                            department_id = ANY (
                                COALESCE(
                                    (string_to_array(NULLIF(current_setting('app.authorized_department_ids', true), ''), ','))::uuid[],
                                    ARRAY[]::uuid[]
                                )
                            )
                            AND (
                                status::text = 'approved'
                                OR uploaded_by = (NULLIF(current_setting('app.employee_id', true), ''))::uuid
                            )
                        )
                        OR (
                            status::text = 'approved'
                            AND EXISTS (
                                SELECT 1
                                FROM org_admin_schema.role_cross_department_access rca
                                WHERE rca.tenant_id = documents.tenant_id
                                  AND rca.source_role_id = ANY (
                                      COALESCE(
                                          (string_to_array(NULLIF(current_setting('app.active_role_ids', true), ''), ','))::uuid[],
                                          ARRAY[]::uuid[]
                                      )
                                  )
                                  AND rca.target_department_id = documents.department_id
                                  AND (
                                      cardinality(rca.allowed_doc_types) = 0
                                      OR documents.doc_type::text = ANY (rca.allowed_doc_types::text[])
                                  )
                            )
                        )
                        OR (
                            status::text = 'approved'
                            AND scope_key IS NOT NULL
                            AND scope_key::text = ANY (
                                COALESCE(
                                    string_to_array(NULLIF(current_setting('app.authorized_scope_keys', true), ''), ','),
                                    ARRAY[]::text[]
                                )
                            )
                        )
                    )
                )
            )
        )
        """
    )