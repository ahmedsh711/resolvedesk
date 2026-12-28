"""Persistence layer for conversations, messages, API idempotency, and daily usage."""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from resolvedesk_bank.conversation_models import (
    ApiIdempotencyRecord,
    ConversationRecord,
    DailyUsageRecord,
    MessageRecord,
)
from resolvedesk_bank.errors import IdempotencyConflictError, NotFoundError, ValidationError
from resolvedesk_bank.gate_models import ConfirmationRecord
from resolvedesk_bank.gate_store import _ensure_utc, _tx
from resolvedesk_bank.service import _maybe_for_update, _validate_non_empty

ConversationStatus = Literal["open", "handed_over", "closed"]
MessageRole = Literal["customer", "assistant", "system"]

_VALID_CONVERSATION_STATUSES = ("open", "handed_over", "closed")
_VALID_MESSAGE_ROLES = ("customer", "assistant", "system")
_USAGE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _UnsetType:
    """Sentinel distinguishing an omitted argument from an explicit None."""


_UNSET = _UnsetType()


def _validate_non_negative_int(value: int, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValidationError(f"{field} must be a non-negative integer")
    return value


def _validate_dict(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{field} must be a dictionary")
    return dict(value)


def _resolve_usage_date(usage_date: str | None, now: datetime | None) -> tuple[str, datetime]:
    ts = _ensure_utc(now)
    if usage_date is None:
        return ts.strftime("%Y-%m-%d"), ts
    cleaned = _validate_non_empty(usage_date, "usage_date", max_length=10)
    if not _USAGE_DATE_RE.fullmatch(cleaned):
        raise ValidationError("usage_date must be formatted as YYYY-MM-DD")
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValidationError("usage_date must be a valid calendar date") from exc
    return cleaned, ts


def create_conversation(
    session: Session,
    *,
    customer_id: str,
    agent_version: str,
    prompt_version: str,
    state_json: dict[str, Any],
    case_id: str | None = None,
    thread_id: str | None = None,
    now: datetime | None = None,
) -> ConversationRecord:
    """Create and persist a new open conversation owned by customer_id."""
    customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
    agent_version = _validate_non_empty(agent_version, "agent_version", max_length=64)
    prompt_version = _validate_non_empty(prompt_version, "prompt_version", max_length=32)
    resolved_state = _validate_dict(state_json, "state_json")
    resolved_case_id = (
        str(uuid4())
        if case_id is None
        else _validate_non_empty(case_id, "case_id", max_length=128)
    )
    resolved_thread_id = (
        str(uuid4())
        if thread_id is None
        else _validate_non_empty(thread_id, "thread_id", max_length=128)
    )
    ts = _ensure_utc(now)

    record = ConversationRecord(
        id=f"conv_{uuid4().hex[:12]}",
        case_id=resolved_case_id,
        thread_id=resolved_thread_id,
        customer_id=customer_id,
        status="open",
        agent_version=agent_version,
        prompt_version=prompt_version,
        state_json=resolved_state,
        pending_proposal_json=None,
        created_at=ts,
        updated_at=ts,
    )
    with _tx(session):
        session.add(record)
        session.flush()
    return record


def get_conversation(
    session: Session,
    *,
    conversation_id: str,
    customer_id: str | None = None,
) -> ConversationRecord | None:
    """Fetch a conversation by id, returning None if customer_id does not match."""
    conversation_id = _validate_non_empty(conversation_id, "conversation_id", max_length=64)
    stmt = select(ConversationRecord).where(ConversationRecord.id == conversation_id)
    if customer_id is not None:
        customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
        stmt = stmt.where(ConversationRecord.customer_id == customer_id)
    return session.execute(stmt).scalar_one_or_none()


def get_conversation_by_case_id(
    session: Session,
    *,
    case_id: str,
) -> ConversationRecord | None:
    """Fetch a conversation by its unique case_id."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    stmt = select(ConversationRecord).where(ConversationRecord.case_id == case_id)
    return session.execute(stmt).scalar_one_or_none()


def update_conversation(
    session: Session,
    *,
    conversation_id: str,
    status: ConversationStatus | None = None,
    state_json: dict[str, Any] | None = None,
    pending_proposal_json: dict[str, Any] | None | _UnsetType = _UNSET,
    now: datetime | None = None,
) -> ConversationRecord:
    """Update status, state_json, and/or pending_proposal_json on an existing conversation."""
    conversation_id = _validate_non_empty(conversation_id, "conversation_id", max_length=64)
    if status is not None and status not in _VALID_CONVERSATION_STATUSES:
        raise ValidationError("status must be 'open', 'handed_over', or 'closed'")
    resolved_state = None if state_json is None else _validate_dict(state_json, "state_json")
    update_proposal = not isinstance(pending_proposal_json, _UnsetType)
    resolved_proposal: dict[str, Any] | None = None
    if update_proposal and pending_proposal_json is not None:
        resolved_proposal = _validate_dict(pending_proposal_json, "pending_proposal_json")
    ts = _ensure_utc(now)

    with _tx(session):
        stmt = _maybe_for_update(
            select(ConversationRecord).where(ConversationRecord.id == conversation_id),
            session,
        )
        record = session.execute(stmt).scalar_one_or_none()
        if record is None:
            raise NotFoundError(f"Conversation {conversation_id!r} not found")
        if status is not None:
            record.status = status
        if resolved_state is not None:
            record.state_json = resolved_state
        if update_proposal:
            record.pending_proposal_json = resolved_proposal
        record.updated_at = ts
        session.flush()
        return record


def append_message(
    session: Session,
    *,
    conversation_id: str,
    role: MessageRole,
    content: str,
    evidence_ids: Sequence[str] = (),
    confirmation_id: str | None = None,
    now: datetime | None = None,
) -> MessageRecord:
    """Append a message to a conversation."""
    conversation_id = _validate_non_empty(conversation_id, "conversation_id", max_length=64)
    if role not in _VALID_MESSAGE_ROLES:
        raise ValidationError("role must be 'customer', 'assistant', or 'system'")
    if not isinstance(content, str) or not content.strip():
        raise ValidationError("content must not be empty")
    if isinstance(evidence_ids, (str, bytes)):
        raise ValidationError("evidence_ids must be a sequence of strings")
    for item in evidence_ids:
        if not isinstance(item, str):
            raise ValidationError("evidence_ids must contain strings")
    resolved_confirmation_id = (
        None
        if confirmation_id is None
        else _validate_non_empty(confirmation_id, "confirmation_id", max_length=64)
    )
    ts = _ensure_utc(now)

    record = MessageRecord(
        id=f"msg_{uuid4().hex[:12]}",
        conversation_id=conversation_id,
        role=role,
        content=content,
        evidence_ids=list(evidence_ids),
        confirmation_id=resolved_confirmation_id,
        created_at=ts,
    )
    with _tx(session):
        session.add(record)
        session.flush()
    return record


def list_messages(session: Session, *, conversation_id: str) -> list[MessageRecord]:
    """List all messages in a conversation ordered chronologically."""
    conversation_id = _validate_non_empty(conversation_id, "conversation_id", max_length=64)
    stmt = (
        select(MessageRecord)
        .where(MessageRecord.conversation_id == conversation_id)
        .order_by(MessageRecord.created_at.asc(), MessageRecord.id.asc())
    )
    return list(session.scalars(stmt).all())


def get_confirmation_for_customer(
    session: Session,
    *,
    confirmation_id: str,
    customer_id: str,
) -> ConfirmationRecord | None:
    """Fetch a confirmation only if it belongs to customer_id."""
    confirmation_id = _validate_non_empty(confirmation_id, "confirmation_id", max_length=64)
    customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
    stmt = select(ConfirmationRecord).where(
        ConfirmationRecord.id == confirmation_id,
        ConfirmationRecord.customer_id == customer_id,
    )
    return session.execute(stmt).scalar_one_or_none()


def get_pending_confirmation_for_case(
    session: Session,
    *,
    case_id: str,
    customer_id: str,
) -> ConfirmationRecord | None:
    """Return the latest pending confirmation for a case owned by customer_id."""
    case_id = _validate_non_empty(case_id, "case_id", max_length=128)
    customer_id = _validate_non_empty(customer_id, "customer_id", max_length=64)
    stmt = (
        select(ConfirmationRecord)
        .where(
            ConfirmationRecord.case_id == case_id,
            ConfirmationRecord.customer_id == customer_id,
            ConfirmationRecord.answer == "pending",
        )
        .order_by(ConfirmationRecord.created_at.desc(), ConfirmationRecord.id.desc())
        .limit(1)
    )
    return session.execute(stmt).scalar_one_or_none()


def compute_request_hash(
    endpoint: str,
    actor_id: str,
    payload: Mapping[str, Any],
) -> str:
    """Compute a canonical SHA-256 hex digest for API idempotency checking."""
    endpoint = _validate_non_empty(endpoint, "endpoint", max_length=64)
    actor_id = _validate_non_empty(actor_id, "actor_id", max_length=128)
    canonical = json.dumps(
        {"actor_id": actor_id, "endpoint": endpoint, "payload": dict(payload)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _assert_idempotency_match(
    record: ApiIdempotencyRecord,
    *,
    endpoint: str,
    actor_id: str,
    request_hash: str,
) -> ApiIdempotencyRecord:
    if (
        record.endpoint != endpoint
        or record.actor_id != actor_id
        or record.request_hash != request_hash
    ):
        raise IdempotencyConflictError(
            "Idempotency key was already used for a different API request"
        )
    return record


def lookup_api_idempotency(
    session: Session,
    *,
    idempotency_key: str,
    endpoint: str,
    actor_id: str,
    request_hash: str,
) -> ApiIdempotencyRecord | None:
    """Return a stored API idempotency record on exact match, raise on conflict, else None."""
    idempotency_key = _validate_non_empty(idempotency_key, "idempotency_key", max_length=128)
    endpoint = _validate_non_empty(endpoint, "endpoint", max_length=64)
    actor_id = _validate_non_empty(actor_id, "actor_id", max_length=128)
    request_hash = _validate_non_empty(request_hash, "request_hash", max_length=64)

    record = session.get(ApiIdempotencyRecord, idempotency_key)
    if record is None:
        return None
    return _assert_idempotency_match(
        record,
        endpoint=endpoint,
        actor_id=actor_id,
        request_hash=request_hash,
    )


def save_api_idempotency(
    session: Session,
    *,
    idempotency_key: str,
    endpoint: str,
    actor_id: str,
    request_hash: str,
    status_code: int,
    response_json: dict[str, Any],
    now: datetime | None = None,
) -> ApiIdempotencyRecord:
    """Persist an API idempotency response, handling concurrent inserts cleanly."""
    idempotency_key = _validate_non_empty(idempotency_key, "idempotency_key", max_length=128)
    endpoint = _validate_non_empty(endpoint, "endpoint", max_length=64)
    actor_id = _validate_non_empty(actor_id, "actor_id", max_length=128)
    request_hash = _validate_non_empty(request_hash, "request_hash", max_length=64)
    if type(status_code) is not int or not (100 <= status_code <= 599):
        raise ValidationError("status_code must be an integer between 100 and 599")
    resolved_response = _validate_dict(response_json, "response_json")
    ts = _ensure_utc(now)

    try:
        with _tx(session):
            existing = lookup_api_idempotency(
                session,
                idempotency_key=idempotency_key,
                endpoint=endpoint,
                actor_id=actor_id,
                request_hash=request_hash,
            )
            if existing is not None:
                return existing

            record = ApiIdempotencyRecord(
                idempotency_key=idempotency_key,
                endpoint=endpoint,
                actor_id=actor_id,
                request_hash=request_hash,
                status_code=status_code,
                response_json=resolved_response,
                created_at=ts,
            )
            session.add(record)
            session.flush()
            return record
    except IntegrityError:
        with _tx(session):
            concurrent = session.get(ApiIdempotencyRecord, idempotency_key)
        if concurrent is None:
            raise
        return _assert_idempotency_match(
            concurrent,
            endpoint=endpoint,
            actor_id=actor_id,
            request_hash=request_hash,
        )


def get_daily_usage(
    session: Session,
    *,
    usage_date: str | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Return (spend_microusd, request_count) for the UTC date, defaulting to (0, 0)."""
    resolved_date, _ = _resolve_usage_date(usage_date, now)
    record = session.get(DailyUsageRecord, resolved_date)
    if record is None:
        return (0, 0)
    return (int(record.spend_microusd), int(record.request_count))


def add_daily_usage(
    session: Session,
    *,
    spend_microusd: int = 0,
    request_count: int = 1,
    usage_date: str | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Atomically increment daily spend and request counters and return the updated totals."""
    spend_delta = _validate_non_negative_int(spend_microusd, "spend_microusd")
    request_delta = _validate_non_negative_int(request_count, "request_count")
    resolved_date, ts = _resolve_usage_date(usage_date, now)
    dialect = session.bind.dialect.name if session.bind is not None else ""

    with _tx(session):
        if dialect == "postgresql":
            pg_stmt = (
                pg_insert(DailyUsageRecord)
                .values(
                    usage_date=resolved_date,
                    spend_microusd=spend_delta,
                    request_count=request_delta,
                    updated_at=ts,
                )
                .on_conflict_do_update(
                    index_elements=[DailyUsageRecord.usage_date],
                    set_={
                        "spend_microusd": DailyUsageRecord.spend_microusd + spend_delta,
                        "request_count": DailyUsageRecord.request_count + request_delta,
                        "updated_at": ts,
                    },
                )
                .returning(DailyUsageRecord.spend_microusd, DailyUsageRecord.request_count)
            )
            row = session.execute(pg_stmt).one()
            return (int(row[0]), int(row[1]))

        if dialect == "sqlite":
            sqlite_stmt = (
                sqlite_insert(DailyUsageRecord)
                .values(
                    usage_date=resolved_date,
                    spend_microusd=spend_delta,
                    request_count=request_delta,
                    updated_at=ts,
                )
                .on_conflict_do_update(
                    index_elements=[DailyUsageRecord.usage_date],
                    set_={
                        "spend_microusd": DailyUsageRecord.spend_microusd + spend_delta,
                        "request_count": DailyUsageRecord.request_count + request_delta,
                        "updated_at": ts,
                    },
                )
                .returning(DailyUsageRecord.spend_microusd, DailyUsageRecord.request_count)
            )
            row = session.execute(sqlite_stmt).one()
            return (int(row[0]), int(row[1]))

        record = session.execute(
            _maybe_for_update(
                select(DailyUsageRecord).where(DailyUsageRecord.usage_date == resolved_date),
                session,
            )
        ).scalar_one_or_none()
        if record is None:
            record = DailyUsageRecord(
                usage_date=resolved_date,
                spend_microusd=spend_delta,
                request_count=request_delta,
                updated_at=ts,
            )
            session.add(record)
        else:
            record.spend_microusd += spend_delta
            record.request_count += request_delta
            record.updated_at = ts
        session.flush()
        return (int(record.spend_microusd), int(record.request_count))
