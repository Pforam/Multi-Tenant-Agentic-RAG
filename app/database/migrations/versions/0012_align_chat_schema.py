"""Make chat_threads.department_id nullable and SET NULL on department delete.

Revision ID: 0012_align_chat_schema
Revises: 0011_chat_summary_cursor
Create Date: 2026-12-18
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_align_chat_schema"
down_revision: str | None = "0011_chat_summary_cursor"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "chat_threads",
        "department_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
        schema="system_schema",
    )
    op.drop_constraint(
        "fk_chat_threads_department_id_departments",
        "chat_threads",
        schema="system_schema",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_chat_threads_department_id_departments",
        source_table="chat_threads",
        referent_table="departments",
        local_cols=["department_id"],
        remote_cols=["id"],
        source_schema="system_schema",
        referent_schema="org_admin_schema",
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_chat_threads_department_id_departments",
        "chat_threads",
        schema="system_schema",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_chat_threads_department_id_departments",
        source_table="chat_threads",
        referent_table="departments",
        local_cols=["department_id"],
        remote_cols=["id"],
        source_schema="system_schema",
        referent_schema="org_admin_schema",
        ondelete="CASCADE",
    )
    # Fails if threads owned by dept-less roles (e.g. Content Admin / executives) exist.
    op.alter_column(
        "chat_threads",
        "department_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
        schema="system_schema",
    )