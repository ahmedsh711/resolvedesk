"""Frozen Pydantic v2 schemas for bank service inputs and outputs."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, StrictInt


class AccountSummary(BaseModel):
    """Read-only summary of a customer bank account."""

    model_config = ConfigDict(frozen=True)

    id: str
    customer_id: str
    account_type: str
    currency: str
    balance_minor: StrictInt
    status: str
    created_at: datetime


class TransactionSummary(BaseModel):
    """Read-only summary of a bank transaction."""

    model_config = ConfigDict(frozen=True)

    id: str
    account_id: str
    card_id: str | None
    amount_minor: StrictInt
    currency: str
    direction: str
    merchant: str
    category: str
    status: str
    occurred_at: datetime


class CardSummary(BaseModel):
    """Read-only summary of a payment card."""

    model_config = ConfigDict(frozen=True)

    id: str
    account_id: str
    customer_id: str
    last4: str
    card_type: str
    status: str
    daily_limit_minor: StrictInt


class DisputeSummary(BaseModel):
    """Read-only summary of a transaction dispute."""

    model_config = ConfigDict(frozen=True)

    id: str
    reference_number: str
    customer_id: str
    account_id: str
    transaction_id: str
    amount_minor: StrictInt
    currency: str
    reason: str
    status: str
    created_at: datetime


class DisputeResult(BaseModel):
    """Result of filing a dispute."""

    model_config = ConfigDict(frozen=True)

    id: str
    reference_number: str
    transaction_id: str
    account_id: str
    amount_minor: StrictInt
    currency: str
    status: str
    idempotent_replay: bool = False


class CardActionResult(BaseModel):
    """Result of freezing, replacing, or otherwise updating a card."""

    model_config = ConfigDict(frozen=True)

    card_id: str
    status: str
    reason: str
    idempotent_replay: bool = False


class TransferResult(BaseModel):
    """Result of transferring funds between two accounts."""

    model_config = ConfigDict(frozen=True)

    from_account_id: str
    to_account_id: str
    amount_minor: StrictInt
    currency: str
    from_balance_minor: StrictInt
    to_balance_minor: StrictInt
    idempotent_replay: bool = False


class RefundResult(BaseModel):
    """Result of issuing a fee refund."""

    model_config = ConfigDict(frozen=True)

    account_id: str
    amount_minor: StrictInt
    currency: str
    new_balance_minor: StrictInt
    reason: str
    idempotent_replay: bool = False
