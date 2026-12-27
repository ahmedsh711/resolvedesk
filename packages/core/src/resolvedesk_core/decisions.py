"""Strict Pydantic v2 contracts for agent decisions, events, and understanding."""

import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json)?(?:[ \t]*\r?\n|[ \t]+)(.*)(?:\r?\n|[ \t]*)```\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _strip_code_fence(raw: str) -> str:
    """Strip an optional surrounding markdown code fence without altering inner JSON."""
    stripped = raw.strip()
    if not stripped.startswith("```"):
        return stripped
    match = _CODE_FENCE_RE.match(stripped)
    if match is None:
        return stripped
    return match.group(1).strip()


def _load_json(raw: str, *, label: str) -> Any:
    if not isinstance(raw, str):
        raise ValueError(f"{label} input must be a string")
    cleaned = _strip_code_fence(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid {label} JSON: {exc}") from exc


class ReplyDecision(BaseModel):
    """Decision to send a response directly to the customer."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["reply"] = "reply"
    message: NonBlankStr
    evidence_ids: list[str] = Field(default_factory=list)


class ToolRequestDecision(BaseModel):
    """Decision to propose a single tool call."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["tool_request"] = "tool_request"
    tool_name: NonBlankStr
    arguments: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    rationale: str = ""


class HandoverDecision(BaseModel):
    """Decision to escalate the case to a human specialist."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["handover"] = "handover"
    reason_code: NonBlankStr
    summary: NonBlankStr
    customer_message: NonBlankStr
    evidence_ids: list[str] = Field(default_factory=list)


Decision = Annotated[
    ReplyDecision | ToolRequestDecision | HandoverDecision,
    Field(discriminator="kind"),
]

_DECISION_ADAPTER: TypeAdapter[Decision] = TypeAdapter(Decision)


class DecisionEnvelope(BaseModel):
    """Optional wrapper object holding a single decision."""

    model_config = ConfigDict(extra="forbid")

    decision: Decision


def parse_decision_json(raw: str) -> Decision:
    """Parse and strictly validate a bare or enveloped Decision JSON string."""
    payload = _load_json(raw, label="decision")
    try:
        if isinstance(payload, dict) and set(payload.keys()) == {"decision"}:
            return DecisionEnvelope.model_validate(payload, strict=True).decision
        return _DECISION_ADAPTER.validate_python(payload, strict=True)
    except ValidationError as exc:
        raise ValueError(f"Invalid decision payload: {exc}") from exc


class UserMessageEvent(BaseModel):
    """Incoming customer chat message event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["user_message"] = "user_message"
    text: str


class ToolResultEvent(BaseModel):
    """Result event produced after executing a requested tool."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["tool_result"] = "tool_result"
    call_id: str
    tool_name: str
    summary: str
    ok: bool = True


Event = Annotated[
    UserMessageEvent | ToolResultEvent,
    Field(discriminator="kind"),
]


class ChecklistItem(BaseModel):
    """A tracked requirement for resolving the customer's case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: NonBlankStr
    description: NonBlankStr
    status: Literal["open", "done", "blocked"] = "open"


class UnderstandOutput(BaseModel):
    """Structured output emitted by the case understanding step."""

    model_config = ConfigDict(extra="forbid")

    checklist: list[ChecklistItem] = Field(default_factory=list)
    known_facts: dict[str, str] = Field(default_factory=dict)
    confirmations: dict[str, bool] = Field(default_factory=dict)
    search_query: str = ""


def parse_understand_json(raw: str) -> UnderstandOutput:
    """Parse and strictly validate an UnderstandOutput JSON string."""
    payload = _load_json(raw, label="understand")
    try:
        return UnderstandOutput.model_validate(payload, strict=True)
    except ValidationError as exc:
        raise ValueError(f"Invalid understand payload: {exc}") from exc
