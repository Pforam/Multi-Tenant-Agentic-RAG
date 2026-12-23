"""Grant DELETE on chat_threads and chat_messages to the runtime app DB role.

Revision ID: 0013_grant_chat_delete
Revises: 0012_align_chat_schema
Create Date: 2026-12-18
"""

import re
from collections.abc import Sequence

from alembic import op

from app.config import get_settings

revision: str = "0013_grant_chat_delete"
down_revision: str | None = "0012_align_chat_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validated_app_role() -> str:
    role_name = get_settings().app_db_user
    if not _SAFE_IDENT_RE.fullmatch(role_name):
        raise ValueError(f"Unsafe APP_DB_USER identifier: {role_name!r}")
    return role_name


def upgrade() -> None:
    app_role = _validated_app_role()
    sql = (
        "GRANT DELETE ON TABLE system_schema.chat_threads, system_schema.chat_messages "
        + f'TO "{app_role}"'
    )
    op.execute(sql)


def downgrade() -> None:
    app_role = _validated_app_role()
    sql = (
        "REVOKE DELETE ON TABLE system_schema.chat_threads, system_schema.chat_messages "
        + f'FROM "{app_role}"'
    )
    op.execute(sql)