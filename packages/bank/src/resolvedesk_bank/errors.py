"""Domain errors for the bank service."""


class BankError(Exception):
    """Base exception for bank domain errors."""


class NotFoundError(BankError):
    """Raised when a requested resource does not exist or is not owned by the customer."""


class ValidationError(BankError):
    """Raised when an input value violates a domain rule."""


class InsufficientFundsError(BankError):
    """Raised when an account balance cannot cover a requested debit."""


class InvalidStateError(BankError):
    """Raised when an operation is invalid for the current resource state."""


class IdempotencyConflictError(BankError):
    """Raised when an idempotency key is reused with a different request payload."""
