"""Strict Pydantic v2 HTTP and SSE contract schemas for the ResolveDesk API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from resolvedesk_api.auth import Role


class ErrorBody(BaseModel):
    """Structured error payload returned for all API failures."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    trace_id: str


class ErrorResponse(BaseModel):
    """Standard JSON error envelope."""

    model_config = ConfigDict(extra="forbid")

    error: ErrorBody


class HealthResponse(BaseModel):
    """Liveness probe response."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]


class ReadyResponse(BaseModel):
    """Readiness probe response."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"]
    database: Literal["ok"]


class DevTokenRequest(BaseModel):
    """Request body for minting a local development JWT."""

    model_config = ConfigDict(extra="forbid")

    role: Role
    customer_id: str | None = None
    actor_id: str | None = None


class DevTokenResponse(BaseModel):
    """Issued local development JWT response."""

    model_config = ConfigDict(extra="forbid")

    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    role: Role
    customer_id: str | None = None


class ConversationCreateResponse(BaseModel):
    """Response returned when a new customer conversation is created."""

    model_config = ConfigDict(extra="forbid")

    id: str
    case_id: str
    status: str
    agent_version: str
    prompt_version: str
    created_at: datetime


class SendMessageRequest(BaseModel):
    """Customer message submission payload.

    Length and emptiness checks run via validate_message_length so invalid
    messages return uniform HTTP 400 API error codes.
    """

    model_config = ConfigDict(extra="forbid")

    content: str


class MessageResponse(BaseModel):
    """Serialized conversation message."""

    model_config = ConfigDict(extra="forbid")

    id: str
    role: str
    content: str
    evidence_ids: list[str]
    confirmation_id: str | None = None
    created_at: datetime


class PendingConfirmationResponse(BaseModel):
    """Details of a pending confirmation awaiting customer approval."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: str
    tool: str
    arguments: dict[str, Any]
    shown_text: str
    action_hash: str
    expires_at: datetime
    evidence_ids: list[str]


class ConversationDetailResponse(BaseModel):
    """Full conversation snapshot including messages and pending confirmation."""

    model_config = ConfigDict(extra="forbid")

    id: str
    case_id: str
    customer_id: str
    status: str
    agent_version: str
    prompt_version: str
    pending_confirmation: PendingConfirmationResponse | None = None
    messages: list[MessageResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ConfirmActionRequest(BaseModel):
    """Customer response to a pending action confirmation."""

    model_config = ConfigDict(extra="forbid")

    answer: Literal["accepted", "refused"]


class ConfirmActionResponse(BaseModel):
    """Outcome after a customer answers a pending confirmation."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: str
    answer: Literal["accepted", "refused"]
    status: Literal["executed", "refused", "blocked", "handed_over"]
    executed: bool
    gate_result: Literal["allow", "block", "needs_human"]
    reason_code: str
    proposed_action_id: str | None = None
    result: dict[str, Any] | None = None
    handover_id: str | None = None
    message: str


class HandoverResponse(BaseModel):
    """Escalated handover packet visible to bank staff and managers."""

    model_config = ConfigDict(extra="forbid")

    id: str
    case_id: str
    customer_id: str
    summary: str
    reason_code: str
    evidence_ids: list[str]
    assigned_to: str | None = None
    decision: str | None = None
    decision_note: str | None = None
    created_at: datetime
    decided_at: datetime | None = None


class HandoverPageResponse(BaseModel):
    """Cursor-paginated list of handover records."""

    model_config = ConfigDict(extra="forbid")

    items: list[HandoverResponse]
    next_cursor: str | None = None


class HandoverDecisionRequest(BaseModel):
    """Staff resolution submitted for a pending handover."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected", "completed_manually"]
    note: str | None = None


class AuditItemResponse(BaseModel):
    """Single action-gate audit record visible to managers."""

    model_config = ConfigDict(extra="forbid")

    id: str
    case_id: str
    customer_id: str
    tool: str
    arguments: dict[str, Any]
    evidence_ids: list[str]
    action_hash: str
    risk_level: str
    gate_result: str
    reason_code: str
    checks: list[dict[str, Any]]
    idempotency_key: str
    execution_status: str
    created_at: datetime


class AuditPageResponse(BaseModel):
    """Cursor-paginated list of action-gate audit records."""

    model_config = ConfigDict(extra="forbid")

    items: list[AuditItemResponse]
    next_cursor: str | None = None
