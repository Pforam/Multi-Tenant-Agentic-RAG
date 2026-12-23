"""Add platform_operators table for single cross-tenant Super Admin.

Revision ID: 0014_platform_operator_role
Revises: 0013_grant_chat_delete
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0014_platform_operator_role"
down_revision = "0013_grant_chat_delete"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_operators",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("username", sa.String(length=64), nullable=False, unique=True),
        sa.Column("email", sa.String(length=255), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="org_admin_schema",
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON org_admin_schema.platform_operators TO rag_app_user")


def downgrade() -> None:
    op.drop_table("platform_operators", schema="org_admin_schema")