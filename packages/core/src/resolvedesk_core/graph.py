"""LangGraph-backed agent core workflow with strict contracts and hard limits."""

import hashlib
import json
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, TypedDict, cast, runtime_checkable

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from resolvedesk_core.decisions import (
    Decision,
    DecisionEnvelope,
    Event,
    HandoverDecision,
    ReplyDecision,
    ToolRequestDecision,
    ToolResultEvent,
    UnderstandOutput,
    UserMessageEvent,
    parse_decision_json,
    parse_understand_json,
)
from resolvedesk_core.ports import ModelMessage, ModelPort, PolicyRetriever, ToolSpec
from resolvedesk_core.prompts import (
    DEFAULT_MAX_EVIDENCE_ITEMS,
    DEFAULT_MAX_RECENT_TURNS,
    DEFAULT_MAX_TOOL_OBSERVATIONS,
    MAX_EVIDENCE_EXCERPT_CHARS,
    MAX_OBSERVATION_SUMMARY_CHARS,
    MAX_TURN_TEXT_CHARS,
    PROMPT_VERSION,
    build_decide_messages,
    build_understand_messages,
    load_prompt_template,
)
from resolvedesk_core.state import (
    MAX_RECENT_TOOL_CALLS,
    MAX_TOOL_CALL_SIGNATURE_CHARS,
    CaseLimits,
    CaseState,
    EvidenceSnippet,
    ToolObservation,
    compute_checklist_fingerprint,
)

_MAX_RETRY_ERROR_CHARS = 400


def _canonical_tool_signature(tool_name: str, arguments: dict[str, Any]) -> str:
    """Return a bounded canonical signature string for a tool call."""
    serialized = json.dumps(
        arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    raw = f"{tool_name}({serialized})"
    if len(raw) <= MAX_TOOL_CALL_SIGNATURE_CHARS:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{raw[: MAX_TOOL_CALL_SIGNATURE_CHARS - 17]}#{digest}"


class _DuplicateReadToolCallError(ValueError):
    """Raised when a model repeats an identical non-write tool call."""


def _validate_thread_id(thread_id: str) -> None:
    if not (1 <= len(thread_id) <= 255):
        raise ValueError(
            f"thread_id length must be between 1 and 255 characters, got {len(thread_id)}"
        )


@runtime_checkable
class AgentCore(Protocol):
    """Port implemented by the single-step ResolveDesk agent core."""

    def step(self, state: CaseState, event: Event) -> tuple[Decision, CaseState]: ...


class _GraphState(TypedDict):
    case_state: CaseState
    event: Event
    decision: Decision | None
    step_started_at: float
    pending_handover: HandoverDecision | None


def _tokens_from_usage(prompt_tokens: int, completion_tokens: int) -> int:
    return max(0, prompt_tokens) + max(0, completion_tokens)


def _make_handover(
    reason_code: str,
    summary: str,
    customer_message: str,
    evidence_ids: Sequence[str],
) -> HandoverDecision:
    return HandoverDecision(
        reason_code=reason_code,
        summary=summary,
        customer_message=customer_message,
        evidence_ids=list(evidence_ids),
    )


class ResolveDeskAgentCore:
    """Explicit LangGraph workflow implementing understand -> search -> decide."""

    def __init__(
        self,
        model: ModelPort,
        *,
        tools: Sequence[ToolSpec] = (),
        retriever: PolicyRetriever | None = None,
        limits: CaseLimits | None = None,
        prompts_dir: Path | None = None,
        search_top_k: int = 6,
        max_evidence_items: int = DEFAULT_MAX_EVIDENCE_ITEMS,
        max_recent_turns: int = DEFAULT_MAX_RECENT_TURNS,
        max_tool_observations: int = DEFAULT_MAX_TOOL_OBSERVATIONS,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._model = model
        self._tools = tuple(tools)
        self._tools_by_name = {tool.name: tool for tool in self._tools}
        self._allowed_tool_names = frozenset(self._tools_by_name.keys())
        self._retriever = retriever
        self._limits = limits if limits is not None else CaseLimits()
        self._search_top_k = search_top_k
        self._max_evidence_items = max_evidence_items
        self._max_recent_turns = max_recent_turns
        self._max_tool_observations = max_tool_observations
        self._checkpointer = checkpointer
        self._clock = clock

        self._understand_prompt = load_prompt_template(
            f"understand_{PROMPT_VERSION}", prompts_dir=prompts_dir
        )
        self._decide_prompt = load_prompt_template(
            f"agent_{PROMPT_VERSION}", prompts_dir=prompts_dir
        )

        self._graph: Any = self._build_graph().compile(checkpointer=self._checkpointer)

    def _build_graph(self) -> StateGraph[_GraphState]:
        builder: StateGraph[_GraphState] = StateGraph(_GraphState)
        builder.add_node("check_limits_start", self._check_limits_start)
        builder.add_node("understand", self._understand)
        builder.add_node("search", self._search)
        builder.add_node("check_limits_decide", self._check_limits_decide)
        builder.add_node("decide", self._decide)
        builder.add_node("finalize", self._finalize)

        builder.add_edge(START, "check_limits_start")
        builder.add_conditional_edges(
            "check_limits_start",
            lambda state: "finalize" if state["pending_handover"] is not None else "understand",
            {"finalize": "finalize", "understand": "understand"},
        )
        builder.add_conditional_edges(
            "understand",
            self._route_after_understand,
            {
                "finalize": "finalize",
                "search": "search",
                "check_limits_decide": "check_limits_decide",
            },
        )
        builder.add_edge("search", "check_limits_decide")
        builder.add_conditional_edges(
            "check_limits_decide",
            lambda state: "finalize" if state["pending_handover"] is not None else "decide",
            {"finalize": "finalize", "decide": "decide"},
        )
        builder.add_conditional_edges(
            "decide",
            lambda state: "finalize" if state["pending_handover"] is not None else END,
            {"finalize": "finalize", END: END},
        )
        builder.add_edge("finalize", END)
        return builder

    @staticmethod
    def _route_after_understand(state: _GraphState) -> str:
        if state["pending_handover"] is not None:
            return "finalize"
        if state["case_state"].needs_search:
            return "search"
        return "check_limits_decide"

    def _check_limits_start(self, state: _GraphState) -> dict[str, Any]:
        case_state = state["case_state"]
        if case_state.steps_used >= self._limits.max_steps:
            return {
                "pending_handover": _make_handover(
                    "step_limit_exceeded",
                    f"Case reached max_steps ({self._limits.max_steps}).",
                    "I am passing your request to a human specialist to complete this safely.",
                    case_state.evidence_ids,
                )
            }
        if case_state.tokens_used >= self._limits.max_tokens:
            return {
                "pending_handover": _make_handover(
                    "token_limit_exceeded",
                    f"Case reached max_tokens ({self._limits.max_tokens}).",
                    "I am passing your request to a human specialist to complete this safely.",
                    case_state.evidence_ids,
                )
            }
        if case_state.elapsed_seconds >= self._limits.max_seconds:
            return {
                "pending_handover": _make_handover(
                    "time_limit_exceeded",
                    f"Case reached max_seconds ({self._limits.max_seconds}).",
                    "I am passing your request to a human specialist to complete this safely.",
                    case_state.evidence_ids,
                )
            }
        return {"pending_handover": None}

    def _append_event(self, case_state: CaseState, event: Event) -> CaseState:
        if isinstance(event, UserMessageEvent):
            turns = [
                *case_state.recent_turns,
                {"role": "user", "text": event.text[:MAX_TURN_TEXT_CHARS]},
            ]
            bounded_turns = turns[-self._max_recent_turns :] if self._max_recent_turns > 0 else []
            return case_state.model_copy(update={"recent_turns": bounded_turns})

        observation = ToolObservation(
            tool_name=event.tool_name,
            call_id=event.call_id,
            summary=event.summary[:MAX_OBSERVATION_SUMMARY_CHARS],
            ok=event.ok,
        )
        observations = [*case_state.tool_observations, observation]
        bounded_obs = (
            observations[-self._max_tool_observations :] if self._max_tool_observations > 0 else []
        )
        update: dict[str, Any] = {"tool_observations": bounded_obs}
        if (
            isinstance(event, ToolResultEvent)
            and not event.ok
            and isinstance(case_state.last_decision, ToolRequestDecision)
            and (not event.tool_name or case_state.last_decision.tool_name == event.tool_name)
        ):
            failed_sig = _canonical_tool_signature(
                case_state.last_decision.tool_name,
                case_state.last_decision.arguments,
            )
            recent = case_state.recent_tool_calls
            if failed_sig in recent:
                last_idx = len(recent) - 1 - recent[::-1].index(failed_sig)
                update["recent_tool_calls"] = [*recent[:last_idx], *recent[last_idx + 1 :]]
        return case_state.model_copy(update=update)

    def _understand(self, state: _GraphState) -> dict[str, Any]:
        original_state = state["case_state"]
        event = state["event"]
        updated_state = self._append_event(original_state, event)
        prev_fp = original_state.checklist_fingerprint

        messages = build_understand_messages(
            self._understand_prompt,
            original_state,
            event,
            max_recent_turns=self._max_recent_turns,
            max_tool_observations=self._max_tool_observations,
        )
        schema = UnderstandOutput.model_json_schema()
        tokens_used = updated_state.tokens_used
        parsed: UnderstandOutput | None = None
        last_error = ""

        for attempt in range(2):
            response = self._model.generate(messages, response_schema=schema)
            tokens_used += _tokens_from_usage(
                response.usage.prompt_tokens, response.usage.completion_tokens
            )
            try:
                parsed = parse_understand_json(response.content)
                break
            except ValueError as exc:
                last_error = str(exc)[:_MAX_RETRY_ERROR_CHARS]
                if attempt == 0:
                    messages = [
                        *messages,
                        ModelMessage(
                            role="user",
                            content=(
                                f"Invalid JSON output: {last_error}. "
                                "Return only valid JSON matching the schema."
                            ),
                        ),
                    ]

        if parsed is None:
            handover = _make_handover(
                "invalid_model_output",
                f"Understand step failed validation twice: {last_error}",
                "I ran into an internal issue and am passing your request to a human specialist.",
                updated_state.evidence_ids,
            )
            return {
                "case_state": updated_state.model_copy(update={"tokens_used": tokens_used}),
                "pending_handover": handover,
            }

        checklist = list(parsed.checklist)
        known_facts = {**updated_state.known_facts, **parsed.known_facts}
        confirmations = {**updated_state.confirmations, **parsed.confirmations}
        pending_search_query = parsed.search_query.strip()
        new_fp = compute_checklist_fingerprint(checklist)
        needs_search = bool(
            self._retriever is not None
            and (
                (new_fp != prev_fp and bool(checklist))
                or (not original_state.evidence and bool(pending_search_query))
            )
        )

        next_state = updated_state.model_copy(
            update={
                "checklist": checklist,
                "checklist_fingerprint": new_fp,
                "known_facts": known_facts,
                "confirmations": confirmations,
                "pending_search_query": pending_search_query,
                "needs_search": needs_search,
                "tokens_used": tokens_used,
            }
        )
        return {"case_state": next_state, "pending_handover": None}

    def _search(self, state: _GraphState) -> dict[str, Any]:
        case_state = state["case_state"]
        query = case_state.pending_search_query.strip()
        if not query:
            query = " ".join(
                item.description.strip() for item in case_state.checklist if item.status == "open"
            ).strip()

        if self._retriever is None or not query:
            return {
                "case_state": case_state.model_copy(
                    update={
                        "last_searched_fingerprint": case_state.checklist_fingerprint,
                        "needs_search": False,
                        "pending_search_query": "",
                    }
                )
            }

        passages = self._retriever.search(query, top_k=self._search_top_k)
        by_chunk_id: dict[str, EvidenceSnippet] = {
            item.chunk_id: item for item in case_state.evidence
        }
        for passage in passages:
            snippet = EvidenceSnippet(
                chunk_id=passage.chunk_id,
                doc_id=passage.doc_id,
                title=passage.title,
                excerpt=passage.text[:MAX_EVIDENCE_EXCERPT_CHARS],
                score=passage.score,
            )
            existing = by_chunk_id.get(snippet.chunk_id)
            if existing is None or snippet.score >= existing.score:
                by_chunk_id[snippet.chunk_id] = snippet

        ranked = sorted(by_chunk_id.values(), key=lambda item: item.score, reverse=True)
        bounded_evidence = (
            ranked[: self._max_evidence_items] if self._max_evidence_items > 0 else []
        )
        next_state = case_state.model_copy(
            update={
                "evidence": bounded_evidence,
                "evidence_ids": [item.chunk_id for item in bounded_evidence],
                "last_searched_fingerprint": case_state.checklist_fingerprint,
                "search_queries_run": [*case_state.search_queries_run, query],
                "needs_search": False,
                "pending_search_query": "",
            }
        )
        return {"case_state": next_state}

    def _check_limits_decide(self, state: _GraphState) -> dict[str, Any]:
        case_state = state["case_state"]
        elapsed = case_state.elapsed_seconds + max(
            0.0, self._clock() - state["step_started_at"]
        )
        if case_state.tokens_used >= self._limits.max_tokens:
            return {
                "pending_handover": _make_handover(
                    "token_limit_exceeded",
                    f"Case reached max_tokens ({self._limits.max_tokens}).",
                    "I am passing your request to a human specialist to complete this safely.",
                    case_state.evidence_ids,
                )
            }
        if elapsed >= self._limits.max_seconds:
            return {
                "pending_handover": _make_handover(
                    "time_limit_exceeded",
                    f"Case reached max_seconds ({self._limits.max_seconds}).",
                    "I am passing your request to a human specialist to complete this safely.",
                    case_state.evidence_ids,
                )
            }
        return {"pending_handover": None}

    def _decide(self, state: _GraphState) -> dict[str, Any]:
        case_state = state["case_state"]
        messages = build_decide_messages(
            self._decide_prompt,
            self._tools,
            case_state,
            limits=self._limits,
            max_recent_turns=self._max_recent_turns,
            max_tool_observations=self._max_tool_observations,
            max_evidence_items=self._max_evidence_items,
        )
        schema = DecisionEnvelope.model_json_schema()
        tokens_used = case_state.tokens_used
        decision: Decision | None = None
        last_error = ""
        handover_reason = "invalid_model_output"

        for attempt in range(2):
            response = self._model.generate(messages, response_schema=schema)
            tokens_used += _tokens_from_usage(
                response.usage.prompt_tokens, response.usage.completion_tokens
            )
            try:
                candidate = parse_decision_json(response.content)
                if isinstance(candidate, ToolRequestDecision):
                    tool_spec = self._tools_by_name.get(candidate.tool_name)
                    if tool_spec is None:
                        allowed = ", ".join(sorted(self._allowed_tool_names)) or "(none)"
                        raise ValueError(
                            f"Unknown tool_name {candidate.tool_name!r}. "
                            f"If {candidate.tool_name!r} is a sub-tool referenced in policy, "
                            "pass its name as an argument to an appropriate wrapper tool "
                            "from the allowed tools if one exists. "
                            f"Allowed tools: {allowed}."
                        )
                    if not tool_spec.is_write:
                        signature = _canonical_tool_signature(
                            candidate.tool_name, candidate.arguments
                        )
                        if signature in case_state.recent_tool_calls:
                            raise _DuplicateReadToolCallError(
                                f"Read/search tool call {signature} was already executed. "
                                "Do not repeat it; choose different search terms, call a "
                                "different tool, reply using existing evidence, or hand over."
                            )
                decision = candidate
                break
            except _DuplicateReadToolCallError as exc:
                handover_reason = "duplicate_tool_call"
                last_error = str(exc)[:_MAX_RETRY_ERROR_CHARS]
                if attempt == 0:
                    messages = [
                        *messages,
                        ModelMessage(
                            role="user",
                            content=(
                                f"Duplicate tool call: {last_error} "
                                "Return only valid JSON matching the schema."
                            ),
                        ),
                    ]
            except ValueError as exc:
                handover_reason = "invalid_model_output"
                last_error = str(exc)[:_MAX_RETRY_ERROR_CHARS]
                if attempt == 0:
                    messages = [
                        *messages,
                        ModelMessage(
                            role="user",
                            content=(
                                f"Invalid JSON output: {last_error}. "
                                "Return only valid JSON matching the schema."
                            ),
                        ),
                    ]

        if decision is None:
            summary_prefix = (
                "Decide step repeated a duplicate read tool call twice"
                if handover_reason == "duplicate_tool_call"
                else "Decide step failed validation twice"
            )
            handover = _make_handover(
                handover_reason,
                f"{summary_prefix}: {last_error}",
                "I ran into an internal issue and am passing your request to a human specialist.",
                case_state.evidence_ids,
            )
            return {
                "case_state": case_state.model_copy(update={"tokens_used": tokens_used}),
                "pending_handover": handover,
            }

        elapsed = case_state.elapsed_seconds + max(
            0.0, self._clock() - state["step_started_at"]
        )
        recent_turns = case_state.recent_turns
        recent_tool_calls = case_state.recent_tool_calls
        if isinstance(decision, ReplyDecision):
            turns = [
                *recent_turns,
                {"role": "assistant", "text": decision.message[:MAX_TURN_TEXT_CHARS]},
            ]
            recent_turns = turns[-self._max_recent_turns :] if self._max_recent_turns > 0 else []
        elif isinstance(decision, ToolRequestDecision):
            tool_spec = self._tools_by_name[decision.tool_name]
            if not tool_spec.is_write:
                signature = _canonical_tool_signature(decision.tool_name, decision.arguments)
                recent_tool_calls = [*recent_tool_calls, signature][-MAX_RECENT_TOOL_CALLS:]
        next_state = case_state.model_copy(
            update={
                "recent_turns": recent_turns,
                "recent_tool_calls": recent_tool_calls,
                "steps_used": case_state.steps_used + 1,
                "tokens_used": tokens_used,
                "elapsed_seconds": elapsed,
                "last_decision": decision,
                "done": isinstance(decision, HandoverDecision),
            }
        )
        return {
            "case_state": next_state,
            "decision": decision,
            "pending_handover": None,
        }

    def _finalize(self, state: _GraphState) -> dict[str, Any]:
        case_state = state["case_state"]
        handover = state["pending_handover"]
        if handover is None:
            return {}
        elapsed = case_state.elapsed_seconds + max(
            0.0, self._clock() - state["step_started_at"]
        )
        next_state = case_state.model_copy(
            update={
                "elapsed_seconds": elapsed,
                "last_decision": handover,
                "done": True,
            }
        )
        return {
            "case_state": next_state,
            "decision": handover,
            "pending_handover": None,
        }

    def step(self, state: CaseState, event: Event) -> tuple[Decision, CaseState]:
        """Run one understand -> optional search -> decide cycle for an event."""
        _validate_thread_id(state.thread_id)

        initial: _GraphState = {
            "case_state": state,
            "event": event,
            "decision": None,
            "step_started_at": self._clock(),
            "pending_handover": None,
        }
        if self._checkpointer is not None:
            config = {"configurable": {"thread_id": state.thread_id}}
            result = cast(dict[str, Any], self._graph.invoke(initial, config=config))
        else:
            result = cast(dict[str, Any], self._graph.invoke(initial))

        decision = result.get("decision")
        updated_state = result.get("case_state")
        if decision is None or not isinstance(updated_state, CaseState):
            raise RuntimeError("Agent graph terminated without producing a decision and state.")
        return cast(Decision, decision), updated_state

    def get_saved_state(self, thread_id: str) -> CaseState | None:
        """Read the latest checkpointed CaseState for thread_id, if available."""
        _validate_thread_id(thread_id)
        if self._checkpointer is None:
            return None
        snapshot = self._graph.get_state({"configurable": {"thread_id": thread_id}})
        if snapshot is None or not snapshot.values or "case_state" not in snapshot.values:
            return None
        raw = snapshot.values["case_state"]
        if isinstance(raw, CaseState):
            return raw
        return CaseState.model_validate(raw)
