import json
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError
from resolvedesk_core import (
    CaseLimits,
    CaseState,
    ChecklistItem,
    Event,
    EvidenceSnippet,
    HandoverDecision,
    ReplyDecision,
    ToolObservation,
    ToolRequestDecision,
    ToolResultEvent,
    UnderstandOutput,
    UserMessageEvent,
    compute_checklist_fingerprint,
    new_case_state,
    parse_decision_json,
    parse_understand_json,
)


class TestParseDecisionJson:
    def test_bare_reply_tool_request_and_handover(self) -> None:
        reply = parse_decision_json(
            json.dumps(
                {
                    "kind": "reply",
                    "message": "  Your balance is $10.  ",
                    "evidence_ids": ["p1"],
                }
            )
        )
        assert isinstance(reply, ReplyDecision)
        assert reply.message == "Your balance is $10."
        assert reply.evidence_ids == ["p1"]

        tool = parse_decision_json(
            json.dumps(
                {
                    "kind": "tool_request",
                    "tool_name": "  get_balance  ",
                    "arguments": {"account_id": "acc-1"},
                    "evidence_ids": ["p2"],
                    "rationale": "Need live balance.",
                }
            )
        )
        assert isinstance(tool, ToolRequestDecision)
        assert tool.tool_name == "get_balance"
        assert tool.arguments == {"account_id": "acc-1"}

        handover = parse_decision_json(
            json.dumps(
                {
                    "kind": "handover",
                    "reason_code": "fraud_risk",
                    "summary": "Customer reports unauthorized wire.",
                    "customer_message": "Connecting you to a specialist.",
                    "evidence_ids": [],
                }
            )
        )
        assert isinstance(handover, HandoverDecision)
        assert handover.reason_code == "fraud_risk"

    def test_enveloped_decisions(self) -> None:
        raw_reply = json.dumps({"decision": {"kind": "reply", "message": "Hello"}})
        assert isinstance(parse_decision_json(raw_reply), ReplyDecision)

        raw_tool = json.dumps({"decision": {"kind": "tool_request", "tool_name": "list_accounts"}})
        assert isinstance(parse_decision_json(raw_tool), ToolRequestDecision)

        raw_handover = json.dumps(
            {
                "decision": {
                    "kind": "handover",
                    "reason_code": "policy_gap",
                    "summary": "Unclear exception.",
                    "customer_message": "Escalating now.",
                }
            }
        )
        assert isinstance(parse_decision_json(raw_handover), HandoverDecision)

    @pytest.mark.parametrize(
        "fenced",
        [
            '```json\n{"kind": "reply", "message": "Hi ```there```"}\n```',
            '```\n{"kind": "reply", "message": "Hi ```there```"}\n```',
            '```JSON\n{"decision": {"kind": "reply", "message": "Hi ```there```"}}\n```',
            '```json {"kind": "reply", "message": "Hi ```there```"} ```',
        ],
    )
    def test_strips_optional_code_fence_without_mutating_inner_json(self, fenced: str) -> None:
        decision = parse_decision_json(fenced)
        assert isinstance(decision, ReplyDecision)
        assert decision.message == "Hi ```there```"

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "not json",
            '```json\n{"kind": "reply", "message": "unclosed"}',
            '```json\n{"kind": "reply", "message": "hi"}\n```\ntrailing',
            '```python\n{"kind": "reply", "message": "hi"}\n```',
            json.dumps({"kind": "reply", "message": "   "}),
            json.dumps({"kind": "reply", "message": ""}),
            json.dumps({"kind": "reply", "message": "ok", "extra": 1}),
            json.dumps({"decision": {"kind": "reply", "message": "ok"}, "extra": 1}),
            json.dumps({"decision": {"kind": "reply", "message": "ok", "extra": 1}}),
            json.dumps({"kind": "tool_request", "tool_name": "   "}),
            json.dumps(
                {
                    "kind": "handover",
                    "reason_code": "  ",
                    "summary": "s",
                    "customer_message": "m",
                }
            ),
            json.dumps({"kind": "unknown", "message": "hi"}),
            json.dumps({"kind": "reply", "message": 123}),
            json.dumps(["not", "an", "object"]),
        ],
    )
    def test_rejects_invalid_decisions(self, bad_payload: str) -> None:
        with pytest.raises(ValueError):
            parse_decision_json(bad_payload)


class TestParseUnderstandJson:
    def test_valid_plain_and_fenced(self) -> None:
        raw = json.dumps(
            {
                "checklist": [{"id": "c1", "description": "Verify identity", "status": "open"}],
                "known_facts": {"product": "checking"},
                "confirmations": {"close_account": False},
                "search_query": "overdraft waiver policy",
            }
        )
        parsed = parse_understand_json(raw)
        assert isinstance(parsed, UnderstandOutput)
        assert parsed.checklist == [
            ChecklistItem(id="c1", description="Verify identity", status="open")
        ]
        assert parsed.known_facts == {"product": "checking"}
        assert parsed.confirmations == {"close_account": False}
        assert parsed.search_query == "overdraft waiver policy"

        fenced = f"```json\n{raw}\n```"
        assert parse_understand_json(fenced) == parsed

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "{bad",
            json.dumps({"extra": True}),
            json.dumps({"checklist": [{"id": "c1", "description": "   "}]}),
            json.dumps({"checklist": [{"id": "c1", "description": "ok", "status": "pending"}]}),
            json.dumps({"confirmations": {"x": "true"}}),
        ],
    )
    def test_rejects_invalid_understand_output(self, bad_payload: str) -> None:
        with pytest.raises(ValueError):
            parse_understand_json(bad_payload)


class TestEvents:
    def test_event_discriminated_union_and_immutability(self) -> None:
        adapter: TypeAdapter[Event] = TypeAdapter(Event)

        user_event = adapter.validate_python({"kind": "user_message", "text": "Help please"})
        assert isinstance(user_event, UserMessageEvent)
        assert user_event.text == "Help please"

        tool_event = adapter.validate_python(
            {
                "kind": "tool_result",
                "call_id": "call-1",
                "tool_name": "get_balance",
                "summary": "Balance is $100",
                "ok": True,
            }
        )
        assert isinstance(tool_event, ToolResultEvent)
        assert tool_event.ok is True

        with pytest.raises(ValidationError):
            user_event.text = "changed"  # type: ignore[misc]

        with pytest.raises(ValidationError):
            adapter.validate_python({"kind": "other", "text": "x"})

        with pytest.raises(ValidationError):
            adapter.validate_python({"kind": "user_message", "text": "x", "extra": 1})


class TestCaseLimitsAndState:
    def test_case_limits_defaults_and_validation(self) -> None:
        defaults = CaseLimits()
        assert defaults.max_steps == 12
        assert defaults.max_tokens == 60_000
        assert defaults.max_seconds == 120.0

        valid = CaseLimits(max_steps=5, max_tokens=1000, max_seconds=10)
        assert valid.max_seconds == 10.0

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_steps": 0},
            {"max_steps": -1},
            {"max_steps": True},
            {"max_steps": False},
            {"max_tokens": 0},
            {"max_tokens": -5},
            {"max_tokens": True},
            {"max_seconds": 0},
            {"max_seconds": -0.1},
            {"max_seconds": True},
            {"max_seconds": False},
            {"max_seconds": float("nan")},
            {"max_seconds": float("inf")},
            {"max_seconds": float("-inf")},
        ],
    )
    def test_case_limits_rejects_invalid_values(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            CaseLimits(**kwargs)  # type: ignore[arg-type]

    def test_case_state_uuid_defaults_and_id_bounds(self) -> None:
        state = new_case_state()
        assert isinstance(state, CaseState)
        assert UUID(state.case_id).version == 4
        assert UUID(state.thread_id).version == 4

        other = new_case_state()
        assert other.case_id != state.case_id
        assert other.thread_id != state.thread_id

        with pytest.raises(ValidationError):
            new_case_state(thread_id="a" * 256)

        with pytest.raises(ValidationError):
            new_case_state(thread_id="")

        with pytest.raises(ValidationError):
            new_case_state(case_id="b" * 256)

    def test_evidence_snippet_and_tool_observation_bounds(self) -> None:
        snippet = EvidenceSnippet(
            chunk_id="c1",
            doc_id="d1",
            title="Policy",
            excerpt="x" * 2500,
            score=0.9,
        )
        assert len(snippet.excerpt) == 2500

        with pytest.raises(ValidationError):
            EvidenceSnippet(
                chunk_id="c1",
                doc_id="d1",
                title="Policy",
                excerpt="x" * 2501,
                score=0.9,
            )

        obs = ToolObservation(
            tool_name="get_balance",
            call_id="call-1",
            summary="y" * 2000,
            ok=True,
        )
        assert len(obs.summary) == 2000

        with pytest.raises(ValidationError):
            ToolObservation(
                tool_name="get_balance",
                call_id="call-1",
                summary="y" * 2001,
                ok=True,
            )

    def test_recent_tool_calls_bounded_in_case_state(self) -> None:
        fresh = new_case_state()
        assert fresh.recent_tool_calls == []

        raw_calls = [f"KB_search({{\"q\":\"{i}-{'x' * 220}\"}})" for i in range(25)]
        state = CaseState(recent_tool_calls=raw_calls)
        assert len(state.recent_tool_calls) == 20
        assert state.recent_tool_calls[0].startswith('KB_search({"q":"5-')
        assert state.recent_tool_calls[-1].startswith('KB_search({"q":"24-')
        assert all(len(entry) == 200 for entry in state.recent_tool_calls)

    def test_checklist_fingerprint_stability_and_sensitivity(self) -> None:
        a = ChecklistItem(id="1", description="Verify Identity", status="open")
        b = ChecklistItem(id="2", description="Check Fee History", status="done")

        fp1 = compute_checklist_fingerprint([a, b])
        fp2 = compute_checklist_fingerprint([b, a])
        assert fp1 == fp2
        assert len(fp1) == 64

        a_case_ws = ChecklistItem(id="1", description="  verify identity  ", status="open")
        assert compute_checklist_fingerprint([a_case_ws, b]) == fp1

        a_status = ChecklistItem(id="1", description="Verify Identity", status="done")
        assert compute_checklist_fingerprint([a_status, b]) != fp1

        a_desc = ChecklistItem(id="1", description="Verify Address", status="open")
        assert compute_checklist_fingerprint([a_desc, b]) != fp1

        assert compute_checklist_fingerprint([a]) != fp1
