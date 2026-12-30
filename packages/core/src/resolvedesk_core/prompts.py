"""Prompt template loading and cache-friendly message construction."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from resolvedesk_core.decisions import Event, UserMessageEvent
from resolvedesk_core.ports import ModelMessage, ToolSpec
from resolvedesk_core.state import (
    MAX_RECENT_TOOL_CALLS,
    MAX_TOOL_CALL_SIGNATURE_CHARS,
    CaseLimits,
    CaseState,
)

PROMPT_VERSION = "v2"

DEFAULT_MAX_RECENT_TURNS = 8
DEFAULT_MAX_TOOL_OBSERVATIONS = 10
DEFAULT_MAX_EVIDENCE_ITEMS = 12
MAX_OBSERVATION_SUMMARY_CHARS = 2_000
MAX_EVIDENCE_EXCERPT_CHARS = 6_000
MAX_TURN_TEXT_CHARS = 2000


def default_prompts_dir() -> Path:
    """Resolve the repository prompts directory relative to this module."""
    return Path(__file__).resolve().parents[4] / "prompts"


def load_prompt_template(name: str, *, prompts_dir: Path | None = None) -> str:
    """Load prompts/<name>.md safely, rejecting traversal and missing files."""
    if (
        not name
        or name != name.strip()
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or ".." in name
        or name.endswith(".md")
    ):
        raise ValueError(f"Invalid prompt template name: {name!r}")

    base_dir = (prompts_dir if prompts_dir is not None else default_prompts_dir()).resolve()
    target = (base_dir / f"{name}.md").resolve()
    if not target.is_relative_to(base_dir):
        raise ValueError(f"Prompt template path escapes prompts directory: {name!r}")
    if not target.is_file():
        raise FileNotFoundError(f"Prompt template not found: {target}")
    return target.read_text(encoding="utf-8")


def _compact_json(payload: object) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def format_tools_block(tools: Sequence[ToolSpec]) -> str:
    """Render allowed tools as a deterministic sorted markdown + JSON block."""
    if not tools:
        return "## Available Tools\n\nNo tools are available."

    ordered = [
        {
            "name": tool.name,
            "is_write": tool.is_write,
            "description": tool.description,
            "parameters_schema": tool.parameters_schema,
        }
        for tool in sorted(tools, key=lambda item: item.name)
    ]
    serialized = json.dumps(ordered, indent=2, sort_keys=True, ensure_ascii=False)
    return f"## Available Tools\n\n```json\n{serialized}\n```"


def _bounded_observations(
    state: CaseState,
    *,
    max_tool_observations: int,
) -> list[dict[str, Any]]:
    items = state.tool_observations[-max_tool_observations:] if max_tool_observations > 0 else []
    return [
        {
            "tool_name": obs.tool_name,
            "call_id": obs.call_id,
            "summary": obs.summary[:MAX_OBSERVATION_SUMMARY_CHARS],
            "ok": obs.ok,
        }
        for obs in items
    ]


def _bounded_recent_turns(
    state: CaseState,
    *,
    max_recent_turns: int,
) -> list[dict[str, str]]:
    if max_recent_turns <= 0:
        return []
    turns = state.recent_turns[-max_recent_turns:]
    return [
        {**turn, "text": turn["text"][:MAX_TURN_TEXT_CHARS]} if "text" in turn else dict(turn)
        for turn in turns
    ]


def _bounded_recent_tool_calls(
    state: CaseState,
    *,
    max_recent_tool_calls: int,
) -> list[str]:
    if max_recent_tool_calls <= 0:
        return []
    calls = state.recent_tool_calls[-max_recent_tool_calls:]
    return [call[:MAX_TOOL_CALL_SIGNATURE_CHARS] for call in calls]


def _bounded_event(event: Event) -> dict[str, Any]:
    if isinstance(event, UserMessageEvent):
        return {"kind": event.kind, "text": event.text[:MAX_TURN_TEXT_CHARS]}
    return {
        "kind": event.kind,
        "call_id": event.call_id,
        "tool_name": event.tool_name,
        "summary": event.summary[:MAX_OBSERVATION_SUMMARY_CHARS],
        "ok": event.ok,
    }


def build_understand_messages(
    system_template: str,
    state: CaseState,
    event: Event,
    *,
    max_recent_turns: int = DEFAULT_MAX_RECENT_TURNS,
    max_tool_observations: int = DEFAULT_MAX_TOOL_OBSERVATIONS,
    max_recent_tool_calls: int = MAX_RECENT_TOOL_CALLS,
) -> list[ModelMessage]:
    """Build cache-friendly messages for the understand step."""
    context = {
        "checklist": [item.model_dump() for item in state.checklist],
        "known_facts": state.known_facts,
        "confirmations": state.confirmations,
        "recent_turns": _bounded_recent_turns(state, max_recent_turns=max_recent_turns),
        "tool_observations": _bounded_observations(
            state, max_tool_observations=max_tool_observations
        ),
        "recent_tool_calls": _bounded_recent_tool_calls(
            state, max_recent_tool_calls=max_recent_tool_calls
        ),
        "evidence_ids": list(state.evidence_ids),
        "event": _bounded_event(event),
    }
    return [
        ModelMessage(role="system", content=system_template),
        ModelMessage(role="user", content=_compact_json(context)),
    ]


def build_decide_messages(
    system_template: str,
    tools: Sequence[ToolSpec],
    state: CaseState,
    *,
    limits: CaseLimits | None = None,
    max_recent_turns: int = DEFAULT_MAX_RECENT_TURNS,
    max_tool_observations: int = DEFAULT_MAX_TOOL_OBSERVATIONS,
    max_evidence_items: int = DEFAULT_MAX_EVIDENCE_ITEMS,
    max_recent_tool_calls: int = MAX_RECENT_TOOL_CALLS,
) -> list[ModelMessage]:
    """Build cache-friendly messages for the decide step."""
    effective_limits = limits if limits is not None else CaseLimits()
    system_content = f"{system_template.rstrip()}\n\n{format_tools_block(tools)}"
    evidence_items = state.evidence[:max_evidence_items] if max_evidence_items > 0 else []
    context = {
        "checklist": [item.model_dump() for item in state.checklist],
        "known_facts": state.known_facts,
        "confirmations": state.confirmations,
        "evidence": [
            {
                "chunk_id": item.chunk_id,
                "doc_id": item.doc_id,
                "title": item.title,
                "excerpt": item.excerpt[:MAX_EVIDENCE_EXCERPT_CHARS],
            }
            for item in evidence_items
        ],
        "tool_observations": _bounded_observations(
            state, max_tool_observations=max_tool_observations
        ),
        "recent_tool_calls": _bounded_recent_tool_calls(
            state, max_recent_tool_calls=max_recent_tool_calls
        ),
        "recent_turns": _bounded_recent_turns(state, max_recent_turns=max_recent_turns),
        "budget": {
            "remaining_steps": max(0, effective_limits.max_steps - state.steps_used),
            "remaining_tokens": max(0, effective_limits.max_tokens - state.tokens_used),
        },
    }
    return [
        ModelMessage(role="system", content=system_content),
        ModelMessage(role="user", content=_compact_json(context)),
    ]
