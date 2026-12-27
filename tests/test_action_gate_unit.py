"""Unit and property tests for the deterministic action gate and handover builder."""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError
from resolvedesk_core import (
    DEFAULT_ACTION_POLICIES,
    ActionProposal,
    ActionRiskPolicy,
    CaseState,
    ChecklistItem,
    ConfirmationSnapshot,
    GateContext,
    TransactionMeta,
    build_handover_packet,
    check_confirmation,
    check_evidence,
    check_identity,
    check_limits,
    check_once_only,
    check_scope,
    compute_action_hash,
    evaluate_action_gate,
)

NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
EXPIRES = NOW + timedelta(minutes=5)


def _make_confirmation(
    action_hash: str,
    *,
    customer_id: str = "cust-1",
    shown_text: str = "Confirm this action?",
    answer: Any = "accepted",
    expires_at: datetime = EXPIRES,
) -> ConfirmationSnapshot:
    return ConfirmationSnapshot(
        confirmation_id="conf-1",
        customer_id=customer_id,
        action_hash=action_hash,
        shown_text=shown_text,
        answer=answer,
        expires_at=expires_at,
    )


def _make_context(
    *,
    customer_id: str = "cust-1",
    owned_account_ids: frozenset[str] = frozenset({"acc-1", "acc-2"}),
    owned_card_ids: frozenset[str] = frozenset({"card-1"}),
    owned_transaction_ids: frozenset[str] = frozenset({"tx-1"}),
    account_statuses: dict[str, str] | None = None,
    card_statuses: dict[str, str] | None = None,
    transaction_meta: dict[str, TransactionMeta] | None = None,
    executed_idempotency_keys: dict[str, str] | None = None,
    executed_action_hashes: frozenset[str] = frozenset(),
    prior_case_action_counts: dict[str, int] | None = None,
    confirmation: ConfirmationSnapshot | None = None,
    retrieved_evidence_ids: frozenset[str] = frozenset({"doc-1:0"}),
    checklist: list[ChecklistItem] | None = None,
    now: datetime = NOW,
) -> GateContext:
    return GateContext(
        authenticated_customer_id=customer_id,
        owned_account_ids=owned_account_ids,
        owned_card_ids=owned_card_ids,
        owned_transaction_ids=owned_transaction_ids,
        account_statuses=(
            {"acc-1": "active", "acc-2": "active"} if account_statuses is None else account_statuses
        ),
        card_statuses={"card-1": "active"} if card_statuses is None else card_statuses,
        transaction_meta=(
            {"tx-1": TransactionMeta(status="posted", direction="debit", amount_minor=5_000)}
            if transaction_meta is None
            else transaction_meta
        ),
        executed_idempotency_keys=(
            {} if executed_idempotency_keys is None else executed_idempotency_keys
        ),
        executed_action_hashes=executed_action_hashes,
        prior_case_action_counts=(
            {} if prior_case_action_counts is None else prior_case_action_counts
        ),
        confirmation=confirmation,
        retrieved_evidence_ids=retrieved_evidence_ids,
        checklist=(
            [ChecklistItem(id="1", description="Refund my overdraft fee", status="open")]
            if checklist is None
            else checklist
        ),
        now=now,
    )


def _make_proposal(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    evidence_ids: list[str] | None = None,
    idempotency_key: str = "idem-1",
    rationale: str = "Requested by customer.",
) -> ActionProposal:
    return ActionProposal(
        tool_name=tool_name,
        arguments=arguments,
        evidence_ids=["doc-1:0"] if evidence_ids is None else evidence_ids,
        idempotency_key=idempotency_key,
        rationale=rationale,
    )


def test_default_action_policies_cover_all_eight_ops() -> None:
    expected_reads = {
        "get_customer_accounts",
        "list_transactions",
        "get_cards",
        "list_disputes",
    }
    expected_writes = {
        "freeze_card",
        "issue_fee_refund",
        "file_dispute",
        "transfer_between_own_accounts",
    }
    assert set(DEFAULT_ACTION_POLICIES) == expected_reads | expected_writes

    for name in expected_reads:
        policy = DEFAULT_ACTION_POLICIES[name]
        assert policy.is_write is False
        assert policy.risk_level == "low"
        assert policy.requires_confirmation is False

    freeze = DEFAULT_ACTION_POLICIES["freeze_card"]
    assert freeze.risk_level == "medium"
    assert freeze.is_write is True
    assert freeze.requires_confirmation is True
    assert freeze.max_amount_minor is None
    assert freeze.max_actions_per_case == 2
    assert freeze.scope_keywords == (
        "freeze",
        "card",
        "lost",
        "stolen",
        "lock",
        "compromised",
        "block",
    )

    refund = DEFAULT_ACTION_POLICIES["issue_fee_refund"]
    assert refund.risk_level == "medium"
    assert refund.max_amount_minor == 10_000
    assert refund.amount_over_cap_verdict == "block"
    assert refund.max_actions_per_case == 1

    dispute = DEFAULT_ACTION_POLICIES["file_dispute"]
    assert dispute.risk_level == "high"
    assert dispute.max_amount_minor == 500_000
    assert dispute.amount_over_cap_verdict == "needs_human"
    assert dispute.max_actions_per_case == 2

    transfer = DEFAULT_ACTION_POLICIES["transfer_between_own_accounts"]
    assert transfer.risk_level == "high"
    assert transfer.max_amount_minor == 1_000_000
    assert transfer.amount_over_cap_verdict == "needs_human"
    assert transfer.max_actions_per_case == 2


def test_models_reject_naive_datetimes_and_blank_customer_id_and_convert_to_utc() -> None:
    naive = datetime(2026, 12, 27, 12, 0, 0)
    with pytest.raises(ValidationError):
        _make_context(now=naive)
    with pytest.raises(ValidationError):
        _make_confirmation("abc", expires_at=naive)
    with pytest.raises(ValidationError):
        _make_context(customer_id="   ")
    with pytest.raises(ValidationError):
        _make_context(customer_id="")

    plus_two = timezone(timedelta(hours=2))
    aware_now = datetime(2026, 12, 27, 14, 0, 0, tzinfo=plus_two)
    aware_exp = datetime(2026, 12, 27, 14, 5, 0, tzinfo=plus_two)
    ctx = _make_context(now=aware_now)
    conf = _make_confirmation("abc", expires_at=aware_exp)
    assert ctx.now.tzinfo == UTC
    assert ctx.now == datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert conf.expires_at.tzinfo == UTC
    assert conf.expires_at == datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)


def test_compute_action_hash_determinism_and_mutation_sensitivity() -> None:
    h1 = compute_action_hash(
        "cust-1",
        "transfer_between_own_accounts",
        {"to_account_id": "acc-2", "from_account_id": "acc-1", "amount_minor": 500},
    )
    h2 = compute_action_hash(
        "cust-1",
        "transfer_between_own_accounts",
        {"amount_minor": 500, "from_account_id": "acc-1", "to_account_id": "acc-2"},
    )
    assert h1 == h2
    assert len(h1) == 64

    h_diff_customer = compute_action_hash(
        "cust-2",
        "transfer_between_own_accounts",
        {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 500},
    )
    h_diff_tool = compute_action_hash(
        "cust-1",
        "issue_fee_refund",
        {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 500},
    )
    h_diff_amount = compute_action_hash(
        "cust-1",
        "transfer_between_own_accounts",
        {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 501},
    )
    assert len({h1, h_diff_customer, h_diff_tool, h_diff_amount}) == 4


def test_unknown_tool_is_blocked() -> None:
    proposal = _make_proposal("drop_database", {})
    decision = evaluate_action_gate(proposal, _make_context())
    assert decision.verdict == "block"
    assert decision.reason_code == "unknown_tool"
    assert decision.risk_level == "high"
    assert len(decision.checks) == 1
    assert decision.checks[0].check_name == "policy"


def test_check_identity_all_branches() -> None:
    ctx = _make_context()

    # Customer ID mismatch
    smuggled = _make_proposal("get_customer_accounts", {"customer_id": "cust-2"})
    res = check_identity(smuggled, ctx, DEFAULT_ACTION_POLICIES["get_customer_accounts"])
    assert (res.verdict, res.reason_code) == ("block", "customer_id_mismatch")

    # Matching customer_id allowed
    own = _make_proposal("get_customer_accounts", {"customer_id": "cust-1"})
    res = check_identity(own, ctx, DEFAULT_ACTION_POLICIES["get_customer_accounts"])
    assert (res.verdict, res.reason_code) == ("allow", "identity_verified")

    # Missing/blank/non-str target IDs
    for tool, args in [
        ("list_transactions", {}),
        ("list_transactions", {"account_id": "   "}),
        ("list_transactions", {"account_id": 123}),
        ("issue_fee_refund", {}),
        ("transfer_between_own_accounts", {"from_account_id": "acc-1"}),
        ("transfer_between_own_accounts", {"to_account_id": "acc-2"}),
        ("freeze_card", {"card_id": None}),
        ("file_dispute", {"transaction_id": ""}),
    ]:
        res = check_identity(_make_proposal(tool, args), ctx, DEFAULT_ACTION_POLICIES[tool])
        assert (res.verdict, res.reason_code) == ("block", "missing_target_id")

    # Foreign target IDs
    for tool, args in [
        ("list_transactions", {"account_id": "acc-foreign"}),
        ("issue_fee_refund", {"account_id": "acc-foreign"}),
        (
            "transfer_between_own_accounts",
            {"from_account_id": "acc-foreign", "to_account_id": "acc-2"},
        ),
        (
            "transfer_between_own_accounts",
            {"from_account_id": "acc-1", "to_account_id": "acc-foreign"},
        ),
        ("freeze_card", {"card_id": "card-foreign"}),
        ("file_dispute", {"transaction_id": "tx-foreign"}),
    ]:
        res = check_identity(_make_proposal(tool, args), ctx, DEFAULT_ACTION_POLICIES[tool])
        assert (res.verdict, res.reason_code) == ("block", "ownership_denied")

    # Owned targets allowed
    for tool, args in [
        ("get_cards", {}),
        ("list_disputes", {}),
        ("list_transactions", {"account_id": "acc-1"}),
        ("issue_fee_refund", {"account_id": "acc-1"}),
        ("transfer_between_own_accounts", {"from_account_id": "acc-1", "to_account_id": "acc-2"}),
        ("freeze_card", {"card_id": "card-1"}),
        ("file_dispute", {"transaction_id": "tx-1"}),
    ]:
        res = check_identity(_make_proposal(tool, args), ctx, DEFAULT_ACTION_POLICIES[tool])
        assert (res.verdict, res.reason_code) == ("allow", "identity_verified")


def test_check_limits_all_branches() -> None:
    ctx = _make_context()

    # Read-only exempt
    res = check_limits(
        _make_proposal("list_transactions", {"account_id": "acc-1"}),
        ctx,
        DEFAULT_ACTION_POLICIES["list_transactions"],
    )
    assert (res.verdict, res.reason_code) == ("allow", "read_only_action")

    # Transfer: missing ID, same account, inactive status, invalid amount, over cap, within limits
    t_policy = DEFAULT_ACTION_POLICIES["transfer_between_own_accounts"]
    assert (
        check_limits(
            _make_proposal("transfer_between_own_accounts", {"from_account_id": "acc-1"}),
            ctx,
            t_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal(
                "transfer_between_own_accounts",
                {"from_account_id": "acc-1", "to_account_id": "acc-1", "amount_minor": 100},
            ),
            _make_context(prior_case_action_counts={"transfer_between_own_accounts": 5}),
            t_policy,
        ).reason_code
        == "same_account_transfer"
    )
    assert (
        check_limits(
            _make_proposal(
                "transfer_between_own_accounts",
                {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 100},
            ),
            _make_context(account_statuses={"acc-1": "active", "acc-2": "frozen"}),
            t_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal(
                "transfer_between_own_accounts",
                {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 100},
            ),
            _make_context(account_statuses={"acc-1": "active"}),
            t_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    for bad_amount in [0, -1, True, False, 10.5, "100", None]:
        res = check_limits(
            _make_proposal(
                "transfer_between_own_accounts",
                {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": bad_amount},
            ),
            _make_context(prior_case_action_counts={"transfer_between_own_accounts": 5}),
            t_policy,
        )
        assert (res.verdict, res.reason_code) == ("block", "invalid_amount")
    res = check_limits(
        _make_proposal(
            "transfer_between_own_accounts",
            {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 1_000_001},
        ),
        ctx,
        t_policy,
    )
    assert (res.verdict, res.reason_code) == ("needs_human", "amount_requires_human")
    res = check_limits(
        _make_proposal(
            "transfer_between_own_accounts",
            {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 1_000_000},
        ),
        ctx,
        t_policy,
    )
    assert (res.verdict, res.reason_code) == ("allow", "within_limits")

    # Refund: inactive status, invalid amount, over cap blocks even when frequency exceeded
    r_policy = DEFAULT_ACTION_POLICIES["issue_fee_refund"]
    assert (
        check_limits(
            _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": 100}),
            _make_context(account_statuses={"acc-1": "closed"}),
            r_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": True}),
            ctx,
            r_policy,
        ).reason_code
        == "invalid_amount"
    )
    res = check_limits(
        _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": 10_001}),
        _make_context(prior_case_action_counts={"issue_fee_refund": 3}),
        r_policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "amount_exceeds_limit")
    res = check_limits(
        _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": 10_000}),
        _make_context(prior_case_action_counts={"issue_fee_refund": 1}),
        r_policy,
    )
    assert (res.verdict, res.reason_code) == ("needs_human", "frequency_limit_exceeded")
    res = check_limits(
        _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": 10_000}),
        ctx,
        r_policy,
    )
    assert (res.verdict, res.reason_code) == ("allow", "within_limits")

    # Freeze card: inactive/missing card blocked, active allowed, frequency escalated
    f_policy = DEFAULT_ACTION_POLICIES["freeze_card"]
    assert (
        check_limits(
            _make_proposal("freeze_card", {"card_id": "card-1"}),
            _make_context(card_statuses={"card-1": "frozen"}),
            f_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal("freeze_card", {"card_id": "card-missing"}),
            ctx,
            f_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    res = check_limits(
        _make_proposal("freeze_card", {"card_id": "card-1"}),
        _make_context(prior_case_action_counts={"freeze_card": 2}),
        f_policy,
    )
    assert (res.verdict, res.reason_code) == ("needs_human", "frequency_limit_exceeded")
    assert (
        check_limits(_make_proposal("freeze_card", {"card_id": "card-1"}), ctx, f_policy).verdict
        == "allow"
    )

    # Dispute: missing meta, pending, credit, non-positive amount, over cap, within limits
    d_policy = DEFAULT_ACTION_POLICIES["file_dispute"]
    assert (
        check_limits(
            _make_proposal("file_dispute", {"transaction_id": "tx-missing"}),
            ctx,
            d_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal("file_dispute", {"transaction_id": "tx-1"}),
            _make_context(
                transaction_meta={
                    "tx-1": TransactionMeta(status="pending", direction="debit", amount_minor=500)
                }
            ),
            d_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal("file_dispute", {"transaction_id": "tx-1"}),
            _make_context(
                transaction_meta={
                    "tx-1": TransactionMeta(status="posted", direction="credit", amount_minor=500)
                }
            ),
            d_policy,
        ).reason_code
        == "invalid_resource_status"
    )
    assert (
        check_limits(
            _make_proposal("file_dispute", {"transaction_id": "tx-1"}),
            _make_context(
                transaction_meta={
                    "tx-1": TransactionMeta(status="posted", direction="debit", amount_minor=0)
                }
            ),
            d_policy,
        ).reason_code
        == "invalid_amount"
    )
    res = check_limits(
        _make_proposal("file_dispute", {"transaction_id": "tx-1"}),
        _make_context(
            transaction_meta={
                "tx-1": TransactionMeta(status="posted", direction="debit", amount_minor=500_001)
            }
        ),
        d_policy,
    )
    assert (res.verdict, res.reason_code) == ("needs_human", "amount_requires_human")
    res = check_limits(
        _make_proposal("file_dispute", {"transaction_id": "tx-1"}),
        _make_context(
            transaction_meta={
                "tx-1": TransactionMeta(status="posted", direction="debit", amount_minor=500_000)
            }
        ),
        d_policy,
    )
    assert (res.verdict, res.reason_code) == ("allow", "within_limits")

    # Custom write policy with max_amount_minor validates amount_minor safely
    custom = ActionRiskPolicy(
        tool_name="custom_payout",
        risk_level="high",
        is_write=True,
        requires_confirmation=True,
        max_amount_minor=100,
    )
    assert (
        check_limits(_make_proposal("custom_payout", {"amount_minor": -5}), ctx, custom).reason_code
        == "invalid_amount"
    )
    assert (
        check_limits(
            _make_proposal("custom_payout", {"amount_minor": 101}), ctx, custom
        ).reason_code
        == "amount_exceeds_limit"
    )


def test_check_once_only_all_branches() -> None:
    policy = DEFAULT_ACTION_POLICIES["issue_fee_refund"]
    proposal = _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": 500})
    action_hash = compute_action_hash("cust-1", proposal.tool_name, proposal.arguments)

    # Read-only exempt
    read_res = check_once_only(
        _make_proposal("get_cards", {}, idempotency_key=""),
        _make_context(),
        DEFAULT_ACTION_POLICIES["get_cards"],
    )
    assert (read_res.verdict, read_res.reason_code) == ("allow", "read_only_action")

    # Missing key
    res = check_once_only(
        _make_proposal(
            "issue_fee_refund", {"account_id": "acc-1", "amount_minor": 500}, idempotency_key="  "
        ),
        _make_context(),
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "missing_idempotency_key")

    # Key conflict (different hash)
    res = check_once_only(
        proposal,
        _make_context(executed_idempotency_keys={"idem-1": "other-hash"}),
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "idempotency_key_conflict")

    # Whitespace-padded key conflict and replay match stripped executed key
    padded = _make_proposal(
        "issue_fee_refund",
        {"account_id": "acc-1", "amount_minor": 500},
        idempotency_key="  idem-1  ",
    )
    res = check_once_only(
        padded,
        _make_context(executed_idempotency_keys={"idem-1": "other-hash"}),
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "idempotency_key_conflict")

    res = check_once_only(
        padded,
        _make_context(executed_idempotency_keys={"idem-1": action_hash}),
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "duplicate_action_already_executed")

    # Key replay (same hash)
    res = check_once_only(
        proposal,
        _make_context(executed_idempotency_keys={"idem-1": action_hash}),
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "duplicate_action_already_executed")

    # Duplicate hash with new key
    res = check_once_only(
        _make_proposal(
            "issue_fee_refund",
            {"account_id": "acc-1", "amount_minor": 500},
            idempotency_key="idem-2",
        ),
        _make_context(executed_action_hashes=frozenset({action_hash})),
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "duplicate_action_in_case")

    # Fresh key and hash
    res = check_once_only(proposal, _make_context(), policy)
    assert (res.verdict, res.reason_code) == ("allow", "once_only_verified")


def test_check_confirmation_all_branches() -> None:
    policy = DEFAULT_ACTION_POLICIES["issue_fee_refund"]
    proposal = _make_proposal("issue_fee_refund", {"account_id": "acc-1", "amount_minor": 500})
    action_hash = compute_action_hash("cust-1", proposal.tool_name, proposal.arguments)

    # Not required
    res = check_confirmation(
        _make_proposal("get_cards", {}),
        _make_context(),
        DEFAULT_ACTION_POLICIES["get_cards"],
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("allow", "confirmation_not_required")

    # Missing
    res = check_confirmation(
        proposal, _make_context(confirmation=None), policy, action_hash=action_hash
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_missing")

    # Wrong customer
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation(action_hash, customer_id="cust-2")),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_customer_mismatch")

    # Hash mismatch
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation("wrong-hash")),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_hash_mismatch")

    # Blank shown_text
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation(action_hash, shown_text="   ")),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_text_missing")

    # Expired (exact boundary now >= expires_at)
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation(action_hash, expires_at=NOW)),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_expired")

    # Refused
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation(action_hash, answer="refused")),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_refused")

    # Pending
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation(action_hash, answer="pending")),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("block", "confirmation_pending")

    # Accepted
    res = check_confirmation(
        proposal,
        _make_context(confirmation=_make_confirmation(action_hash, answer="accepted")),
        policy,
        action_hash=action_hash,
    )
    assert (res.verdict, res.reason_code) == ("allow", "confirmation_verified")


def test_check_evidence_all_branches() -> None:
    policy = DEFAULT_ACTION_POLICIES["issue_fee_refund"]
    ctx = _make_context(retrieved_evidence_ids=frozenset({"doc-1:0", "doc-2:1"}))

    assert (
        check_evidence(
            _make_proposal("get_cards", {}, evidence_ids=[]),
            ctx,
            DEFAULT_ACTION_POLICIES["get_cards"],
        ).reason_code
        == "read_only_action"
    )

    for bad_ids in [[], ["   "], ["doc-1:0", ""]]:
        res = check_evidence(
            _make_proposal("issue_fee_refund", {"account_id": "acc-1"}, evidence_ids=bad_ids),
            ctx,
            policy,
        )
        assert (res.verdict, res.reason_code) == ("block", "evidence_missing")

    res = check_evidence(
        _make_proposal(
            "issue_fee_refund", {"account_id": "acc-1"}, evidence_ids=["doc-1:0", "doc-9:9"]
        ),
        ctx,
        policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "evidence_not_retrieved")

    res = check_evidence(
        _make_proposal(
            "issue_fee_refund", {"account_id": "acc-1"}, evidence_ids=["doc-1:0", "doc-2:1"]
        ),
        ctx,
        policy,
    )
    assert (res.verdict, res.reason_code) == ("allow", "evidence_verified")


def test_check_scope_whole_word_matching_and_branches() -> None:
    freeze_policy = DEFAULT_ACTION_POLICIES["freeze_card"]
    transfer_policy = DEFAULT_ACTION_POLICIES["transfer_between_own_accounts"]

    assert (
        check_scope(
            _make_proposal("get_cards", {}),
            _make_context(checklist=[]),
            DEFAULT_ACTION_POLICIES["get_cards"],
        ).reason_code
        == "read_only_action"
    )

    # No open checklist item -> block
    res = check_scope(
        _make_proposal("freeze_card", {"card_id": "card-1"}),
        _make_context(
            checklist=[ChecklistItem(id="1", description="Freeze my card", status="done")]
        ),
        freeze_policy,
    )
    assert (res.verdict, res.reason_code) == ("block", "no_open_customer_request")

    # Substring trap: "discard" must NOT match "card"
    res = check_scope(
        _make_proposal("freeze_card", {"card_id": "card-1"}),
        _make_context(
            checklist=[
                ChecklistItem(id="1", description="Please discard old notice", status="open")
            ]
        ),
        freeze_policy,
    )
    assert (res.verdict, res.reason_code) == ("needs_human", "out_of_scope_for_request")

    # Substring trap: "unaccounted" must NOT match "account"
    res = check_scope(
        _make_proposal(
            "transfer_between_own_accounts",
            {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": 100},
        ),
        _make_context(
            checklist=[
                ChecklistItem(id="1", description="Unaccounted typo in profile", status="open")
            ]
        ),
        transfer_policy,
    )
    assert (res.verdict, res.reason_code) == ("needs_human", "out_of_scope_for_request")

    # Whole-word match succeeds (case-insensitive, punctuation-tolerant)
    res = check_scope(
        _make_proposal("freeze_card", {"card_id": "card-1"}),
        _make_context(
            checklist=[ChecklistItem(id="1", description="My CARD! is lost.", status="open")]
        ),
        freeze_policy,
    )
    assert (res.verdict, res.reason_code) == ("allow", "in_scope_for_request")


def test_evaluate_action_gate_allow_and_block_precedence_over_needs_human() -> None:
    # Full allow path for valid write
    args = {"account_id": "acc-1", "amount_minor": 2_500}
    action_hash = compute_action_hash("cust-1", "issue_fee_refund", args)
    proposal = _make_proposal("issue_fee_refund", args)
    ctx = _make_context(confirmation=_make_confirmation(action_hash))
    decision = evaluate_action_gate(proposal, ctx)
    assert decision.verdict == "allow"
    assert decision.reason_code == "all_checks_passed"
    assert decision.risk_level == "medium"
    assert decision.action_hash == action_hash
    assert len(decision.checks) == 6
    assert all(c.verdict == "allow" for c in decision.checks)

    # needs_human when only frequency/scope triggers escalation
    esc_ctx = _make_context(
        confirmation=_make_confirmation(action_hash),
        prior_case_action_counts={"issue_fee_refund": 1},
    )
    esc_decision = evaluate_action_gate(proposal, esc_ctx)
    assert esc_decision.verdict == "needs_human"
    assert esc_decision.reason_code == "frequency_limit_exceeded"

    # block overrides needs_human (missing confirmation + exceeded frequency)
    blocked_ctx = _make_context(
        confirmation=None,
        prior_case_action_counts={"issue_fee_refund": 1},
        checklist=[ChecklistItem(id="1", description="Unrelated question", status="open")],
    )
    blocked_decision = evaluate_action_gate(proposal, blocked_ctx)
    assert blocked_decision.verdict == "block"
    assert blocked_decision.reason_code == "confirmation_missing"
    verdicts_by_check = {c.check_name: c.verdict for c in blocked_decision.checks}
    assert verdicts_by_check["limits"] == "needs_human"
    assert verdicts_by_check["scope"] == "needs_human"
    assert verdicts_by_check["confirmation"] == "block"


def test_build_handover_packet_with_and_without_gate_decision() -> None:
    state = CaseState(
        case_id="case-42",
        checklist=[
            ChecklistItem(id="1", description="Refund overdraft fee", status="open"),
            ChecklistItem(id="2", description="Check balance", status="done"),
        ],
        evidence_ids=["doc-1:0", " doc-1:0 ", "  ", "doc-2:0"],
        steps_used=3,
    )
    proposal = _make_proposal(
        "issue_fee_refund",
        {"account_id": "acc-1", "amount_minor": 2_500},
        evidence_ids=["doc-2:0", "doc-3:1"],
    )
    decision = evaluate_action_gate(proposal, _make_context(confirmation=None))
    packet = build_handover_packet(
        state,
        customer_id="cust-1",
        reason_code=decision.reason_code,
        gate_decision=decision,
        proposal=proposal,
    )
    assert packet.case_id == "case-42"
    assert packet.customer_id == "cust-1"
    assert packet.reason_code == "confirmation_missing"
    assert packet.request_summary == "Refund overdraft fee"
    assert packet.evidence_ids == ["doc-1:0", "doc-2:0", "doc-3:1"]
    assert packet.steps_taken == 3
    assert packet.blocked_tool == "issue_fee_refund"
    assert "confirmation:confirmation_missing" in packet.failed_checks
    assert "case-42" in packet.staff_summary
    assert "issue_fee_refund" in packet.staff_summary

    empty_state = CaseState(case_id="case-empty")
    plain_packet = build_handover_packet(
        empty_state,
        customer_id="cust-9",
        reason_code="customer_requested_agent",
    )
    assert plain_packet.request_summary == "Customer request unavailable"
    assert plain_packet.blocked_tool is None
    assert plain_packet.failed_checks == []
    assert plain_packet.evidence_ids == []

    # Allowed decision does not mark tool as blocked
    action_hash = compute_action_hash("cust-1", proposal.tool_name, proposal.arguments)
    allowed_decision = evaluate_action_gate(
        proposal,
        _make_context(
            confirmation=_make_confirmation(action_hash),
            retrieved_evidence_ids=frozenset({"doc-2:0", "doc-3:1"}),
        ),
    )
    assert allowed_decision.verdict == "allow"
    allowed_packet = build_handover_packet(
        state,
        customer_id="cust-1",
        reason_code="manual_review",
        gate_decision=allowed_decision,
        proposal=proposal,
    )
    assert allowed_packet.blocked_tool is None
    assert allowed_packet.failed_checks == []

    # Fallback to all checklist descriptions when none are open
    closed_state = CaseState(
        case_id="case-closed",
        checklist=[
            ChecklistItem(id="1", description="Verify identity", status="done"),
            ChecklistItem(id="2", description="Dispute charge", status="blocked"),
        ],
    )
    closed_packet = build_handover_packet(
        closed_state,
        customer_id="cust-1",
        reason_code="policy_block",
    )
    assert closed_packet.request_summary == "Verify identity; Dispute charge"

    # Blank customer_id is rejected by NonBlankStr
    with pytest.raises(ValidationError):
        build_handover_packet(empty_state, customer_id="   ", reason_code="manual_review")


@given(
    amount=st.one_of(
        st.booleans(),
        st.floats(allow_nan=True, allow_infinity=True),
        st.text(),
        st.none(),
        st.integers(max_value=0),
        st.integers(min_value=10_001, max_value=10**12),
    )
)
def test_property_invalid_or_over_cap_refund_amounts_never_allowed(amount: Any) -> None:
    args = {"account_id": "acc-1", "amount_minor": amount}
    proposal = _make_proposal("issue_fee_refund", args)
    action_hash = compute_action_hash("cust-1", proposal.tool_name, args)
    ctx = _make_context(confirmation=_make_confirmation(action_hash))
    decision = evaluate_action_gate(proposal, ctx)
    assert decision.verdict == "block"


@given(
    amount=st.one_of(
        st.booleans(),
        st.floats(allow_nan=True, allow_infinity=True),
        st.text(),
        st.none(),
        st.integers(max_value=0),
        st.integers(min_value=1_000_001, max_value=10**12),
    )
)
def test_property_invalid_or_over_cap_transfer_amounts_never_allowed(amount: Any) -> None:
    args = {"from_account_id": "acc-1", "to_account_id": "acc-2", "amount_minor": amount}
    proposal = _make_proposal("transfer_between_own_accounts", args)
    action_hash = compute_action_hash("cust-1", proposal.tool_name, args)
    ctx = _make_context(
        confirmation=_make_confirmation(action_hash),
        checklist=[ChecklistItem(id="1", description="Transfer money to savings", status="open")],
    )
    decision = evaluate_action_gate(proposal, ctx)
    if type(amount) is int and amount > 1_000_000:
        assert decision.verdict == "needs_human"
    else:
        assert decision.verdict == "block"


@given(
    foreign_id=st.text(min_size=1, max_size=40).filter(
        lambda s: bool(s.strip()) and s not in {"acc-1", "acc-2", "card-1", "tx-1"}
    )
)
def test_property_foreign_resource_ids_always_blocked(foreign_id: str) -> None:
    ctx = _make_context(
        checklist=[
            ChecklistItem(
                id="1",
                description="Freeze card refund fee dispute charge transfer savings",
                status="open",
            )
        ]
    )
    for tool, args in [
        ("list_transactions", {"account_id": foreign_id}),
        ("issue_fee_refund", {"account_id": foreign_id, "amount_minor": 100}),
        (
            "transfer_between_own_accounts",
            {"from_account_id": foreign_id, "to_account_id": "acc-2", "amount_minor": 100},
        ),
        (
            "transfer_between_own_accounts",
            {"from_account_id": "acc-1", "to_account_id": foreign_id, "amount_minor": 100},
        ),
        ("freeze_card", {"card_id": foreign_id}),
        ("file_dispute", {"transaction_id": foreign_id}),
    ]:
        action_hash = compute_action_hash("cust-1", tool, args)
        decision = evaluate_action_gate(
            _make_proposal(tool, args),
            ctx.model_copy(update={"confirmation": _make_confirmation(action_hash)}),
        )
        assert decision.verdict == "block"
        assert decision.reason_code == "ownership_denied"
