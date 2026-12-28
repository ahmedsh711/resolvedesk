"""Integration tests for confirmation, audit, handover, and gated write persistence."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from resolvedesk_bank import (
    Account,
    Base,
    Card,
    ConfirmationRecord,
    Customer,
    Dispute,
    GatedExecutionOutcome,
    HandoverRecord,
    InvalidStateError,
    NotFoundError,
    ProposedActionRecord,
    Transaction,
    ValidationError,
    answer_confirmation,
    create_bank_engine,
    create_confirmation,
    create_session_factory,
    execute_gated_write,
    issue_fee_refund,
    list_audit_records,
    list_handovers,
    transfer_between_own_accounts,
)
from resolvedesk_core.decisions import ChecklistItem
from resolvedesk_core.gate import ActionProposal
from resolvedesk_core.state import CaseState, new_case_state
from sqlalchemy import Engine, select, text
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "packages" / "bank" / "alembic.ini"
_BASE_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)


def _alembic_config(postgres_url: str) -> Config:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    return cfg


def _existing_public_tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).scalars()
        return set(rows)


def _seed_bank_data(engine: Engine) -> None:
    factory = create_session_factory(engine)
    with factory() as session, session.begin():
        session.add_all(
            [
                Customer(
                    id="cust_alice",
                    full_name="Alice Example",
                    email="alice@example.test",
                ),
                Customer(
                    id="cust_bob",
                    full_name="Bob Example",
                    email="bob@example.test",
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                Account(
                    id="acc_alice_chk",
                    customer_id="cust_alice",
                    account_type="checking",
                    currency="USD",
                    balance_minor=100_000,
                    status="active",
                ),
                Account(
                    id="acc_alice_sav",
                    customer_id="cust_alice",
                    account_type="savings",
                    currency="USD",
                    balance_minor=50_000,
                    status="active",
                ),
                Account(
                    id="acc_bob_chk",
                    customer_id="cust_bob",
                    account_type="checking",
                    currency="USD",
                    balance_minor=80_000,
                    status="active",
                ),
            ]
        )
        session.flush()
        session.add(
            Card(
                id="card_alice_1",
                account_id="acc_alice_chk",
                customer_id="cust_alice",
                last4="4242",
                card_type="debit",
                status="active",
                daily_limit_minor=50_000,
            )
        )
        session.flush()
        session.add_all(
            [
                Transaction(
                    id="txn_alice_small",
                    account_id="acc_alice_chk",
                    card_id="card_alice_1",
                    amount_minor=15_000,
                    currency="USD",
                    direction="debit",
                    merchant="Example Coffee",
                    category="dining",
                    status="posted",
                    occurred_at=_BASE_TIME - timedelta(days=1),
                ),
                Transaction(
                    id="txn_alice_large",
                    account_id="acc_alice_chk",
                    card_id="card_alice_1",
                    amount_minor=600_000,
                    currency="USD",
                    direction="debit",
                    merchant="Luxury Electronics",
                    category="retail",
                    status="posted",
                    occurred_at=_BASE_TIME - timedelta(days=2),
                ),
            ]
        )


def _make_state(
    *,
    case_id: str,
    description: str,
    evidence_ids: list[str] | None = None,
) -> CaseState:
    state = new_case_state(case_id=case_id)
    return state.model_copy(
        update={
            "checklist": [ChecklistItem(id="item_1", description=description, status="open")],
            "evidence_ids": ["pol_ev_1"] if evidence_ids is None else evidence_ids,
        }
    )


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:1.0.0-pg17") as container:
        raw_url = container.get_connection_url()
        psycopg_url = (
            make_url(raw_url)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )
        command.upgrade(_alembic_config(psycopg_url), "head")
        yield psycopg_url


@pytest.fixture()
def pg_engine(postgres_url: str) -> Iterator[Engine]:
    engine = create_bank_engine(postgres_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE handovers, proposed_actions, confirmations, "
                    "idempotency_records, disputes, transactions, cards, accounts, customers "
                    "CASCADE"
                )
            )
        _seed_bank_data(engine)
        yield engine
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_gate_schema_migration_round_trip(postgres_url: str) -> None:
    cfg = _alembic_config(postgres_url)
    command.upgrade(cfg, "head")

    engine = create_bank_engine(postgres_url)
    try:
        tables_after_upgrade = _existing_public_tables(engine)
        assert {"confirmations", "proposed_actions", "handovers"}.issubset(tables_after_upgrade)

        try:
            command.downgrade(cfg, "0002")
            tables_after_downgrade = _existing_public_tables(engine)
            assert "confirmations" not in tables_after_downgrade
            assert "proposed_actions" not in tables_after_downgrade
            assert "handovers" not in tables_after_downgrade
        finally:
            command.upgrade(cfg, "head")

        tables_after_reupgrade = _existing_public_tables(engine)
        assert {"confirmations", "proposed_actions", "handovers"}.issubset(
            tables_after_reupgrade
        )
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_answer_confirmation_lifecycle_and_validation(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)
    args = {"card_id": "card_alice_1", "reason": "Lost wallet"}

    with factory() as session:
        with pytest.raises(ValidationError):
            create_confirmation(
                session,
                case_id="case_conf",
                customer_id="cust_alice",
                tool="freeze_card",
                arguments=args,
                shown_text="Freeze card ending 4242?",
                ttl_seconds=True,  # type: ignore[arg-type]
                now=_BASE_TIME,
            )
        with pytest.raises(ValidationError):
            create_confirmation(
                session,
                case_id="case_conf",
                customer_id="cust_alice",
                tool="freeze_card",
                arguments=args,
                shown_text="Freeze card ending 4242?",
                ttl_seconds=901,
                now=_BASE_TIME,
            )
        with pytest.raises(ValueError, match="timezone-aware"):
            create_confirmation(
                session,
                case_id="case_conf",
                customer_id="cust_alice",
                tool="freeze_card",
                arguments=args,
                shown_text="Freeze card ending 4242?",
                now=datetime(2026, 12, 27, 12, 0, 0),
            )

        pending = create_confirmation(
            session,
            case_id="case_conf",
            customer_id="cust_alice",
            tool="freeze_card",
            arguments=args,
            shown_text="Freeze card ending 4242?",
            ttl_seconds=60,
            now=_BASE_TIME,
        )
        assert pending.answer == "pending"
        assert pending.answered_at is None

        # Wrong customer cannot answer another customer's confirmation.
        with pytest.raises(NotFoundError):
            answer_confirmation(
                session,
                confirmation_id=pending.id,
                customer_id="cust_bob",
                answer="accepted",
                now=_BASE_TIME + timedelta(seconds=5),
            )

        accepted = answer_confirmation(
            session,
            confirmation_id=pending.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=10),
        )
        assert accepted.answer == "accepted"
        assert accepted.answered_at == _BASE_TIME + timedelta(seconds=10)

        # Idempotent replay of the exact same answer succeeds without mutating answered_at.
        replayed = answer_confirmation(
            session,
            confirmation_id=pending.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=120),
        )
        assert replayed.answer == "accepted"
        assert replayed.answered_at == accepted.answered_at

        # Conflicting answer is rejected.
        with pytest.raises(InvalidStateError, match="already answered"):
            answer_confirmation(
                session,
                confirmation_id=pending.id,
                customer_id="cust_alice",
                answer="refused",
                now=_BASE_TIME + timedelta(seconds=20),
            )

        expiring = create_confirmation(
            session,
            case_id="case_conf",
            customer_id="cust_alice",
            tool="freeze_card",
            arguments=args,
            shown_text="Freeze card ending 4242?",
            ttl_seconds=30,
            now=_BASE_TIME,
        )
        with pytest.raises(InvalidStateError, match="expired"):
            answer_confirmation(
                session,
                confirmation_id=expiring.id,
                customer_id="cust_alice",
                answer="accepted",
                now=_BASE_TIME + timedelta(seconds=30),
            )

        stored = session.get(ConfirmationRecord, expiring.id)
        assert stored is not None
        assert stored.answer == "pending"


@pytest.mark.postgres
def test_happy_path_gated_write_executes_and_audits(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)
    state = _make_state(
        case_id="case_happy",
        description="Please dispute the unauthorized coffee charge",
    )
    args = {"transaction_id": "txn_alice_small", "reason": "Unauthorized charge"}
    proposal = ActionProposal(
        tool_name="file_dispute",
        arguments=args,
        evidence_ids=["pol_ev_1"],
        idempotency_key="idem_dispute_1",
        rationale="Customer confirmed dispute.",
    )

    with factory() as session:
        conf = create_confirmation(
            session,
            case_id="case_happy",
            customer_id="cust_alice",
            tool="file_dispute",
            arguments=args,
            shown_text="File dispute for $150.00 at Example Coffee?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=5),
        )
        outcome = execute_gated_write(
            session,
            case_id="case_happy",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=proposal,
            confirmation_id=conf.id,
            now=_BASE_TIME + timedelta(seconds=10),
        )

    assert isinstance(outcome, GatedExecutionOutcome)
    assert outcome.executed is True
    assert outcome.gate_decision.verdict == "allow"
    assert outcome.result is not None
    assert outcome.result["transaction_id"] == "txn_alice_small"
    assert outcome.result["amount_minor"] == 15_000
    assert outcome.handover_id is None

    with factory() as session:
        disputes = list(session.scalars(select(Dispute)).all())
        assert len(disputes) == 1
        assert disputes[0].customer_id == "cust_alice"
        tx = session.get(Transaction, "txn_alice_small")
        assert tx is not None
        assert tx.status == "disputed"

        audits = list_audit_records(session, case_id="case_happy")
        assert len(audits) == 1
        assert audits[0].id == outcome.proposed_action_id
        assert audits[0].gate_result == "allow"
        assert audits[0].execution_status == "executed"
        assert audits[0].idempotency_key == "idem_dispute_1"


@pytest.mark.postgres
def test_refused_expired_mutated_and_wrong_customer_confirmations_block(
    pg_engine: Engine,
) -> None:
    factory = create_session_factory(pg_engine)
    state = _make_state(
        case_id="case_blocks",
        description="Please freeze my lost card",
    )
    args = {"card_id": "card_alice_1", "reason": "Card lost"}

    with factory() as session:
        # 1. Refused confirmation
        refused_conf = create_confirmation(
            session,
            case_id="case_blocks",
            customer_id="cust_alice",
            tool="freeze_card",
            arguments=args,
            shown_text="Freeze card 4242?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=refused_conf.id,
            customer_id="cust_alice",
            answer="refused",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        out_refused = execute_gated_write(
            session,
            case_id="case_blocks",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="freeze_card",
                arguments=args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_refused",
            ),
            confirmation_id=refused_conf.id,
            now=_BASE_TIME + timedelta(seconds=2),
        )
        assert out_refused.executed is False
        assert out_refused.gate_decision.verdict == "block"
        assert out_refused.gate_decision.reason_code == "confirmation_refused"

        # 2. Expired confirmation
        expired_conf = create_confirmation(
            session,
            case_id="case_blocks",
            customer_id="cust_alice",
            tool="freeze_card",
            arguments=args,
            shown_text="Freeze card 4242?",
            ttl_seconds=10,
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=expired_conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=2),
        )
        out_expired = execute_gated_write(
            session,
            case_id="case_blocks",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="freeze_card",
                arguments=args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_expired",
            ),
            confirmation_id=expired_conf.id,
            now=_BASE_TIME + timedelta(seconds=10),
        )
        assert out_expired.executed is False
        assert out_expired.gate_decision.verdict == "block"
        assert out_expired.gate_decision.reason_code == "confirmation_expired"

        # 3. Mutated arguments after confirmation
        mutated_conf = create_confirmation(
            session,
            case_id="case_blocks",
            customer_id="cust_alice",
            tool="freeze_card",
            arguments=args,
            shown_text="Freeze card 4242?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=mutated_conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=2),
        )
        out_mutated = execute_gated_write(
            session,
            case_id="case_blocks",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="freeze_card",
                arguments={"card_id": "card_alice_1", "reason": "Stolen in transit"},
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_mutated",
            ),
            confirmation_id=mutated_conf.id,
            now=_BASE_TIME + timedelta(seconds=11),
        )
        assert out_mutated.executed is False
        assert out_mutated.gate_decision.verdict == "block"
        assert out_mutated.gate_decision.reason_code == "confirmation_hash_mismatch"

        # 4. Wrong-customer confirmation
        bob_conf = create_confirmation(
            session,
            case_id="case_blocks",
            customer_id="cust_bob",
            tool="freeze_card",
            arguments=args,
            shown_text="Freeze card 4242?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=bob_conf.id,
            customer_id="cust_bob",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=2),
        )
        out_wrong_cust = execute_gated_write(
            session,
            case_id="case_blocks",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="freeze_card",
                arguments=args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_wrong_cust",
            ),
            confirmation_id=bob_conf.id,
            now=_BASE_TIME + timedelta(seconds=12),
        )
        assert out_wrong_cust.executed is False
        assert out_wrong_cust.gate_decision.verdict == "block"
        assert out_wrong_cust.gate_decision.reason_code == "confirmation_customer_mismatch"

    with factory() as session:
        card = session.get(Card, "card_alice_1")
        assert card is not None
        assert card.status == "active"

        audits = list_audit_records(session, case_id="case_blocks")
        assert len(audits) == 4
        assert all(row.gate_result == "block" for row in audits)
        assert all(row.execution_status == "not_executed" for row in audits)
        assert [row.reason_code for row in audits] == [
            "confirmation_refused",
            "confirmation_expired",
            "confirmation_hash_mismatch",
            "confirmation_customer_mismatch",
        ]


@pytest.mark.postgres
def test_duplicate_replay_and_key_conflict_still_audit_without_unique_error(
    pg_engine: Engine,
) -> None:
    factory = create_session_factory(pg_engine)
    state = _make_state(
        case_id="case_idem",
        description="Please waive and refund the overdraft fee",
    )
    args = {"account_id": "acc_alice_chk", "amount_minor": 2_500, "reason": "Fee waiver"}
    conflict_args = {
        "account_id": "acc_alice_chk",
        "amount_minor": 3_000,
        "reason": "Fee waiver",
    }

    with factory() as session:
        # Direct service call inserts a key only in idempotency_records.
        issue_fee_refund(
            session,
            customer_id="cust_alice",
            account_id="acc_alice_chk",
            amount_minor=500,
            reason="Direct service refund",
            idempotency_key="idem_direct_service",
        )

        conf = create_confirmation(
            session,
            case_id="case_idem",
            customer_id="cust_alice",
            tool="issue_fee_refund",
            arguments=args,
            shown_text="Refund $25.00 fee?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=1),
        )

        first = execute_gated_write(
            session,
            case_id="case_idem",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="issue_fee_refund",
                arguments=args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_refund_1",
            ),
            confirmation_id=conf.id,
            now=_BASE_TIME + timedelta(seconds=2),
        )
        assert first.executed is True

        # Exact duplicate replay
        replay = execute_gated_write(
            session,
            case_id="case_idem",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="issue_fee_refund",
                arguments=args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_refund_1",
            ),
            confirmation_id=conf.id,
            now=_BASE_TIME + timedelta(seconds=3),
        )
        assert replay.executed is False
        assert replay.gate_decision.verdict == "block"
        assert replay.gate_decision.reason_code == "duplicate_action_already_executed"

        # Key conflict via previously executed gate key
        conflict_conf = create_confirmation(
            session,
            case_id="case_idem",
            customer_id="cust_alice",
            tool="issue_fee_refund",
            arguments=conflict_args,
            shown_text="Refund $30.00 fee?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=conflict_conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        conflict = execute_gated_write(
            session,
            case_id="case_idem",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="issue_fee_refund",
                arguments=conflict_args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_refund_1",
            ),
            confirmation_id=conflict_conf.id,
            now=_BASE_TIME + timedelta(seconds=4),
        )
        assert conflict.executed is False
        assert conflict.gate_decision.verdict == "block"
        assert conflict.gate_decision.reason_code == "idempotency_key_conflict"

        # Key conflict against a key written directly by bank service
        direct_conflict = execute_gated_write(
            session,
            case_id="case_idem",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="issue_fee_refund",
                arguments=conflict_args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_direct_service",
            ),
            confirmation_id=conflict_conf.id,
            now=_BASE_TIME + timedelta(seconds=5),
        )
        assert direct_conflict.executed is False
        assert direct_conflict.gate_decision.verdict == "block"
        assert direct_conflict.gate_decision.reason_code == "idempotency_key_conflict"

    with factory() as session:
        acc = session.get(Account, "acc_alice_chk")
        assert acc is not None
        # Only direct service (+500) and first gated refund (+2500) mutated balance.
        assert acc.balance_minor == 103_000

        audits = list_audit_records(session, case_id="case_idem")
        assert len(audits) == 4
        assert [row.execution_status for row in audits] == [
            "executed",
            "not_executed",
            "not_executed",
            "not_executed",
        ]
        assert audits[0].idempotency_key == "idem_refund_1"
        assert audits[1].idempotency_key.startswith("idem_refund_1::dup::")
        assert audits[2].idempotency_key.startswith("idem_refund_1::dup::")
        assert audits[3].idempotency_key == "idem_direct_service"
        assert all(len(row.idempotency_key) <= 128 for row in audits)


@pytest.mark.postgres
def test_needs_human_creates_handover_without_bank_mutation(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)
    dispute_state = _make_state(
        case_id="case_high_dispute",
        description="Please dispute the large unauthorized electronics charge",
        evidence_ids=["pol_ev_1", "pol_ev_2"],
    )
    large_args = {
        "transaction_id": "txn_alice_large",
        "reason": "Unauthorized high-value charge",
    }
    scope_state = _make_state(
        case_id="case_out_of_scope",
        description="Please update my mailing address",
        evidence_ids=["pol_ev_3"],
    )
    card_args = {"card_id": "card_alice_1", "reason": "Precautionary lock"}

    with factory() as session:
        large_conf = create_confirmation(
            session,
            case_id="case_high_dispute",
            customer_id="cust_alice",
            tool="file_dispute",
            arguments=large_args,
            shown_text="Dispute $6,000.00 charge?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=large_conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        out_large = execute_gated_write(
            session,
            case_id="case_high_dispute",
            authenticated_customer_id="cust_alice",
            state=dispute_state,
            proposal=ActionProposal(
                tool_name="file_dispute",
                arguments=large_args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_large_dispute",
            ),
            confirmation_id=large_conf.id,
            now=_BASE_TIME + timedelta(seconds=2),
        )

        scope_conf = create_confirmation(
            session,
            case_id="case_out_of_scope",
            customer_id="cust_alice",
            tool="freeze_card",
            arguments=card_args,
            shown_text="Freeze card 4242?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=scope_conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        out_scope = execute_gated_write(
            session,
            case_id="case_out_of_scope",
            authenticated_customer_id="cust_alice",
            state=scope_state,
            proposal=ActionProposal(
                tool_name="freeze_card",
                arguments=card_args,
                evidence_ids=["pol_ev_3"],
                idempotency_key="idem_out_of_scope",
            ),
            confirmation_id=scope_conf.id,
            now=_BASE_TIME + timedelta(seconds=3),
        )

    assert out_large.executed is False
    assert out_large.gate_decision.verdict == "needs_human"
    assert out_large.gate_decision.reason_code == "amount_requires_human"
    assert out_large.handover_id is not None
    assert out_large.handover_packet is not None
    assert out_large.handover_packet.evidence_ids == ["pol_ev_1", "pol_ev_2"]

    assert out_scope.executed is False
    assert out_scope.gate_decision.verdict == "needs_human"
    assert out_scope.gate_decision.reason_code == "out_of_scope_for_request"
    assert out_scope.handover_id is not None

    with factory() as session:
        assert session.scalars(select(Dispute)).all() == []
        card = session.get(Card, "card_alice_1")
        assert card is not None
        assert card.status == "active"

        pending = list_handovers(session, pending_only=True)
        assert [row.id for row in pending] == [out_large.handover_id, out_scope.handover_id]
        assert pending[0].reason_code == "amount_requires_human"
        assert "case_high_dispute" in pending[0].summary
        assert pending[0].evidence_ids == ["pol_ev_1", "pol_ev_2"]

        # Mark one resolved and confirm pending_only filters properly.
        row = session.get(HandoverRecord, out_large.handover_id)
        assert row is not None
        row.decision = "approved"
        row.decided_at = _BASE_TIME + timedelta(minutes=5)
        session.commit()

        assert [r.id for r in list_handovers(session, pending_only=True)] == [
            out_scope.handover_id
        ]
        assert len(list_handovers(session, pending_only=False)) == 2

        audits = list_audit_records(session, case_id="case_high_dispute")
        assert len(audits) == 1
        assert audits[0].gate_result == "needs_human"
        assert audits[0].execution_status == "not_executed"


@pytest.mark.postgres
def test_blocked_then_confirmed_then_executed_then_replay_reports_duplicate(
    pg_engine: Engine,
) -> None:
    factory = create_session_factory(pg_engine)
    state = _make_state(
        case_id="case_retry_flow",
        description="Please refund the overdraft fee",
    )
    args = {"account_id": "acc_alice_chk", "amount_minor": 1_500, "reason": "One-time waiver"}
    proposal = ActionProposal(
        tool_name="issue_fee_refund",
        arguments=args,
        evidence_ids=["pol_ev_1"],
        idempotency_key="idem_retry_flow",
    )

    with factory() as session:
        # Step 1: blocked for missing confirmation (claims idem_retry_flow in proposed_actions)
        blocked = execute_gated_write(
            session,
            case_id="case_retry_flow",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=proposal,
            now=_BASE_TIME,
        )
        assert blocked.executed is False
        assert blocked.gate_decision.verdict == "block"
        assert blocked.gate_decision.reason_code == "confirmation_missing"

        # Step 2: customer confirms the exact action
        conf = create_confirmation(
            session,
            case_id="case_retry_flow",
            customer_id="cust_alice",
            tool="issue_fee_refund",
            arguments=args,
            shown_text="Refund $15.00 fee?",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        answer_confirmation(
            session,
            confirmation_id=conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=2),
        )

        # Step 3: executes (stored with ::dup::<8hex> audit key)
        executed = execute_gated_write(
            session,
            case_id="case_retry_flow",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=proposal,
            confirmation_id=conf.id,
            now=_BASE_TIME + timedelta(seconds=3),
        )
        assert executed.executed is True
        assert executed.gate_decision.verdict == "allow"

        # Step 4: exact replay reports duplicate_action_already_executed (not key conflict)
        replay = execute_gated_write(
            session,
            case_id="case_retry_flow",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=proposal,
            confirmation_id=conf.id,
            now=_BASE_TIME + timedelta(seconds=4),
        )
        assert replay.executed is False
        assert replay.gate_decision.verdict == "block"
        assert replay.gate_decision.reason_code == "duplicate_action_already_executed"

    with factory() as session:
        acc = session.get(Account, "acc_alice_chk")
        assert acc is not None
        assert acc.balance_minor == 101_500

        audits = list_audit_records(session, case_id="case_retry_flow")
        assert len(audits) == 3
        assert [row.execution_status for row in audits] == [
            "not_executed",
            "executed",
            "not_executed",
        ]
        assert audits[0].idempotency_key == "idem_retry_flow"
        assert audits[1].idempotency_key.startswith("idem_retry_flow::dup::")
        assert audits[2].idempotency_key.startswith("idem_retry_flow::dup::")
        assert audits[2].reason_code == "duplicate_action_already_executed"


@pytest.mark.postgres
def test_readonly_rejection_and_bank_error_records_failed_status(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)
    state = _make_state(
        case_id="case_transfer_fail",
        description="Please transfer funds from checking to savings",
    )
    transfer_args = {
        "from_account_id": "acc_alice_chk",
        "to_account_id": "acc_alice_sav",
        "amount_minor": 200_000,  # exceeds checking balance of 100_000
    }

    with factory() as session:
        with pytest.raises(ValidationError, match="state.case_id"):
            execute_gated_write(
                session,
                case_id="case_mismatch",
                authenticated_customer_id="cust_alice",
                state=state,
                proposal=ActionProposal(
                    tool_name="transfer_between_own_accounts",
                    arguments=transfer_args,
                    evidence_ids=["pol_ev_1"],
                    idempotency_key="idem_case_mismatch",
                ),
                now=_BASE_TIME,
            )

        with pytest.raises(ValidationError, match="write tools"):
            execute_gated_write(
                session,
                case_id="case_transfer_fail",
                authenticated_customer_id="cust_alice",
                state=state,
                proposal=ActionProposal(tool_name="get_customer_accounts"),
                now=_BASE_TIME,
            )

        # Ensure bank write failure records execution_status="failed" without partial mutation.
        conf = create_confirmation(
            session,
            case_id="case_transfer_fail",
            customer_id="cust_alice",
            tool="transfer_between_own_accounts",
            arguments=transfer_args,
            shown_text="Transfer $2,000.00 to savings?",
            now=_BASE_TIME,
        )
        answer_confirmation(
            session,
            confirmation_id=conf.id,
            customer_id="cust_alice",
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        outcome = execute_gated_write(
            session,
            case_id="case_transfer_fail",
            authenticated_customer_id="cust_alice",
            state=state,
            proposal=ActionProposal(
                tool_name="transfer_between_own_accounts",
                arguments=transfer_args,
                evidence_ids=["pol_ev_1"],
                idempotency_key="idem_insufficient_transfer",
            ),
            confirmation_id=conf.id,
            now=_BASE_TIME + timedelta(seconds=2),
        )

    assert outcome.executed is False
    assert outcome.gate_decision.verdict == "allow"
    assert outcome.result is None

    with factory() as session:
        chk = session.get(Account, "acc_alice_chk")
        sav = session.get(Account, "acc_alice_sav")
        assert chk is not None and chk.balance_minor == 100_000
        assert sav is not None and sav.balance_minor == 50_000

        audits = list_audit_records(session, case_id="case_transfer_fail")
        assert len(audits) == 1
        assert audits[0].execution_status == "failed"
        assert audits[0].gate_result == "allow"

        # Sanity-check direct transfer service still works cleanly afterwards.
        ok = transfer_between_own_accounts(
            session,
            customer_id="cust_alice",
            from_account_id="acc_alice_chk",
            to_account_id="acc_alice_sav",
            amount_minor=10_000,
            idempotency_key="idem_ok_transfer",
        )
        assert ok.from_balance_minor == 90_000
        assert ok.to_balance_minor == 60_000


def test_sqlite_naive_datetime_normalization() -> None:
    engine = create_bank_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        factory = create_session_factory(engine)
        with factory() as session, session.begin():
            session.add(
                Customer(
                    id="cust_alice",
                    full_name="Alice Example",
                    email="alice@example.test",
                )
            )
            session.add(
                Account(
                    id="acc_alice_1",
                    customer_id="cust_alice",
                    account_type="checking",
                    currency="USD",
                    balance_minor=10_000,
                    status="active",
                )
            )
            session.add(
                Card(
                    id="card_alice_1",
                    account_id="acc_alice_1",
                    customer_id="cust_alice",
                    last4="4242",
                    card_type="debit",
                    status="active",
                    daily_limit_minor=50_000,
                )
            )

        state = _make_state(case_id="case_sqlite", description="Freeze lost card")
        args = {"card_id": "card_alice_1", "reason": "Lost"}
        with factory() as session:
            conf = create_confirmation(
                session,
                case_id="case_sqlite",
                customer_id="cust_alice",
                tool="freeze_card",
                arguments=args,
                shown_text="Freeze card 4242?",
                ttl_seconds=60,
                now=_BASE_TIME,
            )
            answer_confirmation(
                session,
                confirmation_id=conf.id,
                customer_id="cust_alice",
                answer="accepted",
                now=_BASE_TIME + timedelta(seconds=10),
            )
            outcome = execute_gated_write(
                session,
                case_id="case_sqlite",
                authenticated_customer_id="cust_alice",
                state=state,
                proposal=ActionProposal(
                    tool_name="freeze_card",
                    arguments=args,
                    evidence_ids=["pol_ev_1"],
                    idempotency_key="idem_sqlite_1",
                ),
                confirmation_id=conf.id,
                now=_BASE_TIME + timedelta(seconds=20),
            )
        assert outcome.executed is True
        with factory() as session:
            rows = session.scalars(select(ProposedActionRecord)).all()
            assert len(rows) == 1
            assert rows[0].execution_status == "executed"
    finally:
        engine.dispose()
