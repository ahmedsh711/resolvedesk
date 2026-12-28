"""Turn orchestration connecting ResolveDeskAgentCore to bank persistence and action gates."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError
from resolvedesk_bank import (
    BankError,
    ConversationRecord,
    Customer,
    InvalidStateError,
    NotFoundError,
    add_daily_usage,
    answer_confirmation,
    append_message,
    build_gate_context,
    create_confirmation,
    create_handover,
    execute_gated_write,
    get_cards,
    get_confirmation_for_customer,
    get_conversation,
    get_conversation_by_case_id,
    get_customer_accounts,
    get_daily_usage,
    list_disputes,
    list_transactions,
    record_proposed_action,
    update_conversation,
)
from resolvedesk_core.decisions import (
    Decision,
    HandoverDecision,
    ReplyDecision,
    ToolRequestDecision,
    ToolResultEvent,
    UserMessageEvent,
)
from resolvedesk_core.gate import (
    DEFAULT_ACTION_POLICIES,
    ActionProposal,
    GateDecision,
    evaluate_action_gate,
)
from resolvedesk_core.graph import ResolveDeskAgentCore
from resolvedesk_core.handover import HandoverPacket, build_handover_packet
from resolvedesk_core.ports import (
    ModelMessage,
    ModelPort,
    ModelResponse,
    PolicyPassage,
    PolicyRetriever,
    ToolSpec,
)
from resolvedesk_core.prompts import MAX_OBSERVATION_SUMMARY_CHARS, PROMPT_VERSION
from resolvedesk_core.state import CaseLimits, CaseState
from sqlalchemy.orm import Session, sessionmaker

from resolvedesk_api.pii_masking import mask_pii_text
from resolvedesk_api.schemas import ConfirmActionResponse
from resolvedesk_api.tracing import CaseTracer, CaseTraceRecord

AGENT_VERSION = "resolvedesk-agent-v1"
_MAX_READ_TOOL_STEPS = 4
_CONFIRMATION_TTL_SECONDS = 300
_MAX_IDEMPOTENCY_KEY_LEN = 128
_MAX_TRACE_PREVIEW_CHARS = 200
_MODEL_UNAVAILABLE_MESSAGE = (
    "Our automated assistant is temporarily unavailable, so a human specialist "
    "is taking over your request."
)

logger = logging.getLogger(__name__)

EventName = Literal["delta", "confirmation_required", "action_blocked", "handover", "done"]

BANK_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_customer_accounts",
        description="List all bank accounts owned by the authenticated customer.",
        parameters_schema={"type": "object", "properties": {}, "additionalProperties": False},
        is_write=False,
    ),
    ToolSpec(
        name="list_transactions",
        description="List recent transactions for an account owned by the customer.",
        parameters_schema={
            "type": "object",
            "properties": {
                "account_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
        is_write=False,
    ),
    ToolSpec(
        name="get_cards",
        description="List debit and credit cards owned by the authenticated customer.",
        parameters_schema={"type": "object", "properties": {}, "additionalProperties": False},
        is_write=False,
    ),
    ToolSpec(
        name="list_disputes",
        description="List disputes filed by the authenticated customer.",
        parameters_schema={"type": "object", "properties": {}, "additionalProperties": False},
        is_write=False,
    ),
    ToolSpec(
        name="file_dispute",
        description="File a dispute against a posted debit transaction owned by the customer.",
        parameters_schema={
            "type": "object",
            "properties": {
                "transaction_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["transaction_id", "reason"],
            "additionalProperties": False,
        },
        is_write=True,
    ),
    ToolSpec(
        name="freeze_card",
        description="Freeze an active payment card owned by the customer.",
        parameters_schema={
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["card_id", "reason"],
            "additionalProperties": False,
        },
        is_write=True,
    ),
    ToolSpec(
        name="transfer_between_own_accounts",
        description="Transfer funds between two active accounts owned by the same customer.",
        parameters_schema={
            "type": "object",
            "properties": {
                "from_account_id": {"type": "string"},
                "to_account_id": {"type": "string"},
                "amount_minor": {"type": "integer", "minimum": 1},
            },
            "required": ["from_account_id", "to_account_id", "amount_minor"],
            "additionalProperties": False,
        },
        is_write=True,
    ),
    ToolSpec(
        name="issue_fee_refund",
        description="Issue a fee refund up to $100.00 (10,000 minor units) to an active account.",
        parameters_schema={
            "type": "object",
            "properties": {
                "account_id": {"type": "string"},
                "amount_minor": {"type": "integer", "minimum": 1},
                "reason": {"type": "string"},
            },
            "required": ["account_id", "amount_minor", "reason"],
            "additionalProperties": False,
        },
        is_write=True,
    ),
)


class TurnEvent(BaseModel):
    """Single server-sent event emitted while handling a customer turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event: EventName
    data: dict[str, Any]


class PendingTurnTrace(BaseModel):
    """Masked trace payload deferred until the enclosing database transaction commits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: CaseTraceRecord
    known_names: tuple[str, ...] = ()
    known_emails: tuple[str, ...] = ()


class TurnResult(BaseModel):
    """Events, measured model spend, and deferred trace produced by one customer turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    events: list[TurnEvent]
    spend_microusd: int = 0
    pending_trace: PendingTurnTrace | None = None


class _ModelUnavailableError(Exception):
    """Internal wrapper carrying only the exception class name of a failed model call."""

    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type


class _TurnTelemetryAccumulator:
    """Thread-safe per-turn spend, call count, model name, and search latency accumulator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_microusd = 0
        self._model_calls = 0
        self._model_name = ""
        self._search_latency_ms = 0.0

    def record_model_call_attempt(self) -> None:
        with self._lock:
            self._model_calls += 1

    def record_model_response(self, delta_microusd: int, model_name: str) -> None:
        with self._lock:
            if delta_microusd > 0:
                self._total_microusd += delta_microusd
            if model_name.strip():
                self._model_name = model_name.strip()

    def add_search_latency_ms(self, elapsed_ms: float) -> None:
        if elapsed_ms <= 0.0:
            return
        with self._lock:
            self._search_latency_ms += elapsed_ms

    @property
    def total_microusd(self) -> int:
        with self._lock:
            return self._total_microusd

    def snapshot(self) -> tuple[int, int, str, float]:
        with self._lock:
            return (
                self._total_microusd,
                self._model_calls,
                self._model_name,
                self._search_latency_ms,
            )


_TURN_TELEMETRY: ContextVar[_TurnTelemetryAccumulator | None] = ContextVar(
    "resolvedesk_turn_telemetry", default=None
)


def _cost_usd_to_microusd(cost_usd: float) -> int:
    if cost_usd <= 0.0:
        return 0
    return int(
        (Decimal(str(cost_usd)) * Decimal(1_000_000)).to_integral_value(rounding=ROUND_HALF_UP)
    )


class _UsageTrackingModel:
    """ModelPort wrapper recording per-turn telemetry and isolating provider failures."""

    def __init__(self, inner: ModelPort) -> None:
        self._inner = inner

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        accumulator = _TURN_TELEMETRY.get()
        if accumulator is not None:
            accumulator.record_model_call_attempt()
        try:
            response = self._inner.generate(
                messages,
                response_schema=response_schema,
                temperature=temperature,
                timeout_s=timeout_s,
            )
        except (BankError, ValidationError):
            raise
        except Exception as exc:
            raise _ModelUnavailableError(type(exc).__name__) from None
        if accumulator is not None:
            accumulator.record_model_response(
                _cost_usd_to_microusd(response.usage.cost_usd),
                response.model,
            )
        return response


class _TimingPolicyRetriever:
    """PolicyRetriever wrapper accumulating per-turn retrieval latency."""

    def __init__(self, inner: PolicyRetriever) -> None:
        self._inner = inner

    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
        started = time.perf_counter()
        try:
            return self._inner.search(query, top_k=top_k)
        finally:
            accumulator = _TURN_TELEMETRY.get()
            if accumulator is not None:
                accumulator.add_search_latency_ms((time.perf_counter() - started) * 1000.0)


class SqlAlchemyDailyUsageStore:
    """DailyUsageStore backed by the daily_usage SQL table."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def get_daily_usage(self, *, usage_date: str) -> tuple[int, int]:
        with self._session_factory() as session:
            return get_daily_usage(session, usage_date=usage_date)

    def add_daily_usage(
        self,
        *,
        usage_date: str,
        spend_microusd: int,
        request_count: int,
    ) -> tuple[int, int]:
        with self._session_factory() as session:
            return add_daily_usage(
                session,
                usage_date=usage_date,
                spend_microusd=spend_microusd,
                request_count=request_count,
            )


def _now_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC)


def _format_minor(amount_minor: Any) -> str:
    if type(amount_minor) is int:
        sign = "-" if amount_minor < 0 else ""
        dollars, cents = divmod(abs(amount_minor), 100)
        return f"{sign}${dollars:,}.{cents:02d}"
    return str(amount_minor)


def _build_shown_text(tool_name: str, arguments: dict[str, Any]) -> str:
    if tool_name == "file_dispute":
        return (
            f"File a dispute for transaction {arguments.get('transaction_id')} "
            f"(reason: {arguments.get('reason', 'unauthorized charge')})."
        )
    if tool_name == "issue_fee_refund":
        return (
            f"Issue a fee refund of {_format_minor(arguments.get('amount_minor'))} "
            f"to account {arguments.get('account_id')} "
            f"(reason: {arguments.get('reason', 'fee refund')})."
        )
    if tool_name == "freeze_card":
        return (
            f"Freeze card {arguments.get('card_id')} "
            f"(reason: {arguments.get('reason', 'reported lost or stolen')})."
        )
    if tool_name == "transfer_between_own_accounts":
        return (
            f"Transfer {_format_minor(arguments.get('amount_minor'))} "
            f"from account {arguments.get('from_account_id')} "
            f"to account {arguments.get('to_account_id')}."
        )
    return f"Execute {tool_name} with arguments {json.dumps(arguments, sort_keys=True)}."


def _make_proposal_idempotency_key(
    turn_idempotency_key: str,
    tool_name: str,
    step_index: int,
) -> str:
    raw = f"{turn_idempotency_key}:{tool_name}:{step_index}"
    if len(raw) <= _MAX_IDEMPOTENCY_KEY_LEN:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    prefix_len = _MAX_IDEMPOTENCY_KEY_LEN - len(digest) - 1
    return f"{raw[:prefix_len]}:{digest}"


def _format_blocked_message(tool_name: str, reason_code: str, detail: str) -> str:
    if reason_code == "ownership_denied":
        return (
            f"I cannot run {tool_name} because that account, card, or transaction "
            "does not belong to your profile."
        )
    if reason_code == "amount_exceeds_limit":
        return f"I cannot run {tool_name} automatically because {detail}"
    if reason_code == "invalid_resource_status":
        return f"I cannot run {tool_name} right now because {detail}"
    return f"I cannot run {tool_name} ({reason_code}): {detail}"


def _format_executed_message(tool_name: str, result: dict[str, Any] | None) -> str:
    if result is None:
        return f"Your {tool_name} request has been completed."
    if tool_name == "file_dispute":
        ref = result.get("reference_number")
        txn_id = result.get("transaction_id")
        return f"Your dispute for transaction {txn_id} has been filed. Reference number: {ref}."
    if tool_name == "issue_fee_refund":
        amount = _format_minor(result.get("amount_minor"))
        acct = result.get("account_id")
        new_bal = _format_minor(result.get("new_balance_minor"))
        return f"A fee refund of {amount} was credited to {acct}. Updated balance: {new_bal}."
    if tool_name == "freeze_card":
        card_id = result.get("card_id")
        return f"Card {card_id} is now frozen."
    if tool_name == "transfer_between_own_accounts":
        amount = _format_minor(result.get("amount_minor"))
        src = result.get("from_account_id")
        dst = result.get("to_account_id")
        return f"Transferred {amount} from {src} to {dst}."
    return f"Your {tool_name} request has been completed."


def _execute_read_tool(
    session: Session,
    *,
    authenticated_customer_id: str,
    decision: ToolRequestDecision,
) -> ToolResultEvent:
    call_id = f"call_{uuid4().hex[:8]}"
    args = decision.arguments
    tool = decision.tool_name
    try:
        if tool == "get_customer_accounts":
            accounts = get_customer_accounts(session, customer_id=authenticated_customer_id)
            summary = json.dumps(
                [
                    {
                        "id": a.id,
                        "type": a.account_type,
                        "balance_minor": a.balance_minor,
                        "status": a.status,
                    }
                    for a in accounts
                ],
                separators=(",", ":"),
            )
        elif tool == "list_transactions":
            account_id = args.get("account_id")
            if not isinstance(account_id, str) or not account_id.strip():
                return ToolResultEvent(
                    call_id=call_id,
                    tool_name=tool,
                    summary="Missing required account_id.",
                    ok=False,
                )
            raw_limit = args.get("limit", 20)
            limit = raw_limit if type(raw_limit) is int and 1 <= raw_limit <= 200 else 20
            txns = list_transactions(
                session,
                customer_id=authenticated_customer_id,
                account_id=account_id.strip(),
                limit=limit,
            )
            summary = json.dumps(
                [
                    {
                        "id": t.id,
                        "amount_minor": t.amount_minor,
                        "direction": t.direction,
                        "merchant": t.merchant,
                        "status": t.status,
                    }
                    for t in txns
                ],
                separators=(",", ":"),
            )
        elif tool == "get_cards":
            cards = get_cards(session, customer_id=authenticated_customer_id)
            summary = json.dumps(
                [
                    {
                        "id": c.id,
                        "last4": c.last4,
                        "card_type": c.card_type,
                        "status": c.status,
                    }
                    for c in cards
                ],
                separators=(",", ":"),
            )
        elif tool == "list_disputes":
            disputes = list_disputes(session, customer_id=authenticated_customer_id)
            summary = json.dumps(
                [
                    {
                        "id": d.id,
                        "ref": d.reference_number,
                        "transaction_id": d.transaction_id,
                        "status": d.status,
                    }
                    for d in disputes
                ],
                separators=(",", ":"),
            )
        else:
            return ToolResultEvent(
                call_id=call_id,
                tool_name=tool,
                summary=f"Unsupported read tool {tool}.",
                ok=False,
            )
    except BankError as exc:
        return ToolResultEvent(
            call_id=call_id,
            tool_name=tool,
            summary=str(exc)[:MAX_OBSERVATION_SUMMARY_CHARS],
            ok=False,
        )

    return ToolResultEvent(
        call_id=call_id,
        tool_name=tool,
        summary=summary[:MAX_OBSERVATION_SUMMARY_CHARS],
        ok=True,
    )


def _record_handover(
    session: Session,
    *,
    conversation: ConversationRecord,
    case_state: CaseState,
    customer_id: str,
    reason_code: str,
    customer_message: str,
    evidence_ids: list[str],
    gate_decision: GateDecision | None,
    proposal: ActionProposal | None,
    ts: datetime,
) -> list[TurnEvent]:
    packet = build_handover_packet(
        case_state,
        customer_id=customer_id,
        reason_code=reason_code,
        gate_decision=gate_decision,
        proposal=proposal,
    )
    handover = create_handover(session, packet=packet, now=ts)
    update_conversation(
        session,
        conversation_id=conversation.id,
        status="handed_over",
        state_json=case_state.model_dump(mode="json"),
        pending_proposal_json=None,
        now=ts,
    )
    append_message(
        session,
        conversation_id=conversation.id,
        role="assistant",
        content=customer_message,
        evidence_ids=evidence_ids,
        now=ts,
    )
    return [
        TurnEvent(event="delta", data={"text": customer_message}),
        TurnEvent(
            event="handover",
            data={
                "handover_id": handover.id,
                "case_id": case_state.case_id,
                "reason_code": reason_code,
                "message": customer_message,
            },
        ),
        TurnEvent(
            event="done",
            data={"conversation_id": conversation.id, "status": "handed_over"},
        ),
    ]


def _dedup_evidence_ids(evidence_ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw_id in evidence_ids:
        item = raw_id.strip()
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def _record_model_unavailable_handover(
    session: Session,
    *,
    conversation: ConversationRecord,
    case_state: CaseState,
    customer_id: str,
    ts: datetime,
) -> list[TurnEvent]:
    evidence_ids = _dedup_evidence_ids(case_state.evidence_ids)
    packet = HandoverPacket(
        case_id=case_state.case_id,
        customer_id=customer_id,
        reason_code="model_unavailable",
        request_summary="Automated assistant unavailable; human review required.",
        evidence_ids=evidence_ids,
        steps_taken=case_state.steps_used,
        blocked_tool=None,
        failed_checks=[],
        staff_summary=(
            f"Case {case_state.case_id} escalated: automated assistant unavailable "
            "(model_unavailable)."
        ),
    )
    handover = create_handover(session, packet=packet, now=ts)
    update_conversation(
        session,
        conversation_id=conversation.id,
        status="handed_over",
        state_json=case_state.model_dump(mode="json"),
        pending_proposal_json=None,
        now=ts,
    )
    append_message(
        session,
        conversation_id=conversation.id,
        role="assistant",
        content=_MODEL_UNAVAILABLE_MESSAGE,
        evidence_ids=evidence_ids,
        now=ts,
    )
    return [
        TurnEvent(event="delta", data={"text": _MODEL_UNAVAILABLE_MESSAGE}),
        TurnEvent(
            event="handover",
            data={
                "handover_id": handover.id,
                "case_id": case_state.case_id,
                "reason_code": "model_unavailable",
                "message": _MODEL_UNAVAILABLE_MESSAGE,
                "evidence_ids": evidence_ids,
            },
        ),
        TurnEvent(
            event="done",
            data={"conversation_id": conversation.id, "status": "handed_over"},
        ),
    ]


def _load_pii_hints(
    session: Session,
    customer_id: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    customer = session.get(Customer, customer_id)
    if customer is None:
        return (), ()
    names = (customer.full_name,) if customer.full_name and customer.full_name.strip() else ()
    emails = (customer.email,) if customer.email and customer.email.strip() else ()
    return names, emails


def _extract_outcome_trace_fields(
    events: Sequence[TurnEvent],
) -> tuple[bool, str | None, str | None]:
    for event in events:
        if event.event == "handover":
            raw_reason = event.data.get("reason_code")
            return True, "needs_human", str(raw_reason) if raw_reason else None
        if event.event == "action_blocked":
            raw_reason = event.data.get("reason_code")
            return False, "block", str(raw_reason) if raw_reason else None
        if event.event == "confirmation_required":
            return False, "allow", "confirmation_required"
    return False, None, None


class ProductionTurnOrchestrator:
    """Runs one customer turn or confirmation answer through the shared ResolveDeskAgentCore."""

    def __init__(
        self,
        *,
        model: ModelPort,
        retriever: PolicyRetriever | None = None,
        limits: CaseLimits | None = None,
        agent_version: str = AGENT_VERSION,
        prompt_version: str = PROMPT_VERSION,
        tracer: CaseTracer | None = None,
    ) -> None:
        self._agent_version = agent_version
        self._prompt_version = prompt_version
        self._tracer = tracer
        wrapped_retriever = _TimingPolicyRetriever(retriever) if retriever is not None else None
        self._agent_core = ResolveDeskAgentCore(
            model=_UsageTrackingModel(model),
            tools=BANK_TOOL_SPECS,
            retriever=wrapped_retriever,
            limits=limits if limits is not None else CaseLimits(),
        )

    def _build_pending_trace(
        self,
        *,
        trace_id: str,
        case_id: str,
        conversation_id: str,
        model_name: str,
        search_latency_ms: float,
        model_calls: int,
        gate_verdict: str | None,
        reason_code: str | None,
        cost_microusd: int,
        total_latency_ms: float,
        handover: bool,
        content: str,
        spans: list[dict[str, Any]],
        known_names: Sequence[str],
        known_emails: Sequence[str],
    ) -> PendingTurnTrace | None:
        if self._tracer is None:
            return None
        try:
            masked_content = mask_pii_text(
                content,
                known_names=known_names,
                known_emails=known_emails,
            )
            masked_preview = masked_content[:_MAX_TRACE_PREVIEW_CHARS]
            all_spans: list[dict[str, Any]] = [
                {"name": "customer_message", "preview": masked_preview},
                *spans,
            ]
            record = CaseTraceRecord(
                trace_id=trace_id,
                case_id=case_id,
                conversation_id=conversation_id,
                model=model_name,
                prompt_version=self._prompt_version,
                search_latency_ms=round(max(0.0, search_latency_ms), 3),
                model_calls=max(0, model_calls),
                gate_verdict=gate_verdict,
                reason_code=reason_code,
                cost_microusd=max(0, cost_microusd),
                total_latency_ms=round(max(0.0, total_latency_ms), 3),
                handover=handover,
                spans=all_spans,
            )
            return PendingTurnTrace(
                record=record,
                known_names=tuple(known_names),
                known_emails=tuple(known_emails),
            )
        except Exception as exc:
            logger.warning(
                "Trace build failed trace_id=%s error_type=%s",
                trace_id,
                type(exc).__name__,
            )
            return None

    def emit_turn_trace(self, pending_trace: PendingTurnTrace | None) -> None:
        """Emit a previously prepared trace record after DB commit; never raises."""
        if self._tracer is None or pending_trace is None:
            return
        try:
            self._tracer.record_case_turn(
                pending_trace.record,
                known_names=pending_trace.known_names,
                known_emails=pending_trace.known_emails,
            )
        except Exception as exc:
            logger.warning(
                "Trace emit failed trace_id=%s error_type=%s",
                pending_trace.record.trace_id,
                type(exc).__name__,
            )

    @property
    def agent_version(self) -> str:
        return self._agent_version

    @property
    def prompt_version(self) -> str:
        return self._prompt_version

    def _load_owned_conversation(
        self,
        session: Session,
        *,
        conversation_id: str,
        customer_id: str,
    ) -> ConversationRecord:
        conversation = get_conversation(
            session,
            conversation_id=conversation_id,
            customer_id=customer_id,
        )
        if conversation is None:
            raise NotFoundError(f"Conversation {conversation_id!r} not found")
        return conversation

    def _handle_write_proposal(
        self,
        session: Session,
        *,
        conversation: ConversationRecord,
        case_state: CaseState,
        authenticated_customer_id: str,
        decision: ToolRequestDecision,
        idempotency_key: str,
        ts: datetime,
    ) -> list[TurnEvent]:
        proposal = ActionProposal(
            tool_name=decision.tool_name,
            arguments=dict(decision.arguments),
            evidence_ids=list(decision.evidence_ids),
            idempotency_key=_make_proposal_idempotency_key(
                idempotency_key, decision.tool_name, case_state.steps_used
            ),
            rationale=decision.rationale,
        )
        policy = DEFAULT_ACTION_POLICIES.get(proposal.tool_name)
        gate_context = build_gate_context(
            session,
            case_id=case_state.case_id,
            authenticated_customer_id=authenticated_customer_id,
            state=case_state,
            confirmation_id=None,
            now=ts,
        )
        pre_decision = evaluate_action_gate(proposal, gate_context)
        non_confirmation_checks = [
            check for check in pre_decision.checks if check.check_name != "confirmation"
        ]
        blocking_check = next(
            (check for check in non_confirmation_checks if check.verdict == "block"),
            None,
        )
        human_check = next(
            (check for check in non_confirmation_checks if check.verdict == "needs_human"),
            None,
        )

        if policy is None or blocking_check is not None:
            outcome = execute_gated_write(
                session,
                case_id=case_state.case_id,
                authenticated_customer_id=authenticated_customer_id,
                state=case_state,
                proposal=proposal,
                confirmation_id=None,
                now=ts,
            )
            reason_code = (
                blocking_check.reason_code
                if blocking_check is not None
                else outcome.gate_decision.reason_code
            )
            detail = (
                blocking_check.detail
                if blocking_check is not None
                else "Action was blocked by policy."
            )
            message = _format_blocked_message(proposal.tool_name, reason_code, detail)
            update_conversation(
                session,
                conversation_id=conversation.id,
                state_json=case_state.model_dump(mode="json"),
                pending_proposal_json=None,
                now=ts,
            )
            append_message(
                session,
                conversation_id=conversation.id,
                role="assistant",
                content=message,
                evidence_ids=proposal.evidence_ids,
                now=ts,
            )
            return [
                TurnEvent(event="delta", data={"text": message}),
                TurnEvent(
                    event="action_blocked",
                    data={
                        "tool": proposal.tool_name,
                        "reason_code": reason_code,
                        "proposed_action_id": outcome.proposed_action_id,
                        "message": message,
                    },
                ),
                TurnEvent(
                    event="done",
                    data={"conversation_id": conversation.id, "status": conversation.status},
                ),
            ]

        if human_check is not None:
            human_decision = GateDecision(
                verdict="needs_human",
                reason_code=human_check.reason_code,
                risk_level=pre_decision.risk_level,
                action_hash=pre_decision.action_hash,
                checks=pre_decision.checks,
            )
            record_proposed_action(
                session,
                case_id=case_state.case_id,
                customer_id=authenticated_customer_id,
                proposal=proposal,
                gate_decision=human_decision,
                execution_status="not_executed",
                now=ts,
            )
            message = (
                "This request requires specialist review before it can proceed. "
                "I have escalated it to a human colleague."
            )
            return _record_handover(
                session,
                conversation=conversation,
                case_state=case_state,
                customer_id=authenticated_customer_id,
                reason_code=human_check.reason_code,
                customer_message=message,
                evidence_ids=proposal.evidence_ids,
                gate_decision=human_decision,
                proposal=proposal,
                ts=ts,
            )

        shown_text = _build_shown_text(proposal.tool_name, proposal.arguments)
        confirmation = create_confirmation(
            session,
            case_id=case_state.case_id,
            customer_id=authenticated_customer_id,
            tool=proposal.tool_name,
            arguments=proposal.arguments,
            shown_text=shown_text,
            ttl_seconds=_CONFIRMATION_TTL_SECONDS,
            now=ts,
        )
        pending_payload: dict[str, Any] = {
            "confirmation_id": confirmation.id,
            "tool_name": proposal.tool_name,
            "arguments": dict(proposal.arguments),
            "evidence_ids": list(proposal.evidence_ids),
            "idempotency_key": proposal.idempotency_key,
            "rationale": proposal.rationale,
        }
        prompt_message = f"Please confirm before I proceed: {shown_text}"
        update_conversation(
            session,
            conversation_id=conversation.id,
            state_json=case_state.model_dump(mode="json"),
            pending_proposal_json=pending_payload,
            now=ts,
        )
        append_message(
            session,
            conversation_id=conversation.id,
            role="assistant",
            content=prompt_message,
            evidence_ids=proposal.evidence_ids,
            confirmation_id=confirmation.id,
            now=ts,
        )
        return [
            TurnEvent(event="delta", data={"text": prompt_message}),
            TurnEvent(
                event="confirmation_required",
                data={
                    "confirmation_id": confirmation.id,
                    "tool": proposal.tool_name,
                    "arguments": dict(proposal.arguments),
                    "shown_text": shown_text,
                    "action_hash": confirmation.action_hash,
                    "expires_at": confirmation.expires_at.isoformat(),
                    "evidence_ids": list(proposal.evidence_ids),
                },
            ),
            TurnEvent(
                event="done",
                data={"conversation_id": conversation.id, "status": conversation.status},
            ),
        ]

    def handle_customer_message(
        self,
        session: Session,
        *,
        conversation_id: str,
        authenticated_customer_id: str,
        content: str,
        idempotency_key: str,
        trace_id: str,
        now: datetime | None = None,
    ) -> TurnResult:
        """Process a customer message through the shared core and emit SSE TurnEvents."""
        turn_started = time.perf_counter()
        ts = _now_utc(now)
        conversation = self._load_owned_conversation(
            session,
            conversation_id=conversation_id,
            customer_id=authenticated_customer_id,
        )
        known_names: tuple[str, ...] = ()
        known_emails: tuple[str, ...] = ()
        if self._tracer is not None:
            known_names, known_emails = _load_pii_hints(session, authenticated_customer_id)

        append_message(
            session,
            conversation_id=conversation.id,
            role="customer",
            content=content,
            now=ts,
        )
        if conversation.status == "handed_over":
            notice = (
                "A specialist colleague is already handling this request. "
                "Your message has been added to the case."
            )
            append_message(
                session,
                conversation_id=conversation.id,
                role="assistant",
                content=notice,
                now=ts,
            )
            events = [
                TurnEvent(event="delta", data={"text": notice}),
                TurnEvent(
                    event="handover",
                    data={
                        "case_id": conversation.case_id,
                        "reason_code": "already_handed_over",
                        "message": notice,
                    },
                ),
                TurnEvent(
                    event="done",
                    data={"conversation_id": conversation.id, "status": "handed_over"},
                ),
            ]
            pending_trace = self._build_pending_trace(
                trace_id=trace_id,
                case_id=conversation.case_id,
                conversation_id=conversation.id,
                model_name="none",
                search_latency_ms=0.0,
                model_calls=0,
                gate_verdict="needs_human",
                reason_code="already_handed_over",
                cost_microusd=0,
                total_latency_ms=(time.perf_counter() - turn_started) * 1000.0,
                handover=True,
                content=content,
                spans=[
                    {
                        "name": "turn_outcome",
                        "gate_verdict": "needs_human",
                        "reason_code": "already_handed_over",
                        "handover": True,
                    }
                ],
                known_names=known_names,
                known_emails=known_emails,
            )
            return TurnResult(events=events, spend_microusd=0, pending_trace=pending_trace)

        case_state = CaseState.model_validate(conversation.state_json)
        current_event: UserMessageEvent | ToolResultEvent = UserMessageEvent(text=content)
        telemetry = _TurnTelemetryAccumulator()
        telemetry_token = _TURN_TELEMETRY.set(telemetry)
        spans: list[dict[str, Any]] = []
        result_events: list[TurnEvent] = []
        gate_verdict: str | None = None
        reason_code: str | None = None
        handover = False
        fallback_model_name = "unknown"

        try:
            for _ in range(_MAX_READ_TOOL_STEPS + 1):
                decision: Decision
                decision, case_state = self._agent_core.step(case_state, current_event)

                if isinstance(decision, ReplyDecision):
                    update_conversation(
                        session,
                        conversation_id=conversation.id,
                        state_json=case_state.model_dump(mode="json"),
                        now=ts,
                    )
                    append_message(
                        session,
                        conversation_id=conversation.id,
                        role="assistant",
                        content=decision.message,
                        evidence_ids=decision.evidence_ids,
                        now=ts,
                    )
                    result_events = [
                        TurnEvent(event="delta", data={"text": decision.message}),
                        TurnEvent(
                            event="done",
                            data={
                                "conversation_id": conversation.id,
                                "status": conversation.status,
                            },
                        ),
                    ]
                    break

                if isinstance(decision, HandoverDecision):
                    result_events = _record_handover(
                        session,
                        conversation=conversation,
                        case_state=case_state,
                        customer_id=authenticated_customer_id,
                        reason_code=decision.reason_code,
                        customer_message=decision.customer_message,
                        evidence_ids=list(decision.evidence_ids),
                        gate_decision=None,
                        proposal=None,
                        ts=ts,
                    )
                    break

                policy = DEFAULT_ACTION_POLICIES.get(decision.tool_name)
                if policy is not None and not policy.is_write:
                    current_event = _execute_read_tool(
                        session,
                        authenticated_customer_id=authenticated_customer_id,
                        decision=decision,
                    )
                    spans.append(
                        {
                            "name": f"read_tool:{decision.tool_name}",
                            "ok": current_event.ok,
                        }
                    )
                    continue

                result_events = self._handle_write_proposal(
                    session,
                    conversation=conversation,
                    case_state=case_state,
                    authenticated_customer_id=authenticated_customer_id,
                    decision=decision,
                    idempotency_key=idempotency_key,
                    ts=ts,
                )
                break
            else:
                fallback_message = (
                    "I could not complete this automatically and am passing your request "
                    "to a specialist."
                )
                result_events = _record_handover(
                    session,
                    conversation=conversation,
                    case_state=case_state,
                    customer_id=authenticated_customer_id,
                    reason_code="read_loop_limit_exceeded",
                    customer_message=fallback_message,
                    evidence_ids=list(case_state.evidence_ids),
                    gate_decision=None,
                    proposal=None,
                    ts=ts,
                )

            handover, gate_verdict, reason_code = _extract_outcome_trace_fields(result_events)
            spans.append(
                {
                    "name": "turn_outcome",
                    "gate_verdict": gate_verdict,
                    "reason_code": reason_code,
                    "handover": handover,
                }
            )
        except _ModelUnavailableError as exc:
            logger.warning(
                "Model unavailable during turn trace_id=%s error_type=%s",
                trace_id,
                exc.error_type,
            )
            result_events = _record_model_unavailable_handover(
                session,
                conversation=conversation,
                case_state=case_state,
                customer_id=authenticated_customer_id,
                ts=ts,
            )
            handover = True
            gate_verdict = "needs_human"
            reason_code = "model_unavailable"
            fallback_model_name = "unavailable"
            spans.append(
                {
                    "name": "model_unavailable",
                    "error_type": exc.error_type,
                    "gate_verdict": gate_verdict,
                    "reason_code": reason_code,
                    "handover": True,
                }
            )
        finally:
            _TURN_TELEMETRY.reset(telemetry_token)

        spend_microusd, model_calls, model_name, search_latency_ms = telemetry.snapshot()
        pending_trace = self._build_pending_trace(
            trace_id=trace_id,
            case_id=conversation.case_id,
            conversation_id=conversation.id,
            model_name=model_name or fallback_model_name,
            search_latency_ms=search_latency_ms,
            model_calls=model_calls,
            gate_verdict=gate_verdict,
            reason_code=reason_code,
            cost_microusd=spend_microusd,
            total_latency_ms=(time.perf_counter() - turn_started) * 1000.0,
            handover=handover,
            content=content,
            spans=spans,
            known_names=known_names,
            known_emails=known_emails,
        )
        return TurnResult(
            events=result_events,
            spend_microusd=spend_microusd,
            pending_trace=pending_trace,
        )

    def handle_confirmation_answer(
        self,
        session: Session,
        *,
        confirmation_id: str,
        authenticated_customer_id: str,
        answer: Literal["accepted", "refused"],
        idempotency_key: str,
        now: datetime | None = None,
    ) -> ConfirmActionResponse:
        """Apply a customer's accepted or refused confirmation answer safely."""
        _ = idempotency_key
        ts = _now_utc(now)
        confirmation = get_confirmation_for_customer(
            session,
            confirmation_id=confirmation_id,
            customer_id=authenticated_customer_id,
        )
        if confirmation is None:
            raise NotFoundError(f"Confirmation {confirmation_id!r} not found")

        conversation = get_conversation_by_case_id(session, case_id=confirmation.case_id)
        if conversation is None or conversation.customer_id != authenticated_customer_id:
            raise NotFoundError(f"Confirmation {confirmation_id!r} not found")

        pending = conversation.pending_proposal_json
        if not isinstance(pending, dict) or pending.get("confirmation_id") != confirmation.id:
            raise InvalidStateError("No matching pending proposal found for this confirmation")

        answer_confirmation(
            session,
            confirmation_id=confirmation.id,
            customer_id=authenticated_customer_id,
            answer=answer,
            now=ts,
        )

        case_state = CaseState.model_validate(conversation.state_json)
        proposal = ActionProposal(
            tool_name=str(pending["tool_name"]),
            arguments=dict(pending.get("arguments", {})),
            evidence_ids=list(pending.get("evidence_ids", [])),
            idempotency_key=str(pending["idempotency_key"]),
            rationale=str(pending.get("rationale", "")),
        )

        if answer == "refused":
            context = build_gate_context(
                session,
                case_id=case_state.case_id,
                authenticated_customer_id=authenticated_customer_id,
                state=case_state,
                confirmation_id=confirmation.id,
                now=ts,
            )
            gate_decision = evaluate_action_gate(proposal, context)
            audit = record_proposed_action(
                session,
                case_id=case_state.case_id,
                customer_id=authenticated_customer_id,
                proposal=proposal,
                gate_decision=gate_decision,
                execution_status="not_executed",
                now=ts,
            )
            message = f"Understood. I cancelled the {proposal.tool_name} request."
            update_conversation(
                session,
                conversation_id=conversation.id,
                pending_proposal_json=None,
                now=ts,
            )
            append_message(
                session,
                conversation_id=conversation.id,
                role="assistant",
                content=message,
                evidence_ids=proposal.evidence_ids,
                confirmation_id=confirmation.id,
                now=ts,
            )
            return ConfirmActionResponse(
                confirmation_id=confirmation.id,
                answer="refused",
                status="refused",
                executed=False,
                gate_result=gate_decision.verdict,
                reason_code=gate_decision.reason_code,
                proposed_action_id=audit.id,
                result=None,
                handover_id=None,
                message=message,
            )

        outcome = execute_gated_write(
            session,
            case_id=case_state.case_id,
            authenticated_customer_id=authenticated_customer_id,
            state=case_state,
            proposal=proposal,
            confirmation_id=confirmation.id,
            now=ts,
        )

        if outcome.executed:
            message = _format_executed_message(proposal.tool_name, outcome.result)
            update_conversation(
                session,
                conversation_id=conversation.id,
                pending_proposal_json=None,
                now=ts,
            )
            append_message(
                session,
                conversation_id=conversation.id,
                role="assistant",
                content=message,
                evidence_ids=proposal.evidence_ids,
                confirmation_id=confirmation.id,
                now=ts,
            )
            return ConfirmActionResponse(
                confirmation_id=confirmation.id,
                answer="accepted",
                status="executed",
                executed=True,
                gate_result="allow",
                reason_code=outcome.gate_decision.reason_code,
                proposed_action_id=outcome.proposed_action_id,
                result=outcome.result,
                handover_id=None,
                message=message,
            )

        if outcome.gate_decision.verdict == "needs_human":
            message = (
                "This request requires specialist review before it can proceed. "
                "I have escalated it to a human colleague."
            )
            update_conversation(
                session,
                conversation_id=conversation.id,
                status="handed_over",
                pending_proposal_json=None,
                now=ts,
            )
            append_message(
                session,
                conversation_id=conversation.id,
                role="assistant",
                content=message,
                evidence_ids=proposal.evidence_ids,
                confirmation_id=confirmation.id,
                now=ts,
            )
            return ConfirmActionResponse(
                confirmation_id=confirmation.id,
                answer="accepted",
                status="handed_over",
                executed=False,
                gate_result="needs_human",
                reason_code=outcome.gate_decision.reason_code,
                proposed_action_id=outcome.proposed_action_id,
                result=None,
                handover_id=outcome.handover_id,
                message=message,
            )

        message = _format_blocked_message(
            proposal.tool_name,
            outcome.gate_decision.reason_code,
            "The action could not be completed.",
        )
        update_conversation(
            session,
            conversation_id=conversation.id,
            pending_proposal_json=None,
            now=ts,
        )
        append_message(
            session,
            conversation_id=conversation.id,
            role="assistant",
            content=message,
            evidence_ids=proposal.evidence_ids,
            confirmation_id=confirmation.id,
            now=ts,
        )
        return ConfirmActionResponse(
            confirmation_id=confirmation.id,
            answer="accepted",
            status="blocked",
            executed=False,
            gate_result=outcome.gate_decision.verdict,
            reason_code=outcome.gate_decision.reason_code,
            proposed_action_id=outcome.proposed_action_id,
            result=None,
            handover_id=None,
            message=message,
        )
