"""Hypothesis property-based tests for ResolveDesk bank money invariants."""

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from resolvedesk_bank import (
    Account,
    Base,
    IdempotencyRecord,
    InsufficientFundsError,
    Transaction,
    ValidationError,
    issue_fee_refund,
    transfer_between_own_accounts,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from sqlalchemy import Engine, create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker


def _make_sqlite_engine() -> Engine:
    """Create a fresh in-memory SQLite engine with foreign keys enabled."""
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    return engine


def _seeded_session(engine: Engine) -> Session:
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    seed_synthetic_bank(session)
    return session


_INVALID_AMOUNTS: st.SearchStrategy[Any] = st.one_of(
    st.floats(allow_nan=True, allow_infinity=True),
    st.booleans(),
    st.text(max_size=20),
    st.just(0),
    st.integers(max_value=-1),
)

_NON_EMPTY_KEYS: st.SearchStrategy[str] = st.text(
    alphabet=st.characters(
        whitelist_categories=("Ll", "Lu", "Nd"),
        whitelist_characters="-_",
    ),
    min_size=1,
    max_size=64,
)


@given(
    steps=st.lists(
        st.tuples(
            st.booleans(),
            st.integers(min_value=1, max_value=500_000),
        ),
        min_size=1,
        max_size=15,
    )
)
@settings(max_examples=50, deadline=None)
def test_transfer_conserves_money_and_keeps_non_negative_balances(
    steps: list[tuple[bool, int]],
) -> None:
    engine = _make_sqlite_engine()
    try:
        with _seeded_session(engine) as session:
            acct_a = session.get(Account, "acct_001")
            acct_b = session.get(Account, "acct_002")
            assert acct_a is not None
            assert acct_b is not None
            initial_total = acct_a.balance_minor + acct_b.balance_minor
            seen_tx_ids = set(session.scalars(select(Transaction.id)).all())

            expected_transfer_pairs = 0
            for idx, (a_to_b, amount) in enumerate(steps):
                from_id, to_id = ("acct_001", "acct_002") if a_to_b else ("acct_002", "acct_001")
                before_from = session.get(Account, from_id)
                before_to = session.get(Account, to_id)
                assert before_from is not None
                assert before_to is not None
                from_bal_before = before_from.balance_minor
                to_bal_before = before_to.balance_minor
                idem_key = f"prop-transfer-{idx}"

                if amount > from_bal_before:
                    try:
                        transfer_between_own_accounts(
                            session,
                            customer_id="cust_001",
                            from_account_id=from_id,
                            to_account_id=to_id,
                            amount_minor=amount,
                            idempotency_key=idem_key,
                        )
                    except InsufficientFundsError:
                        pass
                    else:
                        raise AssertionError(
                            f"Expected InsufficientFundsError for amount={amount} > "
                            f"balance={from_bal_before}"
                        )
                    session.expire_all()
                    after_from = session.get(Account, from_id)
                    after_to = session.get(Account, to_id)
                    assert after_from is not None
                    assert after_to is not None
                    assert after_from.balance_minor == from_bal_before
                    assert after_to.balance_minor == to_bal_before
                    assert after_from.balance_minor + after_to.balance_minor == initial_total
                    assert session.get(IdempotencyRecord, idem_key) is None
                else:
                    result = transfer_between_own_accounts(
                        session,
                        customer_id="cust_001",
                        from_account_id=from_id,
                        to_account_id=to_id,
                        amount_minor=amount,
                        idempotency_key=idem_key,
                    )
                    expected_transfer_pairs += 1
                    assert result.idempotent_replay is False
                    assert result.from_balance_minor >= 0
                    assert result.to_balance_minor >= 0
                    assert result.from_balance_minor + result.to_balance_minor == initial_total

                    session.expire_all()
                    after_from = session.get(Account, from_id)
                    after_to = session.get(Account, to_id)
                    assert after_from is not None
                    assert after_to is not None
                    assert after_from.balance_minor == result.from_balance_minor
                    assert after_to.balance_minor == result.to_balance_minor

                    current_txs = list(session.scalars(select(Transaction)).all())
                    new_txs = [tx for tx in current_txs if tx.id not in seen_tx_ids]
                    assert len(new_txs) == 2
                    by_dir = {tx.direction: tx for tx in new_txs}
                    assert set(by_dir.keys()) == {"debit", "credit"}
                    assert by_dir["debit"].account_id == from_id
                    assert by_dir["debit"].amount_minor == amount
                    assert by_dir["credit"].account_id == to_id
                    assert by_dir["credit"].amount_minor == amount
                    seen_tx_ids.update(tx.id for tx in new_txs)

            all_tx_count = session.scalar(select(func.count(Transaction.id)))
            assert all_tx_count == 14 + 2 * expected_transfer_pairs
    finally:
        engine.dispose()


@given(bad_amount=_INVALID_AMOUNTS)
@settings(max_examples=50, deadline=None)
def test_transfer_rejects_invalid_amounts(bad_amount: Any) -> None:
    engine = _make_sqlite_engine()
    try:
        with _seeded_session(engine) as session:
            try:
                transfer_between_own_accounts(
                    session,
                    customer_id="cust_001",
                    from_account_id="acct_001",
                    to_account_id="acct_002",
                    amount_minor=bad_amount,
                    idempotency_key="bad-transfer-key",
                )
            except ValidationError:
                pass
            else:
                raise AssertionError(
                    f"transfer_between_own_accounts accepted {bad_amount!r}"
                )

            try:
                issue_fee_refund(
                    session,
                    customer_id="cust_001",
                    account_id="acct_001",
                    amount_minor=bad_amount,
                    reason="Invalid amount check",
                    idempotency_key="bad-refund-key",
                )
            except ValidationError:
                pass
            else:
                raise AssertionError(f"issue_fee_refund accepted {bad_amount!r}")

            acct_1 = session.get(Account, "acct_001")
            acct_2 = session.get(Account, "acct_002")
            assert acct_1 is not None
            assert acct_2 is not None
            assert acct_1.balance_minor == 250_000
            assert acct_2.balance_minor == 1_200_000
            assert session.scalar(select(func.count(IdempotencyRecord.idempotency_key))) == 0
    finally:
        engine.dispose()


@given(
    amount=st.integers(min_value=1, max_value=250_000),
    idem_key=_NON_EMPTY_KEYS,
)
@settings(max_examples=50, deadline=None)
def test_transfer_idempotency_replay_mutates_once(amount: int, idem_key: str) -> None:
    engine = _make_sqlite_engine()
    try:
        with _seeded_session(engine) as session:
            before_tx_ids = set(session.scalars(select(Transaction.id)).all())

            first = transfer_between_own_accounts(
                session,
                customer_id="cust_001",
                from_account_id="acct_001",
                to_account_id="acct_002",
                amount_minor=amount,
                idempotency_key=idem_key,
            )
            second = transfer_between_own_accounts(
                session,
                customer_id="cust_001",
                from_account_id="acct_001",
                to_account_id="acct_002",
                amount_minor=amount,
                idempotency_key=idem_key,
            )

            assert first.idempotent_replay is False
            assert second.idempotent_replay is True
            assert second.from_account_id == first.from_account_id
            assert second.to_account_id == first.to_account_id
            assert second.amount_minor == first.amount_minor
            assert second.currency == first.currency
            assert second.from_balance_minor == first.from_balance_minor
            assert second.to_balance_minor == first.to_balance_minor

            session.expire_all()
            acct_1 = session.get(Account, "acct_001")
            acct_2 = session.get(Account, "acct_002")
            assert acct_1 is not None
            assert acct_2 is not None
            assert acct_1.balance_minor == 250_000 - amount
            assert acct_2.balance_minor == 1_200_000 + amount

            new_txs = [
                tx
                for tx in session.scalars(select(Transaction)).all()
                if tx.id not in before_tx_ids
            ]
            assert len(new_txs) == 2
            assert {tx.direction for tx in new_txs} == {"debit", "credit"}
            assert session.scalar(select(func.count(IdempotencyRecord.idempotency_key))) == 1
    finally:
        engine.dispose()
