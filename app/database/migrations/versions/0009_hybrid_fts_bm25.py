"""Add generated tsvector column and GIN index for hybrid BM25-style keyword search.

Revision ID: 0009_hybrid_fts_bm25
Revises: 0008_embedding_384
Create Date: 2026-12-18
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009_hybrid_fts_bm25"
down_revision: str | None = "0008_embedding_384"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE knowledge_admin_schema.document_chunks
            ADD COLUMN content_tsv tsvector
            GENERATED ALWAYS AS (
                setweight(to_tsvector('english', coalesce(chunk_metadata->>'title', '')), 'B')
                || setweight(to_tsvector('english', content), 'A')
            ) STORED;
        """
    )
    op.execute(
        """
        CREATE INDEX ix_document_chunks_content_tsv_gin
        ON knowledge_admin_schema.document_chunks
        USING gin (content_tsv);
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS knowledge_admin_schema.ix_document_chunks_content_tsv_gin;")
    op.execute(
        """
        ALTER TABLE knowledge_admin_schema.document_chunks
            DROP COLUMN IF EXISTS content_tsv;
        """
    )