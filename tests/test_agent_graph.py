import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from resolvedesk_core import (
    AgentCore,
    CaseLimits,
    CaseState,
    HandoverDecision,
    ModelMessage,
    ModelResponse,
    ModelUsage,
    PolicyPassage,
    ReplyDecision,
    ResolveDeskAgentCore,
    ToolRequestDecision,
    ToolResultEvent,
    ToolSpec,
    UserMessageEvent,
    new_case_state,
)


@dataclass
class FakeModel:
    responses: list[ModelResponse]
    calls: list[tuple[list[ModelMessage], dict[str, Any] | None]] = field(default_factory=list)

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        self.calls.append((list(messages), response_schema))
        if not self.responses:
            raise AssertionError("FakeModel received more calls than scripted.")
        return self.responses.pop(0)


@dataclass
class FakeRetriever:
    passages_by_query: dict[str, list[PolicyPassage]] = field(default_factory=dict)
    default_passages: list[PolicyPassage] = field(default_factory=list)
    queries: list[tuple[str, int]] = field(default_factory=list)

    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
        self.queries.append((query, top_k))
        found = self.passages_by_query.get(query, self.default_passages)
        return list(found)[:top_k]


class FakeClock:
    def __init__(self, times: list[float]) -> None:
        self._times = list(times)
        self._last = times[-1] if times else 0.0

    def __call__(self) -> float:
        if self._times:
            self._last = self._times.pop(0)
        return self._last


def _resp(
    payload: dict[str, Any] | str,
    *,
    prompt_tokens: int = 20,
    completion_tokens: int = 10,
) -> ModelResponse:
    content = payload if isinstance(payload, str) else json.dumps(payload)
    return ModelResponse(
        content=content,
        usage=ModelUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=0.0001,
        ),
        model="fake-model-v1",
        latency_ms=5.0,
    )


def _sample_tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="get_balance",
            description="Get balance for an account.",
            parameters_schema={
                "type": "object",
                "properties": {"account_id": {"type": "string"}},
                "required": ["account_id"],
            },
            is_write=False,
        )
    ]


def test_agent_core_conforms_to_protocol() -> None:
    core = ResolveDeskAgentCore(FakeModel([]))
    assert isinstance(core, AgentCore)


def test_happy_path_understand_search_decide_reply() -> None:
    model = FakeModel(
        [
            _resp(
                {
                    "checklist": [
                        {
                            "id": "fee-1",
                            "description": "Explain overdraft fee policy",
                            "status": "open",
                        }
                    ],
                    "known_facts": {"account_type": "checking"},
                    "confirmations": {},
                    "search_query": "overdraft fee limit",
                },
                prompt_tokens=30,
                completion_tokens=15,
            ),
            _resp(
                {
                    "kind": "reply",
                    "message": "Overdraft fees are charged at most once per day.",
                    "evidence_ids": ["od:1"],
                },
                prompt_tokens=40,
                completion_tokens=20,
            ),
        ]
    )
    retriever = FakeRetriever(
        passages_by_query={
            "overdraft fee limit": [
                PolicyPassage(
                    chunk_id="od:1",
                    doc_id="od",
                    title="Overdraft Fees",
                    text="Standard overdraft fees apply once per day." + ("z" * 6100),
                    score=0.92,
                    version=1,
                )
            ]
        }
    )
    core = ResolveDeskAgentCore(model, tools=_sample_tools(), retriever=retriever)
    state = new_case_state(case_id="case-happy", thread_id="thread-happy")

    decision, updated = core.step(state, UserMessageEvent(text="How often do overdraft fees hit?"))

    assert isinstance(decision, ReplyDecision)
    assert decision.evidence_ids == ["od:1"]
    assert updated.steps_used == 1
    assert updated.tokens_used == 105
    assert updated.evidence_ids == ["od:1"]
    assert len(updated.evidence[0].excerpt) == 6000
    assert updated.search_queries_run == ["overdraft fee limit"]
    assert updated.last_searched_fingerprint == updated.checklist_fingerprint
    assert updated.needs_search is False
    assert updated.done is False
    assert updated.last_decision == decision
    assert retriever.queries == [("overdraft fee limit", 6)]
    assert len(model.calls) == 2
    # Original state was not mutated.
    assert state.steps_used == 0
    assert state.evidence == []


def test_tool_request_and_result_skips_redundant_search_when_checklist_unchanged() -> None:
    checklist = [{"id": "bal-1", "description": "Check account balance", "status": "open"}]
    model = FakeModel(
        [
            _resp(
                {
                    "checklist": checklist,
                    "known_facts": {},
                    "confirmations": {},
                    "search_query": "balance verification",
                }
            ),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "get_balance",
                    "arguments": {"account_id": "acc-1"},
                    "evidence_ids": ["bal:1"],
                    "rationale": "Look up balance",
                }
            ),
            _resp(
                {
                    "checklist": checklist,
                    "known_facts": {"balance": "$42.00"},
                    "confirmations": {},
                    "search_query": "balance verification",
                }
            ),
            _resp(
                {
                    "kind": "reply",
                    "message": "Your balance is $42.00.",
                    "evidence_ids": ["bal:1"],
                }
            ),
        ]
    )
    retriever = FakeRetriever(
        default_passages=[
            PolicyPassage(
                chunk_id="bal:1",
                doc_id="bal",
                title="Balance Check",
                text="Verify customer before sharing balance.",
                score=0.9,
                version=1,
            )
        ]
    )
    core = ResolveDeskAgentCore(model, tools=_sample_tools(), retriever=retriever)
    state = new_case_state(case_id="case-tool", thread_id="thread-tool")

    d1, s1 = core.step(state, UserMessageEvent(text="What is my balance?"))
    assert isinstance(d1, ToolRequestDecision)
    assert d1.tool_name == "get_balance"
    assert len(retriever.queries) == 1

    d2, s2 = core.step(
        s1,
        ToolResultEvent(
            call_id="call-1", tool_name="get_balance", summary="balance=42.00", ok=True
        ),
    )
    assert isinstance(d2, ReplyDecision)
    assert len(retriever.queries) == 1
    assert s2.steps_used == 2
    assert len(s2.tool_observations) == 1
    assert s2.tool_observations[0].summary == "balance=42.00"
    # Turn 2 understand saw ToolResultEvent once (in "event"), not duplicated in tool_observations.
    turn2_understand_payload = json.loads(model.calls[2][0][1].content)
    assert turn2_understand_payload["tool_observations"] == []
    assert turn2_understand_payload["event"]["summary"] == "balance=42.00"


def test_checklist_change_triggers_new_search_and_deduplicates_evidence() -> None:
    model = FakeModel(
        [
            _resp(
                {
                    "checklist": [{"id": "c1", "description": "Check balance", "status": "open"}],
                    "known_facts": {},
                    "confirmations": {},
                    "search_query": "balance policy",
                }
            ),
            _resp({"kind": "reply", "message": "Checking balance.", "evidence_ids": ["p:1"]}),
            _resp(
                {
                    "checklist": [
                        {"id": "c1", "description": "Check balance", "status": "done"},
                        {"id": "c2", "description": "Report lost card", "status": "open"},
                    ],
                    "known_facts": {},
                    "confirmations": {},
                    "search_query": "lost card replacement",
                }
            ),
            _resp(
                {
                    "kind": "reply",
                    "message": "I can help with your lost card.",
                    "evidence_ids": ["p:2"],
                }
            ),
        ]
    )
    retriever = FakeRetriever(
        passages_by_query={
            "balance policy": [
                PolicyPassage(
                    chunk_id="p:1",
                    doc_id="d1",
                    title="Balance",
                    text="Balance policy text.",
                    score=0.8,
                    version=1,
                )
            ],
            "lost card replacement": [
                PolicyPassage(
                    chunk_id="p:1",
                    doc_id="d1",
                    title="Balance",
                    text="Balance policy text updated.",
                    score=0.85,
                    version=2,
                ),
                PolicyPassage(
                    chunk_id="p:2",
                    doc_id="d2",
                    title="Lost Card",
                    text="Freeze lost card immediately.",
                    score=0.95,
                    version=1,
                ),
            ],
        }
    )
    core = ResolveDeskAgentCore(model, tools=_sample_tools(), retriever=retriever)
    state = new_case_state()

    _, s1 = core.step(state, UserMessageEvent(text="Check my balance."))
    assert s1.evidence_ids == ["p:1"]

    _, s2 = core.step(s1, UserMessageEvent(text="Also I lost my debit card."))
    assert retriever.queries == [("balance policy", 6), ("lost card replacement", 6)]
    assert s2.search_queries_run == ["balance policy", "lost card replacement"]
    assert s2.evidence_ids == ["p:2", "p:1"]
    assert len(s2.evidence) == 2
    assert s2.last_searched_fingerprint == s2.checklist_fingerprint


def test_empty_search_query_falls_back_to_open_checklist_descriptions() -> None:
    model = FakeModel(
        [
            _resp(
                {
                    "checklist": [
                        {"id": "c1", "description": "Dispute duplicate charge", "status": "open"}
                    ],
                    "known_facts": {},
                    "confirmations": {},
                    "search_query": "",
                }
            ),
            _resp({"kind": "reply", "message": "I can help with the dispute."}),
        ]
    )
    retriever = FakeRetriever()
    core = ResolveDeskAgentCore(model, retriever=retriever)

    core.step(new_case_state(), UserMessageEvent(text="I have a duplicate charge."))
    assert retriever.queries == [("Dispute duplicate charge", 6)]


def test_invalid_decide_json_retries_once_and_succeeds() -> None:
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp("not valid json"),
            _resp({"kind": "reply", "message": "Recovered on retry."}),
        ]
    )
    core = ResolveDeskAgentCore(model)

    decision, updated = core.step(new_case_state(), UserMessageEvent(text="Hi"))
    assert isinstance(decision, ReplyDecision)
    assert decision.message == "Recovered on retry."
    assert updated.steps_used == 1
    assert updated.tokens_used == 90
    assert len(model.calls) == 3
    retry_messages = model.calls[2][0]
    assert retry_messages[-1].role == "user"
    assert "Invalid JSON output:" in retry_messages[-1].content


def test_invalid_decide_json_twice_hands_over() -> None:
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp("broken 1"),
            _resp("broken 2"),
        ]
    )
    core = ResolveDeskAgentCore(model)

    decision, updated = core.step(new_case_state(), UserMessageEvent(text="Hi"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "invalid_model_output"
    assert updated.done is True
    assert updated.steps_used == 0
    assert updated.last_decision == decision


def test_invalid_understand_json_twice_hands_over_without_calling_decide() -> None:
    model = FakeModel(
        [
            _resp("{bad json"),
            _resp("{still bad"),
        ]
    )
    core = ResolveDeskAgentCore(model)

    decision, updated = core.step(new_case_state(), UserMessageEvent(text="Help"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "invalid_model_output"
    assert updated.done is True
    assert updated.steps_used == 0
    assert updated.tokens_used == 60
    assert len(model.calls) == 2


def test_unknown_tool_name_retries_once_and_hands_over_when_repeated() -> None:
    bad_tool_decision = {
        "kind": "tool_request",
        "tool_name": "delete_database",
        "arguments": {},
        "evidence_ids": [],
        "rationale": "oops",
    }
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(bad_tool_decision),
            _resp(bad_tool_decision),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=_sample_tools())

    decision, updated = core.step(new_case_state(), UserMessageEvent(text="Hi"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "invalid_model_output"
    assert updated.done is True
    retry_content = model.calls[2][0][-1].content
    assert "Unknown tool_name" in retry_content
    assert "Allowed tools:" in retry_content
    assert "wrapper tool" in retry_content


def test_unknown_tool_name_keeps_wrapper_guidance_when_allowed_list_is_long() -> None:
    many_tools = [
        ToolSpec(
            name=f"account_service_operation_{idx:02d}",
            description="Sample tool.",
            parameters_schema={"type": "object", "properties": {}},
            is_write=False,
        )
        for idx in range(12)
    ]
    assert len(", ".join(tool.name for tool in many_tools)) > 250

    bad_tool_decision = {
        "kind": "tool_request",
        "tool_name": "hidden_subtool",
        "arguments": {},
        "evidence_ids": [],
        "rationale": "referenced in policy",
    }
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(bad_tool_decision),
            _resp(bad_tool_decision),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=many_tools)

    decision, updated = core.step(new_case_state(), UserMessageEvent(text="Hi"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "invalid_model_output"
    assert updated.done is True
    retry_content = model.calls[2][0][-1].content
    assert "Unknown tool_name 'hidden_subtool'." in retry_content
    assert "wrapper tool" in retry_content
    assert "Allowed tools:" in retry_content


def test_max_steps_limit_stops_on_call_four_with_zero_extra_llm_calls() -> None:
    scripted: list[ModelResponse] = []
    for i in range(3):
        scripted.append(
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""})
        )
        scripted.append(_resp({"kind": "reply", "message": f"Step {i + 1}"}))
    model = FakeModel(scripted)
    core = ResolveDeskAgentCore(model, limits=CaseLimits(max_steps=3))
    state = new_case_state()

    for i in range(3):
        decision, state = core.step(state, UserMessageEvent(text=f"msg {i}"))
        assert isinstance(decision, ReplyDecision)
        assert state.steps_used == i + 1

    calls_before_limit = len(model.calls)
    decision, final_state = core.step(state, UserMessageEvent(text="msg 3"))

    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "step_limit_exceeded"
    assert final_state.steps_used == 3
    assert final_state.done is True
    assert len(model.calls) == calls_before_limit


def test_max_tokens_limit_at_start_and_before_decide() -> None:
    model_start = FakeModel([])
    core_start = ResolveDeskAgentCore(model_start, limits=CaseLimits(max_tokens=100))
    state_over = new_case_state().model_copy(update={"tokens_used": 100})

    decision, updated = core_start.step(state_over, UserMessageEvent(text="Hello"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "token_limit_exceeded"
    assert updated.done is True
    assert len(model_start.calls) == 0

    model_mid = FakeModel(
        [
            _resp(
                {"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""},
                prompt_tokens=60,
                completion_tokens=45,
            )
        ]
    )
    core_mid = ResolveDeskAgentCore(model_mid, limits=CaseLimits(max_tokens=100))
    d2, s2 = core_mid.step(new_case_state(), UserMessageEvent(text="Hello"))
    assert isinstance(d2, HandoverDecision)
    assert d2.reason_code == "token_limit_exceeded"
    assert s2.tokens_used == 105
    assert s2.steps_used == 0
    assert len(model_mid.calls) == 1


def test_max_seconds_limit_at_start_and_before_decide() -> None:
    model_start = FakeModel([])
    core_start = ResolveDeskAgentCore(
        model_start,
        limits=CaseLimits(max_seconds=10.0),
        clock=FakeClock([50.0, 50.0]),
    )
    state_over = new_case_state().model_copy(update={"elapsed_seconds": 10.0})

    decision, updated = core_start.step(state_over, UserMessageEvent(text="Hello"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "time_limit_exceeded"
    assert updated.done is True
    assert len(model_start.calls) == 0

    model_mid = FakeModel(
        [_resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""})]
    )
    core_mid = ResolveDeskAgentCore(
        model_mid,
        limits=CaseLimits(max_seconds=10.0),
        clock=FakeClock([100.0, 111.0, 111.5]),
    )
    d2, s2 = core_mid.step(new_case_state(), UserMessageEvent(text="Hello"))
    assert isinstance(d2, HandoverDecision)
    assert d2.reason_code == "time_limit_exceeded"
    assert s2.elapsed_seconds == pytest.approx(11.5)
    assert s2.steps_used == 0
    assert len(model_mid.calls) == 1


def test_in_memory_checkpointer_round_trip() -> None:
    saver = InMemorySaver()
    model = FakeModel(
        [
            _resp(
                {
                    "checklist": [{"id": "c1", "description": "Update address", "status": "open"}],
                    "known_facts": {"city": "Cairo"},
                    "confirmations": {},
                    "search_query": "",
                }
            ),
            _resp({"kind": "reply", "message": "Please confirm the new address."}),
        ]
    )
    core = ResolveDeskAgentCore(model, checkpointer=saver)
    state = new_case_state(case_id="case-ckpt", thread_id="thread-ckpt")

    assert core.get_saved_state("thread-ckpt") is None
    decision, updated = core.step(state, UserMessageEvent(text="Update my address to Cairo"))

    saved = core.get_saved_state("thread-ckpt")
    assert saved is not None
    assert saved.case_id == "case-ckpt"
    assert saved.thread_id == "thread-ckpt"
    assert saved.known_facts == {"city": "Cairo"}
    assert saved.steps_used == 1
    assert saved.last_decision == decision
    assert saved == updated

    core_no_ckpt = ResolveDeskAgentCore(FakeModel([]))
    assert core_no_ckpt.get_saved_state("thread-ckpt") is None


def test_new_event_not_duplicated_and_reply_appended_to_recent_turns() -> None:
    confirm_prompt = "Confirm freezing card ending in 4242? " + ("x" * 2100)
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp({"kind": "reply", "message": confirm_prompt}),
            _resp(
                {
                    "checklist": [],
                    "known_facts": {},
                    "confirmations": {"freeze_card_4242": True},
                    "search_query": "",
                }
            ),
            _resp({"kind": "reply", "message": "Card 4242 is frozen."}),
        ]
    )
    core = ResolveDeskAgentCore(model)
    state = new_case_state()

    d1, s1 = core.step(state, UserMessageEvent(text="Please freeze my card"))
    assert isinstance(d1, ReplyDecision)
    turn1_understand_payload = json.loads(model.calls[0][0][1].content)
    assert turn1_understand_payload["recent_turns"] == []
    assert turn1_understand_payload["event"]["text"] == "Please freeze my card"

    assert len(s1.recent_turns) == 2
    assert s1.recent_turns[0] == {"role": "user", "text": "Please freeze my card"}
    assert s1.recent_turns[1]["role"] == "assistant"
    assert len(s1.recent_turns[1]["text"]) == 2000

    _, s2 = core.step(s1, UserMessageEvent(text="Yes"))
    turn2_understand_payload = json.loads(model.calls[2][0][1].content)
    assert turn2_understand_payload["event"]["text"] == "Yes"
    assert len(turn2_understand_payload["recent_turns"]) == 2
    assert turn2_understand_payload["recent_turns"][1]["role"] == "assistant"
    assert turn2_understand_payload["recent_turns"][1]["text"].startswith(
        "Confirm freezing card ending in 4242?"
    )
    assert s2.confirmations == {"freeze_card_4242": True}
    assert s2.recent_turns[-1] == {"role": "assistant", "text": "Card 4242 is frozen."}


def test_understand_retries_once_and_clamps_negative_tokens() -> None:
    model = FakeModel(
        [
            _resp("not valid json", prompt_tokens=-5, completion_tokens=-10),
            _resp(
                {
                    "checklist": [],
                    "known_facts": {"k": "v"},
                    "confirmations": {},
                    "search_query": "",
                },
                prompt_tokens=12,
                completion_tokens=-3,
            ),
            _resp({"kind": "reply", "message": "OK"}, prompt_tokens=5, completion_tokens=7),
        ]
    )
    core = ResolveDeskAgentCore(model)

    decision, updated = core.step(new_case_state(), UserMessageEvent(text="Hi"))
    assert isinstance(decision, ReplyDecision)
    assert updated.known_facts == {"k": "v"}
    assert updated.steps_used == 1
    assert updated.tokens_used == 24
    assert len(model.calls) == 3
    assert "Invalid JSON output:" in model.calls[1][0][-1].content


def test_step_and_get_saved_state_reject_invalid_thread_id_length() -> None:
    core = ResolveDeskAgentCore(FakeModel([]))
    empty_thread = CaseState.model_construct(thread_id="")
    long_thread = CaseState.model_construct(thread_id="a" * 256)

    with pytest.raises(ValueError, match="thread_id"):
        core.step(empty_thread, UserMessageEvent(text="Hi"))
    with pytest.raises(ValueError, match="thread_id"):
        core.step(long_thread, UserMessageEvent(text="Hi"))
    with pytest.raises(ValueError, match="thread_id"):
        core.get_saved_state("")
    with pytest.raises(ValueError, match="thread_id"):
        core.get_saved_state("a" * 256)


def test_duplicate_read_tool_call_retries_and_succeeds_with_new_query() -> None:
    tools = [
        ToolSpec(
            name="KB_search",
            description="Search policy documents.",
            parameters_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            is_write=False,
        )
    ]
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "KB_search",
                    "arguments": {"query": "PIN lock"},
                    "evidence_ids": [],
                    "rationale": "First search",
                }
            ),
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "KB_search",
                    "arguments": {"query": "PIN lock"},
                    "evidence_ids": [],
                    "rationale": "Accidental repeat",
                }
            ),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "KB_search",
                    "arguments": {"query": "PIN unlock fraud score"},
                    "evidence_ids": [],
                    "rationale": "Refine search terms",
                }
            ),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=tools)
    state = new_case_state()

    d1, s1 = core.step(state, UserMessageEvent(text="My PIN is locked"))
    assert isinstance(d1, ToolRequestDecision)
    assert s1.recent_tool_calls == ['KB_search({"query":"PIN lock"})']

    d2, s2 = core.step(
        s1,
        ToolResultEvent(call_id="c1", tool_name="KB_search", summary="PIN lock overview", ok=True),
    )
    assert isinstance(d2, ToolRequestDecision)
    assert d2.arguments == {"query": "PIN unlock fraud score"}
    assert s2.recent_tool_calls == [
        'KB_search({"query":"PIN lock"})',
        'KB_search({"query":"PIN unlock fraud score"})',
    ]
    retry_prompt = model.calls[4][0][-1].content
    assert "already executed" in retry_prompt
    assert 'KB_search({"query":"PIN lock"})' in retry_prompt


def test_duplicate_read_tool_call_twice_hands_over_without_looping() -> None:
    tools = [
        ToolSpec(
            name="KB_search",
            description="Search policy documents.",
            parameters_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}, "top_k": {"type": "integer"}},
                "required": ["query"],
            },
            is_write=False,
        )
    ]
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "KB_search",
                    "arguments": {"query": "PIN lock", "top_k": 5},
                    "evidence_ids": [],
                    "rationale": "Repeat attempt 1 with reversed key order",
                }
            ),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "KB_search",
                    "arguments": {"top_k": 5, "query": "PIN lock"},
                    "evidence_ids": [],
                    "rationale": "Repeat attempt 2",
                }
            ),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=tools)
    seeded = new_case_state().model_copy(
        update={"recent_tool_calls": ['KB_search({"query":"PIN lock","top_k":5})']}
    )

    decision, updated = core.step(seeded, UserMessageEvent(text="Still need help"))
    assert isinstance(decision, HandoverDecision)
    assert decision.reason_code == "duplicate_tool_call"
    assert updated.done is True
    assert updated.steps_used == 0
    assert len(model.calls) == 3
    assert "already executed" in model.calls[2][0][-1].content


def test_write_tool_is_not_deduplicated_and_read_calls_cap_at_20() -> None:
    tools = [
        ToolSpec(
            name="KB_search",
            description="Search policy documents.",
            parameters_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            is_write=False,
        ),
        ToolSpec(
            name="lock_card",
            description="Freeze a card.",
            parameters_schema={
                "type": "object",
                "properties": {"card_id": {"type": "string"}},
                "required": ["card_id"],
            },
            is_write=True,
        ),
    ]
    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "lock_card",
                    "arguments": {"card_id": "card-1"},
                    "evidence_ids": [],
                    "rationale": "First write proposal",
                }
            ),
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "lock_card",
                    "arguments": {"card_id": "card-1"},
                    "evidence_ids": [],
                    "rationale": "Second write proposal allowed for action gate idempotency",
                }
            ),
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "KB_search",
                    "arguments": {"query": "new-query-20"},
                    "evidence_ids": [],
                    "rationale": "Cap test",
                }
            ),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=tools)
    seeded = new_case_state().model_copy(
        update={"recent_tool_calls": [f'KB_search({{"query":"q-{i}"}})' for i in range(20)]}
    )

    d1, s1 = core.step(seeded, UserMessageEvent(text="Lock card-1"))
    assert isinstance(d1, ToolRequestDecision)
    assert d1.tool_name == "lock_card"
    assert len(s1.recent_tool_calls) == 20

    d2, s2 = core.step(s1, ToolResultEvent(call_id="w1", tool_name="lock_card", summary="ok"))
    assert isinstance(d2, ToolRequestDecision)
    assert d2.tool_name == "lock_card"
    assert len(s2.recent_tool_calls) == 20

    d3, s3 = core.step(s2, ToolResultEvent(call_id="w2", tool_name="lock_card", summary="ok"))
    assert isinstance(d3, ToolRequestDecision)
    assert len(s3.recent_tool_calls) == 20
    assert s3.recent_tool_calls[0] == 'KB_search({"query":"q-1"})'
    assert s3.recent_tool_calls[-1] == 'KB_search({"query":"new-query-20"})'


def test_long_distinct_read_tool_calls_do_not_falsely_collide() -> None:
    tools = [
        ToolSpec(
            name="search_policy",
            description="Search policy documents.",
            parameters_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            is_write=False,
        )
    ]
    shared_prefix = "debit card replacement and international travel policy details " * 4
    assert len(shared_prefix) > 200
    query_a = f"{shared_prefix}variant-alpha"
    query_b = f"{shared_prefix}variant-beta"

    model = FakeModel(
        [
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "search_policy",
                    "arguments": {"query": query_a},
                    "evidence_ids": [],
                    "rationale": "First long query",
                }
            ),
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "search_policy",
                    "arguments": {"query": query_b},
                    "evidence_ids": [],
                    "rationale": "Second long query sharing first 200 chars",
                }
            ),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=tools)

    d1, s1 = core.step(new_case_state(), UserMessageEvent(text="Travel question A"))
    assert isinstance(d1, ToolRequestDecision)
    assert d1.arguments == {"query": query_a}

    d2, s2 = core.step(
        s1,
        ToolResultEvent(call_id="c1", tool_name="search_policy", summary="ok", ok=True),
    )
    assert isinstance(d2, ToolRequestDecision)
    assert d2.arguments == {"query": query_b}
    assert len(s2.recent_tool_calls) == 2
    assert all(len(sig) == 200 for sig in s2.recent_tool_calls)
    assert "#" in s2.recent_tool_calls[0] and "#" in s2.recent_tool_calls[1]
    assert s2.recent_tool_calls[0] != s2.recent_tool_calls[1]
    assert len(model.calls) == 4


def test_failed_read_tool_evicts_signature_allowing_retry_after_intervening_step() -> None:
    tools = [
        ToolSpec(
            name="read_account",
            description="Read account details.",
            parameters_schema={
                "type": "object",
                "properties": {"account_id": {"type": "string"}},
                "required": ["account_id"],
            },
            is_write=False,
        ),
        ToolSpec(
            name="verify_identity",
            description="Check verification status.",
            parameters_schema={
                "type": "object",
                "properties": {"user_id": {"type": "string"}},
                "required": ["user_id"],
            },
            is_write=False,
        ),
    ]
    model = FakeModel(
        [
            # Step 1: request read_account (will fail)
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "read_account",
                    "arguments": {"account_id": "acct-1"},
                    "evidence_ids": [],
                    "rationale": "First attempt before verification",
                }
            ),
            # Step 2: tool result ok=False evicts read_account; call verify_identity
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "verify_identity",
                    "arguments": {"user_id": "u-1"},
                    "evidence_ids": [],
                    "rationale": "Unlock access first",
                }
            ),
            # Step 3: verify_identity ok=True; retry exact same read_account call cleanly
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "read_account",
                    "arguments": {"account_id": "acct-1"},
                    "evidence_ids": [],
                    "rationale": "Retry after verification",
                }
            ),
            # Step 4: read_account ok=True; repeating it now triggers duplicate guard & handover
            _resp({"checklist": [], "known_facts": {}, "confirmations": {}, "search_query": ""}),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "read_account",
                    "arguments": {"account_id": "acct-1"},
                    "evidence_ids": [],
                    "rationale": "Accidental repeat after success",
                }
            ),
            _resp(
                {
                    "kind": "tool_request",
                    "tool_name": "read_account",
                    "arguments": {"account_id": "acct-1"},
                    "evidence_ids": [],
                    "rationale": "Second repeat after success",
                }
            ),
        ]
    )
    core = ResolveDeskAgentCore(model, tools=tools)

    d1, s1 = core.step(new_case_state(), UserMessageEvent(text="Check my account"))
    assert isinstance(d1, ToolRequestDecision)
    assert s1.recent_tool_calls == ['read_account({"account_id":"acct-1"})']

    d2, s2 = core.step(
        s1,
        ToolResultEvent(
            call_id="c1",
            tool_name="read_account",
            summary="Error: Tool not yet available",
            ok=False,
        ),
    )
    assert isinstance(d2, ToolRequestDecision)
    assert d2.tool_name == "verify_identity"
    assert s2.recent_tool_calls == ['verify_identity({"user_id":"u-1"})']

    d3, s3 = core.step(
        s2,
        ToolResultEvent(
            call_id="c2",
            tool_name="verify_identity",
            summary="Verified",
            ok=True,
        ),
    )
    assert isinstance(d3, ToolRequestDecision)
    assert d3.tool_name == "read_account"
    assert d3.arguments == {"account_id": "acct-1"}
    assert s3.recent_tool_calls == [
        'verify_identity({"user_id":"u-1"})',
        'read_account({"account_id":"acct-1"})',
    ]

    d4, s4 = core.step(
        s3,
        ToolResultEvent(
            call_id="c3",
            tool_name="read_account",
            summary="Account active",
            ok=True,
        ),
    )
    assert isinstance(d4, HandoverDecision)
    assert d4.reason_code == "duplicate_tool_call"
    assert s4.done is True
    assert "already executed" in model.calls[8][0][-1].content


def test_failed_read_tool_removes_only_last_matching_signature() -> None:
    core = ResolveDeskAgentCore(FakeModel([]))
    sig_a = 'read_account({"account_id":"acct-1"})'
    sig_b = 'verify_identity({"user_id":"u-1"})'
    state = new_case_state().model_copy(
        update={
            "recent_tool_calls": [sig_a, sig_b, sig_a],
            "last_decision": ToolRequestDecision(
                tool_name="read_account",
                arguments={"account_id": "acct-1"},
            ),
        }
    )

    updated = core._append_event(
        state,
        ToolResultEvent(call_id="c1", tool_name="read_account", summary="Error: temp", ok=False),
    )
    assert updated.recent_tool_calls == [sig_a, sig_b]

    mismatched = core._append_event(
        state,
        ToolResultEvent(call_id="c2", tool_name="other_tool", summary="Error: temp", ok=False),
    )
    assert mismatched.recent_tool_calls == [sig_a, sig_b, sig_a]

    blank_name = core._append_event(
        state,
        ToolResultEvent(call_id="c3", tool_name="", summary="Error: temp", ok=False),
    )
    assert blank_name.recent_tool_calls == [sig_a, sig_b]

    absent = core._append_event(
        state.model_copy(update={"recent_tool_calls": [sig_b]}),
        ToolResultEvent(call_id="c4", tool_name="read_account", summary="Error: temp", ok=False),
    )
    assert absent.recent_tool_calls == [sig_b]
