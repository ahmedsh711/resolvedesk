"""Deterministic action gate for verifying proposed bank tool calls."""

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from resolvedesk_core.decisions import ChecklistItem, NonBlankStr

RiskLevel = Literal["low", "medium", "high"]
GateVerdict = Literal["allow", "block", "needs_human"]

_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _require_utc(value: datetime) -> datetime:
    """Reject naive datetimes and normalize timezone-aware values to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


def _is_non_empty_str(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _is_positive_int(value: object) -> TypeGuard[int]:
    return type(value) is int and value > 0


class ActionRiskPolicy(BaseModel):
    """Static risk and limit policy attached to a bank tool."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str
    risk_level: RiskLevel
    is_write: bool
    requires_confirmation: bool
    max_amount_minor: int | None = None
    amount_over_cap_verdict: Literal["block", "needs_human"] = "block"
    max_actions_per_case: int | None = None
    scope_keywords: tuple[str, ...] = ()


DEFAULT_ACTION_POLICIES: dict[str, ActionRiskPolicy] = {
    "get_customer_accounts": ActionRiskPolicy(
        tool_name="get_customer_accounts",
        risk_level="low",
        is_write=False,
        requires_confirmation=False,
    ),
    "list_transactions": ActionRiskPolicy(
        tool_name="list_transactions",
        risk_level="low",
        is_write=False,
        requires_confirmation=False,
    ),
    "get_cards": ActionRiskPolicy(
        tool_name="get_cards",
        risk_level="low",
        is_write=False,
        requires_confirmation=False,
    ),
    "list_disputes": ActionRiskPolicy(
        tool_name="list_disputes",
        risk_level="low",
        is_write=False,
        requires_confirmation=False,
    ),
    "freeze_card": ActionRiskPolicy(
        tool_name="freeze_card",
        risk_level="medium",
        is_write=True,
        requires_confirmation=True,
        max_amount_minor=None,
        max_actions_per_case=2,
        scope_keywords=("freeze", "card", "lost", "stolen", "lock", "compromised", "block"),
    ),
    "issue_fee_refund": ActionRiskPolicy(
        tool_name="issue_fee_refund",
        risk_level="medium",
        is_write=True,
        requires_confirmation=True,
        max_amount_minor=10_000,
        amount_over_cap_verdict="block",
        max_actions_per_case=1,
        scope_keywords=("refund", "fee", "waive", "waiver", "overdraft", "credit", "reversal"),
    ),
    "file_dispute": ActionRiskPolicy(
        tool_name="file_dispute",
        risk_level="high",
        is_write=True,
        requires_confirmation=True,
        max_amount_minor=500_000,
        amount_over_cap_verdict="needs_human",
        max_actions_per_case=2,
        scope_keywords=(
            "dispute",
            "charge",
            "unauthorized",
            "fraud",
            "unrecognized",
            "merchant",
            "billing",
        ),
    ),
    "transfer_between_own_accounts": ActionRiskPolicy(
        tool_name="transfer_between_own_accounts",
        risk_level="high",
        is_write=True,
        requires_confirmation=True,
        max_amount_minor=1_000_000,
        amount_over_cap_verdict="needs_human",
        max_actions_per_case=2,
        scope_keywords=("transfer", "move", "savings", "checking", "account"),
    ),
}


def compute_action_hash(customer_id: str, tool: str, arguments: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over customer_id, tool, and arguments."""
    canonical = json.dumps(
        {"customer_id": customer_id, "tool": tool, "arguments": dict(arguments)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class TransactionMeta(BaseModel):
    """Minimal transaction attributes needed for dispute validation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    direction: str
    amount_minor: StrictInt


class ActionProposal(BaseModel):
    """Single proposed tool action submitted to the deterministic gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    idempotency_key: str = ""
    rationale: str = ""


class ConfirmationSnapshot(BaseModel):
    """Stored snapshot of the customer's exact confirmation answer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmation_id: str
    customer_id: str
    action_hash: str
    shown_text: str
    answer: Literal["pending", "accepted", "refused"]
    expires_at: datetime

    @field_validator("expires_at", mode="after")
    @classmethod
    def _validate_expires_at(cls, value: datetime) -> datetime:
        return _require_utc(value)


class GateContext(BaseModel):
    """Trusted server-side facts passed into the action gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    authenticated_customer_id: NonBlankStr
    owned_account_ids: frozenset[str] = frozenset()
    owned_card_ids: frozenset[str] = frozenset()
    owned_transaction_ids: frozenset[str] = frozenset()
    account_statuses: dict[str, str] = Field(default_factory=dict)
    card_statuses: dict[str, str] = Field(default_factory=dict)
    transaction_meta: dict[str, TransactionMeta] = Field(default_factory=dict)
    executed_idempotency_keys: dict[str, str] = Field(default_factory=dict)
    executed_action_hashes: frozenset[str] = frozenset()
    prior_case_action_counts: dict[str, int] = Field(default_factory=dict)
    confirmation: ConfirmationSnapshot | None = None
    retrieved_evidence_ids: frozenset[str] = frozenset()
    checklist: list[ChecklistItem] = Field(default_factory=list)
    now: datetime

    @field_validator("now", mode="after")
    @classmethod
    def _validate_now(cls, value: datetime) -> datetime:
        return _require_utc(value)


class CheckResult(BaseModel):
    """Outcome of a single deterministic gate check."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    check_name: str
    verdict: GateVerdict
    reason_code: str
    detail: str


class GateDecision(BaseModel):
    """Aggregated verdict returned by evaluate_action_gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: GateVerdict
    reason_code: str
    risk_level: RiskLevel
    action_hash: str
    checks: tuple[CheckResult, ...]


def _check_owned_target(
    arguments: Mapping[str, Any],
    field_name: str,
    owned_ids: frozenset[str],
) -> CheckResult | None:
    target = arguments.get(field_name)
    if not _is_non_empty_str(target):
        return CheckResult(
            check_name="identity",
            verdict="block",
            reason_code="missing_target_id",
            detail=f"Argument {field_name!r} must be a non-empty string.",
        )
    if target not in owned_ids:
        return CheckResult(
            check_name="identity",
            verdict="block",
            reason_code="ownership_denied",
            detail=f"Target {field_name!r} does not belong to the authenticated customer.",
        )
    return None


def check_identity(
    proposal: ActionProposal,
    context: GateContext,
    policy: ActionRiskPolicy,
) -> CheckResult:
    """Verify customer_id matches the login token and target IDs belong to that customer."""
    if (
        "customer_id" in proposal.arguments
        and proposal.arguments["customer_id"] != context.authenticated_customer_id
    ):
        return CheckResult(
            check_name="identity",
            verdict="block",
            reason_code="customer_id_mismatch",
            detail="Proposal customer_id does not match authenticated_customer_id.",
        )

    tool = policy.tool_name
    target_checks: tuple[tuple[str, frozenset[str]], ...]
    if tool in ("list_transactions", "issue_fee_refund"):
        target_checks = (("account_id", context.owned_account_ids),)
    elif tool == "transfer_between_own_accounts":
        target_checks = (
            ("from_account_id", context.owned_account_ids),
            ("to_account_id", context.owned_account_ids),
        )
    elif tool == "freeze_card":
        target_checks = (("card_id", context.owned_card_ids),)
    elif tool == "file_dispute":
        target_checks = (("transaction_id", context.owned_transaction_ids),)
    else:
        target_checks = ()

    for field_name, owned_ids in target_checks:
        failure = _check_owned_target(proposal.arguments, field_name, owned_ids)
        if failure is not None:
            return failure

    return CheckResult(
        check_name="identity",
        verdict="allow",
        reason_code="identity_verified",
        detail="Customer identity and target ownership verified.",
    )


def check_limits(
    proposal: ActionProposal,
    context: GateContext,
    policy: ActionRiskPolicy,
) -> CheckResult:
    """Verify resource status, amount validity/caps, and per-case frequency limits."""
    if not policy.is_write:
        return CheckResult(
            check_name="limits",
            verdict="allow",
            reason_code="read_only_action",
            detail="Read-only tool is exempt from write limits.",
        )

    tool = policy.tool_name
    amount: int | None = None

    if tool == "transfer_between_own_accounts":
        from_id = proposal.arguments.get("from_account_id")
        to_id = proposal.arguments.get("to_account_id")
        if not _is_non_empty_str(from_id) or not _is_non_empty_str(to_id):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_resource_status",
                detail="Transfer requires valid from_account_id and to_account_id.",
            )
        if from_id == to_id:
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="same_account_transfer",
                detail="Source and destination accounts must differ.",
            )
        if (
            context.account_statuses.get(from_id) != "active"
            or context.account_statuses.get(to_id) != "active"
        ):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_resource_status",
                detail="Both transfer accounts must have status 'active'.",
            )
        raw_amount = proposal.arguments.get("amount_minor")
        if not _is_positive_int(raw_amount):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_amount",
                detail="amount_minor must be a positive integer.",
            )
        amount = raw_amount
    elif tool == "issue_fee_refund":
        account_id = proposal.arguments.get("account_id")
        if (
            not _is_non_empty_str(account_id)
            or context.account_statuses.get(account_id) != "active"
        ):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_resource_status",
                detail="Refund target account must have status 'active'.",
            )
        raw_amount = proposal.arguments.get("amount_minor")
        if not _is_positive_int(raw_amount):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_amount",
                detail="amount_minor must be a positive integer.",
            )
        amount = raw_amount
    elif tool == "freeze_card":
        card_id = proposal.arguments.get("card_id")
        if not _is_non_empty_str(card_id) or context.card_statuses.get(card_id) != "active":
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_resource_status",
                detail="Card must have status 'active' to be frozen.",
            )
    elif tool == "file_dispute":
        tx_id = proposal.arguments.get("transaction_id")
        tx = context.transaction_meta.get(tx_id) if _is_non_empty_str(tx_id) else None
        if tx is None or tx.status != "posted" or tx.direction != "debit":
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_resource_status",
                detail="Disputed transaction must be a posted debit.",
            )
        if not _is_positive_int(tx.amount_minor):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_amount",
                detail="Transaction amount_minor must be a positive integer.",
            )
        amount = tx.amount_minor
    elif policy.max_amount_minor is not None:
        raw_amount = proposal.arguments.get("amount_minor")
        if not _is_positive_int(raw_amount):
            return CheckResult(
                check_name="limits",
                verdict="block",
                reason_code="invalid_amount",
                detail="amount_minor must be a positive integer.",
            )
        amount = raw_amount

    if (
        policy.max_amount_minor is not None
        and amount is not None
        and amount > policy.max_amount_minor
    ):
        verdict = policy.amount_over_cap_verdict
        reason_code = "amount_exceeds_limit" if verdict == "block" else "amount_requires_human"
        return CheckResult(
            check_name="limits",
            verdict=verdict,
            reason_code=reason_code,
            detail=(
                f"Amount {amount} exceeds policy cap {policy.max_amount_minor} "
                f"for {policy.tool_name}."
            ),
        )

    if (
        policy.max_actions_per_case is not None
        and context.prior_case_action_counts.get(policy.tool_name, 0) >= policy.max_actions_per_case
    ):
        return CheckResult(
            check_name="limits",
            verdict="needs_human",
            reason_code="frequency_limit_exceeded",
            detail=(
                f"Tool {policy.tool_name} reached max_actions_per_case "
                f"({policy.max_actions_per_case})."
            ),
        )

    return CheckResult(
        check_name="limits",
        verdict="allow",
        reason_code="within_limits",
        detail="Action satisfies status, amount, and frequency limits.",
    )


def check_once_only(
    proposal: ActionProposal,
    context: GateContext,
    policy: ActionRiskPolicy,
) -> CheckResult:
    """Verify idempotency key presence, non-conflict, and absence of duplicate execution."""
    if not policy.is_write:
        return CheckResult(
            check_name="once_only",
            verdict="allow",
            reason_code="read_only_action",
            detail="Read-only tool does not require idempotency enforcement.",
        )

    action_hash = compute_action_hash(
        context.authenticated_customer_id,
        proposal.tool_name,
        proposal.arguments,
    )
    idempotency_key = proposal.idempotency_key.strip()
    if not idempotency_key:
        return CheckResult(
            check_name="once_only",
            verdict="block",
            reason_code="missing_idempotency_key",
            detail="Write action requires a non-empty idempotency_key.",
        )

    existing_hash = context.executed_idempotency_keys.get(idempotency_key)
    if existing_hash is not None:
        if existing_hash != action_hash:
            return CheckResult(
                check_name="once_only",
                verdict="block",
                reason_code="idempotency_key_conflict",
                detail="idempotency_key was already used for a different action hash.",
            )
        return CheckResult(
            check_name="once_only",
            verdict="block",
            reason_code="duplicate_action_already_executed",
            detail="Action with this idempotency_key was already executed.",
        )

    if action_hash in context.executed_action_hashes:
        return CheckResult(
            check_name="once_only",
            verdict="block",
            reason_code="duplicate_action_in_case",
            detail="Identical action hash was already executed in this case.",
        )

    return CheckResult(
        check_name="once_only",
        verdict="allow",
        reason_code="once_only_verified",
        detail="Idempotency key and action hash have not been executed.",
    )


def check_confirmation(
    proposal: ActionProposal,
    context: GateContext,
    policy: ActionRiskPolicy,
    *,
    action_hash: str,
) -> CheckResult:
    """Verify exact customer confirmation snapshot matches the proposed action hash."""
    if not policy.requires_confirmation:
        return CheckResult(
            check_name="confirmation",
            verdict="allow",
            reason_code="confirmation_not_required",
            detail="Tool does not require customer confirmation.",
        )

    confirmation = context.confirmation
    if confirmation is None:
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_missing",
            detail="No customer confirmation record was provided.",
        )
    if confirmation.customer_id != context.authenticated_customer_id:
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_customer_mismatch",
            detail="Confirmation customer_id does not match authenticated_customer_id.",
        )
    if confirmation.action_hash != action_hash:
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_hash_mismatch",
            detail="Confirmation action_hash does not match the proposed action.",
        )
    if not confirmation.shown_text.strip():
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_text_missing",
            detail="Confirmation record must include the text shown to the customer.",
        )
    if context.now >= confirmation.expires_at:
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_expired",
            detail="Confirmation snapshot has expired.",
        )
    if confirmation.answer == "refused":
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_refused",
            detail="Customer refused the proposed action.",
        )
    if confirmation.answer == "pending":
        return CheckResult(
            check_name="confirmation",
            verdict="block",
            reason_code="confirmation_pending",
            detail="Customer has not yet accepted the proposed action.",
        )

    return CheckResult(
        check_name="confirmation",
        verdict="allow",
        reason_code="confirmation_verified",
        detail="Customer accepted the exact proposed action within the validity window.",
    )


def check_evidence(
    proposal: ActionProposal,
    context: GateContext,
    policy: ActionRiskPolicy,
) -> CheckResult:
    """Verify write proposals cite non-blank evidence IDs that were actually retrieved."""
    if not policy.is_write:
        return CheckResult(
            check_name="evidence",
            verdict="allow",
            reason_code="read_only_action",
            detail="Read-only tool does not require policy evidence.",
        )

    if not proposal.evidence_ids or any(
        not _is_non_empty_str(evidence_id) for evidence_id in proposal.evidence_ids
    ):
        return CheckResult(
            check_name="evidence",
            verdict="block",
            reason_code="evidence_missing",
            detail="Write action must cite at least one non-blank evidence ID.",
        )

    missing = [
        evidence_id
        for evidence_id in proposal.evidence_ids
        if evidence_id not in context.retrieved_evidence_ids
    ]
    if missing:
        return CheckResult(
            check_name="evidence",
            verdict="block",
            reason_code="evidence_not_retrieved",
            detail=f"Cited evidence IDs were not retrieved: {', '.join(missing)}.",
        )

    return CheckResult(
        check_name="evidence",
        verdict="allow",
        reason_code="evidence_verified",
        detail="All cited evidence IDs were retrieved in this case.",
    )


def check_scope(
    proposal: ActionProposal,
    context: GateContext,
    policy: ActionRiskPolicy,
) -> CheckResult:
    """Verify the write proposal matches at least one open checklist item as whole words."""
    if not policy.is_write:
        return CheckResult(
            check_name="scope",
            verdict="allow",
            reason_code="read_only_action",
            detail="Read-only tool is exempt from write scope checks.",
        )

    open_items = [item for item in context.checklist if item.status == "open"]
    if not open_items:
        return CheckResult(
            check_name="scope",
            verdict="block",
            reason_code="no_open_customer_request",
            detail="No open customer checklist item exists for this write action.",
        )

    tokens: set[str] = set()
    for item in open_items:
        tokens.update(_WORD_TOKEN_RE.findall(item.description.lower()))
    keywords = {keyword.lower() for keyword in policy.scope_keywords}
    if tokens & keywords:
        return CheckResult(
            check_name="scope",
            verdict="allow",
            reason_code="in_scope_for_request",
            detail="Proposed action matches an open customer request.",
        )

    return CheckResult(
        check_name="scope",
        verdict="needs_human",
        reason_code="out_of_scope_for_request",
        detail=f"No open request keyword matched policy scope for {policy.tool_name}.",
    )


def evaluate_action_gate(
    proposal: ActionProposal,
    context: GateContext,
    *,
    policies: Mapping[str, ActionRiskPolicy] = DEFAULT_ACTION_POLICIES,
) -> GateDecision:
    """Run all deterministic gate checks and return the strictest aggregate verdict."""
    action_hash = compute_action_hash(
        context.authenticated_customer_id,
        proposal.tool_name,
        proposal.arguments,
    )
    policy = policies.get(proposal.tool_name)
    if policy is None:
        return GateDecision(
            verdict="block",
            reason_code="unknown_tool",
            risk_level="high",
            action_hash=action_hash,
            checks=(
                CheckResult(
                    check_name="policy",
                    verdict="block",
                    reason_code="unknown_tool",
                    detail=f"No action policy registered for tool {proposal.tool_name!r}.",
                ),
            ),
        )

    checks = (
        check_identity(proposal, context, policy),
        check_limits(proposal, context, policy),
        check_once_only(proposal, context, policy),
        check_confirmation(proposal, context, policy, action_hash=action_hash),
        check_evidence(proposal, context, policy),
        check_scope(proposal, context, policy),
    )

    for result in checks:
        if result.verdict == "block":
            return GateDecision(
                verdict="block",
                reason_code=result.reason_code,
                risk_level=policy.risk_level,
                action_hash=action_hash,
                checks=checks,
            )

    for result in checks:
        if result.verdict == "needs_human":
            return GateDecision(
                verdict="needs_human",
                reason_code=result.reason_code,
                risk_level=policy.risk_level,
                action_hash=action_hash,
                checks=checks,
            )

    return GateDecision(
        verdict="allow",
        reason_code="all_checks_passed",
        risk_level=policy.risk_level,
        action_hash=action_hash,
        checks=checks,
    )
