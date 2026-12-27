"""tau2 adapter that runs the production ResolveDeskAgentCore inside tau2-bench.

Module-level translation helpers and the local BM25 policy retriever depend only
on the stdlib and ``resolvedesk_core`` so they can be imported and tested without
``tau2`` installed. Benchmark and provider SDK imports happen lazily.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

from resolvedesk_core.decisions import (
    Decision,
    Event,
    HandoverDecision,
    ReplyDecision,
    ToolRequestDecision,
    ToolResultEvent,
    UserMessageEvent,
)
from resolvedesk_core.graph import ResolveDeskAgentCore
from resolvedesk_core.ports import (
    ModelMessage,
    ModelResponse,
    ModelUsage,
    PolicyPassage,
    PolicyRetriever,
    ToolSpec,
)
from resolvedesk_core.prompts import MAX_OBSERVATION_SUMMARY_CHARS
from resolvedesk_core.state import CaseLimits, CaseState, new_case_state

SCRIPT_DIR = Path(__file__).resolve().parent

AGENT_REGISTRY_NAME = "resolvedesk"
TRANSFER_TOOL_NAME = "transfer_to_human_agents"
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

DEFAULT_PACE_RPM = 12
DEFAULT_PACE_TPM = 200_000
DEFAULT_MAX_429_RETRIES = 6
DEFAULT_MAX_NETWORK_RETRIES = 3
_RETRY_BUFFER_SECONDS = 2.0
_FALLBACK_BACKOFFS: tuple[float, ...] = (15.0, 30.0, 60.0, 60.0, 60.0, 60.0)
_NETWORK_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 10.0, 20.0)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Mirrors tau2.domains.banking_knowledge.tools.TransferReasonLiteral verbatim.
VALID_TRANSFER_REASONS: frozenset[str] = frozenset(
    {
        "fraud_or_security_concern",
        "account_closure_request",
        "deceased_account_holder",
        "legal_or_regulatory_matter",
        "account_ownership_dispute",
        "complex_billing_dispute",
        "abusive_customer_behavior",
        "third_party_inquiry",
        "technical_system_error",
        "unconfirmed_external_communication",
        "customer_demands_after_unavailable_offer_refusal",
        "kb_search_unsuccessful_customer_requests_transfer",
        "specialized_department_required",
        "accessibility_or_special_needs",
        "customer_frustrated_demands_human",
        "supervisor_request_service_complaint",
        "customer_requests_human_no_specific_reason",
        "request_completed_customer_wants_human_followup",
        "other",
    }
)

_CORE_ERROR_REASON_CODES: frozenset[str] = frozenset(
    {
        "step_limit_exceeded",
        "token_limit_exceeded",
        "time_limit_exceeded",
        "invalid_model_output",
    }
)


def _load_tau2_paced() -> ModuleType:
    module_name = "_rd_tau2_paced"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT_DIR / "tau2_paced.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load tau2_paced.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def map_handover_reason(reason_code: str) -> str:
    """Map an agent core handover reason code to a valid tau2 transfer reason."""
    normalized = reason_code.strip()
    if normalized in VALID_TRANSFER_REASONS:
        return normalized
    if normalized in _CORE_ERROR_REASON_CODES:
        return "technical_system_error"
    return "other"


def decision_to_payload(
    decision: Decision,
    *,
    available_tool_names: frozenset[str],
    call_id_factory: Callable[[], str],
) -> dict[str, Any]:
    """Translate a core Decision into a tau2 AssistantMessage-compatible dict."""
    if isinstance(decision, ReplyDecision):
        return {
            "role": "assistant",
            "content": decision.message,
            "tool_calls": None,
        }

    if isinstance(decision, ToolRequestDecision):
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id_factory(),
                    "name": decision.tool_name,
                    "arguments": dict(decision.arguments),
                    "requestor": "assistant",
                }
            ],
        }

    if isinstance(decision, HandoverDecision):
        if TRANSFER_TOOL_NAME in available_tool_names:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id_factory(),
                        "name": TRANSFER_TOOL_NAME,
                        "arguments": {
                            "summary": decision.summary,
                            "reason": map_handover_reason(decision.reason_code),
                        },
                        "requestor": "assistant",
                    }
                ],
            }
        return {
            "role": "assistant",
            "content": decision.customer_message,
            "tool_calls": None,
        }

    raise TypeError(f"Unsupported decision type: {type(decision).__name__}")


def _format_single_tool_summary(message: dict[str, Any]) -> str:
    content = "" if message.get("content") is None else str(message.get("content"))
    label = str(message.get("tool_name") or message.get("name") or message.get("id") or "tool")
    status = " ERROR" if bool(message.get("error", False)) else ""
    return f"[{label}{status}] {content}"


def event_from_message_dict(message: dict[str, Any]) -> Event:
    """Translate a tau2 incoming user, tool, or multi-tool message dict to an Event."""
    role = message.get("role")
    if role == "user":
        content = message.get("content")
        return UserMessageEvent(text="" if content is None else str(content))

    if role == "tool":
        tool_messages = message.get("tool_messages")
        if isinstance(tool_messages, list):
            if not tool_messages:
                return ToolResultEvent(
                    call_id="",
                    tool_name="multi_tool",
                    summary="",
                    ok=True,
                )
            call_ids: list[str] = []
            tool_names: list[str] = []
            parts: list[str] = []
            all_ok = True
            count = len(tool_messages)
            separator = "\n"
            available = max(0, MAX_OBSERVATION_SUMMARY_CHARS - len(separator) * (count - 1))
            base_budget, remainder = divmod(available, count)
            for idx, item in enumerate(tool_messages):
                if not isinstance(item, dict):
                    raise ValueError("Each item in tool_messages must be a dict")
                item_id = str(item.get("id") or "")
                if item_id:
                    call_ids.append(item_id)
                item_name = str(item.get("tool_name") or item.get("name") or "tool")
                if item_name not in tool_names:
                    tool_names.append(item_name)
                if bool(item.get("error", False)):
                    all_ok = False
                item_budget = base_budget + (1 if idx < remainder else 0)
                parts.append(_format_single_tool_summary(item)[:item_budget])
            combined = separator.join(parts)[:MAX_OBSERVATION_SUMMARY_CHARS]
            return ToolResultEvent(
                call_id=",".join(call_ids),
                tool_name=",".join(tool_names),
                summary=combined,
                ok=all_ok,
            )

        call_id = str(message.get("id") or "")
        tool_name = str(message.get("tool_name") or message.get("name") or "")
        content = "" if message.get("content") is None else str(message.get("content"))
        ok = not bool(message.get("error", False))
        return ToolResultEvent(
            call_id=call_id,
            tool_name=tool_name,
            summary=content[:MAX_OBSERVATION_SUMMARY_CHARS],
            ok=ok,
        )

    raise ValueError(f"Unsupported incoming message role for agent event: {role!r}")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _chunk_policy_text(text: str, *, max_chars: int = 1200) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", cleaned) if part.strip()]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for para in paragraphs:
        if len(para) > max_chars:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                current_len = 0
            for start in range(0, len(para), max_chars):
                chunks.append(para[start : start + max_chars])
            continue
        added = len(para) + (2 if current else 0)
        if current and current_len + added > max_chars:
            chunks.append("\n\n".join(current))
            current = [para]
            current_len = len(para)
        else:
            current.append(para)
            current_len += added

    if current:
        chunks.append("\n\n".join(current))
    return chunks


class LocalKeywordPolicyRetriever:
    """Pure-Python Okapi BM25 retriever conforming to PolicyRetriever."""

    def __init__(
        self,
        passages: Sequence[PolicyPassage],
        *,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self._passages = tuple(passages)
        self._k1 = k1
        self._b = b
        self._term_freqs: list[Counter[str]] = []
        self._doc_lengths: list[int] = []
        doc_freqs: Counter[str] = Counter()

        for passage in self._passages:
            tokens = _tokenize(f"{passage.title} {passage.text}")
            counts = Counter(tokens)
            self._term_freqs.append(counts)
            self._doc_lengths.append(len(tokens))
            for term in counts:
                doc_freqs[term] += 1

        self._num_docs = len(self._passages)
        self._avgdl = (
            sum(self._doc_lengths) / self._num_docs if self._num_docs > 0 else 0.0
        )
        self._idf: dict[str, float] = {
            term: math.log((self._num_docs - df + 0.5) / (df + 0.5) + 1.0)
            for term, df in doc_freqs.items()
        }

    @classmethod
    def from_documents(
        cls,
        documents: Sequence[tuple[str, str, str]],
        *,
        version: int = 1,
    ) -> LocalKeywordPolicyRetriever:
        """Build a retriever from (doc_id, title, text) tuples."""
        passages = [
            PolicyPassage(
                chunk_id=f"{doc_id}#c{idx}",
                doc_id=doc_id,
                title=title,
                text=text,
                score=0.0,
                version=version,
            )
            for idx, (doc_id, title, text) in enumerate(documents)
        ]
        return cls(passages)

    @classmethod
    def from_policy_text(
        cls,
        policy_text: str,
        *,
        doc_id: str = "domain_policy",
        title: str = "Domain Policy",
        chunk_chars: int = 1200,
    ) -> LocalKeywordPolicyRetriever:
        """Split a domain policy string into paragraph chunks and index them."""
        chunks = _chunk_policy_text(policy_text, max_chars=chunk_chars)
        docs = [(doc_id, f"{title} ({idx + 1})", chunk) for idx, chunk in enumerate(chunks)]
        return cls.from_documents(docs)

    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
        """Return up to top_k passages ranked by Okapi BM25 score."""
        if top_k <= 0 or self._num_docs == 0:
            return []
        query_terms = _tokenize(query)
        if not query_terms:
            return []

        avgdl = self._avgdl if self._avgdl > 0.0 else 1.0
        scored: list[tuple[float, int]] = []
        for idx, counts in enumerate(self._term_freqs):
            dl = self._doc_lengths[idx]
            norm = 1.0 - self._b + self._b * (dl / avgdl)
            score = 0.0
            for term in query_terms:
                tf = counts.get(term, 0)
                if tf == 0:
                    continue
                idf = self._idf.get(term, 0.0)
                score += idf * (tf * (self._k1 + 1.0)) / (tf + self._k1 * norm)
            if score > 0.0:
                scored.append((score, idx))

        scored.sort(key=lambda item: (-item[0], item[1]))
        results: list[PolicyPassage] = []
        for score, idx in scored[:top_k]:
            p = self._passages[idx]
            results.append(
                PolicyPassage(
                    chunk_id=p.chunk_id,
                    doc_id=p.doc_id,
                    title=p.title,
                    text=p.text,
                    score=score,
                    version=p.version,
                )
            )
        return results


def _resolve_provider_config(llm: str) -> tuple[str, str, str]:
    """Resolve (model, base_url, api_key) for gemini/... or openrouter/... names."""
    if not llm or not llm.strip():
        raise ValueError("llm model identifier must be non-empty")
    raw = llm.strip()
    if raw.startswith("gemini/"):
        model = raw.removeprefix("gemini/").strip()
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY environment variable is required for gemini/*")
        return model, GEMINI_OPENAI_BASE_URL, api_key
    if raw.startswith("openrouter/"):
        model = raw.removeprefix("openrouter/").strip()
        api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "OPENROUTER_API_KEY environment variable is required for openrouter/*"
            )
        return model, OPENROUTER_BASE_URL, api_key
    raise ValueError(
        f"Unsupported agent LLM prefix for ResolveDesk adapter: {raw!r}. "
        "Expected 'gemini/<model>' or 'openrouter/<model>'."
    )


@dataclass(slots=True)
class PacedOpenAIModelPort:
    """OpenAI-compatible ModelPort paced and retried via tau2_paced helpers."""

    model: str
    base_url: str
    api_key: str = field(repr=False)
    max_rpm: int = DEFAULT_PACE_RPM
    max_tpm: int = DEFAULT_PACE_TPM
    max_429_retries: int = DEFAULT_MAX_429_RETRIES
    max_network_retries: int = DEFAULT_MAX_NETWORK_RETRIES
    clock: Callable[[], float] = time.monotonic
    sleeper: Callable[[float], None] = time.sleep
    _client: Any = field(default=None, init=False, repr=False)
    _pacer: Any = field(default=None, init=False, repr=False)
    _paced_mod: ModuleType = field(init=False, repr=False)
    _total_sleep_seconds: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self._paced_mod = _load_tau2_paced()
        if self.max_rpm > 0:
            self._pacer = self._paced_mod.RatePacer(
                self.max_rpm,
                self.max_tpm,
                clock=self.clock,
                sleeper=self.sleeper,
            )
        else:
            self._pacer = None

    @property
    def total_sleep_seconds(self) -> float:
        """Cumulative seconds spent in pacing waits and retry backoffs."""
        return self._total_sleep_seconds

    @classmethod
    def from_llm_name(
        cls,
        llm: str,
        *,
        max_rpm: int | None = None,
        max_tpm: int | None = None,
    ) -> PacedOpenAIModelPort:
        model, base_url, api_key = _resolve_provider_config(llm)
        rpm = (
            max_rpm
            if max_rpm is not None
            else int(os.getenv("TAU2_PACE_RPM", str(DEFAULT_PACE_RPM)))
        )
        tpm = (
            max_tpm
            if max_tpm is not None
            else int(os.getenv("TAU2_PACE_TPM", str(DEFAULT_PACE_TPM)))
        )
        return cls(
            model=model,
            base_url=base_url,
            api_key=api_key,
            max_rpm=rpm,
            max_tpm=max(1, tpm) if rpm > 0 else tpm,
        )

    def _get_client(self) -> Any:
        if self._client is None:
            openai_mod: Any = importlib.import_module("openai")
            self._client = openai_mod.OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                max_retries=0,
            )
        return self._client

    def _sleep(self, seconds: float) -> None:
        if seconds > 0.0:
            self.sleeper(seconds)
            self._total_sleep_seconds += seconds

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "timeout": timeout_s,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}

        estimated = self._paced_mod.estimate_input_tokens(payload)
        client = self._get_client()
        rate_limit_attempt = 0
        network_attempt = 0
        start_ts = self.clock()

        while True:
            if self._pacer is not None:
                slept = float(self._pacer.wait_before_call(estimated))
                self._total_sleep_seconds += max(0.0, slept)
            try:
                response = client.chat.completions.create(**payload)
            except Exception as exc:
                msg = self._paced_mod.redact_secrets(str(exc))
                if self._paced_mod.is_rate_limit_error(exc, msg):
                    if (
                        not self._paced_mod.is_daily_quota_error(msg)
                        and rate_limit_attempt < self.max_429_retries
                    ):
                        parsed = self._paced_mod.parse_retry_delay_seconds(msg)
                        fallback = _FALLBACK_BACKOFFS[
                            min(rate_limit_attempt, len(_FALLBACK_BACKOFFS) - 1)
                        ]
                        delay = (parsed if parsed is not None else fallback) + _RETRY_BUFFER_SECONDS
                        rate_limit_attempt += 1
                        print(
                            f"[resolvedesk_agent] 429 rate limit, retrying in {delay:.1f}s "
                            f"(attempt {rate_limit_attempt}/{self.max_429_retries})",
                            file=sys.stderr,
                            flush=True,
                        )
                        self._sleep(delay)
                        continue
                    raise RuntimeError(f"Model request failed (rate limit): {msg}") from None
                if (
                    self._paced_mod.is_transient_network_error(exc, msg)
                    and network_attempt < self.max_network_retries
                ):
                    network_attempt += 1
                    delay = _NETWORK_BACKOFF_SECONDS[
                        min(network_attempt - 1, len(_NETWORK_BACKOFF_SECONDS) - 1)
                    ]
                    print(
                        f"[resolvedesk_agent] transient network error, retrying in {delay:.1f}s "
                        f"(attempt {network_attempt}/{self.max_network_retries})",
                        file=sys.stderr,
                        flush=True,
                    )
                    self._sleep(delay)
                    continue
                raise RuntimeError(f"Model request failed: {msg}") from None

            end_ts = self.clock()
            choices = getattr(response, "choices", None)
            if not choices:
                raise RuntimeError("Model response contained no choices")
            raw_content = choices[0].message.content
            content = raw_content if isinstance(raw_content, str) else ""
            usage = getattr(response, "usage", None)
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            if self._pacer is not None:
                self._pacer.record_tokens(prompt_tokens, reserved_tokens=estimated)
            model_name = str(getattr(response, "model", None) or self.model)
            return ModelResponse(
                content=content,
                usage=ModelUsage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=0.0,
                ),
                model=model_name,
                latency_ms=max(0.0, (end_ts - start_ts) * 1000.0),
            )


def _tool_spec_from_openai_schema(schema: dict[str, Any]) -> ToolSpec:
    fn = schema.get("function", {})
    name = str(fn.get("name") or "")
    description = str(fn.get("description") or "")
    parameters = fn.get("parameters")
    params_schema = dict(parameters) if isinstance(parameters, dict) else {"type": "object"}
    return ToolSpec(
        name=name,
        description=description,
        parameters_schema=params_schema,
        is_write=False,
    )


def build_tau2_agent_class() -> tuple[type[Any], type[Any]]:
    """Lazily import tau2 and return (Tau2ResolveDeskAgent, Tau2ResolveDeskState)."""
    from pydantic import BaseModel, Field
    from tau2.agent.base_agent import HalfDuplexAgent
    from tau2.data_model.message import (
        AssistantMessage,
        MultiToolMessage,
        ToolCall,
        ToolMessage,
        UserMessage,
    )

    class Tau2ResolveDeskState(BaseModel):
        """Serializable state wrapper carried by tau2 between turns."""

        case_state_json: str
        call_id_to_name: dict[str, str] = Field(default_factory=dict)

    class Tau2ResolveDeskAgent(HalfDuplexAgent[Tau2ResolveDeskState]):  # type: ignore[misc]
        """HalfDuplexAgent wrapping the production ResolveDeskAgentCore."""

        def __init__(
            self,
            tools: list[Any],
            domain_policy: str,
            llm: str | None = None,
            llm_args: dict[str, Any] | None = None,
            *,
            model: Any | None = None,
            retriever: PolicyRetriever | None = None,
            limits: CaseLimits | None = None,
            additional_stop_tool_names: frozenset[str] = frozenset(),
        ) -> None:
            super().__init__(tools=tools, domain_policy=domain_policy)
            self.llm = llm
            self.llm_args = dict(llm_args) if llm_args else {}
            self.additional_stop_tool_names = additional_stop_tool_names

            tool_specs = [
                _tool_spec_from_openai_schema(tool.openai_schema) for tool in tools
            ]
            self._available_tool_names = frozenset(spec.name for spec in tool_specs)

            if model is None:
                if not llm:
                    raise ValueError("Either model or llm must be provided")
                model = PacedOpenAIModelPort.from_llm_name(llm)

            effective_retriever = retriever
            if effective_retriever is None and domain_policy.strip():
                effective_retriever = LocalKeywordPolicyRetriever.from_policy_text(domain_policy)

            if hasattr(model, "total_sleep_seconds"):
                def active_clock() -> float:
                    return time.monotonic() - float(model.total_sleep_seconds)
            else:
                active_clock = time.monotonic

            self._core = ResolveDeskAgentCore(
                model=model,
                tools=tool_specs,
                retriever=effective_retriever,
                limits=limits,
                clock=active_clock,
            )

        def is_stop(self, message: Any) -> bool:
            return any(
                call.name in self.additional_stop_tool_names
                for call in (message.tool_calls or [])
            )

        def get_init_state(
            self, message_history: list[Any] | None = None
        ) -> Tau2ResolveDeskState:
            case_state = new_case_state()
            if message_history:
                turns: list[dict[str, str]] = []
                for msg in message_history:
                    role = getattr(msg, "role", None)
                    content = getattr(msg, "content", None)
                    if role in {"user", "assistant"} and isinstance(content, str) and content:
                        turns.append({"role": role, "text": content[:2000]})
                if turns:
                    case_state = case_state.model_copy(update={"recent_turns": turns[-8:]})
            return Tau2ResolveDeskState(
                case_state_json=case_state.model_dump_json(),
                call_id_to_name={},
            )

        def _to_message_dict(
            self, message: Any, call_id_to_name: dict[str, str]
        ) -> dict[str, Any]:
            if isinstance(message, UserMessage):
                if message.is_audio:
                    raise ValueError("Audio user messages are not supported in Release 1.")
                return {"role": "user", "content": message.content}

            if isinstance(message, MultiToolMessage):
                return {
                    "role": "tool",
                    "tool_messages": [
                        {
                            "id": tm.id,
                            "tool_name": call_id_to_name.get(tm.id, ""),
                            "content": tm.content,
                            "error": tm.error,
                        }
                        for tm in message.tool_messages
                    ],
                }

            if isinstance(message, ToolMessage):
                return {
                    "role": "tool",
                    "id": message.id,
                    "tool_name": call_id_to_name.get(message.id, ""),
                    "content": message.content,
                    "error": message.error,
                }

            raise ValueError(f"Unsupported input message type: {type(message).__name__}")

        def generate_next_message(
            self, message: Any, state: Tau2ResolveDeskState
        ) -> tuple[Any, Tau2ResolveDeskState]:
            case_state = CaseState.model_validate_json(state.case_state_json)
            call_map = dict(state.call_id_to_name)
            event = event_from_message_dict(self._to_message_dict(message, call_map))

            decision, updated_case_state = self._core.step(case_state, event)
            payload = decision_to_payload(
                decision,
                available_tool_names=self._available_tool_names,
                call_id_factory=lambda: f"call_{uuid4().hex[:12]}",
            )

            tool_calls: list[ToolCall] | None = None
            raw_calls = payload.get("tool_calls")
            if raw_calls:
                tool_calls = [
                    ToolCall(
                        id=tc["id"],
                        name=tc["name"],
                        arguments=tc["arguments"],
                        requestor=tc.get("requestor", "assistant"),
                    )
                    for tc in raw_calls
                ]
                for tc in tool_calls:
                    call_map[tc.id] = tc.name

            assistant_message = AssistantMessage(
                role="assistant",
                content=payload.get("content"),
                tool_calls=tool_calls,
            )
            next_state = Tau2ResolveDeskState(
                case_state_json=updated_case_state.model_dump_json(),
                call_id_to_name=call_map,
            )
            return assistant_message, next_state

    return Tau2ResolveDeskAgent, Tau2ResolveDeskState


def create_resolvedesk_agent(tools: list[Any], domain_policy: str, **kwargs: Any) -> Any:
    """Factory registered under 'resolvedesk' in the tau2 registry."""
    agent_cls, _ = build_tau2_agent_class()
    return agent_cls(
        tools=tools,
        domain_policy=domain_policy,
        llm=kwargs.get("llm"),
        llm_args=kwargs.get("llm_args"),
        model=kwargs.get("model"),
        retriever=kwargs.get("retriever"),
        limits=kwargs.get("limits"),
        additional_stop_tool_names=kwargs.get("additional_stop_tool_names", frozenset()),
    )


def register_resolvedesk_agent() -> None:
    """Idempotently register the 'resolvedesk' agent factory in tau2."""
    from tau2.registry import registry

    if registry.get_agent_factory(AGENT_REGISTRY_NAME) is None:
        registry.register_agent_factory(create_resolvedesk_agent, AGENT_REGISTRY_NAME)


def main() -> None:
    """Install LiteLLM pacing for user_llm when enabled, register 'resolvedesk', and run cli."""
    max_rpm = int(os.getenv("TAU2_PACE_RPM", str(DEFAULT_PACE_RPM)))
    max_tpm = int(os.getenv("TAU2_PACE_TPM", str(DEFAULT_PACE_TPM)))
    max_429_retries = int(os.getenv("TAU2_MAX_429_RETRIES", str(DEFAULT_MAX_429_RETRIES)))
    if max_rpm > 0:
        tau2_paced = _load_tau2_paced()
        tau2_paced.install_litellm_pacer(max_rpm, max_tpm, max_429_retries)

    register_resolvedesk_agent()
    tau2_cli: Any = importlib.import_module("tau2.cli")
    tau2_cli.main()


if __name__ == "__main__":
    main()
