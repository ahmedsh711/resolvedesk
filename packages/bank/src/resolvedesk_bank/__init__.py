"""ResolveDesk bank domain and service package."""

from resolvedesk_bank.db import create_bank_engine, create_session_factory
from resolvedesk_bank.embeddings import FastEmbedReranker, FastEmbedTextEmbedder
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
from resolvedesk_bank.policy_ingestion import (
    IngestionStats,
    PolicyDocumentInput,
    chunk_policy_text,
    compute_content_hash,
    ingest_policy_documents,
    load_tau2_policy_documents,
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
    "FastEmbedReranker",
    "FastEmbedTextEmbedder",
    "IdempotencyConflictError",
    "IdempotencyRecord",
    "IngestionStats",
    "InsufficientFundsError",
    "InvalidStateError",
    "NotFoundError",
    "PolicyChunk",
    "PolicyDocument",
    "PolicyDocumentInput",
    "PostgresPolicyRetriever",
    "RefundResult",
    "SearchMode",
    "Transaction",
    "TransactionSummary",
    "TransferResult",
    "ValidationError",
    "__version__",
    "build_tsquery_expression",
    "chunk_policy_text",
    "compute_content_hash",
    "create_bank_engine",
    "create_session_factory",
    "file_dispute",
    "format_vector_literal",
    "freeze_card",
    "get_cards",
    "get_customer_accounts",
    "ingest_policy_documents",
    "issue_fee_refund",
    "list_disputes",
    "list_transactions",
    "load_tau2_policy_documents",
    "transfer_between_own_accounts",
    "utcnow",
]
