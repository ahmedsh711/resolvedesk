"""Deterministic, idempotent synthetic bank seed data."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from resolvedesk_bank.models import Account, Card, Customer, Dispute, Transaction

_SEED_BASE = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


def _ts(day: int, hour: int = 9, minute: int = 0) -> datetime:
    """Return a deterministic UTC timestamp in November 2026."""
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def _build_customers() -> list[Customer]:
    return [
        Customer(
            id="cust_001",
            full_name="Maya Carter",
            email="maya.carter@example.bank",
            tier="plus",
            status="active",
            created_at=_SEED_BASE,
        ),
        Customer(
            id="cust_002",
            full_name="Omar Haddad",
            email="omar.haddad@example.bank",
            tier="standard",
            status="active",
            created_at=_ts(2),
        ),
        Customer(
            id="cust_003",
            full_name="Elena Brooks",
            email="elena.brooks@example.bank",
            tier="premier",
            status="active",
            created_at=_ts(3),
        ),
        Customer(
            id="cust_004",
            full_name="David Park",
            email="david.park@example.bank",
            tier="standard",
            status="active",
            created_at=_ts(4),
        ),
        Customer(
            id="cust_005",
            full_name="Nadia Hassan",
            email="nadia.hassan@example.bank",
            tier="plus",
            status="active",
            created_at=_ts(5),
        ),
    ]


def _build_accounts() -> list[Account]:
    return [
        Account(
            id="acct_001",
            customer_id="cust_001",
            account_type="checking",
            currency="USD",
            balance_minor=250_000,
            status="active",
            created_at=_SEED_BASE,
        ),
        Account(
            id="acct_002",
            customer_id="cust_001",
            account_type="savings",
            currency="USD",
            balance_minor=1_200_000,
            status="active",
            created_at=_SEED_BASE,
        ),
        Account(
            id="acct_003",
            customer_id="cust_002",
            account_type="checking",
            currency="USD",
            balance_minor=85_500,
            status="active",
            created_at=_ts(2),
        ),
        Account(
            id="acct_004",
            customer_id="cust_002",
            account_type="savings",
            currency="USD",
            balance_minor=540_000,
            status="active",
            created_at=_ts(2),
        ),
        Account(
            id="acct_005",
            customer_id="cust_003",
            account_type="checking",
            currency="USD",
            balance_minor=410_250,
            status="active",
            created_at=_ts(3),
        ),
        Account(
            id="acct_006",
            customer_id="cust_003",
            account_type="savings",
            currency="USD",
            balance_minor=2_000_000,
            status="active",
            created_at=_ts(3),
        ),
        Account(
            id="acct_007",
            customer_id="cust_004",
            account_type="checking",
            currency="USD",
            balance_minor=125_000,
            status="active",
            created_at=_ts(4),
        ),
        Account(
            id="acct_008",
            customer_id="cust_005",
            account_type="checking",
            currency="USD",
            balance_minor=320_000,
            status="active",
            created_at=_ts(5),
        ),
    ]


def _build_cards() -> list[Card]:
    return [
        Card(
            id="card_001",
            account_id="acct_001",
            customer_id="cust_001",
            last4="4242",
            card_type="debit",
            status="active",
            daily_limit_minor=150_000,
            created_at=_SEED_BASE,
        ),
        Card(
            id="card_002",
            account_id="acct_001",
            customer_id="cust_001",
            last4="1881",
            card_type="credit",
            status="active",
            daily_limit_minor=300_000,
            created_at=_ts(1, 10),
        ),
        Card(
            id="card_003",
            account_id="acct_003",
            customer_id="cust_002",
            last4="5510",
            card_type="debit",
            status="active",
            daily_limit_minor=100_000,
            created_at=_ts(2),
        ),
        Card(
            id="card_004",
            account_id="acct_005",
            customer_id="cust_003",
            last4="9034",
            card_type="credit",
            status="frozen",
            daily_limit_minor=500_000,
            created_at=_ts(3),
        ),
        Card(
            id="card_005",
            account_id="acct_007",
            customer_id="cust_004",
            last4="7721",
            card_type="debit",
            status="active",
            daily_limit_minor=100_000,
            created_at=_ts(4),
        ),
        Card(
            id="card_006",
            account_id="acct_008",
            customer_id="cust_005",
            last4="3368",
            card_type="debit",
            status="frozen",
            daily_limit_minor=200_000,
            created_at=_ts(5),
        ),
    ]


def _build_transactions() -> list[Transaction]:
    return [
        Transaction(
            id="txn_001",
            account_id="acct_001",
            card_id=None,
            amount_minor=350_000,
            currency="USD",
            direction="credit",
            merchant="Northwind Payroll",
            category="income",
            status="posted",
            occurred_at=_ts(10, 8, 0),
            created_at=_ts(10, 8, 5),
        ),
        Transaction(
            id="txn_002",
            account_id="acct_001",
            card_id="card_001",
            amount_minor=6_450,
            currency="USD",
            direction="debit",
            merchant="Greenleaf Market",
            category="groceries",
            status="posted",
            occurred_at=_ts(11, 14, 20),
            created_at=_ts(11, 14, 25),
        ),
        Transaction(
            id="txn_003",
            account_id="acct_001",
            card_id="card_002",
            amount_minor=2_200,
            currency="USD",
            direction="debit",
            merchant="Metro Transit",
            category="transport",
            status="pending",
            occurred_at=_ts(12, 7, 45),
            created_at=_ts(12, 7, 46),
        ),
        Transaction(
            id="txn_004",
            account_id="acct_001",
            card_id="card_001",
            amount_minor=3_500,
            currency="USD",
            direction="debit",
            merchant="Harbor Monthly Fee",
            category="fee",
            status="posted",
            occurred_at=_ts(12, 18, 0),
            created_at=_ts(12, 18, 1),
        ),
        Transaction(
            id="txn_005",
            account_id="acct_002",
            card_id=None,
            amount_minor=50_000,
            currency="USD",
            direction="credit",
            merchant="Internal Transfer",
            category="transfer",
            status="posted",
            occurred_at=_ts(13, 10, 0),
            created_at=_ts(13, 10, 0),
        ),
        Transaction(
            id="txn_006",
            account_id="acct_003",
            card_id="card_003",
            amount_minor=4_890,
            currency="USD",
            direction="debit",
            merchant="Corner Roasters",
            category="dining",
            status="posted",
            occurred_at=_ts(13, 12, 15),
            created_at=_ts(13, 12, 16),
        ),
        Transaction(
            id="txn_007",
            account_id="acct_003",
            card_id="card_003",
            amount_minor=9_900,
            currency="USD",
            direction="debit",
            merchant="CloudStream Media",
            category="subscription",
            status="reversed",
            occurred_at=_ts(14, 9, 30),
            created_at=_ts(14, 9, 32),
        ),
        Transaction(
            id="txn_008",
            account_id="acct_004",
            card_id=None,
            amount_minor=12_000,
            currency="USD",
            direction="credit",
            merchant="Interest Credit",
            category="interest",
            status="posted",
            occurred_at=_ts(15, 6, 0),
            created_at=_ts(15, 6, 0),
        ),
        Transaction(
            id="txn_009",
            account_id="acct_005",
            card_id="card_004",
            amount_minor=42_500,
            currency="USD",
            direction="debit",
            merchant="Apex Airlines",
            category="travel",
            status="posted",
            occurred_at=_ts(15, 16, 10),
            created_at=_ts(15, 16, 12),
        ),
        Transaction(
            id="txn_010",
            account_id="acct_005",
            card_id="card_004",
            amount_minor=8_750,
            currency="USD",
            direction="debit",
            merchant="Downtown Hotel",
            category="travel",
            status="pending",
            occurred_at=_ts(16, 19, 0),
            created_at=_ts(16, 19, 2),
        ),
        Transaction(
            id="txn_011",
            account_id="acct_007",
            card_id="card_005",
            amount_minor=5_400,
            currency="USD",
            direction="debit",
            merchant="City Utilities",
            category="utilities",
            status="posted",
            occurred_at=_ts(17, 11, 0),
            created_at=_ts(17, 11, 3),
        ),
        Transaction(
            id="txn_012",
            account_id="acct_007",
            card_id=None,
            amount_minor=150_000,
            currency="USD",
            direction="credit",
            merchant="BluePeak Consulting",
            category="income",
            status="posted",
            occurred_at=_ts(18, 8, 30),
            created_at=_ts(18, 8, 32),
        ),
        Transaction(
            id="txn_013",
            account_id="acct_008",
            card_id="card_006",
            amount_minor=7_320,
            currency="USD",
            direction="debit",
            merchant="Oakwood Pharmacy",
            category="health",
            status="reversed",
            occurred_at=_ts(19, 13, 40),
            created_at=_ts(19, 13, 45),
        ),
        Transaction(
            id="txn_014",
            account_id="acct_001",
            card_id="card_001",
            amount_minor=14_999,
            currency="USD",
            direction="debit",
            merchant="Unknown Online Store",
            category="retail",
            status="disputed",
            occurred_at=_ts(20, 22, 10),
            created_at=_ts(20, 22, 15),
        ),
    ]


def _build_disputes() -> list[Dispute]:
    return [
        Dispute(
            id="disp_001",
            reference_number="DSP-2026-0001",
            customer_id="cust_001",
            account_id="acct_001",
            transaction_id="txn_014",
            amount_minor=14_999,
            currency="USD",
            reason="Cardholder did not authorize this online purchase.",
            status="open",
            created_at=_ts(21, 9, 0),
        ),
    ]


def _insert_missing[ModelT: (Customer, Account, Card, Transaction, Dispute)](
    session: Session,
    model: type[ModelT],
    rows: list[ModelT],
) -> int:
    ids = [row.id for row in rows]
    existing_ids = set(session.scalars(select(model.id).where(model.id.in_(ids))).all())
    to_add = [row for row in rows if row.id not in existing_ids]
    if to_add:
        session.add_all(to_add)
        session.flush()
    return len(to_add)


def seed_synthetic_bank(session: Session) -> dict[str, int]:
    """Insert deterministic synthetic bank fixtures idempotently.

    Returns the number of newly inserted rows per table.
    """
    tx = session.begin_nested() if session.in_transaction() else session.begin()
    with tx:
        return {
            "customers": _insert_missing(session, Customer, _build_customers()),
            "accounts": _insert_missing(session, Account, _build_accounts()),
            "cards": _insert_missing(session, Card, _build_cards()),
            "transactions": _insert_missing(session, Transaction, _build_transactions()),
            "disputes": _insert_missing(session, Dispute, _build_disputes()),
        }
