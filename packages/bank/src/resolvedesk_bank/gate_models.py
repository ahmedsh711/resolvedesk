"""SQLAlchemy 2.x ORM models for confirmations, action gate audits, and handovers."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from resolvedesk_bank.models import Base, utcnow

_JSON_TYPE = JSON(none_as_null=True).with_variant(JSONB(), "postgresql")


class ConfirmationRecord(Base):
    """Customer confirmation bound to a specific proposed action hash."""

    __tablename__ = "confirmations"
    __table_args__ = (
        CheckConstraint(
            "answer IN ('pending', 'accepted', 'refused')",
            name="ck_confirmations_answer",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    customer_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.id"), index=True, nullable=False
    )
    tool: Mapped[str] = mapped_column(String(64), nullable=False)
    action_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    shown_text: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ProposedActionRecord(Base):
    """Audit record for an action evaluated by the deterministic gate."""

    __tablename__ = "proposed_actions"
    __table_args__ = (
        CheckConstraint(
            "risk_level IN ('low', 'medium', 'high')",
            name="ck_proposed_actions_risk_level",
        ),
        CheckConstraint(
            "gate_result IN ('allow', 'block', 'needs_human')",
            name="ck_proposed_actions_gate_result",
        ),
        CheckConstraint(
            "execution_status IN ('not_executed', 'executed', 'failed')",
            name="ck_proposed_actions_execution_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    customer_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.id"), index=True, nullable=False
    )
    tool: Mapped[str] = mapped_column(String(64), nullable=False)
    arguments: Mapped[dict[str, Any]] = mapped_column(_JSON_TYPE, nullable=False)
    evidence_ids: Mapped[list[str]] = mapped_column(_JSON_TYPE, nullable=False)
    action_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    risk_level: Mapped[str] = mapped_column(String(16), nullable=False)
    gate_result: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    checks_json: Mapped[list[dict[str, Any]]] = mapped_column(_JSON_TYPE, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    execution_status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class HandoverRecord(Base):
    """Escalated case queued for human agent review and decision."""

    __tablename__ = "handovers"
    __table_args__ = (
        CheckConstraint(
            "decision IS NULL OR decision IN ('approved', 'rejected', 'completed_manually')",
            name="ck_handovers_decision",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    customer_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.id"), index=True, nullable=False
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_ids: Mapped[list[str]] = mapped_column(_JSON_TYPE, nullable=False)
    assigned_to: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
