"""ResolveDesk bank domain and service package."""

from resolvedesk_bank.db import create_bank_engine, create_session_factory
from resolvedesk_bank.errors import (
    BankError,
    IdempotencyConflictError,
    InsufficientFundsError,
    InvalidStateError,
    NotFoundError,
    ValidationError,
)
from resolvedesk_bank.models import (
    Account,
    Base,
    Card,
    Customer,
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

__version__ = "0.1.0"

__all__ = [
    "Account",
    "AccountSummary",
    "BankError",
    "Base",
    "Card",
    "CardActionResult",
    "CardSummary",
    "Customer",
    "Dispute",
    "DisputeResult",
    "DisputeSummary",
    "IdempotencyConflictError",
    "IdempotencyRecord",
    "InsufficientFundsError",
    "InvalidStateError",
    "NotFoundError",
    "RefundResult",
    "Transaction",
    "TransactionSummary",
    "TransferResult",
    "ValidationError",
    "__version__",
    "create_bank_engine",
    "create_session_factory",
    "utcnow",
]
