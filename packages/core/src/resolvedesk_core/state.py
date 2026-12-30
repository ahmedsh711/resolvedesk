"""Case state, bounded observations, and execution limits for the agent core."""

import hashlib
import json
from collections.abc import Sequence
from uuid import uuid4

from pydantic import BaseModel, Field, StrictInt, field_validator

from resolvedesk_core.decisions import ChecklistItem, Decision

MAX_RECENT_TOOL_CALLS = 20
MAX_TOOL_CALL_SIGNATURE_CHARS = 200
MAX_OBSERVATION_SUMMARY_LENGTH = 2_000
MAX_EVIDENCE_EXCERPT_LENGTH = 6_000


class EvidenceSnippet(BaseModel):
    """A bounded policy excerpt kept in agent state."""

    chunk_id: str
    doc_id: str
    title: str
    excerpt: str = Field(max_length=MAX_EVIDENCE_EXCERPT_LENGTH)
    score: float


class ToolObservation(BaseModel):
    """A bounded summary of a completed tool call."""

    tool_name: str
    call_id: str
    summary: str = Field(max_length=MAX_OBSERVATION_SUMMARY_LENGTH)
    ok: bool


class CaseLimits(BaseModel):
    """Hard execution budgets enforced around the agent loop."""

    max_steps: StrictInt = Field(default=12, gt=0)
    max_tokens: StrictInt = Field(default=60_000, gt=0)
    max_seconds: float = Field(default=120.0, gt=0.0, allow_inf_nan=False)

    @field_validator("max_seconds", mode="before")
    @classmethod
    def _reject_bool_seconds(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("max_seconds must be a finite positive number, not bool")
        return value


class CaseState(BaseModel):
    """Serializable state carried across turns for a single support case."""

    case_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=255)
    thread_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=255)
    checklist: list[ChecklistItem] = Field(default_factory=list)
    checklist_fingerprint: str = ""
    last_searched_fingerprint: str = ""
    known_facts: dict[str, str] = Field(default_factory=dict)
    evidence: list[EvidenceSnippet] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    confirmations: dict[str, bool] = Field(default_factory=dict)
    recent_turns: list[dict[str, str]] = Field(default_factory=list)
    tool_observations: list[ToolObservation] = Field(default_factory=list)
    recent_tool_calls: list[str] = Field(default_factory=list)
    steps_used: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)
    elapsed_seconds: float = Field(default=0.0, ge=0.0)
    search_queries_run: list[str] = Field(default_factory=list)
    pending_search_query: str = ""
    needs_search: bool = False
    last_decision: Decision | None = None
    done: bool = False

    @field_validator("recent_tool_calls", mode="after")
    @classmethod
    def _bound_recent_tool_calls(cls, value: list[str]) -> list[str]:
        return [
            item[:MAX_TOOL_CALL_SIGNATURE_CHARS] for item in value[-MAX_RECENT_TOOL_CALLS:]
        ]


def compute_checklist_fingerprint(checklist: Sequence[ChecklistItem]) -> str:
    """Compute a canonical SHA-256 hex digest over sorted checklist items."""
    canonical = sorted(
        (item.id, item.description.strip().lower(), item.status) for item in checklist
    )
    payload = json.dumps(canonical, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def new_case_state(*, case_id: str | None = None, thread_id: str | None = None) -> CaseState:
    """Construct a fresh CaseState with UUID4 defaults for omitted IDs."""
    return CaseState(
        case_id=str(uuid4()) if case_id is None else case_id,
        thread_id=str(uuid4()) if thread_id is None else thread_id,
    )
