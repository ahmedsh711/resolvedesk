"""Add confirmations, proposed_actions, and handovers schema.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-27 00:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create confirmations, proposed_actions, and handovers tables and indexes."""
    op.create_table(
        "confirmations",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("case_id", sa.String(length=128), nullable=False),
        sa.Column("customer_id", sa.String(length=64), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("action_hash", sa.String(length=64), nullable=False),
        sa.Column("shown_text", sa.Text(), nullable=False),
        sa.Column("answer", sa.String(length=16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "answer IN ('pending', 'accepted', 'refused')",
            name="ck_confirmations_answer",
        ),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_confirmations_case_id"), "confirmations", ["case_id"], unique=False)
    op.create_index(
        op.f("ix_confirmations_customer_id"),
        "confirmations",
        ["customer_id"],
        unique=False,
    )

    op.create_table(
        "proposed_actions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("case_id", sa.String(length=128), nullable=False),
        sa.Column("customer_id", sa.String(length=64), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column(
            "arguments",
            sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "evidence_ids",
            sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("action_hash", sa.String(length=64), nullable=False),
        sa.Column("risk_level", sa.String(length=16), nullable=False),
        sa.Column("gate_result", sa.String(length=16), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=False),
        sa.Column(
            "checks_json",
            sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("execution_status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "risk_level IN ('low', 'medium', 'high')",
            name="ck_proposed_actions_risk_level",
        ),
        sa.CheckConstraint(
            "gate_result IN ('allow', 'block', 'needs_human')",
            name="ck_proposed_actions_gate_result",
        ),
        sa.CheckConstraint(
            "execution_status IN ('not_executed', 'executed', 'failed')",
            name="ck_proposed_actions_execution_status",
        ),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        op.f("ix_proposed_actions_case_id"),
        "proposed_actions",
        ["case_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_proposed_actions_customer_id"),
        "proposed_actions",
        ["customer_id"],
        unique=False,
    )

    op.create_table(
        "handovers",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("case_id", sa.String(length=128), nullable=False),
        sa.Column("customer_id", sa.String(length=64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=False),
        sa.Column(
            "evidence_ids",
            sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("assigned_to", sa.String(length=128), nullable=True),
        sa.Column("decision", sa.String(length=32), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "decision IS NULL OR decision IN ('approved', 'rejected', 'completed_manually')",
            name="ck_handovers_decision",
        ),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_handovers_case_id"), "handovers", ["case_id"], unique=False)
    op.create_index(
        op.f("ix_handovers_customer_id"),
        "handovers",
        ["customer_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop handovers, proposed_actions, and confirmations tables and indexes."""
    op.drop_index(op.f("ix_handovers_customer_id"), table_name="handovers")
    op.drop_index(op.f("ix_handovers_case_id"), table_name="handovers")
    op.drop_table("handovers")

    op.drop_index(op.f("ix_proposed_actions_customer_id"), table_name="proposed_actions")
    op.drop_index(op.f("ix_proposed_actions_case_id"), table_name="proposed_actions")
    op.drop_table("proposed_actions")

    op.drop_index(op.f("ix_confirmations_customer_id"), table_name="confirmations")
    op.drop_index(op.f("ix_confirmations_case_id"), table_name="confirmations")
    op.drop_table("confirmations")
