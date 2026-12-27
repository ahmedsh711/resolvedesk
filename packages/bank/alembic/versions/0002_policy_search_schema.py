"""Add policy search documents and chunks schema.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-27 00:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create policy_documents and policy_chunks tables and search indexes."""
    is_postgres = op.get_bind().dialect.name == "postgresql"
    if is_postgres:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    op.create_table(
        "policy_documents",
        sa.Column("doc_id", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_policy_documents_version_positive"),
        sa.PrimaryKeyConstraint("doc_id"),
    )

    op.create_table(
        "policy_chunks",
        sa.Column("id", sa.String(length=160), nullable=False),
        sa.Column("doc_id", sa.String(length=128), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "search_vector",
            sa.Text().with_variant(postgresql.TSVECTOR(), "postgresql"),
            nullable=True,
        ),
        sa.Column("embedding_model", sa.String(length=128), nullable=True),
        sa.Column(
            "embedding",
            sa.JSON(none_as_null=True).with_variant(Vector(), "postgresql"),
            nullable=True,
        ),
        sa.CheckConstraint("chunk_index >= 0", name="ck_policy_chunks_chunk_index_non_negative"),
        sa.CheckConstraint("version >= 1", name="ck_policy_chunks_version_positive"),
        sa.CheckConstraint(
            "(embedding IS NULL AND embedding_model IS NULL) "
            "OR (embedding IS NOT NULL AND embedding_model IS NOT NULL)",
            name="ck_policy_chunks_embedding_model_pair",
        ),
        sa.ForeignKeyConstraint(["doc_id"], ["policy_documents.doc_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_policy_chunks_doc_id"), "policy_chunks", ["doc_id"], unique=False)
    op.create_index(
        op.f("ix_policy_chunks_embedding_model"),
        "policy_chunks",
        ["embedding_model"],
        unique=False,
    )
    if is_postgres:
        op.create_index(
            "ix_policy_chunks_search_vector",
            "policy_chunks",
            ["search_vector"],
            unique=False,
            postgresql_using="gin",
        )


def downgrade() -> None:
    """Drop policy_chunks and policy_documents tables and search indexes."""
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("ix_policy_chunks_search_vector", table_name="policy_chunks")

    op.drop_index(op.f("ix_policy_chunks_embedding_model"), table_name="policy_chunks")
    op.drop_index(op.f("ix_policy_chunks_doc_id"), table_name="policy_chunks")
    op.drop_table("policy_chunks")
    op.drop_table("policy_documents")
