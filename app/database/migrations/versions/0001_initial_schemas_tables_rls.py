"""Initial schemas, tables, permissions, and RLS

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS: list[tuple[str, str, str]] = [
    ("documents:view_tenant_files", "documents", "View files across all tenant departments"),
    ("documents:download", "documents", "Download view-authorized files"),
    ("documents:upload", "documents", "Upload documents and images to authorized departments"),
    ("documents:modify", "documents", "Modify document metadata or content"),
    ("documents:delete", "documents", "Delete documents or revisions"),
    ("documents:approve_rag", "documents", "Approve or reject content into permanent RAG"),
    ("revisions:manage", "revisions", "Create, supersede, or restore document revisions"),
    ("feedback:submit", "feedback", "Submit field feedback and observations"),
    ("feedback:moderate", "feedback", "Approve or reject staged employee feedback"),
    ("org:manage_employees", "organization", "Create, update, and deactivate employees"),
    ("org:manage_departments", "organization", "Create and manage departments"),
    ("org:manage_roles", "organization", "Assign tenant and department roles"),
    ("org:manage_api_keys", "organization", "Manage encrypted tenant Anthropic API key"),
    ("org:manage_quotas", "organization", "Configure department token quotas"),
]

ROLE_DEFINITIONS: list[tuple[str, str, str, str, list[str]]] = [
    (
        "tenant",
        "super_admin",
        "Tenant Super Admin",
        "Organization administrator with zero access to departmental content or RAG.",
        [
            "org:manage_employees",
            "org:manage_departments",
            "org:manage_roles",
            "org:manage_api_keys",
            "org:manage_quotas",
        ],
    ),
    (
        "tenant",
        "content_admin",
        "Content Admin",
        "Manages documents, revisions, and RAG approvals across all tenant departments.",
        [
            "documents:view_tenant_files",
            "documents:download",
            "documents:upload",
            "documents:modify",
            "documents:delete",
            "documents:approve_rag",
            "revisions:manage",
            "feedback:submit",
            "feedback:moderate",
        ],
    ),
    (
        "department",
        "department_lead",
        "Department Lead",
        "Department lead with upload, viewing, and feedback rights in assigned department.",
        [
            "documents:view_tenant_files",
            "documents:download",
            "documents:upload",
            "feedback:submit",
        ],
    ),
    (
        "department",
        "senior_engineer",
        "Senior Engineer",
        "Senior engineer with upload, viewing, and feedback rights in assigned department.",
        [
            "documents:view_tenant_files",
            "documents:download",
            "documents:upload",
            "feedback:submit",
        ],
    ),
    (
        "department",
        "junior_engineer",
        "Junior Engineer",
        "Junior engineer with upload, viewing, and feedback rights in assigned department.",
        [
            "documents:view_tenant_files",
            "documents:download",
            "documents:upload",
            "feedback:submit",
        ],
    ),
    (
        "department",
        "technician",
        "Technician",
        "Technician with upload, viewing, and feedback rights in assigned department.",
        [
            "documents:view_tenant_files",
            "documents:download",
            "documents:upload",
            "feedback:submit",
        ],
    ),
]


def upgrade() -> None:
    op.execute('CREATE EXTENSION IF NOT EXISTS "pgcrypto"')
    op.execute("CREATE SCHEMA IF NOT EXISTS org_admin_schema")
    op.execute("CREATE SCHEMA IF NOT EXISTS knowledge_admin_schema")
    op.execute("CREATE SCHEMA IF NOT EXISTS system_schema")

    # Non-superuser runtime role so PostgreSQL strictly enforces RLS policies.
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_app_user') THEN
                CREATE ROLE rag_app_user LOGIN PASSWORD 'rag_app_password'
                    NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
        END
        $$;
        """
    )

    # --- org_admin_schema ---
    op.create_table(
        "tenants",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="org_admin_schema",
    )

    op.create_table(
        "departments",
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
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("tenant_id", "code", name="uq_departments_tenant_code"),
        schema="org_admin_schema",
    )
    op.create_index("ix_departments_tenant_id", "departments", ["tenant_id"], schema="org_admin_schema")

    op.create_table(
        "employees",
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
        sa.Column("employee_code", sa.String(64), nullable=False),
        sa.Column("full_name", sa.String(200), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("tenant_id", "employee_code", name="uq_employees_tenant_emp_code"),
        schema="org_admin_schema",
    )
    op.create_index("ix_employees_tenant_id", "employees", ["tenant_id"], schema="org_admin_schema")

    op.create_table(
        "roles",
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
            nullable=True,
        ),
        sa.Column("scope", sa.String(24), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("tenant_id", "scope", "code", name="uq_roles_tenant_scope_code"),
        schema="org_admin_schema",
    )

    op.create_table(
        "permissions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("code", sa.String(100), nullable=False, unique=True),
        sa.Column("category", sa.String(50), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        schema="org_admin_schema",
    )

    op.create_table(
        "role_permissions",
        sa.Column(
            "role_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.roles.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "permission_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.permissions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        schema="org_admin_schema",
    )

    op.create_table(
        "tenant_role_assignments",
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
            "employee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "role_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.roles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "employee_id",
            "role_id",
            name="uq_tenant_role_assignments_emp_role",
        ),
        schema="org_admin_schema",
    )

    op.create_table(
        "employee_departments",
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
            "employee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "role_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.roles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "employee_id",
            "department_id",
            name="uq_employee_departments_emp_dept",
        ),
        schema="org_admin_schema",
    )

    op.create_table(
        "tenant_api_keys",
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
            unique=True,
        ),
        sa.Column("encrypted_api_key", sa.Text(), nullable=False),
        sa.Column("key_hint", sa.String(24), nullable=False),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="org_admin_schema",
    )

    op.create_table(
        "department_quotas",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("daily_token_limit", sa.BigInteger(), nullable=False, server_default="500000"),
        sa.Column(
            "monthly_token_limit", sa.BigInteger(), nullable=False, server_default="10000000"
        ),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="org_admin_schema",
    )

    # --- knowledge_admin_schema ---
    op.create_table(
        "documents",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("doc_type", sa.String(32), nullable=False, server_default="other"),
        sa.Column("current_revision_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column(
            "uploaded_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="knowledge_admin_schema",
    )
    op.create_index(
        "ix_documents_tenant_dept",
        "documents",
        ["tenant_id", "department_id"],
        schema="knowledge_admin_schema",
    )

    op.create_table(
        "document_versions",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_admin_schema.documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("storage_rel_path", sa.Text(), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(120), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256_checksum", sa.String(64), nullable=False),
        sa.Column("approval_status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column(
            "uploaded_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "approved_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("change_notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("document_id", "revision_number", name="uq_document_versions_doc_rev"),
        schema="knowledge_admin_schema",
    )

    op.create_table(
        "drawing_annotations",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_version_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_admin_schema.document_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "annotation_data",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("derivative_rel_path", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="knowledge_admin_schema",
    )

    op.create_table(
        "feedback",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "submitted_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_admin_schema.documents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("feedback_type", sa.String(32), nullable=False, server_default="field_observation"),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("attachment_rel_path", sa.Text(), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "reviewed_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="knowledge_admin_schema",
    )

    op.create_table(
        "approval_records",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_type", sa.String(32), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column(
            "decided_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="knowledge_admin_schema",
    )

    op.create_table(
        "knowledge_metadata",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_version_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_admin_schema.document_versions.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("qdrant_collection", sa.String(120), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedding_model", sa.String(120), nullable=False),
        sa.Column(
            "indexed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="knowledge_admin_schema",
    )

    # --- system_schema ---
    op.create_table(
        "chat_threads",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "employee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(200), nullable=False, server_default="New Conversation"),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="system_schema",
    )

    op.create_table(
        "chat_messages",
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
            "thread_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("system_schema.chat_threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(24), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("citations", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("agent_used", sa.String(64), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="system_schema",
    )

    op.create_table(
        "quota_usage",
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
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "employee_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_admin_schema.employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("model_name", sa.String(80), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("estimated_cost_usd", sa.Numeric(10, 6), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="system_schema",
    )

    op.create_table(
        "audit_logs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_employee_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(64), nullable=True),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("resource_type", sa.String(64), nullable=False),
        sa.Column("resource_id", sa.String(128), nullable=True),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("entry_hash", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="system_schema",
    )

    # --- Seed canonical permissions and system roles ---
    for code, category, description in PERMISSIONS:
        op.execute(
            sa.text(
                """
                INSERT INTO org_admin_schema.permissions (code, category, description)
                VALUES (:code, :category, :description)
                """
            ).bindparams(code=code, category=category, description=description)
        )

    for scope, code, name, description, perm_codes in ROLE_DEFINITIONS:
        op.execute(
            sa.text(
                """
                INSERT INTO org_admin_schema.roles (tenant_id, scope, code, name, description, is_system)
                VALUES (NULL, :scope, :code, :name, :description, true)
                """
            ).bindparams(scope=scope, code=code, name=name, description=description)
        )
        for perm_code in perm_codes:
            op.execute(
                sa.text(
                    """
                    INSERT INTO org_admin_schema.role_permissions (role_id, permission_id)
                    SELECT r.id, p.id
                    FROM org_admin_schema.roles r
                    CROSS JOIN org_admin_schema.permissions p
                    WHERE r.tenant_id IS NULL AND r.code = :role_code AND p.code = :perm_code
                    """
                ).bindparams(role_code=code, perm_code=perm_code)
            )

    # --- Grants for runtime role rag_app_user ---
    op.execute(
        "GRANT USAGE ON SCHEMA org_admin_schema, knowledge_admin_schema, system_schema TO rag_app_user"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA org_admin_schema TO rag_app_user"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA knowledge_admin_schema TO rag_app_user"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON system_schema.chat_threads TO rag_app_user")
    op.execute(
        "GRANT SELECT, INSERT ON system_schema.chat_messages, system_schema.quota_usage, system_schema.audit_logs TO rag_app_user"
    )

    # --- Enable & Force Row-Level Security (RLS) ---
    rls_tables = [
        "org_admin_schema.tenants",
        "org_admin_schema.departments",
        "org_admin_schema.employees",
        "org_admin_schema.roles",
        "org_admin_schema.tenant_role_assignments",
        "org_admin_schema.employee_departments",
        "org_admin_schema.tenant_api_keys",
        "org_admin_schema.department_quotas",
        "knowledge_admin_schema.documents",
        "knowledge_admin_schema.document_versions",
        "knowledge_admin_schema.drawing_annotations",
        "knowledge_admin_schema.feedback",
        "knowledge_admin_schema.approval_records",
        "knowledge_admin_schema.knowledge_metadata",
        "system_schema.chat_threads",
        "system_schema.chat_messages",
        "system_schema.quota_usage",
        "system_schema.audit_logs",
    ]
    for tbl in rls_tables:
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")

    cur_tenant = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    cur_emp = "NULLIF(current_setting('app.employee_id', true), '')::uuid"
    cur_role = "COALESCE(current_setting('app.role_type', true), '')"
    auth_depts = (
        "COALESCE(string_to_array(NULLIF(current_setting('app.authorized_department_ids', true), ''), ',')::uuid[], ARRAY[]::uuid[])"
    )

    # 1. org_admin_schema policies
    op.execute(
        f"""
        CREATE POLICY tenant_self_select ON org_admin_schema.tenants
        FOR SELECT USING (id = {cur_tenant});
        """
    )

    for tbl in [
        "org_admin_schema.departments",
        "org_admin_schema.employees",
        "org_admin_schema.tenant_role_assignments",
        "org_admin_schema.employee_departments",
        "org_admin_schema.department_quotas",
    ]:
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_all ON {tbl}
            FOR ALL
            USING (tenant_id = {cur_tenant})
            WITH CHECK (tenant_id = {cur_tenant});
            """
        )

    op.execute(
        f"""
        CREATE POLICY roles_tenant_or_system ON org_admin_schema.roles
        FOR ALL
        USING (tenant_id IS NULL OR tenant_id = {cur_tenant})
        WITH CHECK (tenant_id = {cur_tenant});
        """
    )

    op.execute(
        f"""
        CREATE POLICY api_keys_super_admin_only ON org_admin_schema.tenant_api_keys
        FOR ALL
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'super_admin')
        WITH CHECK (tenant_id = {cur_tenant} AND {cur_role} = 'super_admin');
        """
    )

    # 2. knowledge_admin_schema policies (super_admin has ZERO access)
    op.execute(
        f"""
        CREATE POLICY documents_select_policy ON knowledge_admin_schema.documents
        FOR SELECT
        USING (
            tenant_id = {cur_tenant}
            AND {cur_role} IN ('content_admin', 'employee')
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY documents_insert_policy ON knowledge_admin_schema.documents
        FOR INSERT
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND (
                {cur_role} = 'content_admin'
                OR (
                    {cur_role} = 'employee'
                    AND uploaded_by = {cur_emp}
                    AND status = 'pending'
                    AND department_id = ANY({auth_depts})
                )
            )
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY documents_modify_policy ON knowledge_admin_schema.documents
        FOR UPDATE
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin')
        WITH CHECK (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )
    op.execute(
        f"""
        CREATE POLICY documents_delete_policy ON knowledge_admin_schema.documents
        FOR DELETE
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )

    op.execute(
        f"""
        CREATE POLICY doc_versions_select_policy ON knowledge_admin_schema.document_versions
        FOR SELECT
        USING (
            tenant_id = {cur_tenant}
            AND {cur_role} IN ('content_admin', 'employee')
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY doc_versions_insert_policy ON knowledge_admin_schema.document_versions
        FOR INSERT
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND (
                {cur_role} = 'content_admin'
                OR (
                    {cur_role} = 'employee'
                    AND uploaded_by = {cur_emp}
                    AND approval_status = 'pending'
                    AND department_id = ANY({auth_depts})
                )
            )
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY doc_versions_modify_policy ON knowledge_admin_schema.document_versions
        FOR UPDATE
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin')
        WITH CHECK (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )
    op.execute(
        f"""
        CREATE POLICY doc_versions_delete_policy ON knowledge_admin_schema.document_versions
        FOR DELETE
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )

    op.execute(
        f"""
        CREATE POLICY annotations_select_policy ON knowledge_admin_schema.drawing_annotations
        FOR SELECT
        USING (tenant_id = {cur_tenant} AND {cur_role} IN ('content_admin', 'employee'));
        """
    )
    op.execute(
        f"""
        CREATE POLICY annotations_insert_policy ON knowledge_admin_schema.drawing_annotations
        FOR INSERT
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND {cur_role} IN ('content_admin', 'employee')
            AND created_by = {cur_emp}
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY annotations_modify_policy ON knowledge_admin_schema.drawing_annotations
        FOR UPDATE
        USING (
            tenant_id = {cur_tenant}
            AND ({cur_role} = 'content_admin' OR ({cur_role} = 'employee' AND created_by = {cur_emp}))
        )
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND ({cur_role} = 'content_admin' OR ({cur_role} = 'employee' AND created_by = {cur_emp}))
        );
        """
    )

    op.execute(
        f"""
        CREATE POLICY feedback_select_policy ON knowledge_admin_schema.feedback
        FOR SELECT
        USING (
            tenant_id = {cur_tenant}
            AND (
                {cur_role} = 'content_admin'
                OR ({cur_role} = 'employee' AND submitted_by = {cur_emp})
            )
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY feedback_insert_policy ON knowledge_admin_schema.feedback
        FOR INSERT
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND {cur_role} IN ('content_admin', 'employee')
            AND submitted_by = {cur_emp}
            AND status = 'pending'
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY feedback_modify_policy ON knowledge_admin_schema.feedback
        FOR UPDATE
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin')
        WITH CHECK (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )
    op.execute(
        f"""
        CREATE POLICY feedback_delete_policy ON knowledge_admin_schema.feedback
        FOR DELETE
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )

    op.execute(
        f"""
        CREATE POLICY approval_records_select ON knowledge_admin_schema.approval_records
        FOR SELECT
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )
    op.execute(
        f"""
        CREATE POLICY approval_records_insert ON knowledge_admin_schema.approval_records
        FOR INSERT
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND {cur_role} = 'content_admin'
            AND decided_by = {cur_emp}
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY knowledge_meta_select ON knowledge_admin_schema.knowledge_metadata
        FOR SELECT
        USING (tenant_id = {cur_tenant} AND {cur_role} IN ('content_admin', 'employee'));
        """
    )
    op.execute(
        f"""
        CREATE POLICY knowledge_meta_manage ON knowledge_admin_schema.knowledge_metadata
        FOR ALL
        USING (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin')
        WITH CHECK (tenant_id = {cur_tenant} AND {cur_role} = 'content_admin');
        """
    )

    # 3. system_schema policies
    op.execute(
        f"""
        CREATE POLICY chat_threads_owner_only ON system_schema.chat_threads
        FOR ALL
        USING (
            tenant_id = {cur_tenant}
            AND employee_id = {cur_emp}
            AND {cur_role} IN ('content_admin', 'employee')
        )
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND employee_id = {cur_emp}
            AND {cur_role} IN ('content_admin', 'employee')
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY chat_messages_owner_only ON system_schema.chat_messages
        FOR ALL
        USING (
            tenant_id = {cur_tenant}
            AND {cur_role} IN ('content_admin', 'employee')
            AND EXISTS (
                SELECT 1 FROM system_schema.chat_threads t
                WHERE t.id = chat_messages.thread_id
                  AND t.tenant_id = {cur_tenant}
                  AND t.employee_id = {cur_emp}
            )
        )
        WITH CHECK (
            tenant_id = {cur_tenant}
            AND {cur_role} IN ('content_admin', 'employee')
            AND EXISTS (
                SELECT 1 FROM system_schema.chat_threads t
                WHERE t.id = chat_messages.thread_id
                  AND t.tenant_id = {cur_tenant}
                  AND t.employee_id = {cur_emp}
            )
        );
        """
    )
    op.execute(
        f"""
        CREATE POLICY quota_usage_tenant_policy ON system_schema.quota_usage
        FOR ALL
        USING (tenant_id = {cur_tenant})
        WITH CHECK (tenant_id = {cur_tenant});
        """
    )
    op.execute(
        f"""
        CREATE POLICY audit_logs_select_policy ON system_schema.audit_logs
        FOR SELECT
        USING (tenant_id = {cur_tenant} AND {cur_role} IN ('super_admin', 'content_admin'));
        """
    )
    op.execute(
        f"""
        CREATE POLICY audit_logs_insert_policy ON system_schema.audit_logs
        FOR INSERT
        WITH CHECK (tenant_id IS NULL OR tenant_id = {cur_tenant});
        """
    )


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS system_schema CASCADE")
    op.execute("DROP SCHEMA IF EXISTS knowledge_admin_schema CASCADE")
    op.execute("DROP SCHEMA IF EXISTS org_admin_schema CASCADE")