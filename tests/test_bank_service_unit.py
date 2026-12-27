"""Unit tests for the ResolveDesk bank service on SQLite."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from resolvedesk_bank import (
    MAX_FEE_REFUND_MINOR,
    Account,
    Base,
    Card,
    Customer,
    Dispute,
    IdempotencyConflictError,
    IdempotencyRecord,
    InsufficientFundsError,
    InvalidStateError,
    NotFoundError,
    Transaction,
    ValidationError,
    file_dispute,
    freeze_card,
    get_cards,
    get_customer_accounts,
    issue_fee_refund,
    list_disputes,
    list_transactions,
    transfer_between_own_accounts,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from sqlalchemy import Engine, create_engine, event, func, inspect, select
from sqlalchemy.orm import Session, sessionmaker

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "packages" / "bank" / "alembic.ini"


def _create_sqlite_engine(url: str = "sqlite:///:memory:") -> Engine:
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


@pytest.fixture
def db_session() -> Iterator[Session]:
    engine = _create_sqlite_engine()
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        seed_synthetic_bank(session)
        yield session
    engine.dispose()


def test_seed_synthetic_bank_is_idempotent() -> None:
    expected_counts = {
        "customers": 5,
        "accounts": 8,
        "cards": 6,
        "transactions": 14,
        "disputes": 1,
    }
    zero_counts = dict.fromkeys(expected_counts, 0)

    engine = _create_sqlite_engine()
    try:
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, expire_on_commit=False)

        with factory() as session:
            assert session.in_transaction() is False
            assert seed_synthetic_bank(session) == expected_counts
            assert seed_synthetic_bank(session) == zero_counts

        with factory() as session:
            with session.begin():
                assert session.in_transaction() is True
                assert seed_synthetic_bank(session) == zero_counts

            assert session.scalar(select(func.count(Customer.id))) == 5
            assert session.scalar(select(func.count(Account.id))) == 8
            assert session.scalar(select(func.count(Card.id))) == 6
            assert session.scalar(select(func.count(Transaction.id))) == 14
            assert session.scalar(select(func.count(Dispute.id))) == 1
    finally:
        engine.dispose()


def test_reads_and_ownership_isolation(db_session: Session) -> None:
    accounts = get_customer_accounts(db_session, customer_id="cust_001")
    assert {a.id for a in accounts} == {"acct_001", "acct_002"}

    cards = get_cards(db_session, customer_id="cust_001")
    assert {c.id for c in cards} == {"card_001", "card_002"}

    disputes = list_disputes(db_session, customer_id="cust_001")
    assert {d.id for d in disputes} == {"disp_001"}

    txs = list_transactions(db_session, customer_id="cust_001", account_id="acct_001", limit=2)
    assert len(txs) == 2
    assert all(tx.account_id == "acct_001" for tx in txs)

    with pytest.raises(NotFoundError):
        list_transactions(db_session, customer_id="cust_001", account_id="acct_003")

    for bad_limit in (0, 201, True, 10.0):
        with pytest.raises(ValidationError):
            list_transactions(
                db_session,
                customer_id="cust_001",
                account_id="acct_001",
                limit=bad_limit,  # type: ignore[arg-type]
            )


def test_file_dispute_replay_and_state_checks(db_session: Session) -> None:
    first = file_dispute(
        db_session,
        customer_id="cust_001",
        transaction_id="txn_002",
        reason="Merchant billed twice",
        idempotency_key="disp-key-1",
    )
    assert first.status == "open"
    assert first.idempotent_replay is False

    db_session.expire_all()
    tx = db_session.get(Transaction, "txn_002")
    assert tx is not None
    assert tx.status == "disputed"

    replay = file_dispute(
        db_session,
        customer_id="cust_001",
        transaction_id="txn_002",
        reason="Merchant billed twice",
        idempotency_key="disp-key-1",
    )
    assert replay.idempotent_replay is True
    assert replay.id == first.id
    assert replay.reference_number == first.reference_number
    assert db_session.scalar(select(func.count(Dispute.id))) == 2

    with pytest.raises(NotFoundError):
        file_dispute(
            db_session,
            customer_id="cust_002",
            transaction_id="txn_004",
            reason="Not my transaction",
            idempotency_key="disp-key-other-owner",
        )

    with pytest.raises(InvalidStateError):
        file_dispute(
            db_session,
            customer_id="cust_001",
            transaction_id="txn_003",  # pending debit
            reason="Pending charge",
            idempotency_key="disp-key-pending",
        )

    with pytest.raises(InvalidStateError):
        file_dispute(
            db_session,
            customer_id="cust_001",
            transaction_id="txn_001",  # posted credit
            reason="Credit charge",
            idempotency_key="disp-key-credit",
        )

    with pytest.raises(InvalidStateError):
        file_dispute(
            db_session,
            customer_id="cust_001",
            transaction_id="txn_002",  # already disputed
            reason="Duplicate dispute",
            idempotency_key="disp-key-duplicate",
        )

    for failed_key in (
        "disp-key-other-owner",
        "disp-key-pending",
        "disp-key-credit",
        "disp-key-duplicate",
    ):
        assert db_session.get(IdempotencyRecord, failed_key) is None


def test_freeze_card_replay_and_state_checks(db_session: Session) -> None:
    first = freeze_card(
        db_session,
        customer_id="cust_001",
        card_id="card_001",
        reason="Card misplaced",
        idempotency_key="freeze-key-1",
    )
    assert first.status == "frozen"
    assert first.idempotent_replay is False

    replay = freeze_card(
        db_session,
        customer_id="cust_001",
        card_id="card_001",
        reason="Card misplaced",
        idempotency_key="freeze-key-1",
    )
    assert replay.idempotent_replay is True
    assert replay.card_id == first.card_id
    assert replay.status == "frozen"

    with pytest.raises(InvalidStateError):
        freeze_card(
            db_session,
            customer_id="cust_001",
            card_id="card_001",
            reason="Freeze again",
            idempotency_key="freeze-key-already-frozen",
        )

    with db_session.begin():
        db_session.add_all(
            [
                Card(
                    id="card_replaced",
                    account_id="acct_001",
                    customer_id="cust_001",
                    last4="1111",
                    card_type="debit",
                    status="replaced",
                    daily_limit_minor=50_000,
                ),
                Card(
                    id="card_cancelled",
                    account_id="acct_001",
                    customer_id="cust_001",
                    last4="2222",
                    card_type="debit",
                    status="cancelled",
                    daily_limit_minor=50_000,
                ),
            ]
        )

    with pytest.raises(InvalidStateError):
        freeze_card(
            db_session,
            customer_id="cust_001",
            card_id="card_replaced",
            reason="Try freeze replaced",
            idempotency_key="freeze-key-replaced",
        )

    with pytest.raises(InvalidStateError):
        freeze_card(
            db_session,
            customer_id="cust_001",
            card_id="card_cancelled",
            reason="Try freeze cancelled",
            idempotency_key="freeze-key-cancelled",
        )

    with pytest.raises(NotFoundError):
        freeze_card(
            db_session,
            customer_id="cust_002",
            card_id="card_002",
            reason="Wrong customer",
            idempotency_key="freeze-key-wrong-owner",
        )

    for failed_key in (
        "freeze-key-already-frozen",
        "freeze-key-replaced",
        "freeze-key-cancelled",
        "freeze-key-wrong-owner",
    ):
        assert db_session.get(IdempotencyRecord, failed_key) is None


def test_transfer_errors_and_replay(db_session: Session) -> None:
    with db_session.begin():
        db_session.add_all(
            [
                Account(
                    id="acct_eur",
                    customer_id="cust_001",
                    account_type="savings",
                    currency="EUR",
                    balance_minor=100_000,
                    status="active",
                ),
                Account(
                    id="acct_frozen",
                    customer_id="cust_001",
                    account_type="checking",
                    currency="USD",
                    balance_minor=100_000,
                    status="frozen",
                ),
            ]
        )

    with pytest.raises(InsufficientFundsError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_001",
            to_account_id="acct_002",
            amount_minor=999_999,
            idempotency_key="xfer-err-funds",
        )

    with pytest.raises(ValidationError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_001",
            to_account_id="acct_001",
            amount_minor=1_000,
            idempotency_key="xfer-err-same",
        )

    with pytest.raises(ValidationError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_001",
            to_account_id="acct_eur",
            amount_minor=1_000,
            idempotency_key="xfer-err-currency",
        )

    with pytest.raises(InvalidStateError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_frozen",
            to_account_id="acct_002",
            amount_minor=1_000,
            idempotency_key="xfer-err-frozen-src",
        )

    with pytest.raises(InvalidStateError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_001",
            to_account_id="acct_frozen",
            amount_minor=1_000,
            idempotency_key="xfer-err-frozen-dst",
        )

    with pytest.raises(NotFoundError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_001",
            to_account_id="acct_003",
            amount_minor=1_000,
            idempotency_key="xfer-err-other-owner",
        )

    assert db_session.scalar(select(func.count(IdempotencyRecord.idempotency_key))) == 0

    first = transfer_between_own_accounts(
        db_session,
        customer_id="cust_001",
        from_account_id="acct_001",
        to_account_id="acct_002",
        amount_minor=5_000,
        idempotency_key="xfer-ok-1",
    )
    replay = transfer_between_own_accounts(
        db_session,
        customer_id="cust_001",
        from_account_id="acct_001",
        to_account_id="acct_002",
        amount_minor=5_000,
        idempotency_key="xfer-ok-1",
    )
    assert first.idempotent_replay is False
    assert replay.idempotent_replay is True
    assert replay.from_balance_minor == 245_000
    assert replay.to_balance_minor == 1_205_000


def test_fee_refund_cap_and_replay(db_session: Session) -> None:
    assert MAX_FEE_REFUND_MINOR == 10_000

    with pytest.raises(ValidationError):
        issue_fee_refund(
            db_session,
            customer_id="cust_001",
            account_id="acct_001",
            amount_minor=10_001,
            reason="Over cap",
            idempotency_key="refund-over-cap",
        )
    assert db_session.get(IdempotencyRecord, "refund-over-cap") is None

    first = issue_fee_refund(
        db_session,
        customer_id="cust_001",
        account_id="acct_001",
        amount_minor=MAX_FEE_REFUND_MINOR,
        reason="Courtesy waiver",
        idempotency_key="refund-ok-cap",
    )
    replay = issue_fee_refund(
        db_session,
        customer_id="cust_001",
        account_id="acct_001",
        amount_minor=MAX_FEE_REFUND_MINOR,
        reason="Courtesy waiver",
        idempotency_key="refund-ok-cap",
    )
    assert first.idempotent_replay is False
    assert replay.idempotent_replay is True
    assert first.new_balance_minor == 260_000
    assert replay.new_balance_minor == 260_000

    db_session.expire_all()
    acct = db_session.get(Account, "acct_001")
    assert acct is not None
    assert acct.balance_minor == 260_000
    assert db_session.scalar(select(func.count(Transaction.id))) == 15


def test_idempotency_conflict_detection(db_session: Session) -> None:
    transfer_between_own_accounts(
        db_session,
        customer_id="cust_001",
        from_account_id="acct_001",
        to_account_id="acct_002",
        amount_minor=2_500,
        idempotency_key="shared-idem-key",
    )

    # Different payload
    with pytest.raises(IdempotencyConflictError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_001",
            from_account_id="acct_001",
            to_account_id="acct_002",
            amount_minor=3_000,
            idempotency_key="shared-idem-key",
        )

    # Different operation
    with pytest.raises(IdempotencyConflictError):
        issue_fee_refund(
            db_session,
            customer_id="cust_001",
            account_id="acct_001",
            amount_minor=2_500,
            reason="Reused key",
            idempotency_key="shared-idem-key",
        )

    # Different customer
    with pytest.raises(IdempotencyConflictError):
        transfer_between_own_accounts(
            db_session,
            customer_id="cust_002",
            from_account_id="acct_003",
            to_account_id="acct_004",
            amount_minor=2_500,
            idempotency_key="shared-idem-key",
        )


def test_alembic_upgrade_downgrade_upgrade_sqlite(tmp_path: Path) -> None:
    db_file = tmp_path / "bank_migration.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))

    expected_tables = {
        "customers",
        "accounts",
        "cards",
        "transactions",
        "disputes",
        "idempotency_records",
    }

    command.upgrade(cfg, "head")
    engine = _create_sqlite_engine(db_url)
    try:
        assert expected_tables.issubset(set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()

    command.downgrade(cfg, "base")
    engine = _create_sqlite_engine(db_url)
    try:
        assert expected_tables.isdisjoint(set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = _create_sqlite_engine(db_url)
    try:
        assert expected_tables.issubset(set(inspect(engine).get_table_names()))
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            assert seed_synthetic_bank(session) == {
                "customers": 5,
                "accounts": 8,
                "cards": 6,
                "transactions": 14,
                "disputes": 1,
            }
    finally:
        engine.dispose()
