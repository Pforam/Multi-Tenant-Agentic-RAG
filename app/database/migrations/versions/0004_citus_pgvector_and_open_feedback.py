"""Install citus & pgvector extensions, document_chunks table, and open feedback RLS

Revision ID: 0004_citus_pgvector_feedback
Revises: 0003_cross_dept_rbac
Create Date: 2026-12-11
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_citus_pgvector_feedback"
down_revision: str | Sequence[str] | None = "0003_cross_dept_rbac"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Install citus (ready for future sharding) and pgvector extensions
    op.execute("CREATE EXTENSION IF NOT EXISTS citus;")
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    # 2. Create pgvector document_chunks table with HNSW index and RLS
    op.execute(
        """
        CREATE TABLE knowledge_admin_schema.document_chunks (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES org_admin_schema.tenants(id) ON DELETE CASCADE,
            department_id uuid NOT NULL REFERENCES org_admin_schema.departments(id) ON DELETE CASCADE,
            document_id uuid NOT NULL REFERENCES knowledge_admin_schema.documents(id) ON DELETE CASCADE,
            document_version_id uuid NOT NULL REFERENCES knowledge_admin_schema.document_versions(id) ON DELETE CASCADE,
            chunk_index integer NOT NULL,
            content text NOT NULL,
            chunk_metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
            embedding vector(1536) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_document_chunks_ver_idx UNIQUE (document_version_id, chunk_index)
        );
        """
    )
    op.execute(
        """
        CREATE INDEX ix_document_chunks_tenant_doc
        ON knowledge_admin_schema.document_chunks (tenant_id, document_id);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_document_chunks_embedding_hnsw
        ON knowledge_admin_schema.document_chunks
        USING hnsw (embedding vector_cosine_ops);
        """
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON knowledge_admin_schema.document_chunks TO rag_app_user;"
    )

    cur_tenant = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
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

    # RLS on document_chunks inherits exact 4-tier visibility from parent approved document
    op.execute("ALTER TABLE knowledge_admin_schema.document_chunks ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE knowledge_admin_schema.document_chunks FORCE ROW LEVEL SECURITY;")
    op.execute(
        f"""
        CREATE POLICY document_chunks_select_policy ON knowledge_admin_schema.document_chunks
        FOR SELECT
        USING (
            tenant_id = {cur_tenant}
            AND (
                {cur_role} = 'content_admin'
                OR (
                    {cur_role} = 'employee'
                    AND EXISTS (
                        SELECT 1
                        FROM knowledge_admin_schema.documents d
                        WHERE d.id = document_chunks.document_id
                          AND d.status = 'approved'
                    )
                )
            )
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY document_chunks_write_policy ON knowledge_admin_schema.document_chunks
        FOR ALL
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin')
        WITH CHECK (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )

    # 3. Update feedback RLS so ALL employees and executives can submit feedback on any readable department/document
    op.execute("DROP POLICY IF EXISTS feedback_insert_policy ON knowledge_admin_schema.feedback;")
    op.execute(
        f"""
        CREATE POLICY feedback_insert_policy ON knowledge_admin_schema.feedback
        FOR INSERT
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND submitted_by = {cur_emp}
            AND (
                {cur_role} = 'content_admin'
                OR (
                    {cur_role} = 'employee'
                    AND (
                        department_id = ANY({auth_depts})
                        OR EXISTS (
                            SELECT 1
                            FROM org_admin_schema.role_cross_department_access rca
                            WHERE rca.tenant_id = feedback.tenant_id
                              AND rca.source_role_id = ANY({active_roles})
                              AND rca.target_department_id = feedback.department_id
                        )
                        OR EXISTS (
                            SELECT 1
                            FROM knowledge_admin_schema.documents d
                            WHERE d.tenant_id = feedback.tenant_id
                              AND d.department_id = feedback.department_id
                              AND d.status = 'approved'
                              AND d.scope_key IS NOT NULL
                              AND d.scope_key::text = ANY({auth_scopes})
                        )
                    )
                )
            )
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS knowledge_admin_schema.document_chunks CASCADE;")