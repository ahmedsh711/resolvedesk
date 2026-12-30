import json
from pathlib import Path

import pytest
from resolvedesk_core import (
    PROMPT_VERSION,
    CaseLimits,
    CaseState,
    ChecklistItem,
    EvidenceSnippet,
    ToolObservation,
    ToolResultEvent,
    ToolSpec,
    UserMessageEvent,
    build_decide_messages,
    build_understand_messages,
    format_tools_block,
    load_prompt_template,
    new_case_state,
)
from resolvedesk_core.prompts import default_prompts_dir


def _sample_tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="lock_card",
            description="Temporarily freeze a customer card.",
            parameters_schema={
                "type": "object",
                "properties": {"card_id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["card_id"],
            },
            is_write=True,
        ),
        ToolSpec(
            name="get_balance",
            description="Return current account balance.",
            parameters_schema={
                "type": "object",
                "properties": {"account_id": {"type": "string"}},
                "required": ["account_id"],
            },
            is_write=False,
        ),
    ]


def test_prompt_version_and_load_real_templates() -> None:
    assert PROMPT_VERSION == "v2"
    prompts_dir = default_prompts_dir()
    assert prompts_dir.is_dir()

    understand_tpl = load_prompt_template(f"understand_{PROMPT_VERSION}")
    agent_tpl = load_prompt_template(f"agent_{PROMPT_VERSION}")
    assert "checklist" in understand_tpl
    assert "recent_tool_calls" in understand_tpl
    assert "tool_request" in agent_tpl
    assert "recent_tool_calls" in agent_tpl

    # v1 prompt files remain intact and explicitly loadable for reproducibility.
    understand_v1 = load_prompt_template("understand_v1")
    agent_v1 = load_prompt_template("agent_v1")
    assert "checklist" in understand_v1
    assert "tool_request" in agent_v1


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "../pyproject",
        "..\\pyproject",
        "sub/understand_v1",
        "understand_v1.md",
        "understand\x00v1",
        " understand_v1",
    ],
)
def test_load_prompt_template_rejects_traversal_and_invalid_names(bad_name: str) -> None:
    with pytest.raises(ValueError):
        load_prompt_template(bad_name)


def test_load_prompt_template_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_prompt_template("does_not_exist", prompts_dir=tmp_path)


def test_load_prompt_template_custom_dir(tmp_path: Path) -> None:
    (tmp_path / "custom_v1.md").write_text("Custom instructions.", encoding="utf-8")
    assert load_prompt_template("custom_v1", prompts_dir=tmp_path) == "Custom instructions."


def test_format_tools_block_is_deterministic_across_order() -> None:
    tools_a = _sample_tools()
    tools_b = [
        ToolSpec(
            name="get_balance",
            description="Return current account balance.",
            parameters_schema={
                "required": ["account_id"],
                "properties": {"account_id": {"type": "string"}},
                "type": "object",
            },
            is_write=False,
        ),
        ToolSpec(
            name="lock_card",
            description="Temporarily freeze a customer card.",
            parameters_schema={
                "required": ["card_id"],
                "properties": {"reason": {"type": "string"}, "card_id": {"type": "string"}},
                "type": "object",
            },
            is_write=True,
        ),
    ]

    block_a = format_tools_block(tools_a)
    block_b = format_tools_block(tools_b)
    assert block_a == block_b
    assert block_a.index('"get_balance"') < block_a.index('"lock_card"')
    assert '"is_write": true' in block_a
    assert "No tools are available." in format_tools_block([])


def test_understand_messages_keep_static_system_prefix_and_bound_context() -> None:
    tpl = load_prompt_template(f"understand_{PROMPT_VERSION}")
    long_summary = "x" * 2400
    turns = [{"role": "user", "text": f"turn-{i}"} for i in range(12)]
    obs = [
        ToolObservation.model_construct(
            tool_name="get_balance",
            call_id=f"c-{i}",
            summary=long_summary,
            ok=True,
        )
        for i in range(14)
    ]
    recent_calls = [f"KB_search({{\"query\":\"topic-{i}-{'z' * 210}\"}})" for i in range(25)]
    evidence = [
        EvidenceSnippet(
            chunk_id=f"doc:{i}",
            doc_id="doc",
            title="Policy",
            excerpt="SUPER_SECRET_LONG_POLICY_TEXT",
            score=1.0 - i * 0.01,
        )
        for i in range(3)
    ]

    state_turn_1 = CaseState.model_construct(
        case_id="case-1",
        thread_id="thread-1",
        recent_turns=turns,
        tool_observations=obs,
        recent_tool_calls=recent_calls,
        evidence=evidence,
        evidence_ids=[item.chunk_id for item in evidence],
    )
    state_turn_2 = state_turn_1.model_copy(
        update={
            "checklist": [
                ChecklistItem(id="req-1", description="Check overdraft fee", status="open")
            ],
            "known_facts": {"account_type": "checking"},
            "confirmations": {"waive_fee": False},
        }
    )

    msgs_1 = build_understand_messages(tpl, state_turn_1, UserMessageEvent(text="Hello"))
    msgs_2 = build_understand_messages(
        tpl,
        state_turn_2,
        ToolResultEvent(call_id="c-99", tool_name="get_balance", summary="ok", ok=True),
    )

    assert [m.role for m in msgs_1] == ["system", "user"]
    assert msgs_1[0].content == tpl
    assert msgs_1[0].content == msgs_2[0].content
    assert msgs_1[1].content != msgs_2[1].content

    payload_1 = json.loads(msgs_1[1].content)
    assert payload_1["evidence_ids"] == ["doc:0", "doc:1", "doc:2"]
    assert "SUPER_SECRET_LONG_POLICY_TEXT" not in msgs_1[1].content
    assert len(payload_1["recent_turns"]) == 8
    assert payload_1["recent_turns"][0]["text"] == "turn-4"
    assert len(payload_1["tool_observations"]) == 10
    assert payload_1["tool_observations"][0]["call_id"] == "c-4"
    assert all(len(item["summary"]) == 2000 for item in payload_1["tool_observations"])
    assert len(payload_1["recent_tool_calls"]) == 20
    assert payload_1["recent_tool_calls"][0].startswith('KB_search({"query":"topic-5-')
    assert all(len(item) == 200 for item in payload_1["recent_tool_calls"])


def test_decide_messages_keep_static_system_prefix_and_bound_context() -> None:
    tpl = load_prompt_template(f"agent_{PROMPT_VERSION}")
    tools = _sample_tools()
    evidence = [
        EvidenceSnippet.model_construct(
            chunk_id=f"doc:{i}",
            doc_id="doc",
            title=f"Policy {i}",
            excerpt="e" * 6500,
            score=1.0 - i * 0.01,
        )
        for i in range(15)
    ]
    obs = [
        ToolObservation.model_construct(
            tool_name="get_balance",
            call_id=f"c-{i}",
            summary="s" * 2400,
            ok=True,
        )
        for i in range(13)
    ]
    turns = [{"role": "user", "text": f"t-{i}"} for i in range(11)]
    recent_calls = [f"lookup({i})" for i in range(25)]

    state_1 = CaseState.model_construct(
        case_id="case-1",
        thread_id="thread-1",
        evidence=evidence,
        evidence_ids=[e.chunk_id for e in evidence],
        tool_observations=obs,
        recent_tool_calls=recent_calls,
        recent_turns=turns,
        steps_used=2,
        tokens_used=1200,
    )
    state_2 = state_1.model_copy(
        update={
            "checklist": [ChecklistItem(id="c1", description="Freeze debit card", status="open")],
            "steps_used": 3,
            "tokens_used": 2500,
        }
    )

    limits = CaseLimits(max_steps=10, max_tokens=5000, max_seconds=60.0)
    msgs_1 = build_decide_messages(tpl, tools, state_1, limits=limits)
    msgs_2 = build_decide_messages(tpl, list(reversed(tools)), state_2, limits=limits)

    assert [m.role for m in msgs_1] == ["system", "user"]
    assert msgs_1[0].content == msgs_2[0].content
    assert msgs_1[1].content != msgs_2[1].content

    payload_1 = json.loads(msgs_1[1].content)
    assert len(payload_1["evidence"]) == 12
    assert all(len(item["excerpt"]) == 6000 for item in payload_1["evidence"])
    assert len(payload_1["tool_observations"]) == 10
    assert all(len(item["summary"]) == 2000 for item in payload_1["tool_observations"])
    assert len(payload_1["recent_tool_calls"]) == 20
    assert payload_1["recent_tool_calls"][0] == "lookup(5)"
    assert payload_1["recent_tool_calls"][-1] == "lookup(24)"
    assert len(payload_1["recent_turns"]) == 8
    assert payload_1["budget"] == {"remaining_steps": 8, "remaining_tokens": 3800}

    payload_2 = json.loads(msgs_2[1].content)
    assert payload_2["budget"] == {"remaining_steps": 7, "remaining_tokens": 2500}


def test_understand_messages_clip_oversized_events_and_recent_turns() -> None:
    tpl = load_prompt_template(f"understand_{PROMPT_VERSION}")
    state = new_case_state(case_id="case-clip", thread_id="thread-clip").model_copy(
        update={
            "recent_turns": [
                {"role": "user", "text": "u" * 2500},
                {"role": "assistant", "text": "a" * 2600},
            ]
        }
    )

    user_msgs = build_understand_messages(tpl, state, UserMessageEvent(text="m" * 2800))
    user_payload = json.loads(user_msgs[1].content)
    assert len(user_payload["event"]["text"]) == 2000
    assert len(user_payload["recent_turns"][0]["text"]) == 2000
    assert len(user_payload["recent_turns"][1]["text"]) == 2000

    tool_msgs = build_understand_messages(
        tpl,
        state,
        ToolResultEvent(call_id="c-1", tool_name="get_balance", summary="r" * 2400, ok=True),
    )
    tool_payload = json.loads(tool_msgs[1].content)
    assert len(tool_payload["event"]["summary"]) == 2000
    assert len(tool_payload["recent_turns"][0]["text"]) == 2000

    decide_msgs = build_decide_messages(load_prompt_template(f"agent_{PROMPT_VERSION}"), [], state)
    decide_payload = json.loads(decide_msgs[1].content)
    assert len(decide_payload["recent_turns"][0]["text"]) == 2000
    assert len(decide_payload["recent_turns"][1]["text"]) == 2000
