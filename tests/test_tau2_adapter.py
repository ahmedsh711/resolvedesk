from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from resolvedesk_core.decisions import (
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
from resolvedesk_core.state import CaseLimits, new_case_state

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "evals" / "scripts"
SPLIT_PATH = REPO_ROOT / "evals" / "splits" / "banking_knowledge_v1.json"


def _load_script(name: str, filename: str) -> ModuleType:
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_split() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(SPLIT_PATH.read_text(encoding="utf-8"))
    return data


def test_adapter_module_imports_without_tau2() -> None:
    blocked = ("tau2", "litellm", "openai")
    saved = {name: sys.modules.pop(name, None) for name in blocked}
    try:
        adapter = _load_script("rd_tau2_adapter_clean", "tau2_resolvedesk_agent.py")
        assert hasattr(adapter, "decision_to_payload")
        for name in blocked:
            assert name not in sys.modules
    finally:
        for name, module in saved.items():
            if module is not None:
                sys.modules[name] = module


def test_select_split_task_ids_allows_dev_and_val_blocks_all_test_and_cross_split() -> None:
    runner = _load_script("rd_run_agent_eval", "run_agent_eval.py")
    split = _load_split()
    assert len(split["dev"]) == 30
    assert len(split["val"]) == 20
    assert len(split["test"]) == 47

    assert runner.select_split_task_ids(split, split_name="dev") == split["dev"]
    assert runner.select_split_task_ids(split, split_name="dev", num_tasks=4) == split["dev"][:4]
    assert runner.select_split_task_ids(split, split_name="val") == split["val"]
    assert runner.select_split_task_ids(split, split_name="val", num_tasks=3) == split["val"][:3]

    # Block every single one of the 47 test task IDs under both dev and val without echoing ID.
    for test_id in split["test"]:
        for split_name in ("dev", "val"):
            with pytest.raises(ValueError, match="blocked test split") as exc_info:
                runner.select_split_task_ids(
                    split, split_name=split_name, task_ids=[str(test_id)]
                )
            assert str(test_id) not in str(exc_info.value)

    # Cross-split blocking without echoing ID.
    val_id = str(split["val"][0])
    dev_id = str(split["dev"][0])
    with pytest.raises(ValueError, match="outside requested 'dev' split") as dev_exc:
        runner.select_split_task_ids(split, split_name="dev", task_ids=[dev_id, val_id])
    assert val_id not in str(dev_exc.value)

    with pytest.raises(ValueError, match="outside requested 'val' split") as val_exc:
        runner.select_split_task_ids(split, split_name="val", task_ids=[val_id, dev_id])
    assert dev_id not in str(val_exc.value)

    # Unknown ID and direct 'test' split selection rejected.
    with pytest.raises(ValueError, match="unknown task ID") as unk_exc:
        runner.select_split_task_ids(split, split_name="dev", task_ids=["unknown_secret_id_99"])
    assert "unknown_secret_id_99" not in str(unk_exc.value)

    with pytest.raises(ValueError, match="split must be one of"):
        runner.select_split_task_ids(split, split_name="test")

    with pytest.raises(ValueError):
        runner.select_split_task_ids(split, split_name="dev", num_tasks=0)

    with pytest.raises(ValueError):
        runner.select_split_task_ids(split, split_name="val", num_tasks=len(split["val"]) + 1)


@pytest.mark.parametrize("agent", ["resolvedesk", "llm_agent"])
@pytest.mark.parametrize("split_name", ["dev", "val"])
def test_run_agent_eval_dry_run_command_and_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    split_name: str,
) -> None:
    runner = _load_script("rd_run_agent_eval", "run_agent_eval.py")
    split = _load_split()
    expected_ids = split[split_name][:2]
    recorded: dict[str, Any] = {}

    def fake_which(exe: str) -> str:
        return f"/fake/bin/{exe}"

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = False,
        **kwargs: Any,
    ) -> Any:
        recorded["args"] = args
        recorded["env"] = env
        recorded["check"] = check

        class _Proc:
            returncode = 0
            stdout = ""

        return _Proc()

    monkeypatch.setattr(runner.shutil, "which", fake_which)
    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "_get_git_commit", lambda: "deadbeef1234")
    monkeypatch.delenv("TAU2_DATA_DIR", raising=False)

    out_dir = tmp_path / "raw"
    data_dir = tmp_path / "data"
    save_to = f"{agent}_{split_name}_42_dry"

    exit_code = runner.main(
        [
            "--split",
            split_name,
            "--agent",
            agent,
            "--agent-llm",
            "gemini/test-agent",
            "--user-llm",
            "gemini/test-user",
            "--num-tasks",
            "2",
            "--prompt-version",
            "v1",
            "--seed",
            "42",
            "--pace-rpm",
            "12",
            "--pace-tpm",
            "200000",
            "--save-to",
            save_to,
            "--split-path",
            str(SPLIT_PATH),
            "--data-dir",
            str(data_dir),
            "--output-dir",
            str(out_dir),
            "--dry-run",
        ]
    )

    assert exit_code == 0
    cmd = recorded["args"]
    if agent == "resolvedesk":
        assert Path(cmd[1]).name == "tau2_resolvedesk_agent.py"
        assert cmd[2] == "run"
        assert recorded["env"]["TAU2_PACE_RPM"] == "12"
        assert recorded["env"]["TAU2_PACE_TPM"] == "200000"
    else:
        assert cmd[0] == "/fake/bin/tau2"
        assert cmd[1] == "run"

    assert cmd[cmd.index("--domain") + 1] == "banking_knowledge"
    assert cmd[cmd.index("--agent") + 1] == agent
    assert cmd[cmd.index("--agent-llm") + 1] == "gemini/test-agent"
    assert cmd[cmd.index("--user-llm") + 1] == "gemini/test-user"
    assert cmd[cmd.index("--seed") + 1] == "42"
    assert cmd[cmd.index("--max-concurrency") + 1] == "1"
    assert cmd[cmd.index("--communicate-scorer") + 1] == "substring"
    assert cmd[cmd.index("--save-to") + 1] == save_to
    assert "--dry-run" in cmd
    idx = cmd.index("--task-ids")
    assert cmd[idx + 1 : idx + 3] == expected_ids

    meta_path = out_dir / f"{save_to}_meta.json"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for key in (
        "git_commit",
        "tau2_commit",
        "split",
        "agent",
        "agent_llm",
        "user_llm",
        "prompt_version",
        "seed",
        "task_ids",
        "command",
        "dry_run",
        "started_at",
    ):
        assert key in meta
    assert meta["git_commit"] == "deadbeef1234"
    assert meta["tau2_commit"] == split["tau2_commit"]
    assert meta["split"] == split_name
    assert meta["agent"] == agent
    assert meta["prompt_version"] == "v1"
    assert meta["task_ids"] == expected_ids
    assert meta["dry_run"] is True


def test_run_agent_eval_post_run_sanitizes_and_exits_2_on_all_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _load_script("rd_run_agent_eval", "run_agent_eval.py")
    split = _load_split()
    secret_val = "".join(["fake", "_", "eval", "_", "key99"])
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "raw"
    save_to = "resolvedesk_dev_42_fail"
    results_dir = data_dir / "simulations" / save_to
    results_dir.mkdir(parents=True)
    results_file = results_dir / "results.json"
    results_file.write_text(
        json.dumps(
            {
                "simulations": [
                    {
                        "task_id": split["dev"][0],
                        "error": f"HTTP 429 https://example.invalid?key={secret_val}",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run(*args: Any, **kwargs: Any) -> Any:
        class _Proc:
            returncode = 0

        return _Proc()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "_get_git_commit", lambda: "abc123")
    monkeypatch.delenv("TAU2_DATA_DIR", raising=False)

    exit_code = runner.main(
        [
            "--split",
            "dev",
            "--agent",
            "resolvedesk",
            "--agent-llm",
            "gemini/test-agent",
            "--user-llm",
            "gemini/test-user",
            "--num-tasks",
            "1",
            "--save-to",
            save_to,
            "--split-path",
            str(SPLIT_PATH),
            "--data-dir",
            str(data_dir),
            "--output-dir",
            str(out_dir),
        ]
    )

    assert exit_code == 2
    scrubbed = results_file.read_text(encoding="utf-8")
    assert secret_val not in scrubbed
    assert "?key=[REDACTED]" in scrubbed


def test_map_handover_reason() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    assert len(adapter.VALID_TRANSFER_REASONS) == 19
    for reason in adapter.VALID_TRANSFER_REASONS:
        assert adapter.map_handover_reason(reason) == reason

    for core_code in (
        "step_limit_exceeded",
        "token_limit_exceeded",
        "time_limit_exceeded",
        "invalid_model_output",
    ):
        assert adapter.map_handover_reason(core_code) == "technical_system_error"

    assert adapter.map_handover_reason("some_unrecognized_reason") == "other"
    assert adapter.map_handover_reason("") == "other"


def test_decision_to_payload() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    counter = iter(["c1", "c2", "c3"])
    factory = lambda: next(counter)  # noqa: E731

    reply = ReplyDecision(message="Your balance is $100.")
    assert adapter.decision_to_payload(
        reply,
        available_tool_names=frozenset({"transfer_to_human_agents"}),
        call_id_factory=factory,
    ) == {
        "role": "assistant",
        "content": "Your balance is $100.",
        "tool_calls": None,
    }

    tool_req = ToolRequestDecision(
        tool_name="get_user_information_by_id",
        arguments={"user_id": "u-1"},
    )
    assert adapter.decision_to_payload(
        tool_req,
        available_tool_names=frozenset({"get_user_information_by_id"}),
        call_id_factory=factory,
    ) == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "name": "get_user_information_by_id",
                "arguments": {"user_id": "u-1"},
                "requestor": "assistant",
            }
        ],
    }

    handover = HandoverDecision(
        reason_code="step_limit_exceeded",
        summary="Reached max steps while checking account.",
        customer_message="Passing you to a specialist now.",
    )
    transfer_payload = adapter.decision_to_payload(
        handover,
        available_tool_names=frozenset({"transfer_to_human_agents"}),
        call_id_factory=factory,
    )
    assert transfer_payload == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c2",
                "name": "transfer_to_human_agents",
                "arguments": {
                    "summary": "Reached max steps while checking account.",
                    "reason": "technical_system_error",
                },
                "requestor": "assistant",
            }
        ],
    }

    fallback_payload = adapter.decision_to_payload(
        handover,
        available_tool_names=frozenset({"get_current_time"}),
        call_id_factory=factory,
    )
    assert fallback_payload == {
        "role": "assistant",
        "content": "Passing you to a specialist now.",
        "tool_calls": None,
    }


def test_event_from_message_dict_handles_user_single_and_multi_tool() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")

    user_evt = adapter.event_from_message_dict({"role": "user", "content": "Hello"})
    assert user_evt == UserMessageEvent(text="Hello")

    empty_user = adapter.event_from_message_dict({"role": "user", "content": None})
    assert empty_user == UserMessageEvent(text="")

    long_text = "x" * 900
    single_evt = adapter.event_from_message_dict(
        {
            "role": "tool",
            "id": "call_1",
            "tool_name": "lookup_user",
            "content": long_text,
            "error": True,
        }
    )
    assert isinstance(single_evt, ToolResultEvent)
    assert single_evt.call_id == "call_1"
    assert single_evt.tool_name == "lookup_user"
    assert single_evt.ok is False
    assert len(single_evt.summary) == 600

    multi_evt = adapter.event_from_message_dict(
        {
            "role": "tool",
            "tool_messages": [
                {"id": "t1", "tool_name": "tool_a", "content": "a" * 400, "error": False},
                {"id": "t2", "tool_name": "tool_b", "content": "b" * 400, "error": True},
            ],
        }
    )
    assert isinstance(multi_evt, ToolResultEvent)
    assert multi_evt.call_id == "t1,t2"
    assert multi_evt.tool_name == "tool_a,tool_b"
    assert multi_evt.ok is False
    assert len(multi_evt.summary) == 600
    assert "[tool_a]" in multi_evt.summary

    multi_ok = adapter.event_from_message_dict(
        {
            "role": "tool",
            "tool_messages": [
                {"id": "t1", "tool_name": "tool_a", "content": "ok1", "error": False},
                {"id": "t2", "tool_name": "tool_a", "content": "ok2", "error": False},
            ],
        }
    )
    assert multi_ok.ok is True
    assert multi_ok.tool_name == "tool_a"

    empty_multi = adapter.event_from_message_dict({"role": "tool", "tool_messages": []})
    assert empty_multi == ToolResultEvent(call_id="", tool_name="multi_tool", summary="", ok=True)

    with pytest.raises(ValueError, match="Unsupported incoming message role"):
        adapter.event_from_message_dict({"role": "system", "content": "bad"})


def test_local_keyword_policy_retriever_ranks_matching_doc_first() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    docs = [
        ("doc_cards", "Debit Card Activation", "Activate a replacement debit card after PIN."),
        ("doc_wire", "Wire Transfer Fees", "International wire transfer fees are 25 USD."),
        ("doc_fraud", "Fraud Escalation", "Suspected fraud requires immediate human transfer."),
    ]
    retriever = adapter.LocalKeywordPolicyRetriever.from_documents(docs)
    assert isinstance(retriever, PolicyRetriever)

    results = retriever.search("international wire fee", top_k=2)
    assert len(results) >= 1
    assert isinstance(results[0], PolicyPassage)
    assert results[0].doc_id == "doc_wire"
    assert results[0].score > 0.0

    assert retriever.search("", top_k=5) == []
    assert retriever.search("wire", top_k=0) == []

    chunked = adapter.LocalKeywordPolicyRetriever.from_policy_text(
        "Paragraph one about mortgages.\n\nParagraph two about checking overdrafts.",
        chunk_chars=45,
    )
    hits = chunked.search("checking overdraft", top_k=1)
    assert len(hits) == 1
    assert "overdraft" in hits[0].text.lower()


class _FakeModelPort:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: int = 0

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        content = self._responses[self.calls]
        self.calls += 1
        return ModelResponse(
            content=content,
            usage=ModelUsage(prompt_tokens=20, completion_tokens=10, cost_usd=0.0),
            model="fake-model",
            latency_ms=1.0,
        )


def test_full_offline_turn_cycle_and_step_limit_handover() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    tools = [
        ToolSpec(
            name="get_user_information_by_id",
            description="Lookup a user by ID.",
            parameters_schema={
                "type": "object",
                "properties": {"user_id": {"type": "string"}},
                "required": ["user_id"],
            },
        ),
        ToolSpec(
            name="transfer_to_human_agents",
            description="Transfer to a human agent.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["summary"],
            },
        ),
    ]
    available = frozenset(tool.name for tool in tools)
    retriever = adapter.LocalKeywordPolicyRetriever.from_documents(
        [("p1", "Verification", "Always look up user information by user_id before answering.")]
    )

    fake_model = _FakeModelPort(
        [
            # Turn 1 understand
            json.dumps(
                {
                    "checklist": [
                        {"id": "c1", "description": "Look up customer u-42", "status": "open"}
                    ],
                    "known_facts": {"user_id": "u-42"},
                    "confirmations": {},
                    "search_query": "look up user information",
                }
            ),
            # Turn 1 decide -> tool request
            json.dumps(
                {
                    "kind": "tool_request",
                    "tool_name": "get_user_information_by_id",
                    "arguments": {"user_id": "u-42"},
                    "evidence_ids": ["p1#c0"],
                    "rationale": "Fetch user details",
                }
            ),
            # Turn 2 understand
            json.dumps(
                {
                    "checklist": [
                        {"id": "c1", "description": "Look up customer u-42", "status": "done"}
                    ],
                    "known_facts": {"user_id": "u-42", "name": "Amina"},
                    "confirmations": {},
                    "search_query": "",
                }
            ),
            # Turn 2 decide -> reply
            json.dumps(
                {
                    "kind": "reply",
                    "message": "Thanks Amina, I found your profile.",
                    "evidence_ids": ["p1#c0"],
                }
            ),
        ]
    )

    core = ResolveDeskAgentCore(
        model=fake_model,
        tools=tools,
        retriever=retriever,
        limits=CaseLimits(max_steps=2),
    )
    state = new_case_state(case_id="case-offline-1", thread_id="thread-offline-1")
    call_seq = iter(["call_1", "call_2", "call_3"])
    factory = lambda: next(call_seq)  # noqa: E731

    # Turn 1: user message -> tool_request
    evt1 = adapter.event_from_message_dict({"role": "user", "content": "Hi, my id is u-42."})
    dec1, state = core.step(state, evt1)
    pay1 = adapter.decision_to_payload(
        dec1, available_tool_names=available, call_id_factory=factory
    )
    assert pay1["role"] == "assistant"
    assert pay1["content"] is None
    assert pay1["tool_calls"][0]["name"] == "get_user_information_by_id"
    assert pay1["tool_calls"][0]["arguments"] == {"user_id": "u-42"}

    # Turn 2: tool result -> reply
    evt2 = adapter.event_from_message_dict(
        {
            "role": "tool",
            "id": pay1["tool_calls"][0]["id"],
            "tool_name": pay1["tool_calls"][0]["name"],
            "content": '{"user_id": "u-42", "name": "Amina"}',
            "error": False,
        }
    )
    dec2, state = core.step(state, evt2)
    pay2 = adapter.decision_to_payload(
        dec2, available_tool_names=available, call_id_factory=factory
    )
    assert pay2 == {
        "role": "assistant",
        "content": "Thanks Amina, I found your profile.",
        "tool_calls": None,
    }

    # Turn 3: step limit reached -> HandoverDecision -> transfer_to_human_agents
    evt3 = adapter.event_from_message_dict({"role": "user", "content": "One more question."})
    dec3, state = core.step(state, evt3)
    assert isinstance(dec3, HandoverDecision)
    assert dec3.reason_code == "step_limit_exceeded"
    pay3 = adapter.decision_to_payload(
        dec3, available_tool_names=available, call_id_factory=factory
    )
    assert pay3["content"] is None
    assert pay3["tool_calls"][0]["name"] == "transfer_to_human_agents"
    assert pay3["tool_calls"][0]["arguments"]["reason"] == "technical_system_error"
    assert "max_steps" in pay3["tool_calls"][0]["arguments"]["summary"]
