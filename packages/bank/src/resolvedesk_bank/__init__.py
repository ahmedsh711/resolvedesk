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
from resolvedesk_bank.policy_models import PolicyChunk, PolicyDocument
from resolvedesk_bank.policy_search import (
    PostgresPolicyRetriever,
    SearchMode,
    build_tsquery_expression,
    format_vector_literal,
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
from resolvedesk_bank.service import (
    MAX_FEE_REFUND_MINOR,
    file_dispute,
    freeze_card,
    get_cards,
    get_customer_accounts,
    issue_fee_refund,
    list_disputes,
    list_transactions,
    transfer_between_own_accounts,
)

__version__ = "0.1.0"

__all__ = [
    "MAX_FEE_REFUND_MINOR",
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
    "PolicyChunk",
    "PolicyDocument",
    "PostgresPolicyRetriever",
    "RefundResult",
    "SearchMode",
    "Transaction",
    "TransactionSummary",
    "TransferResult",
    "ValidationError",
    "__version__",
    "build_tsquery_expression",
    "create_bank_engine",
    "create_session_factory",
    "file_dispute",
    "format_vector_literal",
    "freeze_card",
    "get_cards",
    "get_customer_accounts",
    "issue_fee_refund",
    "list_disputes",
    "list_transactions",
    "transfer_between_own_accounts",
    "utcnow",
]
