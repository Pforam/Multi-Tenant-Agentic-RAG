"""Add last_summarized_message_id cursor column to system_schema.chat_threads.

Revision ID: 0011_chat_summary_cursor
Revises: 0010_tenant_byok_key
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_chat_summary_cursor"
down_revision: str | None = "0010_tenant_byok_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chat_threads",
        sa.Column(
            "last_summarized_message_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        schema="system_schema",
    )
    op.create_foreign_key(
        "fk_chat_threads_last_summarized_msg",
        source_table="chat_threads",
        referent_table="chat_messages",
        local_cols=["last_summarized_message_id"],
        remote_cols=["id"],
        source_schema="system_schema",
        referent_schema="system_schema",
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_chat_threads_last_summarized_msg",
        "chat_threads",
        schema="system_schema",
        type_="foreignkey",
    )
    op.drop_column("chat_threads", "last_summarized_message_id", schema="system_schema")