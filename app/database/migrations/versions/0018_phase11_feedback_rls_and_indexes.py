"""Restore pending-only feedback INSERT RLS, add indexes/check, and tighten audit_logs SELECT.

Revision ID: 0018_phase11_feedback_rls
Revises: 1f094e3aa94a
Create Date: 2026-12-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018_phase11_feedback_rls"
down_revision: str | Sequence[str] | None = "1f094e3aa94a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CUR_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
_CUR_EMP = "NULLIF(current_setting('app.employee_id', true), '')::uuid"
_CUR_ROLE = "COALESCE(current_setting('app.role_type', true), '')"
_AUTH_DEPTS = (
    "COALESCE(string_to_array("
    "NULLIF(current_setting('app.authorized_department_ids', true), ''), ','"
    ")::uuid[], ARRAY[]::uuid[])"
)
_ACTIVE_ROLES = (
    "COALESCE(string_to_array("
    "NULLIF(current_setting('app.active_role_ids', true), ''), ','"
    ")::uuid[], ARRAY[]::uuid[])"
)
_AUTH_SCOPES = (
    "COALESCE(string_to_array("
    "NULLIF(current_setting('app.authorized_scope_keys', true), ''), ','"
    "), ARRAY[]::text[])"
)


def upgrade() -> None:
    """Enforce pending-only feedback inserts, queue indexes, status check, and audit SELECT."""
    op.execute("DROP POLICY IF EXISTS feedback_insert_policy ON knowledge_admin_schema.feedback")
    op.execute(
        f"""
        CREATE POLICY feedback_insert_policy ON knowledge_admin_schema.feedback
        FOR INSERT
        WITH CHECK (
            tenant_id = {_CUR_TENANT}
            AND submitted_by = {_CUR_EMP}
            AND status = 'pending'
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR (
                    {_CUR_ROLE} = 'employee'
                    AND (
                        department_id = ANY({_AUTH_DEPTS})
                        OR EXISTS (
                            SELECT 1
                            FROM org_admin_schema.role_cross_department_access rca
                            WHERE rca.tenant_id = feedback.tenant_id
                              AND rca.source_role_id = ANY({_ACTIVE_ROLES})
                              AND rca.target_department_id = feedback.department_id
                        )
                        OR EXISTS (
                            SELECT 1
                            FROM knowledge_admin_schema.documents d
                            WHERE d.tenant_id = feedback.tenant_id
                              AND d.department_id = feedback.department_id
                              AND d.status = 'approved'
                              AND d.scope_key IS NOT NULL
                              AND d.scope_key::text = ANY({_AUTH_SCOPES})
                        )
                    )
                )
            )
        )
        """
    )

    op.execute(
        """
        ALTER TABLE knowledge_admin_schema.feedback
            ADD CONSTRAINT ck_feedback_status
            CHECK (status IN ('pending', 'approved', 'denied'))
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_feedback_tenant_status
        ON knowledge_admin_schema.feedback (tenant_id, status)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_feedback_tenant_submitted_by
        ON knowledge_admin_schema.feedback (tenant_id, submitted_by)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_feedback_tenant_dept
        ON knowledge_admin_schema.feedback (tenant_id, department_id)
        """
    )

    op.execute("DROP POLICY IF EXISTS audit_logs_select_policy ON system_schema.audit_logs")
    op.execute(
        f"""
        CREATE POLICY audit_logs_select_policy ON system_schema.audit_logs
        FOR SELECT
        USING (
            tenant_id = {_CUR_TENANT}
            AND {_CUR_ROLE} = 'content_admin'
        )
        """
    )


def downgrade() -> None:
    """Revert Phase 11 feedback RLS/index/check updates and audit_logs SELECT policy."""
    op.execute("DROP POLICY IF EXISTS audit_logs_select_policy ON system_schema.audit_logs")
    op.execute(
        f"""
        CREATE POLICY audit_logs_select_policy ON system_schema.audit_logs
        FOR SELECT
        USING (
            tenant_id = {_CUR_TENANT}
            AND {_CUR_ROLE} = ANY (ARRAY['super_admin'::text, 'content_admin'::text])
        )
        """
    )

    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_feedback_tenant_dept")
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_feedback_tenant_submitted_by")
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_feedback_tenant_status")
    op.execute(
        "ALTER TABLE knowledge_admin_schema.feedback DROP CONSTRAINT IF EXISTS ck_feedback_status"
    )

    op.execute("DROP POLICY IF EXISTS feedback_insert_policy ON knowledge_admin_schema.feedback")
    op.execute(
        f"""
        CREATE POLICY feedback_insert_policy ON knowledge_admin_schema.feedback
        FOR INSERT
        WITH CHECK (
            tenant_id = {_CUR_TENANT}
            AND submitted_by = {_CUR_EMP}
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR (
                    {_CUR_ROLE} = 'employee'
                    AND (
                        department_id = ANY({_AUTH_DEPTS})
                        OR EXISTS (
                            SELECT 1
                            FROM org_admin_schema.role_cross_department_access rca
                            WHERE rca.tenant_id = feedback.tenant_id
                              AND rca.source_role_id = ANY({_ACTIVE_ROLES})
                              AND rca.target_department_id = feedback.department_id
                        )
                        OR EXISTS (
                            SELECT 1
                            FROM knowledge_admin_schema.documents d
                            WHERE d.tenant_id = feedback.tenant_id
                              AND d.department_id = feedback.department_id
                              AND d.status = 'approved'
                              AND d.scope_key IS NOT NULL
                              AND d.scope_key::text = ANY({_AUTH_SCOPES})
                        )
                    )
                )
            )
        )
        """
    )