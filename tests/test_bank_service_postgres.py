"""Integration tests for ResolveDesk bank service against Postgres 17 + pgvector."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from resolvedesk_bank import (
    IdempotencyConflictError,
    NotFoundError,
    create_bank_engine,
    create_session_factory,
    file_dispute,
    freeze_card,
    issue_fee_refund,
    list_transactions,
    transfer_between_own_accounts,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from sqlalchemy import text
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "packages" / "bank" / "alembic.ini"


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:1.0.0-pg17") as container:
        raw_url = container.get_connection_url()
        psycopg_url = (
            make_url(raw_url)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )
        yield psycopg_url


@pytest.mark.postgres
def test_postgres_migrations_and_pgvector_extension(postgres_url: str) -> None:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    command.upgrade(cfg, "head")

    engine = create_bank_engine(postgres_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
            version = conn.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector';")
            ).scalar_one()
        assert isinstance(version, str)
        assert version.strip() != ""
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_seed_is_idempotent(postgres_url: str) -> None:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    command.upgrade(cfg, "head")

    engine = create_bank_engine(postgres_url)
    try:
        factory = create_session_factory(engine)
        with factory() as session:
            first = seed_synthetic_bank(session)
            second = seed_synthetic_bank(session)
        assert first == {
            "customers": 5,
            "accounts": 8,
            "cards": 6,
            "transactions": 14,
            "disputes": 1,
        }
        assert second == {
            "customers": 0,
            "accounts": 0,
            "cards": 0,
            "transactions": 0,
            "disputes": 0,
        }
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_transfer_replay_ownership_and_conflict(postgres_url: str) -> None:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    command.upgrade(cfg, "head")

    engine = create_bank_engine(postgres_url)
    try:
        factory = create_session_factory(engine)
        with factory() as session:
            seed_synthetic_bank(session)

            with pytest.raises(NotFoundError):
                list_transactions(session, customer_id="cust_001", account_id="acct_003")

            first = transfer_between_own_accounts(
                session,
                customer_id="cust_001",
                from_account_id="acct_001",
                to_account_id="acct_002",
                amount_minor=4_000,
                idempotency_key="pg-xfer-1",
            )
            replay = transfer_between_own_accounts(
                session,
                customer_id="cust_001",
                from_account_id="acct_001",
                to_account_id="acct_002",
                amount_minor=4_000,
                idempotency_key="pg-xfer-1",
            )
            assert first.idempotent_replay is False
            assert replay.idempotent_replay is True
            assert replay.from_balance_minor == first.from_balance_minor
            assert replay.to_balance_minor == first.to_balance_minor

            with pytest.raises(IdempotencyConflictError):
                transfer_between_own_accounts(
                    session,
                    customer_id="cust_001",
                    from_account_id="acct_001",
                    to_account_id="acct_002",
                    amount_minor=5_000,
                    idempotency_key="pg-xfer-1",
                )
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_dispute_freeze_and_refund_replay(postgres_url: str) -> None:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    command.upgrade(cfg, "head")

    engine = create_bank_engine(postgres_url)
    try:
        factory = create_session_factory(engine)
        with factory() as session:
            seed_synthetic_bank(session)

            disp_first = file_dispute(
                session,
                customer_id="cust_001",
                transaction_id="txn_004",
                reason="Unexpected fee",
                idempotency_key="pg-disp-1",
            )
            disp_replay = file_dispute(
                session,
                customer_id="cust_001",
                transaction_id="txn_004",
                reason="Unexpected fee",
                idempotency_key="pg-disp-1",
            )
            assert disp_first.idempotent_replay is False
            assert disp_replay.idempotent_replay is True
            assert disp_replay.reference_number == disp_first.reference_number

            card_first = freeze_card(
                session,
                customer_id="cust_002",
                card_id="card_003",
                reason="Lost card",
                idempotency_key="pg-freeze-1",
            )
            card_replay = freeze_card(
                session,
                customer_id="cust_002",
                card_id="card_003",
                reason="Lost card",
                idempotency_key="pg-freeze-1",
            )
            assert card_first.idempotent_replay is False
            assert card_replay.idempotent_replay is True
            assert card_replay.status == "frozen"

            refund_first = issue_fee_refund(
                session,
                customer_id="cust_002",
                account_id="acct_003",
                amount_minor=1_500,
                reason="Fee reversal",
                idempotency_key="pg-refund-1",
            )
            refund_replay = issue_fee_refund(
                session,
                customer_id="cust_002",
                account_id="acct_003",
                amount_minor=1_500,
                reason="Fee reversal",
                idempotency_key="pg-refund-1",
            )
            assert refund_first.idempotent_replay is False
            assert refund_replay.idempotent_replay is True
            assert refund_replay.new_balance_minor == refund_first.new_balance_minor
    finally:
        engine.dispose()
