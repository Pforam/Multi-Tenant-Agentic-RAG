"""Tighten drawing_annotations RLS to readable document versions and add DELETE policy + indexes.

Revision ID: 0019_phase12_drawings_rls
Revises: 0018_phase11_feedback_rls
Create Date: 2026-12-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019_phase12_drawings_rls"
down_revision: str | Sequence[str] | None = "0018_phase11_feedback_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CUR_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
_CUR_EMP = "NULLIF(current_setting('app.employee_id', true), '')::uuid"
_CUR_ROLE = "COALESCE(current_setting('app.role_type', true), '')"

_VERSION_READ_CHECK = f"""
EXISTS (
    SELECT 1
    FROM knowledge_admin_schema.document_versions dv
    WHERE dv.id = drawing_annotations.document_version_id
      AND dv.tenant_id = drawing_annotations.tenant_id
      AND dv.department_id = drawing_annotations.department_id
      AND (
          {_CUR_ROLE} = 'content_admin'
          OR dv.approval_status = 'approved'
          OR dv.uploaded_by = {_CUR_EMP}
      )
)
""".strip()


def upgrade() -> None:
    """Enforce document-version RLS across SELECT/INSERT/UPDATE/DELETE and add indexes."""
    op.execute(
        "DROP POLICY IF EXISTS annotations_select_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )
    op.execute(
        "DROP POLICY IF EXISTS annotations_insert_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )
    op.execute(
        "DROP POLICY IF EXISTS annotations_modify_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )
    op.execute(
        "DROP POLICY IF EXISTS annotations_delete_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )

    op.execute(
        f"""
        CREATE POLICY annotations_select_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR SELECT
        USING (
            tenant_id = {_CUR_TENANT}
            AND {_CUR_ROLE} IN ('content_admin', 'employee')
            AND {_VERSION_READ_CHECK}
        )
        """
    )

    op.execute(
        f"""
        CREATE POLICY annotations_insert_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR INSERT
        WITH CHECK (
            tenant_id = {_CUR_TENANT}
            AND {_CUR_ROLE} IN ('content_admin', 'employee')
            AND created_by = {_CUR_EMP}
            AND {_VERSION_READ_CHECK}
        )
        """
    )

    op.execute(
        f"""
        CREATE POLICY annotations_modify_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR UPDATE
        USING (
            tenant_id = {_CUR_TENANT}
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR ({_CUR_ROLE} = 'employee' AND created_by = {_CUR_EMP})
            )
            AND {_VERSION_READ_CHECK}
        )
        WITH CHECK (
            tenant_id = {_CUR_TENANT}
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR ({_CUR_ROLE} = 'employee' AND created_by = {_CUR_EMP})
            )
            AND {_VERSION_READ_CHECK}
        )
        """
    )

    op.execute(
        f"""
        CREATE POLICY annotations_delete_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR DELETE
        USING (
            tenant_id = {_CUR_TENANT}
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR ({_CUR_ROLE} = 'employee' AND created_by = {_CUR_EMP})
            )
            AND {_VERSION_READ_CHECK}
        )
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_drawing_annotations_tenant_ver
        ON knowledge_admin_schema.drawing_annotations (tenant_id, document_version_id)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_drawing_annotations_tenant_creator
        ON knowledge_admin_schema.drawing_annotations (tenant_id, created_by)
        """
    )


def downgrade() -> None:
    """Restore original 0001 drawing_annotations policies and remove Phase 12 indexes."""
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_drawing_annotations_tenant_creator")
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_drawing_annotations_tenant_ver")
    op.execute(
        "DROP POLICY IF EXISTS annotations_delete_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )
    op.execute(
        "DROP POLICY IF EXISTS annotations_modify_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )
    op.execute(
        "DROP POLICY IF EXISTS annotations_insert_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )
    op.execute(
        "DROP POLICY IF EXISTS annotations_select_policy "
        "ON knowledge_admin_schema.drawing_annotations"
    )

    op.execute(
        f"""
        CREATE POLICY annotations_select_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR SELECT
        USING (tenant_id = {_CUR_TENANT} AND {_CUR_ROLE} IN ('content_admin', 'employee'))
        """
    )
    op.execute(
        f"""
        CREATE POLICY annotations_insert_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR INSERT
        WITH CHECK (
            tenant_id = {_CUR_TENANT}
            AND {_CUR_ROLE} IN ('content_admin', 'employee')
            AND created_by = {_CUR_EMP}
        )
        """
    )
    op.execute(
        f"""
        CREATE POLICY annotations_modify_policy
        ON knowledge_admin_schema.drawing_annotations
        FOR UPDATE
        USING (
            tenant_id = {_CUR_TENANT}
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR ({_CUR_ROLE} = 'employee' AND created_by = {_CUR_EMP})
            )
        )
        WITH CHECK (
            tenant_id = {_CUR_TENANT}
            AND (
                {_CUR_ROLE} = 'content_admin'
                OR ({_CUR_ROLE} = 'employee' AND created_by = {_CUR_EMP})
            )
        )
        """
    )