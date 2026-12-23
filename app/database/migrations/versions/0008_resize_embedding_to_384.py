"""Resize document_chunks embedding column to vector(384) for local fastembed.

Revision ID: 0008_embedding_384
Revises: 0007_audit_hash_lookup
Create Date: 2026-12-17
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_embedding_384"
down_revision: str | None = "0007_audit_hash_lookup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_document_chunks_embedding_hnsw;")
    op.execute(
        """
        ALTER TABLE knowledge_admin_schema.document_chunks
            ALTER COLUMN embedding TYPE vector(384);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_document_chunks_embedding_hnsw
        ON knowledge_admin_schema.document_chunks
        USING hnsw (embedding vector_cosine_ops);
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_document_chunks_embedding_hnsw;")
    op.execute(
        """
        ALTER TABLE knowledge_admin_schema.document_chunks
            ALTER COLUMN embedding TYPE vector(1536);
        """
    )
    op.execute(
        """
        CREATE INDEX ix_document_chunks_embedding_hnsw
        ON knowledge_admin_schema.document_chunks
        USING hnsw (embedding vector_cosine_ops);
        """
    )