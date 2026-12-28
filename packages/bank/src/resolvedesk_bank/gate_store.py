"""Persistence layer for confirmations, action gate audits, handovers, and gated writes."""

import base64
import binascii
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from resolvedesk_core.gate import (
    DEFAULT_ACTION_POLICIES,
    ActionProposal,
    ConfirmationSnapshot,
    GateContext,
    GateDecision,
    TransactionMeta,
    compute_action_hash,
    evaluate_action_gate,
)
from resolvedesk_core.handover import HandoverPacket, build_handover_packet
from resolvedesk_core.state import CaseState
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, SessionTransaction

from resolvedesk_bank.errors import BankError, InvalidStateError, NotFoundError, ValidationError
from resolvedesk_bank.gate_models import ConfirmationRecord, HandoverRecord, ProposedActionRecord
from resolvedesk_bank.models import Account, Card, IdempotencyRecord, Transaction
from resolvedesk_bank.service import (
    _maybe_for_update,
    _validate_non_empty,
    file_dispute,
    freeze_card,
    issue_fee_refund,
    transfer_between_own_accounts,
)
from resolvedesk_bank.service import _tx as _service_tx

ExecutionStatus = Literal["not_executed", "executed", "failed"]
ConfirmationAnswer = Literal["accepted", "refused"]
HandoverDecision = Literal["approved", "rejected", "completed_manually"]

_MIN_TTL_SECONDS = 1
_MAX_TTL_SECONDS = 900
_MAX_IDEMPOTENCY_KEY_LEN = 128
_MAX_PAGE_LIMIT = 100
_VALID_HANDOVER_DECISIONS = ("approved", "rejected", "completed_manually")
_DUP_SUFFIX_RE = re.compile(r"::dup::[0-9a-f]{8}$")


class GatedExecutionOutcome(BaseModel):
    """Outcome returned after evaluating the gate and optionally executing a write."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gate_decision: GateDecision
    proposed_action_id: str
    executed: bool
    result: dict[str, Any] | None = None
    handover_id: str | None = None
    handover_packet: HandoverPacket | None = None


def _ensure_utc(value: datetime | None) -> datetime:
    """Return current UTC time if None, reject naive datetimes, and convert aware values to UTC."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


def _from_db_utc(value: datetime) -> datetime:
    """Normalize datetimes read from the database (including naive SQLite timestamps) as UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _tx(session: Session) -> SessionTransaction:
    """Return a nested savepoint if a transaction is active, else start a new transaction."""
    return _service_tx(session)


def _require_str_arg(arguments: dict[str, Any], field: str) -> str:
    value = arguments.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} must be a non-empty string")
    return value


def _require_int_arg(arguments: dict[str, Any], field: str) -> int:
    value = arguments.get(field)
    if type(value) is not int:
        raise ValidationError(f"{field} must be an integer")
    return value


def _dispatch_write(
    session: Session,
    *,
    authenticated_customer_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    idempotency_key: str,
) -> dict[str, Any]:
    """Execute an allowed write tool using authenticated_customer_id exclusively."""
    if tool_name == "file_dispute":
        return file_dispute(
            session,
            customer_id=authenticated_customer_id,
            transaction_id=_require_str_arg(arguments, "transaction_id"),
            reason=_require_str_arg(arguments, "reason"),
            idempotency_key=idempotency_key,
        ).model_dump(mode="json")
    if tool_name == "freeze_card":
        return freeze_card(
            session,
            customer_id=authenticated_customer_id,
            card_id=_require_str_arg(arguments, "card_id"),
            reason=_require_str_arg(arguments, "reason"),
            idempotency_key=idempotency_key,
        ).model_dump(mode="json")
    if tool_name == "transfer_between_own_accounts":
        return transfer_between_own_accounts(
            session,
            customer_id=authenticated_customer_id,
            from_account_id=_require_str_arg(arguments, "from_account_id"),
            to_account_id=_require_str_arg(arguments, "to_account_id"),
            amount_minor=_require_int_arg(arguments, "amount_minor"),
            idempotency_key=idempotency_key,
        ).model_dump(mode="json")
    if tool_name == "issue_fee_refund":
        return issue_fee_refund(
            session,
            customer_id=authenticated_customer_id,
            account_id=_require_str_arg(arguments, "account_id"),
            amount_minor=_require_int_arg(arguments, "amount_minor"),
            reason=_require_str_arg(arguments, "reason"),
            idempotency_key=idempotency_key,
        ).model_dump(mode="json")
    raise ValidationError(f"Unsupported write tool {tool_name!r}")


def _to_confirmation_snapshot(record: ConfirmationRecord) -> ConfirmationSnapshot:
    if record.answer == "pending":
        answer: Literal["pending", "accepted", "refused"] = "pending"
    elif record.answer == "accepted":
        answer = "accepted"
    elif record.answer == "refused":
        answer = "refused"
    else:
        raise InvalidStateError(f"Unexpected confirmation answer {record.answer!r}")

    return ConfirmationSnapshot(
        confirmation_id=record.id,
        customer_id=record.customer_id,
        action_hash=record.action_hash,
        shown_text=record.shown_text,
        answer=answer,
        expires_at=_from_db_utc(record.expires_at),
    )


def create_confirmation(
    session: Session,
    *,
    case_id: str,
    customer_id: str,
    tool: str,
    arguments: dict[str, Any],
    shown_text: str,
    ttl_seconds: int = 300,
    now: datetime | None = None,
) -> ConfirmationRecord:
    """Persist a pending customer confirmation bound to the canonical action hash."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
    tool = _validate_non_empty(tool, "tool", max_length=64)
    shown_text = _validate_non_empty(shown_text, "shown_text")
    if type(ttl_seconds) is not int or not (_MIN_TTL_SECONDS <= ttl_seconds <= _MAX_TTL_SECONDS):
        raise ValidationError(
            f"ttl_seconds must be an integer between {_MIN_TTL_SECONDS} and {_MAX_TTL_SECONDS}"
        )

    ts = _ensure_utc(now)
    action_hash = compute_action_hash(customer_id, tool, arguments)
    record = ConfirmationRecord(
        id=f"conf_{uuid4().hex[:12]}",
        case_id=case_id,
        customer_id=customer_id,
        tool=tool,
        action_hash=action_hash,
        shown_text=shown_text,
        answer="pending",
        expires_at=ts + timedelta(seconds=ttl_seconds),
        answered_at=None,
        created_at=ts,
    )
    with _tx(session):
        session.add(record)
        session.flush()
    return record


def answer_confirmation(
    session: Session,
    *,
    confirmation_id: str,
    customer_id: str,
    answer: ConfirmationAnswer,
    now: datetime | None = None,
) -> ConfirmationRecord:
    """Record a customer's accepted/refused decision on an owned pending confirmation."""
    confirmation_id = _validate_non_empty(confirmation_id, "confirmation_id", max_length=64)
    customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
    if answer not in ("accepted", "refused"):
        raise ValidationError("answer must be 'accepted' or 'refused'")

    ts = _ensure_utc(now)
    with _tx(session):
        stmt = _maybe_for_update(
            select(ConfirmationRecord).where(
                ConfirmationRecord.id == confirmation_id,
                ConfirmationRecord.customer_id == customer_id,
            ),
            session,
        )
        record = session.execute(stmt).scalar_one_or_none()
        if record is None:
            raise NotFoundError(f"Confirmation {confirmation_id!r} not found")
        if record.answer == answer:
            return record
        if record.answer != "pending":
            raise InvalidStateError(f"Confirmation was already answered as {record.answer!r}")
        if ts >= _from_db_utc(record.expires_at):
            raise InvalidStateError("Confirmation has expired")

        record.answer = answer
        record.answered_at = ts
        session.flush()
        return record


def record_proposed_action(
    session: Session,
    *,
    case_id: str,
    customer_id: str,
    proposal: ActionProposal,
    gate_decision: GateDecision,
    execution_status: ExecutionStatus,
    now: datetime | None = None,
) -> ProposedActionRecord:
    """Persist an audit record for a gate-evaluated action, preserving duplicate attempts."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
    if execution_status not in ("not_executed", "executed", "failed"):
        raise ValidationError(
            "execution_status must be 'not_executed', 'executed', or 'failed'"
        )

    ts = _ensure_utc(now)
    raw_key = proposal.idempotency_key.strip()
    base_key = raw_key[:_MAX_IDEMPOTENCY_KEY_LEN] if raw_key else f"blocked_{uuid4().hex[:12]}"

    with _tx(session):
        exists = (
            session.execute(
                select(ProposedActionRecord.id).where(
                    ProposedActionRecord.idempotency_key == base_key
                )
            ).scalar_one_or_none()
            is not None
        )
        if exists:
            suffix = f"::dup::{uuid4().hex[:8]}"
            audit_key = f"{base_key[: _MAX_IDEMPOTENCY_KEY_LEN - len(suffix)]}{suffix}"
        else:
            audit_key = base_key

        record = ProposedActionRecord(
            id=f"act_{uuid4().hex[:12]}",
            case_id=case_id,
            customer_id=customer_id,
            tool=proposal.tool_name[:64],
            arguments=dict(proposal.arguments),
            evidence_ids=list(proposal.evidence_ids),
            action_hash=gate_decision.action_hash,
            risk_level=gate_decision.risk_level,
            gate_result=gate_decision.verdict,
            reason_code=gate_decision.reason_code[:64],
            checks_json=[check.model_dump(mode="json") for check in gate_decision.checks],
            idempotency_key=audit_key,
            execution_status=execution_status,
            created_at=ts,
        )
        session.add(record)
        session.flush()
        return record


def create_handover(
    session: Session,
    *,
    packet: HandoverPacket,
    now: datetime | None = None,
) -> HandoverRecord:
    """Persist an escalated handover packet for human agent review."""
    case_id = _validate_non_empty(packet.case_id, "case_id", max_length=128)
    customer_id = _validate_non_empty(packet.customer_id, "customer_id", max_length=64)
    reason_code = _validate_non_empty(packet.reason_code, "reason_code", max_length=64)
    ts = _ensure_utc(now)

    record = HandoverRecord(
        id=f"hov_{uuid4().hex[:12]}",
        case_id=case_id,
        customer_id=customer_id,
        summary=packet.staff_summary,
        reason_code=reason_code,
        evidence_ids=list(packet.evidence_ids),
        assigned_to=None,
        decision=None,
        decision_note=None,
        created_at=ts,
        decided_at=None,
    )
    with _tx(session):
        session.add(record)
        session.flush()
    return record


def list_audit_records(session: Session, *, case_id: str) -> list[ProposedActionRecord]:
    """Return all proposed action audit records for a case in chronological order."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    stmt = (
        select(ProposedActionRecord)
        .where(ProposedActionRecord.case_id == case_id)
        .order_by(ProposedActionRecord.created_at.asc(), ProposedActionRecord.id.asc())
    )
    return list(session.scalars(stmt).all())


def list_handovers(session: Session, *, pending_only: bool = True) -> list[HandoverRecord]:
    """Return handover records ordered chronologically, optionally pending ones only."""
    stmt = select(HandoverRecord)
    if pending_only:
        stmt = stmt.where(HandoverRecord.decision.is_(None))
    stmt = stmt.order_by(HandoverRecord.created_at.asc(), HandoverRecord.id.asc())
    return list(session.scalars(stmt).all())


def encode_cursor(ts: datetime, record_id: str) -> str:
    """Encode a timezone-aware timestamp and record id into a URL-safe base64 JSON cursor."""
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise ValidationError("cursor timestamp must be timezone-aware")
    cleaned_id = _validate_non_empty(record_id, "record_id")
    payload = json.dumps(
        {"ts": ts.astimezone(UTC).isoformat(), "id": cleaned_id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Decode a URL-safe base64 JSON cursor into (utc_timestamp, record_id)."""
    if not isinstance(cursor, str) or not cursor.strip():
        raise ValidationError("cursor must be a non-empty string")
    raw_cursor = cursor.strip()
    try:
        decoded_bytes = base64.b64decode(raw_cursor.encode("ascii"), altchars=b"-_", validate=True)
        decoded_text = decoded_bytes.decode("utf-8")
        data = json.loads(decoded_text)
    except (UnicodeEncodeError, UnicodeDecodeError, binascii.Error, ValueError) as exc:
        raise ValidationError("Invalid pagination cursor") from exc

    if not isinstance(data, dict):
        raise ValidationError("Invalid pagination cursor payload")
    if set(data.keys()) != {"ts", "id"}:
        raise ValidationError("Pagination cursor must contain exactly 'ts' and 'id' fields")
    ts_raw = data.get("ts")
    record_id = data.get("id")
    if (
        not isinstance(ts_raw, str)
        or not isinstance(record_id, str)
        or not record_id
        or record_id != record_id.strip()
    ):
        raise ValidationError("Pagination cursor must contain string 'ts' and 'id' fields")
    try:
        parsed_ts = datetime.fromisoformat(ts_raw)
    except ValueError as exc:
        raise ValidationError("Pagination cursor timestamp is invalid") from exc
    if parsed_ts.tzinfo is None or parsed_ts.utcoffset() is None:
        raise ValidationError("Pagination cursor timestamp must be timezone-aware")
    return (parsed_ts.astimezone(UTC), record_id)


def _validate_page_limit(limit: int) -> int:
    if type(limit) is not int or not (1 <= limit <= _MAX_PAGE_LIMIT):
        raise ValidationError(f"limit must be an integer between 1 and {_MAX_PAGE_LIMIT}")
    return limit


def resolve_handover(
    session: Session,
    *,
    handover_id: str,
    staff_id: str,
    decision: HandoverDecision,
    note: str | None = None,
    now: datetime | None = None,
) -> HandoverRecord:
    """Resolve a pending handover idempotently with staff ownership and decision audit."""
    handover_id = _validate_non_empty(handover_id, "handover_id", max_length=64)
    staff_id = _validate_non_empty(staff_id, "staff_id", max_length=128)
    if decision not in _VALID_HANDOVER_DECISIONS:
        raise ValidationError(
            "decision must be 'approved', 'rejected', or 'completed_manually'"
        )
    if note is not None and not isinstance(note, str):
        raise ValidationError("note must be a string or None")
    normalized_note = None if note is None else (note.strip() or None)
    ts = _ensure_utc(now)

    with _tx(session):
        stmt = _maybe_for_update(
            select(HandoverRecord).where(HandoverRecord.id == handover_id),
            session,
        )
        record = session.execute(stmt).scalar_one_or_none()
        if record is None:
            raise NotFoundError(f"Handover {handover_id!r} not found")
        if record.decision is not None:
            if (
                record.decision == decision
                and record.assigned_to == staff_id
                and record.decision_note == normalized_note
            ):
                return record
            raise InvalidStateError(f"Handover was already decided as {record.decision!r}")

        record.assigned_to = staff_id
        record.decision = decision
        record.decision_note = normalized_note
        record.decided_at = ts
        session.flush()
        return record


def list_handovers_page(
    session: Session,
    *,
    pending_only: bool = True,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[HandoverRecord], str | None]:
    """Return a cursor-paginated slice of handovers ordered by (created_at, id) ascending."""
    page_limit = _validate_page_limit(limit)
    stmt = select(HandoverRecord)
    if pending_only:
        stmt = stmt.where(HandoverRecord.decision.is_(None))
    if cursor is not None:
        cursor_ts, cursor_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                HandoverRecord.created_at > cursor_ts,
                and_(
                    HandoverRecord.created_at == cursor_ts,
                    HandoverRecord.id > cursor_id,
                ),
            )
        )
    stmt = stmt.order_by(HandoverRecord.created_at.asc(), HandoverRecord.id.asc()).limit(
        page_limit + 1
    )
    rows = list(session.scalars(stmt).all())
    if len(rows) > page_limit:
        page = rows[:page_limit]
        last = page[-1]
        return page, encode_cursor(_from_db_utc(last.created_at), last.id)
    return rows, None


def list_audit_records_page(
    session: Session,
    *,
    case_id: str,
    limit: int = 50,
    cursor: str | None = None,
) -> tuple[list[ProposedActionRecord], str | None]:
    """Return a cursor-paginated slice of audit records for a case ordered ascending."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    page_limit = _validate_page_limit(limit)
    stmt = select(ProposedActionRecord).where(ProposedActionRecord.case_id == case_id)
    if cursor is not None:
        cursor_ts, cursor_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                ProposedActionRecord.created_at > cursor_ts,
                and_(
                    ProposedActionRecord.created_at == cursor_ts,
                    ProposedActionRecord.id > cursor_id,
                ),
            )
        )
    stmt = stmt.order_by(
        ProposedActionRecord.created_at.asc(), ProposedActionRecord.id.asc()
    ).limit(page_limit + 1)
    rows = list(session.scalars(stmt).all())
    if len(rows) > page_limit:
        page = rows[:page_limit]
        last = page[-1]
        return page, encode_cursor(_from_db_utc(last.created_at), last.id)
    return rows, None


def build_gate_context(
    session: Session,
    *,
    case_id: str,
    authenticated_customer_id: str,
    state: CaseState,
    confirmation_id: str | None = None,
    now: datetime | None = None,
) -> GateContext:
    """Assemble trusted database facts into a GateContext for the action gate."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    authenticated_customer_id = _validate_non_empty(
        authenticated_customer_id, "authenticated_customer_id", max_length=64
    )
    ts = _ensure_utc(now)

    accounts = list(
        session.scalars(
            select(Account).where(Account.customer_id == authenticated_customer_id)
        ).all()
    )
    owned_account_ids = frozenset(account.id for account in accounts)
    account_statuses = {account.id: account.status for account in accounts}

    cards = list(
        session.scalars(select(Card).where(Card.customer_id == authenticated_customer_id)).all()
    )
    owned_card_ids = frozenset(card.id for card in cards)
    card_statuses = {card.id: card.status for card in cards}

    transactions = list(
        session.scalars(
            select(Transaction)
            .join(Account, Transaction.account_id == Account.id)
            .where(Account.customer_id == authenticated_customer_id)
        ).all()
    )
    owned_transaction_ids = frozenset(tx.id for tx in transactions)
    transaction_meta = {
        tx.id: TransactionMeta(
            status=tx.status,
            direction=tx.direction,
            amount_minor=tx.amount_minor,
        )
        for tx in transactions
    }

    executed_rows = session.execute(
        select(ProposedActionRecord.idempotency_key, ProposedActionRecord.action_hash).where(
            ProposedActionRecord.execution_status == "executed"
        )
    ).all()
    executed_idempotency_keys: dict[str, str] = {
        _DUP_SUFFIX_RE.sub("", key): action_hash for key, action_hash in executed_rows
    }
    for service_key in session.scalars(select(IdempotencyRecord.idempotency_key)).all():
        executed_idempotency_keys.setdefault(service_key, "")

    case_executed_rows = session.execute(
        select(ProposedActionRecord.action_hash, ProposedActionRecord.tool).where(
            ProposedActionRecord.case_id == case_id,
            ProposedActionRecord.customer_id == authenticated_customer_id,
            ProposedActionRecord.execution_status == "executed",
        )
    ).all()
    executed_action_hashes = frozenset(action_hash for action_hash, _ in case_executed_rows)
    prior_case_action_counts: dict[str, int] = {}
    for _, tool_name in case_executed_rows:
        prior_case_action_counts[tool_name] = prior_case_action_counts.get(tool_name, 0) + 1

    confirmation: ConfirmationSnapshot | None = None
    if confirmation_id is not None and confirmation_id.strip():
        record = session.get(ConfirmationRecord, confirmation_id.strip())
        if record is not None:
            confirmation = _to_confirmation_snapshot(record)

    return GateContext(
        authenticated_customer_id=authenticated_customer_id,
        owned_account_ids=owned_account_ids,
        owned_card_ids=owned_card_ids,
        owned_transaction_ids=owned_transaction_ids,
        account_statuses=account_statuses,
        card_statuses=card_statuses,
        transaction_meta=transaction_meta,
        executed_idempotency_keys=executed_idempotency_keys,
        executed_action_hashes=executed_action_hashes,
        prior_case_action_counts=prior_case_action_counts,
        confirmation=confirmation,
        retrieved_evidence_ids=frozenset(state.evidence_ids),
        checklist=list(state.checklist),
        now=ts,
    )


def execute_gated_write(
    session: Session,
    *,
    case_id: str,
    authenticated_customer_id: str,
    state: CaseState,
    proposal: ActionProposal,
    confirmation_id: str | None = None,
    now: datetime | None = None,
) -> GatedExecutionOutcome:
    """Evaluate a proposed write against the gate, execute if allowed, and always audit."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    if case_id != state.case_id:
        raise ValidationError("case_id must match state.case_id")
    authenticated_customer_id = _validate_non_empty(
        authenticated_customer_id, "authenticated_customer_id", max_length=64
    )
    policy = DEFAULT_ACTION_POLICIES.get(proposal.tool_name)
    if policy is not None and not policy.is_write:
        raise ValidationError("execute_gated_write only accepts write tools")

    ts = _ensure_utc(now)
    with _tx(session):
        context = build_gate_context(
            session,
            case_id=case_id,
            authenticated_customer_id=authenticated_customer_id,
            state=state,
            confirmation_id=confirmation_id,
            now=ts,
        )
        gate_decision = evaluate_action_gate(proposal, context)

        if gate_decision.verdict == "allow":
            idempotency_key = proposal.idempotency_key.strip()
            try:
                result = _dispatch_write(
                    session,
                    authenticated_customer_id=authenticated_customer_id,
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    idempotency_key=idempotency_key,
                )
            except BankError:
                audit = record_proposed_action(
                    session,
                    case_id=case_id,
                    customer_id=authenticated_customer_id,
                    proposal=proposal,
                    gate_decision=gate_decision,
                    execution_status="failed",
                    now=ts,
                )
                return GatedExecutionOutcome(
                    gate_decision=gate_decision,
                    proposed_action_id=audit.id,
                    executed=False,
                    result=None,
                )

            audit = record_proposed_action(
                session,
                case_id=case_id,
                customer_id=authenticated_customer_id,
                proposal=proposal,
                gate_decision=gate_decision,
                execution_status="executed",
                now=ts,
            )
            return GatedExecutionOutcome(
                gate_decision=gate_decision,
                proposed_action_id=audit.id,
                executed=True,
                result=result,
            )

        audit = record_proposed_action(
            session,
            case_id=case_id,
            customer_id=authenticated_customer_id,
            proposal=proposal,
            gate_decision=gate_decision,
            execution_status="not_executed",
            now=ts,
        )
        if gate_decision.verdict == "needs_human":
            packet = build_handover_packet(
                state,
                customer_id=authenticated_customer_id,
                reason_code=gate_decision.reason_code,
                gate_decision=gate_decision,
                proposal=proposal,
            )
            handover = create_handover(session, packet=packet, now=ts)
            return GatedExecutionOutcome(
                gate_decision=gate_decision,
                proposed_action_id=audit.id,
                executed=False,
                handover_id=handover.id,
                handover_packet=packet,
            )

        return GatedExecutionOutcome(
            gate_decision=gate_decision,
            proposed_action_id=audit.id,
            executed=False,
        )
