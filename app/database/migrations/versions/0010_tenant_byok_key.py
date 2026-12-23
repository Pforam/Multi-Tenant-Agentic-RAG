"""Add encrypted BYOK Anthropic API key columns to org_admin_schema.tenants.

Revision ID: 0010_tenant_byok_key
Revises: 0009_hybrid_fts_bm25
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_tenant_byok_key"
down_revision: str | None = "0009_hybrid_fts_bm25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("anthropic_api_key_encrypted", sa.Text(), nullable=True),
        schema="org_admin_schema",
    )
    op.add_column(
        "tenants",
        sa.Column("anthropic_api_key_hint", sa.String(length=32), nullable=True),
        schema="org_admin_schema",
    )
    op.add_column(
        "tenants",
        sa.Column("anthropic_api_key_updated_at", sa.DateTime(timezone=True), nullable=True),
        schema="org_admin_schema",
    )


def downgrade() -> None:
    op.drop_column("tenants", "anthropic_api_key_updated_at", schema="org_admin_schema")
    op.drop_column("tenants", "anthropic_api_key_hint", schema="org_admin_schema")
    op.drop_column("tenants", "anthropic_api_key_encrypted", schema="org_admin_schema")