"""SQLAlchemy 2.x ORM models for conversations, messages, API idempotency, and daily usage."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from resolvedesk_bank.models import Base, utcnow

_JSON_TYPE = JSON(none_as_null=True).with_variant(JSONB(), "postgresql")


class ConversationRecord(Base):
    """Persisted customer conversation linked to an agent case and LangGraph thread."""

    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'handed_over', 'closed')",
            name="ck_conversations_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    thread_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    customer_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.id"), index=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), default="open", nullable=False)
    agent_version: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    state_json: Mapped[dict[str, Any]] = mapped_column(_JSON_TYPE, nullable=False)
    pending_proposal_json: Mapped[dict[str, Any] | None] = mapped_column(
        _JSON_TYPE, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class MessageRecord(Base):
    """Single message belonging to a customer conversation."""

    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint(
            "role IN ('customer', 'assistant', 'system')",
            name="ck_messages_role",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_ids: Mapped[list[str]] = mapped_column(_JSON_TYPE, nullable=False)
    confirmation_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("confirmations.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ApiIdempotencyRecord(Base):
    """Stored HTTP response payload for idempotent API mutations."""

    __tablename__ = "api_idempotency"

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_json: Mapped[dict[str, Any]] = mapped_column(_JSON_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class DailyUsageRecord(Base):
    """UTC daily spend and request counters for API budget enforcement."""

    __tablename__ = "daily_usage"
    __table_args__ = (
        CheckConstraint("spend_microusd >= 0", name="ck_daily_usage_spend_non_negative"),
        CheckConstraint("request_count >= 0", name="ck_daily_usage_requests_non_negative"),
    )

    usage_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    spend_microusd: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    request_count: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
