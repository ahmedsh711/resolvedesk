"""Structured handover packet builder for human-staff escalations."""

from pydantic import BaseModel, ConfigDict, Field

from resolvedesk_core.decisions import NonBlankStr
from resolvedesk_core.gate import ActionProposal, GateDecision
from resolvedesk_core.state import CaseState


class HandoverPacket(BaseModel):
    """Compact factual escalation payload handed to bank staff."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    customer_id: NonBlankStr
    reason_code: str
    request_summary: str
    evidence_ids: list[str]
    steps_taken: int
    blocked_tool: str | None = None
    failed_checks: list[str] = Field(default_factory=list)
    staff_summary: str


def build_handover_packet(
    state: CaseState,
    *,
    customer_id: str,
    reason_code: str,
    gate_decision: GateDecision | None = None,
    proposal: ActionProposal | None = None,
) -> HandoverPacket:
    """Build a structured handover packet from case state and optional gate decision."""
    open_descriptions = [
        item.description.strip()
        for item in state.checklist
        if item.status == "open" and item.description.strip()
    ]
    all_descriptions = [
        item.description.strip() for item in state.checklist if item.description.strip()
    ]
    selected_descriptions = open_descriptions or all_descriptions
    request_summary = (
        "; ".join(selected_descriptions)
        if selected_descriptions
        else "Customer request unavailable"
    )

    seen_evidence: set[str] = set()
    evidence_ids: list[str] = []
    sources: list[str] = list(state.evidence_ids)
    if proposal is not None:
        sources.extend(proposal.evidence_ids)
    for evidence_id in sources:
        cleaned = evidence_id.strip()
        if cleaned and cleaned not in seen_evidence:
            seen_evidence.add(cleaned)
            evidence_ids.append(cleaned)

    failed_checks: list[str] = []
    if gate_decision is not None:
        failed_checks = [
            f"{check.check_name}:{check.reason_code}"
            for check in gate_decision.checks
            if check.verdict != "allow"
        ]

    blocked_tool: str | None = None
    if proposal is not None and (gate_decision is None or gate_decision.verdict != "allow"):
        blocked_tool = proposal.tool_name

    summary_parts = [
        f"Case {state.case_id} escalated for reason {reason_code}.",
        f"Request: {request_summary}.",
        f"Steps taken: {state.steps_used}.",
    ]
    if blocked_tool is not None:
        summary_parts.append(f"Blocked tool: {blocked_tool}.")
    if failed_checks:
        summary_parts.append(f"Failed checks: {', '.join(failed_checks)}.")

    return HandoverPacket(
        case_id=state.case_id,
        customer_id=customer_id,
        reason_code=reason_code,
        request_summary=request_summary,
        evidence_ids=evidence_ids,
        steps_taken=state.steps_used,
        blocked_tool=blocked_tool,
        failed_checks=failed_checks,
        staff_summary=" ".join(summary_parts),
    )
