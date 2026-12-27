"""SQLAlchemy 2.x ORM models for ResolveDesk policy search storage."""

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from resolvedesk_bank.models import Base, utcnow


class PolicyDocument(Base):
    """Source policy document tracked with version and content hash."""

    __tablename__ = "policy_documents"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_policy_documents_version_positive"),
    )

    doc_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class PolicyChunk(Base):
    """Indexed chunk of a policy document for keyword and vector search."""

    __tablename__ = "policy_chunks"
    __table_args__ = (
        CheckConstraint("chunk_index >= 0", name="ck_policy_chunks_chunk_index_non_negative"),
        CheckConstraint("version >= 1", name="ck_policy_chunks_version_positive"),
        CheckConstraint(
            "(embedding IS NULL AND embedding_model IS NULL) "
            "OR (embedding IS NOT NULL AND embedding_model IS NOT NULL)",
            name="ck_policy_chunks_embedding_model_pair",
        ),
        Index("ix_policy_chunks_search_vector", "search_vector", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    doc_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("policy_documents.doc_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    search_vector: Mapped[Any] = mapped_column(
        Text().with_variant(TSVECTOR(), "postgresql"),
        nullable=True,
    )
    embedding_model: Mapped[str | None] = mapped_column(
        String(128),
        index=True,
        nullable=True,
    )
    embedding: Mapped[Any] = mapped_column(
        JSON(none_as_null=True).with_variant(Vector(), "postgresql"),
        nullable=True,
    )
