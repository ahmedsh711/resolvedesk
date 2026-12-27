"""Typed, transactional, idempotent service operations for the ResolveDesk bank."""

import hashlib
import json
from typing import Any
from uuid import uuid4

from sqlalchemy import Select, select
from sqlalchemy.orm import Session, SessionTransaction

from resolvedesk_bank.errors import (
    IdempotencyConflictError,
    InsufficientFundsError,
    InvalidStateError,
    NotFoundError,
    ValidationError,
)
from resolvedesk_bank.models import (
    Account,
    Card,
    Dispute,
    IdempotencyRecord,
    Transaction,
    utcnow,
)
from resolvedesk_bank.schemas import (
    AccountSummary,
    CardActionResult,
    CardSummary,
    DisputeResult,
    DisputeSummary,
    RefundResult,
    TransactionSummary,
    TransferResult,
)

MAX_FEE_REFUND_MINOR = 10_000


def _validate_non_empty(value: str, field: str, *, max_length: int | None = None) -> str:
    """Strip whitespace and require a non-empty string within optional max length."""
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a non-empty string")
    stripped = value.strip()
    if not stripped:
        raise ValidationError(f"{field} must not be empty")
    if max_length is not None and len(stripped) > max_length:
        raise ValidationError(f"{field} must be at most {max_length} characters")
    return stripped


def _validate_positive_minor(amount_minor: int, field: str = "amount_minor") -> int:
    """Require an exact positive integer minor-unit amount (reject bool, float, str)."""
    if type(amount_minor) is not int or amount_minor <= 0:
        raise ValidationError(f"{field} must be a positive integer")
    return amount_minor


def _hash_request(payload: dict[str, Any]) -> str:
    """Compute canonical JSON SHA-256 hex digest for idempotency conflict detection."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _tx(session: Session) -> SessionTransaction:
    """Return a nested savepoint if a transaction is active, else start a new transaction."""
    if session.in_transaction():
        return session.begin_nested()
    return session.begin()


def _maybe_for_update[SelectT: Select[Any]](stmt: SelectT, session: Session) -> SelectT:
    """Apply SELECT ... FOR UPDATE when connected to PostgreSQL."""
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        return stmt.with_for_update()
    return stmt


def _check_idempotency(
    session: Session,
    *,
    idempotency_key: str,
    customer_id: str,
    operation: str,
    request_hash: str,
) -> dict[str, Any] | None:
    """Return stored response JSON on matching replay, raise on conflict, else None."""
    stmt = _maybe_for_update(
        select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == idempotency_key),
        session,
    )
    record = session.execute(stmt).scalar_one_or_none()
    if record is None:
        return None
    if (
        record.customer_id != customer_id
        or record.operation != operation
        or record.request_hash != request_hash
    ):
        raise IdempotencyConflictError(
            "Idempotency key was already used for a different request"
        )
    return dict(record.response_json)


def _save_idempotency(
    session: Session,
    *,
    idempotency_key: str,
    customer_id: str,
    operation: str,
    request_hash: str,
    response_json: dict[str, Any],
) -> None:
    """Persist an idempotency record inside the active write transaction."""
    session.add(
        IdempotencyRecord(
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
            response_json=response_json,
        )
    )


def get_customer_accounts(session: Session, *, customer_id: str) -> list[AccountSummary]:
    """Return all accounts owned by the authenticated customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    stmt = (
        select(Account)
        .where(Account.customer_id == customer_id)
        .order_by(Account.created_at.asc(), Account.id.asc())
    )
    accounts = session.execute(stmt).scalars().all()
    return [
        AccountSummary(
            id=account.id,
            customer_id=account.customer_id,
            account_type=account.account_type,
            currency=account.currency,
            balance_minor=account.balance_minor,
            status=account.status,
            created_at=account.created_at,
        )
        for account in accounts
    ]


def list_transactions(
    session: Session,
    *,
    customer_id: str,
    account_id: str,
    limit: int = 50,
) -> list[TransactionSummary]:
    """Return recent transactions for an account owned by the customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    account_id = _validate_non_empty(account_id, "account_id")
    if type(limit) is not int or not (1 <= limit <= 200):
        raise ValidationError("limit must be an integer between 1 and 200")

    account_stmt = select(Account.id).where(
        Account.id == account_id,
        Account.customer_id == customer_id,
    )
    if session.execute(account_stmt).scalar_one_or_none() is None:
        raise NotFoundError(f"Account {account_id!r} not found")

    tx_stmt = (
        select(Transaction)
        .where(Transaction.account_id == account_id)
        .order_by(Transaction.occurred_at.desc(), Transaction.id.desc())
        .limit(limit)
    )
    transactions = session.execute(tx_stmt).scalars().all()
    return [
        TransactionSummary(
            id=tx.id,
            account_id=tx.account_id,
            card_id=tx.card_id,
            amount_minor=tx.amount_minor,
            currency=tx.currency,
            direction=tx.direction,
            merchant=tx.merchant,
            category=tx.category,
            status=tx.status,
            occurred_at=tx.occurred_at,
        )
        for tx in transactions
    ]


def get_cards(session: Session, *, customer_id: str) -> list[CardSummary]:
    """Return all payment cards owned by the authenticated customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    stmt = (
        select(Card)
        .where(Card.customer_id == customer_id)
        .order_by(Card.created_at.asc(), Card.id.asc())
    )
    cards = session.execute(stmt).scalars().all()
    return [
        CardSummary(
            id=card.id,
            account_id=card.account_id,
            customer_id=card.customer_id,
            last4=card.last4,
            card_type=card.card_type,
            status=card.status,
            daily_limit_minor=card.daily_limit_minor,
        )
        for card in cards
    ]


def list_disputes(session: Session, *, customer_id: str) -> list[DisputeSummary]:
    """Return all disputes filed by the authenticated customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    stmt = (
        select(Dispute)
        .where(Dispute.customer_id == customer_id)
        .order_by(Dispute.created_at.desc(), Dispute.id.desc())
    )
    disputes = session.execute(stmt).scalars().all()
    return [
        DisputeSummary(
            id=dispute.id,
            reference_number=dispute.reference_number,
            customer_id=dispute.customer_id,
            account_id=dispute.account_id,
            transaction_id=dispute.transaction_id,
            amount_minor=dispute.amount_minor,
            currency=dispute.currency,
            reason=dispute.reason,
            status=dispute.status,
            created_at=dispute.created_at,
        )
        for dispute in disputes
    ]


def file_dispute(
    session: Session,
    *,
    customer_id: str,
    transaction_id: str,
    reason: str,
    idempotency_key: str,
) -> DisputeResult:
    """File a dispute against a posted debit transaction owned by the customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    transaction_id = _validate_non_empty(transaction_id, "transaction_id")
    reason = _validate_non_empty(reason, "reason", max_length=500)
    idempotency_key = _validate_non_empty(idempotency_key, "idempotency_key", max_length=128)
    operation = "file_dispute"
    request_hash = _hash_request(
        {
            "operation": operation,
            "customer_id": customer_id,
            "transaction_id": transaction_id,
            "reason": reason,
        }
    )

    with _tx(session):
        stored = _check_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
        )
        if stored is not None:
            return DisputeResult(**stored, idempotent_replay=True)

        tx_stmt = _maybe_for_update(
            select(Transaction)
            .join(Account, Transaction.account_id == Account.id)
            .where(Transaction.id == transaction_id, Account.customer_id == customer_id),
            session,
        )
        tx = session.execute(tx_stmt).scalar_one_or_none()
        if tx is None:
            raise NotFoundError(f"Transaction {transaction_id!r} not found")
        if tx.status != "posted":
            raise InvalidStateError(f"Transaction status {tx.status!r} cannot be disputed")
        if tx.direction != "debit":
            raise InvalidStateError("Only debit transactions can be disputed")

        existing_dispute_stmt = select(Dispute.id).where(Dispute.transaction_id == tx.id)
        if session.execute(existing_dispute_stmt).scalar_one_or_none() is not None:
            raise InvalidStateError("A dispute already exists for this transaction")

        dispute = Dispute(
            id=f"disp_{uuid4().hex[:12]}",
            reference_number=f"DSP-{uuid4().hex[:8].upper()}",
            customer_id=customer_id,
            account_id=tx.account_id,
            transaction_id=tx.id,
            amount_minor=tx.amount_minor,
            currency=tx.currency,
            reason=reason,
            status="open",
        )
        tx.status = "disputed"
        session.add(dispute)

        result = DisputeResult(
            id=dispute.id,
            reference_number=dispute.reference_number,
            transaction_id=tx.id,
            account_id=tx.account_id,
            amount_minor=tx.amount_minor,
            currency=tx.currency,
            status=dispute.status,
            idempotent_replay=False,
        )
        _save_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
            response_json=result.model_dump(mode="json", exclude={"idempotent_replay"}),
        )
        return result


def freeze_card(
    session: Session,
    *,
    customer_id: str,
    card_id: str,
    reason: str,
    idempotency_key: str,
) -> CardActionResult:
    """Freeze an active card owned by the customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    card_id = _validate_non_empty(card_id, "card_id")
    reason = _validate_non_empty(reason, "reason", max_length=500)
    idempotency_key = _validate_non_empty(idempotency_key, "idempotency_key", max_length=128)
    operation = "freeze_card"
    request_hash = _hash_request(
        {
            "operation": operation,
            "customer_id": customer_id,
            "card_id": card_id,
            "reason": reason,
        }
    )

    with _tx(session):
        stored = _check_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
        )
        if stored is not None:
            return CardActionResult(**stored, idempotent_replay=True)

        card_stmt = _maybe_for_update(
            select(Card).where(Card.id == card_id, Card.customer_id == customer_id),
            session,
        )
        card = session.execute(card_stmt).scalar_one_or_none()
        if card is None:
            raise NotFoundError(f"Card {card_id!r} not found")
        if card.status in ("replaced", "cancelled"):
            raise InvalidStateError(f"Card with status {card.status!r} cannot be frozen")
        if card.status == "frozen":
            raise InvalidStateError("Card is already frozen")

        card.status = "frozen"
        result = CardActionResult(
            card_id=card.id,
            status=card.status,
            reason=reason,
            idempotent_replay=False,
        )
        _save_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
            response_json=result.model_dump(mode="json", exclude={"idempotent_replay"}),
        )
        return result


def transfer_between_own_accounts(
    session: Session,
    *,
    customer_id: str,
    from_account_id: str,
    to_account_id: str,
    amount_minor: int,
    idempotency_key: str,
) -> TransferResult:
    """Atomically transfer funds between two active accounts owned by the same customer."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    from_account_id = _validate_non_empty(from_account_id, "from_account_id")
    to_account_id = _validate_non_empty(to_account_id, "to_account_id")
    amount_minor = _validate_positive_minor(amount_minor)
    idempotency_key = _validate_non_empty(idempotency_key, "idempotency_key", max_length=128)
    if from_account_id == to_account_id:
        raise ValidationError("Source and destination accounts must differ")

    operation = "transfer_between_own_accounts"
    request_hash = _hash_request(
        {
            "operation": operation,
            "customer_id": customer_id,
            "from_account_id": from_account_id,
            "to_account_id": to_account_id,
            "amount_minor": amount_minor,
        }
    )

    with _tx(session):
        stored = _check_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
        )
        if stored is not None:
            return TransferResult(**stored, idempotent_replay=True)

        account_ids = sorted([from_account_id, to_account_id])
        accounts_stmt = _maybe_for_update(
            select(Account)
            .where(Account.id.in_(account_ids), Account.customer_id == customer_id)
            .order_by(Account.id.asc()),
            session,
        )
        accounts = {acc.id: acc for acc in session.execute(accounts_stmt).scalars().all()}
        from_account = accounts.get(from_account_id)
        to_account = accounts.get(to_account_id)
        if from_account is None:
            raise NotFoundError(f"Account {from_account_id!r} not found")
        if to_account is None:
            raise NotFoundError(f"Account {to_account_id!r} not found")
        if from_account.status != "active":
            raise InvalidStateError(
                f"Source account status {from_account.status!r} cannot send transfers"
            )
        if to_account.status != "active":
            raise InvalidStateError(
                f"Destination account status {to_account.status!r} cannot receive transfers"
            )
        if from_account.currency != to_account.currency:
            raise ValidationError("Cannot transfer between accounts with different currencies")
        if from_account.balance_minor < amount_minor:
            raise InsufficientFundsError("Insufficient funds for transfer")

        from_account.balance_minor -= amount_minor
        to_account.balance_minor += amount_minor

        now = utcnow()
        session.add_all(
            [
                Transaction(
                    id=f"txn_{uuid4().hex[:12]}",
                    account_id=from_account.id,
                    card_id=None,
                    amount_minor=amount_minor,
                    currency=from_account.currency,
                    direction="debit",
                    merchant=f"Transfer to {to_account.id}",
                    category="transfer",
                    status="posted",
                    occurred_at=now,
                ),
                Transaction(
                    id=f"txn_{uuid4().hex[:12]}",
                    account_id=to_account.id,
                    card_id=None,
                    amount_minor=amount_minor,
                    currency=to_account.currency,
                    direction="credit",
                    merchant=f"Transfer from {from_account.id}",
                    category="transfer",
                    status="posted",
                    occurred_at=now,
                ),
            ]
        )

        result = TransferResult(
            from_account_id=from_account.id,
            to_account_id=to_account.id,
            amount_minor=amount_minor,
            currency=from_account.currency,
            from_balance_minor=from_account.balance_minor,
            to_balance_minor=to_account.balance_minor,
            idempotent_replay=False,
        )
        _save_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
            response_json=result.model_dump(mode="json", exclude={"idempotent_replay"}),
        )
        return result


def issue_fee_refund(
    session: Session,
    *,
    customer_id: str,
    account_id: str,
    amount_minor: int,
    reason: str,
    idempotency_key: str,
) -> RefundResult:
    """Credit a fee refund up to MAX_FEE_REFUND_MINOR to an active customer account."""
    customer_id = _validate_non_empty(customer_id, "customer_id")
    account_id = _validate_non_empty(account_id, "account_id")
    amount_minor = _validate_positive_minor(amount_minor)
    if amount_minor > MAX_FEE_REFUND_MINOR:
        raise ValidationError(
            f"Fee refund exceeds maximum of {MAX_FEE_REFUND_MINOR} minor units"
        )
    reason = _validate_non_empty(reason, "reason", max_length=500)
    idempotency_key = _validate_non_empty(idempotency_key, "idempotency_key", max_length=128)
    operation = "issue_fee_refund"
    request_hash = _hash_request(
        {
            "operation": operation,
            "customer_id": customer_id,
            "account_id": account_id,
            "amount_minor": amount_minor,
            "reason": reason,
        }
    )

    with _tx(session):
        stored = _check_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
        )
        if stored is not None:
            return RefundResult(**stored, idempotent_replay=True)

        account_stmt = _maybe_for_update(
            select(Account).where(Account.id == account_id, Account.customer_id == customer_id),
            session,
        )
        account = session.execute(account_stmt).scalar_one_or_none()
        if account is None:
            raise NotFoundError(f"Account {account_id!r} not found")
        if account.status != "active":
            raise InvalidStateError(
                f"Account status {account.status!r} cannot receive fee refunds"
            )

        account.balance_minor += amount_minor
        session.add(
            Transaction(
                id=f"txn_{uuid4().hex[:12]}",
                account_id=account.id,
                card_id=None,
                amount_minor=amount_minor,
                currency=account.currency,
                direction="credit",
                merchant="ResolveDesk Fee Refund",
                category="fee_refund",
                status="posted",
                occurred_at=utcnow(),
            )
        )

        result = RefundResult(
            account_id=account.id,
            amount_minor=amount_minor,
            currency=account.currency,
            new_balance_minor=account.balance_minor,
            reason=reason,
            idempotent_replay=False,
        )
        _save_idempotency(
            session,
            idempotency_key=idempotency_key,
            customer_id=customer_id,
            operation=operation,
            request_hash=request_hash,
            response_json=result.model_dump(mode="json", exclude={"idempotent_replay"}),
        )
        return result
