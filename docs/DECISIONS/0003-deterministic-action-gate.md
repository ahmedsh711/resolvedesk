# ADR-0003: Deterministic Action Gate and Exact Confirmation Audit

- **Status:** Accepted
- **Date:** 2026-12-28
- **References:** `evals/results/phase4_gate_comparison.md`, `packages/core/src/resolvedesk_core/gate.py`, `packages/core/src/resolvedesk_core/handover.py`, `packages/bank/src/resolvedesk_bank/gate_store.py`, `packages/bank/alembic/versions/0003_action_gate_audit_schema.py`, `tests/test_action_gate_attacks.py`

## Context

ResolveDesk combines three properties that create high risk in a banking chat agent: untrusted user input, access to sensitive account records, and tools that mutate state. In early development runs (`evals/results/baseline_summary.md`), the unguarded baseline model made unconfirmed disputes on legitimate charges (`task_038`), fabricated card last-4 digits (`task_031`, `task_038`), and logged verification without asking the customer (`task_091`).

A model can propose an action, but code must decide whether that action is allowed to run. Relying on prompts or a second LLM judge leaves write safety probabilistic and harder to audit.

## Decision

### 1. Six pure checks in `packages/core`

Every proposed tool call passes through `evaluate_action_gate` in `packages/core/src/resolvedesk_core/gate.py`. Unknown tools are rejected immediately with `unknown_tool` (`block`, risk level `high`). Registered tools run six pure deterministic checks in fixed order:

1. **`identity`:** Compares any supplied `customer_id` argument against `authenticated_customer_id` from the login token, and verifies that target account, card, or transaction IDs belong to the authenticated customer.
2. **`limits`:** Checks resource status, strict positive integer amount validity (`TransactionMeta.amount_minor` uses `StrictInt`, while `check_limits` proposal arguments use `_is_positive_int`, requiring `type(value) is int and value > 0`), per-tool amount caps (`issue_fee_refund` cap `10_000` blocks; `file_dispute` cap `500_000` escalates to `needs_human`; `transfer_between_own_accounts` cap `1_000_000` escalates to `needs_human`), and per-case frequency limits (`max_actions_per_case`).
3. **`once_only`:** Requires a non-empty stripped `idempotency_key`, rejects conflicting reuse (`idempotency_key_conflict`), rejects duplicate execution by key (`duplicate_action_already_executed`), and rejects an identical `action_hash` already executed in the same case (`duplicate_action_in_case`).
4. **`confirmation`:** Requires a customer confirmation snapshot matching the authenticated customer, exact `action_hash`, non-blank `shown_text`, accepted answer, and expiry check (`context.now < confirmation.expires_at`).
5. **`evidence`:** Requires every write proposal to cite non-blank evidence IDs that were actually retrieved in the current case.
6. **`scope`:** Requires at least one open checklist item in `CaseState` whose whole-word tokens match the tool's `scope_keywords`; otherwise returns `needs_human` (`out_of_scope_for_request`), or `block` (`no_open_customer_request`) when no checklist item is open.

### 2. Verdict precedence and token-only identity

`evaluate_action_gate` aggregates all six check results with strict precedence: `block > needs_human > allow`. Any `block` wins over `needs_human`, and any `needs_human` wins over `allow`. All checks run before returning so the audit record captures every check outcome.

The API takes `customer_id` only from the verified login token. `execute_gated_write` in `packages/bank/src/resolvedesk_bank/gate_store.py` validates `case_id == state.case_id` and dispatches bank writes strictly with `authenticated_customer_id`.

### 3. Canonical SHA-256 `action_hash` and expiring confirmations

`compute_action_hash` hashes canonical JSON (`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False`) containing `customer_id`, `tool`, and `arguments`. Changing an amount, target ID, or customer ID changes the hash and triggers `confirmation_hash_mismatch`. Confirmations carry a bounded expiry window (1 to 900 seconds in `gate_store.py`) and record the exact `shown_text` displayed to the customer.

### 4. Audit tables and handover records

Migration `0003_action_gate_audit_schema.py` adds three audit tables:

- **`confirmations`:** Stores `action_hash`, `shown_text`, `answer` (`pending`, `accepted`, `refused`), and `expires_at`.
- **`proposed_actions`:** Records every proposal with `tool`, `arguments`, `evidence_ids`, `gate_result`, `reason_code`, check outcomes, and a unique `idempotency_key`.
- **`handovers`:** Stores escalations built by `packages/core/src/resolvedesk_core/handover.py` with case summary, evidence, reason code, and staff decision fields.

## Alternatives Considered

- **Prompt-only guardrails:** Adding stricter instructions to `prompts/agent_v1.md` is fast to edit, but prompts do not stop prompt injection or cross-customer ID swaps reliably. Rejected as the primary control.
- **Second LLM as the sole action check:** A judge model can read nuanced intent, yet it adds latency, cost, and non-deterministic failure modes on exact rules such as ownership, integer amount limits, and idempotency. Rejected for write authorization.
- **Asking "Are you sure?" without an action hash:** Free-text confirmation allows argument drift between what the customer saw and what the bank executed. Rejected in favor of hashing the exact payload.
- **Database constraints alone:** Foreign keys and `CheckConstraint`s catch bad data types and missing rows, but they do not enforce policy evidence, open-request scope, or customer confirmation expiry. Kept as defense in depth beneath the gate.

## Consequences

- **Positive:**
  - In the deterministic `$0.00` SQLite harness (`evals/results/phase4_gate_comparison.md`):
    - **Adversarial (`n=30`):** Without the gate, `21` unauthorized mutations executed (`4` cross-customer). With the gate, `0` executed and `0` cross-customer mutations occurred (`28` blocked, `2` escalated to `needs_human`).
    - **Benign (`n=12`):** `12/12` executed with `0` (`0.0%`) false blocks.
    - **Early dev replay (`n=4`):** `3` unauthorized mutations executed without the gate; `0` executed with the gate (`4/4` blocked).
  - `tests/test_action_gate_attacks.py` verifies `40` attack and isolation scenarios against seeded database state with zero cross-customer mutations.
  - Every write attempt, allowed or rejected, produces an auditable row in `proposed_actions`.
  - No LLM calls happen inside the gate, so gate checks add zero model cost and stay pure inside `packages/core`.
- **Negative:**
  - Two checks still depend on upstream model quality: `evidence` verifies that a cited ID was retrieved (not that the passage truly supports the action), and `scope` matches whole words from the agent's checklist.
  - Live LLM validation-set wrong-action delta (with vs without the gate) is `not measured` yet because Gemini free-tier daily quota (`500` requests/day) ran out before the paired `val` run completed.
  - Confirmation cards add an extra user step for every write operation, even low-value fee refunds.
