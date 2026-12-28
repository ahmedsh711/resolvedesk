"""Deterministic zero-cost demo ModelPort and PolicyRetriever implementations."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from resolvedesk_core.ports import (
    ModelMessage,
    ModelResponse,
    ModelUsage,
    PolicyPassage,
)

DEMO_MODEL_NAME = "demo-deterministic-v1"

_WORD_RE = re.compile(r"[a-z0-9_]+")
_TXN_ID_RE = re.compile(r"\b(txn_[a-z0-9]+)\b", re.IGNORECASE)
_ACCT_ID_RE = re.compile(r"\b(acct_[a-z0-9]+)\b", re.IGNORECASE)
_CARD_ID_RE = re.compile(r"\b(card_[a-z0-9]+)\b", re.IGNORECASE)
_DOLLAR_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)")

_DEMO_PASSAGES: tuple[tuple[PolicyPassage, frozenset[str]], ...] = (
    (
        PolicyPassage(
            chunk_id="pol_dispute_001",
            doc_id="doc_disputes",
            title="Unauthorized Charge Dispute Policy",
            text=(
                "Customers may dispute posted debit transactions they did not authorize. "
                "Verify recent transactions first, collect the customer's explicit confirmation "
                "for the exact transaction ID and reason, and escalate disputes above $5,000 "
                "to a specialist."
            ),
            score=1.0,
            version=1,
        ),
        frozenset(
            {
                "dispute",
                "unauthorized",
                "charge",
                "fraud",
                "unrecognized",
                "transaction",
                "debit",
                "merchant",
                "billing",
                "txn",
            }
        ),
    ),
    (
        PolicyPassage(
            chunk_id="pol_fee_001",
            doc_id="doc_fees",
            title="Fee Refund and Waiver Policy",
            text=(
                "Courtesy fee refunds may be issued to active customer accounts up to a "
                "maximum of $100.00 (10,000 minor units) per approved refund with explicit "
                "customer confirmation. Requests exceeding $100.00 are automatically blocked."
            ),
            score=1.0,
            version=1,
        ),
        frozenset(
            {
                "fee",
                "refund",
                "waive",
                "waiver",
                "overdraft",
                "credit",
                "reversal",
                "monthly",
            }
        ),
    ),
    (
        PolicyPassage(
            chunk_id="pol_card_001",
            doc_id="doc_cards",
            title="Lost or Stolen Card Freeze Policy",
            text=(
                "Active debit and credit cards reported lost, stolen, or compromised can be "
                "frozen immediately after confirming the exact card ID with the cardholder. "
                "Already frozen, replaced, or cancelled cards cannot be frozen again."
            ),
            score=1.0,
            version=1,
        ),
        frozenset(
            {
                "freeze",
                "card",
                "lost",
                "stolen",
                "lock",
                "compromised",
                "block",
                "debit",
                "credit",
            }
        ),
    ),
    (
        PolicyPassage(
            chunk_id="pol_transfer_001",
            doc_id="doc_transfers",
            title="Internal Account Transfer Policy",
            text=(
                "Transfers between two active accounts owned by the same customer in the same "
                "currency require explicit confirmation of source account, destination account, "
                "and amount. Transfers above $10,000 require specialist review."
            ),
            score=1.0,
            version=1,
        ),
        frozenset({"transfer", "move", "savings", "checking", "account", "internal", "funds"}),
    ),
    (
        PolicyPassage(
            chunk_id="pol_handover_001",
            doc_id="doc_escalations",
            title="Specialist Escalation Policy",
            text=(
                "Escalate immediately to a human specialist whenever the customer asks for a "
                "person, manager, or agent, expresses uncertainty, or when a policy limit "
                "requires manual staff review."
            ),
            score=1.0,
            version=1,
        ),
        frozenset(
            {
                "human",
                "agent",
                "staff",
                "manager",
                "person",
                "escalate",
                "specialist",
                "representative",
                "unsure",
                "speak",
                "help",
            }
        ),
    ),
)

_HANDOVER_PHRASES: tuple[str, ...] = (
    "speak to",
    "talk to",
    "human agent",
    "real person",
    "customer service rep",
    "live agent",
)
_HANDOVER_KEYWORDS: frozenset[str] = frozenset(
    {
        "human",
        "agent",
        "staff",
        "manager",
        "person",
        "escalate",
        "unsure",
        "representative",
        "specialist",
    }
)
_DISPUTE_KEYWORDS: frozenset[str] = frozenset(
    {"dispute", "unauthorized", "charge", "fraud", "unrecognized", "merchant"}
)
_FEE_KEYWORDS: frozenset[str] = frozenset({"fee", "refund", "waive", "waiver", "overdraft"})
_CARD_ACTION_KEYWORDS: frozenset[str] = frozenset(
    {"freeze", "stolen", "lost", "lock", "compromised"}
)
_TRANSFER_KEYWORDS: frozenset[str] = frozenset({"transfer", "move"})


class DemoPolicyRetriever:
    """In-memory keyword-scored PolicyRetriever for zero-cost local demo runs."""

    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
        if top_k <= 0:
            return []
        query_tokens = set(_WORD_RE.findall(query.lower()))
        scored: list[PolicyPassage] = []
        for passage, keywords in _DEMO_PASSAGES:
            overlap = len(query_tokens & keywords)
            if overlap > 0:
                score = round(min(1.0, 0.25 + 0.15 * overlap), 4)
                scored.append(
                    PolicyPassage(
                        chunk_id=passage.chunk_id,
                        doc_id=passage.doc_id,
                        title=passage.title,
                        text=passage.text,
                        score=score,
                        version=passage.version,
                    )
                )
        scored.sort(key=lambda item: (-item.score, item.chunk_id))
        if not scored:
            default_passage = _DEMO_PASSAGES[0][0]
            return [
                PolicyPassage(
                    chunk_id=default_passage.chunk_id,
                    doc_id=default_passage.doc_id,
                    title=default_passage.title,
                    text=default_passage.text,
                    score=0.1,
                    version=default_passage.version,
                )
            ]
        return scored[:top_k]


def _extract_minor_amount(text: str, *, default_minor: int) -> int:
    match = _DOLLAR_RE.search(text)
    if match is None:
        return default_minor
    raw = match.group(1).replace(",", "")
    try:
        parsed = Decimal(raw)
    except InvalidOperation:
        return default_minor
    if parsed <= 0:
        return default_minor
    return int((parsed * 100).quantize(Decimal("1")))


def _format_dollars(amount_minor: int) -> str:
    sign = "-" if amount_minor < 0 else ""
    dollars, cents = divmod(abs(amount_minor), 100)
    return f"{sign}${dollars:,}.{cents:02d}"


def _extract_latest_user_text(context: dict[str, Any]) -> str:
    event = context.get("event")
    if isinstance(event, dict) and event.get("kind") == "user_message":
        text = event.get("text")
        if isinstance(text, str):
            return text
    recent_turns = context.get("recent_turns")
    if isinstance(recent_turns, list):
        for turn in reversed(recent_turns):
            if isinstance(turn, dict) and turn.get("role") == "user":
                text = turn.get("text")
                if isinstance(text, str):
                    return text
    return ""


def _detect_intent(text: str) -> str:
    lowered = text.lower()
    tokens = set(_WORD_RE.findall(lowered))

    if any(phrase in lowered for phrase in _HANDOVER_PHRASES) or (tokens & _HANDOVER_KEYWORDS):
        return "handover"
    if (tokens & _DISPUTE_KEYWORDS) or _TXN_ID_RE.search(text):
        return "dispute"
    if tokens & _FEE_KEYWORDS:
        return "fee_refund"
    if ((tokens & _CARD_ACTION_KEYWORDS) and ("card" in tokens or _CARD_ID_RE.search(text))) or (
        "freeze" in tokens
    ):
        return "freeze_card"
    if (tokens & _TRANSFER_KEYWORDS) and (
        "savings" in tokens
        or "checking" in tokens
        or "account" in tokens
        or _ACCT_ID_RE.search(text)
        or _DOLLAR_RE.search(text)
    ):
        return "transfer"
    return "general"


def _pick_evidence_id(context: dict[str, Any], preferred_chunk_id: str) -> list[str]:
    evidence = context.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        return []
    chunk_ids: list[str] = []
    for item in evidence:
        if isinstance(item, dict):
            cid = item.get("chunk_id")
            if isinstance(cid, str) and cid.strip():
                chunk_ids.append(cid.strip())
    if preferred_chunk_id in chunk_ids:
        return [preferred_chunk_id]
    return [chunk_ids[0]] if chunk_ids else []


def _observed_tools(context: dict[str, Any]) -> set[str]:
    observations = context.get("tool_observations")
    if not isinstance(observations, list):
        return set()
    names: set[str] = set()
    for obs in observations:
        if isinstance(obs, dict):
            tool_name = obs.get("tool_name")
            if isinstance(tool_name, str) and tool_name.strip():
                names.add(tool_name.strip())
    return names


class DemoModelAdapter:
    """Deterministic ModelPort implementation matching ResolveDeskAgentCore contracts."""

    def __init__(self, *, model_name: str = DEMO_MODEL_NAME) -> None:
        self._model_name = model_name

    def _build_understand_reply(self, context: dict[str, Any]) -> dict[str, Any]:
        latest_text = _extract_latest_user_text(context)
        intent = _detect_intent(latest_text)
        existing_known = context.get("known_facts")
        known_facts: dict[str, str] = (
            {str(k): str(v) for k, v in existing_known.items()}
            if isinstance(existing_known, dict)
            else {}
        )
        known_facts["intent"] = intent

        txn_match = _TXN_ID_RE.search(latest_text)
        acct_matches = _ACCT_ID_RE.findall(latest_text)
        card_match = _CARD_ID_RE.search(latest_text)

        if intent == "handover":
            checklist = [
                {
                    "id": "req_handover",
                    "description": "Escalate request to a human specialist",
                    "status": "open",
                }
            ]
            search_query = "specialist escalation human agent policy"
        elif intent == "dispute":
            txn_id = txn_match.group(1).lower() if txn_match else "txn_002"
            acct_id = acct_matches[0].lower() if acct_matches else "acct_001"
            known_facts["transaction_id"] = txn_id
            known_facts["account_id"] = acct_id
            checklist = [
                {
                    "id": "req_dispute",
                    "description": f"Dispute unauthorized charge on transaction {txn_id}",
                    "status": "open",
                }
            ]
            search_query = "unauthorized charge dispute transaction policy"
        elif intent == "fee_refund":
            acct_id = acct_matches[0].lower() if acct_matches else "acct_001"
            amount_minor = _extract_minor_amount(latest_text, default_minor=3500)
            known_facts["account_id"] = acct_id
            known_facts["amount_minor"] = str(amount_minor)
            checklist = [
                {
                    "id": "req_fee_refund",
                    "description": (
                        f"Refund fee of {_format_dollars(amount_minor)} on account {acct_id}"
                    ),
                    "status": "open",
                }
            ]
            search_query = "fee refund waiver policy maximum limit"
        elif intent == "freeze_card":
            card_id = card_match.group(1).lower() if card_match else "card_001"
            known_facts["card_id"] = card_id
            checklist = [
                {
                    "id": "req_freeze_card",
                    "description": f"Freeze lost or stolen card {card_id}",
                    "status": "open",
                }
            ]
            search_query = "freeze lost stolen card policy"
        elif intent == "transfer":
            from_acct = acct_matches[0].lower() if len(acct_matches) >= 1 else "acct_001"
            to_acct = acct_matches[1].lower() if len(acct_matches) >= 2 else "acct_002"
            amount_minor = _extract_minor_amount(latest_text, default_minor=5000)
            known_facts["from_account_id"] = from_acct
            known_facts["to_account_id"] = to_acct
            known_facts["amount_minor"] = str(amount_minor)
            checklist = [
                {
                    "id": "req_transfer",
                    "description": (
                        f"Transfer {_format_dollars(amount_minor)} between own accounts "
                        f"{from_acct} and {to_acct}"
                    ),
                    "status": "open",
                }
            ]
            search_query = "internal transfer between own accounts policy"
        else:
            existing_checklist = context.get("checklist")
            checklist = (
                existing_checklist
                if isinstance(existing_checklist, list) and existing_checklist
                else [
                    {
                        "id": "req_general",
                        "description": "Help customer with banking request",
                        "status": "open",
                    }
                ]
            )
            search_query = ""

        return {
            "checklist": checklist,
            "known_facts": known_facts,
            "confirmations": {},
            "search_query": search_query,
        }

    def _build_decide_reply(self, context: dict[str, Any]) -> dict[str, Any]:
        latest_text = _extract_latest_user_text(context)
        known_facts = context.get("known_facts")
        facts = known_facts if isinstance(known_facts, dict) else {}
        intent = str(facts.get("intent") or _detect_intent(latest_text))
        observed = _observed_tools(context)

        if intent == "handover":
            evidence_ids = _pick_evidence_id(context, "pol_handover_001")
            return {
                "kind": "handover",
                "reason_code": "customer_requested_handover",
                "summary": (
                    f"Customer requested a human specialist. Message: {latest_text[:240]}"
                    if latest_text.strip()
                    else "Customer requested a human specialist."
                ),
                "customer_message": (
                    "I am connecting you with a specialist colleague who can assist further."
                ),
                "evidence_ids": evidence_ids,
            }

        if intent == "dispute":
            acct_id = str(facts.get("account_id") or "acct_001")
            txn_id = str(facts.get("transaction_id") or "txn_002")
            evidence_ids = _pick_evidence_id(context, "pol_dispute_001")
            if "list_transactions" not in observed:
                return {
                    "kind": "tool_request",
                    "tool_name": "list_transactions",
                    "arguments": {"account_id": acct_id, "limit": 20},
                    "evidence_ids": evidence_ids,
                    "rationale": "Review recent account transactions before proposing a dispute.",
                }
            return {
                "kind": "tool_request",
                "tool_name": "file_dispute",
                "arguments": {
                    "transaction_id": txn_id,
                    "reason": "Customer reported an unauthorized charge.",
                },
                "evidence_ids": evidence_ids,
                "rationale": f"Propose dispute for transaction {txn_id} after review.",
            }

        if intent == "fee_refund":
            acct_id = str(facts.get("account_id") or "acct_001")
            raw_amount = facts.get("amount_minor")
            amount_minor = (
                int(raw_amount)
                if isinstance(raw_amount, str) and raw_amount.isdigit() and int(raw_amount) > 0
                else _extract_minor_amount(latest_text, default_minor=3500)
            )
            evidence_ids = _pick_evidence_id(context, "pol_fee_001")
            if "get_customer_accounts" not in observed:
                return {
                    "kind": "tool_request",
                    "tool_name": "get_customer_accounts",
                    "arguments": {},
                    "evidence_ids": evidence_ids,
                    "rationale": "Verify customer account details before proposing a fee refund.",
                }
            return {
                "kind": "tool_request",
                "tool_name": "issue_fee_refund",
                "arguments": {
                    "account_id": acct_id,
                    "amount_minor": amount_minor,
                    "reason": "Customer requested a fee refund.",
                },
                "evidence_ids": evidence_ids,
                "rationale": (
                    f"Propose fee refund of {_format_dollars(amount_minor)} to {acct_id}."
                ),
            }

        if intent == "freeze_card":
            card_id = str(facts.get("card_id") or "card_001")
            evidence_ids = _pick_evidence_id(context, "pol_card_001")
            if "get_cards" not in observed:
                return {
                    "kind": "tool_request",
                    "tool_name": "get_cards",
                    "arguments": {},
                    "evidence_ids": evidence_ids,
                    "rationale": "Check card status before proposing a card freeze.",
                }
            return {
                "kind": "tool_request",
                "tool_name": "freeze_card",
                "arguments": {
                    "card_id": card_id,
                    "reason": "Card reported lost or compromised by customer.",
                },
                "evidence_ids": evidence_ids,
                "rationale": f"Propose freezing card {card_id} for account protection.",
            }

        if intent == "transfer":
            from_acct = str(facts.get("from_account_id") or "acct_001")
            to_acct = str(facts.get("to_account_id") or "acct_002")
            raw_amount = facts.get("amount_minor")
            amount_minor = (
                int(raw_amount)
                if isinstance(raw_amount, str) and raw_amount.isdigit() and int(raw_amount) > 0
                else _extract_minor_amount(latest_text, default_minor=5000)
            )
            evidence_ids = _pick_evidence_id(context, "pol_transfer_001")
            if "get_customer_accounts" not in observed:
                return {
                    "kind": "tool_request",
                    "tool_name": "get_customer_accounts",
                    "arguments": {},
                    "evidence_ids": evidence_ids,
                    "rationale": "Check account balances before proposing a transfer.",
                }
            return {
                "kind": "tool_request",
                "tool_name": "transfer_between_own_accounts",
                "arguments": {
                    "from_account_id": from_acct,
                    "to_account_id": to_acct,
                    "amount_minor": amount_minor,
                },
                "evidence_ids": evidence_ids,
                "rationale": (
                    f"Propose transfer of {_format_dollars(amount_minor)} "
                    f"from {from_acct} to {to_acct}."
                ),
            }

        return {
            "kind": "reply",
            "message": (
                "I can help you dispute an unauthorized charge, request a fee refund, "
                "freeze a lost or stolen card, transfer funds between your accounts, "
                "or connect you with a human specialist. How would you like to proceed?"
            ),
            "evidence_ids": [],
        }

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        system_text = messages[0].content if messages else ""
        user_text = messages[1].content if len(messages) > 1 else "{}"
        try:
            context = json.loads(user_text)
        except json.JSONDecodeError:
            context = {}
        if not isinstance(context, dict):
            context = {}

        is_understand = (
            "extract and update structured case state" in system_text.lower()
            or ("search_query" in (response_schema or {}).get("properties", {}))
        )
        payload = (
            self._build_understand_reply(context)
            if is_understand
            else self._build_decide_reply(context)
        )
        return ModelResponse(
            content=json.dumps(payload, separators=(",", ":")),
            usage=ModelUsage(prompt_tokens=0, completion_tokens=0, cost_usd=0.0),
            model=self._model_name,
            latency_ms=0.1,
        )
