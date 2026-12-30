from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from enum import Enum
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
from resolvedesk_core.prompts import MAX_EVIDENCE_EXCERPT_CHARS, PROMPT_VERSION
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
    assert meta["prompt_version"] == PROMPT_VERSION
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

    long_text = "x" * 2400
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
    assert len(single_evt.summary) == 2000

    multi_evt = adapter.event_from_message_dict(
        {
            "role": "tool",
            "tool_messages": [
                {"id": "t1", "tool_name": "tool_a", "content": "a" * 800, "error": False},
                {
                    "id": "t2",
                    "tool_name": "tool_b",
                    "content": "Database timeout",
                    "error": True,
                },
            ],
        }
    )
    assert isinstance(multi_evt, ToolResultEvent)
    assert multi_evt.call_id == "t1,t2"
    assert multi_evt.tool_name == "tool_a,tool_b"
    assert multi_evt.ok is False
    assert len(multi_evt.summary) <= 2000
    assert "[tool_a]" in multi_evt.summary
    assert "[tool_b ERROR] Database timeout" in multi_evt.summary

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


def test_event_from_message_dict_treats_error_prefix_as_not_ok() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")

    single_err = adapter.event_from_message_dict(
        {
            "role": "tool",
            "id": "call_err",
            "tool_name": "x",
            "content": "Error: Tool 'x' has not been unlocked.",
            "error": False,
        }
    )
    assert isinstance(single_err, ToolResultEvent)
    assert single_err.ok is False

    single_leading_ws_err = adapter.event_from_message_dict(
        {
            "role": "tool",
            "id": "call_ws_err",
            "tool_name": "x",
            "content": "  \nError: Tool 'x' has not been unlocked.",
            "error": False,
        }
    )
    assert isinstance(single_leading_ws_err, ToolResultEvent)
    assert single_leading_ws_err.ok is False

    single_ok = adapter.event_from_message_dict(
        {
            "role": "tool",
            "id": "call_ok",
            "tool_name": "x",
            "content": "Account status: active",
            "error": False,
        }
    )
    assert isinstance(single_ok, ToolResultEvent)
    assert single_ok.ok is True

    multi_err = adapter.event_from_message_dict(
        {
            "role": "tool",
            "tool_messages": [
                {"id": "t1", "tool_name": "ok_tool", "content": "All good", "error": False},
                {
                    "id": "t2",
                    "tool_name": "x",
                    "content": "Error: Tool 'x' has not been unlocked.",
                    "error": False,
                },
            ],
        }
    )
    assert isinstance(multi_err, ToolResultEvent)
    assert multi_err.ok is False
    assert "[x ERROR] Error: Tool 'x' has not been unlocked." in multi_err.summary

    assert (
        adapter.extract_kb_evidence_from_tool_message(
            {
                "role": "tool",
                "tool_name": "KB_search",
                "content": "Error: Tool 'KB_search' unavailable.",
                "error": False,
            }
        )
        == ([], "")
    )

    multi_ok = adapter.event_from_message_dict(
        {
            "role": "tool",
            "tool_messages": [
                {"id": "t1", "tool_name": "ok_tool", "content": "No error here", "error": False},
                {"id": "t2", "tool_name": "other", "content": None, "error": False},
            ],
        }
    )
    assert isinstance(multi_ok, ToolResultEvent)
    assert multi_ok.ok is True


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


def test_resolve_provider_config(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    gem_key = "".join(["gem", "_", "test", "_", "key1"])
    or_key = "".join(["or", "_", "test", "_", "key2"])

    monkeypatch.setenv("GEMINI_API_KEY", gem_key)
    monkeypatch.setenv("OPENROUTER_API_KEY", or_key)

    assert adapter._resolve_provider_config("gemini/gemini-3.5-flash-lite") == (
        "gemini-3.5-flash-lite",
        adapter.GEMINI_OPENAI_BASE_URL,
        gem_key,
    )
    assert adapter._resolve_provider_config("openrouter/anthropic/claude-3.5-sonnet") == (
        "anthropic/claude-3.5-sonnet",
        adapter.OPENROUTER_BASE_URL,
        or_key,
    )

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        adapter._resolve_provider_config("gemini/gemini-3.5-flash-lite")

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
        adapter._resolve_provider_config("openrouter/openai/gpt-4o-mini")

    for bad_llm in ("openai/gpt-4o", "gpt-4o", "", "   "):
        with pytest.raises(ValueError):
            adapter._resolve_provider_config(bad_llm)


def _make_fake_client(outcomes: list[Any]) -> tuple[Any, list[dict[str, Any]]]:
    from types import SimpleNamespace

    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return client, calls


def _make_chat_response(
    content: str = '{"ok": true}', prompt: int = 30, completion: int = 10
) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
        model="fake-resolved-model",
    )


def test_paced_openai_model_port_max_rpm_zero_bypasses_pacer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    fake_key = "".join(["fake", "_", "zero", "_", "rpm"])
    sleeps: list[float] = []

    monkeypatch.setenv("GEMINI_API_KEY", fake_key)
    monkeypatch.setenv("TAU2_PACE_RPM", "0")
    port = adapter.PacedOpenAIModelPort.from_llm_name("gemini/gemini-3.5-flash-lite")
    assert port.max_rpm == 0
    assert port._pacer is None

    port.sleeper = sleeps.append
    client, calls = _make_fake_client([_make_chat_response(), _make_chat_response()])
    port._client = client

    resp1 = port.generate([ModelMessage(role="user", content="hi")])
    resp2 = port.generate([ModelMessage(role="user", content="again")])
    assert resp1.content == '{"ok": true}'
    assert resp2.model == "fake-resolved-model"
    assert len(calls) == 2
    assert sleeps == []
    assert port.total_sleep_seconds == pytest.approx(0.0)


def test_paced_openai_model_port_429_retry_daily_quota_network_and_empty_choices() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    fake_secret = "".join(["sec", "_", "redacted", "_", "8888"])
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    class _RateLimitError(Exception):
        pass

    _RateLimitError.__name__ = "RateLimitError"

    class _ServiceUnavailableError(Exception):
        pass

    _ServiceUnavailableError.__name__ = "ServiceUnavailableError"

    # 1. Transient 429 retry then success, tracking retryDelay + buffer sleep.
    port = adapter.PacedOpenAIModelPort(
        model="gemini-3.5-flash-lite",
        base_url=adapter.GEMINI_OPENAI_BASE_URL,
        api_key=fake_secret,
        max_rpm=0,
        clock=fake_clock,
        sleeper=fake_sleep,
    )
    client, calls = _make_fake_client(
        [
            _RateLimitError(f'429 RESOURCE_EXHAUSTED {{"retryDelay": "4s"}} ?key={fake_secret}'),
            _make_chat_response(content='{"step": 2}'),
        ]
    )
    port._client = client
    resp = port.generate([ModelMessage(role="user", content="hello")], response_schema={})
    assert resp.content == '{"step": 2}'
    assert len(calls) == 2
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert sleeps == [pytest.approx(6.0)]
    assert port.total_sleep_seconds == pytest.approx(6.0)

    # 2. Daily quota stops immediately, redacts secret, and drops __cause__ (from None).
    sleeps.clear()
    port_daily = adapter.PacedOpenAIModelPort(
        model="gemini-3.5-flash-lite",
        base_url=adapter.GEMINI_OPENAI_BASE_URL,
        api_key=fake_secret,
        max_rpm=0,
        clock=fake_clock,
        sleeper=fake_sleep,
    )
    daily_client, daily_calls = _make_fake_client(
        [_RateLimitError(f"429 RequestsPerDay exceeded api_key={fake_secret}")]
    )
    port_daily._client = daily_client
    with pytest.raises(RuntimeError, match="rate limit") as daily_exc:
        port_daily.generate([ModelMessage(role="user", content="hello")])
    assert len(daily_calls) == 1
    assert sleeps == []
    assert fake_secret not in str(daily_exc.value)
    assert "api_key=[REDACTED]" in str(daily_exc.value)
    assert daily_exc.value.__cause__ is None

    # 3. Transient 5xx/network error retries with 5.0s backoff and tracks sleep.
    sleeps.clear()
    port_net = adapter.PacedOpenAIModelPort(
        model="gemini-3.5-flash-lite",
        base_url=adapter.GEMINI_OPENAI_BASE_URL,
        api_key=fake_secret,
        max_rpm=0,
        clock=fake_clock,
        sleeper=fake_sleep,
    )
    net_client, net_calls = _make_fake_client(
        [
            _ServiceUnavailableError(f"503 Service Unavailable ?key={fake_secret}"),
            _make_chat_response(content="recovered"),
        ]
    )
    port_net._client = net_client
    net_resp = port_net.generate([ModelMessage(role="user", content="hello")])
    assert net_resp.content == "recovered"
    assert len(net_calls) == 2
    assert sleeps == [pytest.approx(5.0)]
    assert port_net.total_sleep_seconds == pytest.approx(5.0)

    # 4. Non-retryable error redacts secret with from None.
    port_err = adapter.PacedOpenAIModelPort(
        model="gemini-3.5-flash-lite",
        base_url=adapter.GEMINI_OPENAI_BASE_URL,
        api_key=fake_secret,
        max_rpm=0,
        clock=fake_clock,
        sleeper=fake_sleep,
    )
    err_client, _ = _make_fake_client([ValueError(f"401 bad Bearer {fake_secret}")])
    port_err._client = err_client
    with pytest.raises(RuntimeError, match="Model request failed") as err_exc:
        port_err.generate([ModelMessage(role="user", content="hello")])
    assert fake_secret not in str(err_exc.value)
    assert "Bearer [REDACTED]" in str(err_exc.value)
    assert err_exc.value.__cause__ is None

    # 5. Empty choices raises RuntimeError.
    from types import SimpleNamespace

    port_empty = adapter.PacedOpenAIModelPort(
        model="gemini-3.5-flash-lite",
        base_url=adapter.GEMINI_OPENAI_BASE_URL,
        api_key=fake_secret,
        max_rpm=0,
        clock=fake_clock,
        sleeper=fake_sleep,
    )
    empty_client, _ = _make_fake_client([SimpleNamespace(choices=[], usage=None, model="x")])
    port_empty._client = empty_client
    with pytest.raises(RuntimeError, match="no choices"):
        port_empty.generate([ModelMessage(role="user", content="hello")])


def test_paced_openai_model_port_tracks_pacer_wait_sleep_seconds() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    now = [0.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    # RPM=6 -> 10.0s min spacing between calls.
    port = adapter.PacedOpenAIModelPort(
        model="gemini-3.5-flash-lite",
        base_url=adapter.GEMINI_OPENAI_BASE_URL,
        api_key="dummy-key-value",
        max_rpm=6,
        max_tpm=100_000,
        clock=fake_clock,
        sleeper=fake_sleep,
    )
    client, _ = _make_fake_client([_make_chat_response(), _make_chat_response()])
    port._client = client

    port.generate([ModelMessage(role="user", content="first")])
    assert port.total_sleep_seconds == pytest.approx(0.0)
    port.generate([ModelMessage(role="user", content="second")])
    assert sleeps == [pytest.approx(10.0)]
    assert port.total_sleep_seconds == pytest.approx(10.0)


def test_adapter_main_skips_litellm_pacer_when_pace_rpm_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    events: list[str] = []

    class _FakePaced:
        @staticmethod
        def install_litellm_pacer(*args: Any, **kwargs: Any) -> None:
            events.append("install_pacer")

    fake_cli = ModuleType("tau2.cli")
    fake_cli.main = lambda: events.append("cli_main")  # type: ignore[attr-defined]

    monkeypatch.setenv("TAU2_PACE_RPM", "0")
    monkeypatch.setattr(adapter, "_load_tau2_paced", lambda: _FakePaced())
    monkeypatch.setattr(adapter, "register_resolvedesk_agent", lambda: events.append("register"))
    monkeypatch.setitem(sys.modules, "tau2.cli", fake_cli)

    adapter.main()
    assert events == ["register", "cli_main"]


def _install_fake_tau2_modules(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Register minimal in-memory tau2 stubs for exercising Tau2ResolveDeskAgent."""
    from typing import Generic, TypeVar

    from pydantic import BaseModel

    state_t = TypeVar("state_t")

    base_agent_mod = ModuleType("tau2.agent.base_agent")

    class HalfDuplexAgent(Generic[state_t]):
        def __init__(self, tools: list[Any], domain_policy: str) -> None:
            self.tools = tools
            self.domain_policy = domain_policy

    base_agent_mod.HalfDuplexAgent = HalfDuplexAgent  # type: ignore[attr-defined]

    msg_mod = ModuleType("tau2.data_model.message")

    class ToolCall(BaseModel):
        id: str
        name: str
        arguments: dict[str, Any] = {}
        requestor: str = "assistant"

    class AssistantMessage(BaseModel):
        role: str = "assistant"
        content: str | None = None
        tool_calls: list[ToolCall] | None = None

    class UserMessage(BaseModel):
        role: str = "user"
        content: str | None = None
        is_audio: bool = False

    class ToolMessage(BaseModel):
        role: str = "tool"
        id: str
        content: str | None = None
        error: bool = False

    class MultiToolMessage(BaseModel):
        role: str = "tool"
        tool_messages: list[ToolMessage]

    msg_mod.ToolCall = ToolCall  # type: ignore[attr-defined]
    msg_mod.AssistantMessage = AssistantMessage  # type: ignore[attr-defined]
    msg_mod.UserMessage = UserMessage  # type: ignore[attr-defined]
    msg_mod.ToolMessage = ToolMessage  # type: ignore[attr-defined]
    msg_mod.MultiToolMessage = MultiToolMessage  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "tau2", ModuleType("tau2"))
    monkeypatch.setitem(sys.modules, "tau2.agent", ModuleType("tau2.agent"))
    monkeypatch.setitem(sys.modules, "tau2.agent.base_agent", base_agent_mod)
    monkeypatch.setitem(sys.modules, "tau2.data_model", ModuleType("tau2.data_model"))
    monkeypatch.setitem(sys.modules, "tau2.data_model.message", msg_mod)
    return msg_mod


class _FakeToolObj:
    def __init__(self, name: str, description: str = "desc") -> None:
        self.openai_schema: dict[str, Any] = {
            "function": {
                "name": name,
                "description": description,
                "parameters": {"type": "object", "properties": {}},
            }
        }


def test_extract_kb_evidence_from_plaintext_30kb_output() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    sections = []
    for idx in range(10):
        body = f"Detailed banking policy rule #{idx}. " + ("A" * 6500)
        sections.append(
            f"Document ID: doc_{idx}\n"
            f"Title: Banking Policy Section {idx}\n"
            f"Score: {1.0 - idx * 0.05:.2f}\n\n"
            f"{body}"
        )
    # Append duplicate doc_0 to confirm deduplication.
    sections.append(
        "Document ID: doc_0\n"
        "Title: Banking Policy Section 0\n"
        "Score: 0.99\n\n"
        "Duplicate content should not appear twice."
    )
    large_output = "\n\n---\n\n".join(sections)
    assert len(large_output) > 28_000

    snippets, summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_kb_1",
            "tool_name": "KB_search",
            "content": large_output,
            "error": False,
        }
    )

    assert len(snippets) == 6
    assert len({s.chunk_id for s in snippets}) == 6
    assert len({s.doc_id for s in snippets}) == 6
    for idx, snippet in enumerate(snippets):
        assert snippet.doc_id == f"doc_{idx}"
        assert snippet.title == f"Banking Policy Section {idx}"
        assert snippet.chunk_id
        assert len(snippet.excerpt) == MAX_EVIDENCE_EXCERPT_CHARS
        assert isinstance(snippet.score, float)
    assert 0 < len(summary) <= 600
    assert "KB_search returned 6 passages:" in summary
    assert "Banking Policy Section 0" in summary


def test_extract_kb_evidence_from_headings_and_unstructured_blob() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    md_output = "\n\n".join(
        f"## Guide Topic {idx}\nInformation about topic {idx}. " + ("detail " * 80)
        for idx in range(8)
    )
    snippets, summary = adapter.extract_kb_evidence_from_tool_message(
        {"role": "tool", "id": "c1", "tool_name": "grep", "content": md_output, "error": False}
    )
    assert len(snippets) == 6
    assert all(0 < len(s.excerpt) <= MAX_EVIDENCE_EXCERPT_CHARS for s in snippets)
    assert all(s.chunk_id and s.doc_id and s.title for s in snippets)
    assert "grep returned 6 passages:" in summary
    assert len(summary) <= 600

    # Single giant blob with no separators falls back to chunking.
    blob = "\n\n".join(f"Paragraph {idx}: " + ("policy text " * 70) for idx in range(50))
    blob_snippets, blob_summary = adapter.extract_kb_evidence_from_tool_message(
        {"role": "tool", "id": "c2", "tool_name": "kb_search", "content": blob, "error": False}
    )
    assert len(blob_snippets) == 6
    assert len({s.chunk_id for s in blob_snippets}) == 6
    assert all(0 < len(s.excerpt) <= MAX_EVIDENCE_EXCERPT_CHARS for s in blob_snippets)
    assert len(blob_summary) <= 600


def test_extract_kb_evidence_from_json_and_multi_tool_message() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    docs = [
        {
            "doc_id": f"jdoc_{idx}",
            "title": f"JSON Policy {idx}",
            "content": f"JSON rule {idx}. " + ("B" * 6500),
            "score": round(0.95 - idx * 0.04, 3),
        }
        for idx in range(9)
    ]
    # Include a duplicate doc_id.
    docs.insert(
        2,
        {
            "doc_id": "jdoc_0",
            "title": "JSON Policy 0 Duplicate",
            "content": "Should be deduplicated.",
            "score": 0.99,
        },
    )
    raw_json_wrapped = json.dumps({"results": docs})
    assert len(raw_json_wrapped) > 30_000

    snippets, summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_j",
            "tool_name": "KB_search",
            "content": raw_json_wrapped,
            "error": False,
        }
    )
    assert len(snippets) == 6
    assert [s.doc_id for s in snippets] == [f"jdoc_{i}" for i in range(6)]
    assert snippets[0].score == pytest.approx(0.95)
    assert all(len(s.excerpt) == MAX_EVIDENCE_EXCERPT_CHARS for s in snippets)
    assert len(summary) <= 600
    assert "KB_search returned 6 passages:" in summary

    # Direct JSON list format.
    list_snippets, _ = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_list",
            "tool_name": "KB_search",
            "content": json.dumps(
                [
                    {"id": "d1", "title": "Cards", "text": "Card replacement takes 5 days."},
                    {"id": "d2", "title": "Wires", "text": "Wire fee is 25 USD."},
                ]
            ),
            "error": False,
        }
    )
    assert len(list_snippets) == 2
    assert list_snippets[0].doc_id == "d1"
    assert list_snippets[1].doc_id == "d2"

    # MultiToolMessage with KB_search + grep + non-KB tool.
    multi_snippets, multi_summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "tool_messages": [
                {
                    "id": "m1",
                    "tool_name": "KB_search",
                    "content": json.dumps(docs[:4]),
                    "error": False,
                },
                {
                    "id": "m2",
                    "tool_name": "grep",
                    "content": json.dumps(docs[3:8]),
                    "error": False,
                },
                {
                    "id": "m3",
                    "tool_name": "get_user_information_by_id",
                    "content": '{"name": "Omar"}',
                    "error": False,
                },
            ],
        }
    )
    # jdoc_3 overlaps between KB_search and grep so it must be deduplicated, capped at 6.
    assert len(multi_snippets) == 6
    assert len({s.doc_id for s in multi_snippets}) == 6
    assert len(multi_summary) <= 600
    assert "returned 6 passages:" in multi_summary
    assert "Omar" in multi_summary

    # MultiToolMessage where first KB_search already fills the cap of 6 must not emit 7+.
    capped_snippets, capped_summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "tool_messages": [
                {
                    "id": "c1",
                    "tool_name": "KB_search",
                    "content": json.dumps(docs[:6]),
                    "error": False,
                },
                {
                    "id": "c2",
                    "tool_name": "grep",
                    "content": json.dumps(docs[6:9]),
                    "error": False,
                },
            ],
        }
    )
    assert len(capped_snippets) == 6
    assert len(capped_summary) <= 600

    # Non-KB tool and errored KB_search produce no snippets and empty summary.
    assert adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "n1",
            "tool_name": "get_balance",
            "content": '{"balance": 100}',
            "error": False,
        }
    ) == ([], "")
    assert adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "e1",
            "tool_name": "KB_search",
            "content": "Timeout error",
            "error": True,
        }
    ) == ([], "")


def test_extract_kb_evidence_from_tau2_numbered_multi_doc_output() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    internal_sections = []
    for idx in range(1, 13):
        internal_sections.append(
            f"## Section {idx}: Account Feature Details\n"
            f"1. Review eligibility rule #{idx}.\n"
            f"2. Confirm fee schedule for tier {idx}.\n"
            + ("Policy detail for Green Account checking terms and conditions. " * 25)
            + "\n\n---\n"
        )
    doc1_body = "## Overview\nGreen Account checking FAQ.\n\n" + "\n".join(internal_sections)
    doc1 = (
        "1. FAQ: Green Account (checking)\n"
        "   ID: doc_bank_accounts_faq_001\n"
        "   Score: 14.2051\n"
        f"   Content: {doc1_body}"
    )
    doc2 = (
        "2. Internal: PIN Lock Investigation Protocol - Fraud Risk Scoring\n"
        "   ID: doc_bank_accounts_bank_accounts_(general)_041\n"
        "   Score: 12.0317\n"
        "   Content: Step 1: Verify customer identity.\n"
        "   Step 2: Calculate fraud risk score before unlocking the PIN.\n"
        "   ## Escalation Thresholds\n"
        "   Score >= 70 requires transfer to fraud specialist."
    )
    doc3 = (
        "3. Debit Card Replacement Guide\n"
        "   ID: doc_debit_cards_replacement_009\n"
        "   Score: 9.5\n"
        "   Content: Standard replacement arrives in 5 to 7 business days."
    )
    raw_output = f"{doc1}\n\n{doc2}\n\n{doc3}"
    assert len(raw_output) > 19_000

    snippets, summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_kb_numbered",
            "tool_name": "KB_search",
            "content": raw_output,
            "error": False,
        }
    )

    assert len(snippets) == 3
    assert [s.doc_id for s in snippets] == [
        "doc_bank_accounts_faq_001",
        "doc_bank_accounts_bank_accounts_(general)_041",
        "doc_debit_cards_replacement_009",
    ]
    assert [s.title for s in snippets] == [
        "FAQ: Green Account (checking)",
        "Internal: PIN Lock Investigation Protocol - Fraud Risk Scoring",
        "Debit Card Replacement Guide",
    ]
    assert snippets[0].score == pytest.approx(14.2051)
    assert snippets[1].score == pytest.approx(12.0317)
    assert snippets[2].score == pytest.approx(9.5)
    assert all(0 < len(s.excerpt) <= MAX_EVIDENCE_EXCERPT_CHARS for s in snippets)
    assert len(snippets[0].excerpt) == MAX_EVIDENCE_EXCERPT_CHARS
    assert "Green Account checking FAQ." in snippets[0].excerpt
    assert "Step 1: Verify customer identity." in snippets[1].excerpt
    assert "Standard replacement arrives in 5 to 7 business days." in snippets[2].excerpt
    assert len(summary) <= 600
    assert "KB_search returned 3 passages:" in summary
    for snippet in snippets:
        assert snippet.title in summary


def test_extract_kb_evidence_tau2_numbered_edge_cases() -> None:
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")

    # Single numbered doc with no Content: label, CRLF line endings, and long title.
    long_title = "Very Long Policy Title " * 12
    single = (
        f"1. {long_title}\r\n"
        "   ID: doc_single_001\r\n"
        "   Score: 7.25\r\n"
        "   Body line without Content prefix.\r\n"
        "   ## Subheading inside single doc\r\n"
        "   More details."
    )
    snippets, summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_single",
            "tool_name": "KB_search",
            "content": single,
            "error": False,
        }
    )
    assert len(snippets) == 1
    assert snippets[0].doc_id == "doc_single_001"
    assert snippets[0].score == pytest.approx(7.25)
    assert len(snippets[0].title) <= 160
    assert "Body line without Content prefix." in snippets[0].excerpt
    assert len(summary) <= 600

    # More than 6 numbered docs caps cleanly at 6, and header Score: is not overwritten by body.
    eight_docs = "\n\n".join(
        f"{i}. Doc Title {i}\n   ID: num_{i}\n   Score: {20 - i}.5\n"
        f"   Content: Rule {i}. Score: 999.0"
        for i in range(1, 9)
    )
    capped, capped_summary = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_eight",
            "tool_name": "KB_search",
            "content": eight_docs,
            "error": False,
        }
    )
    assert len(capped) == 6
    assert [s.doc_id for s in capped] == [f"num_{i}" for i in range(1, 7)]
    assert [s.score for s in capped] == [pytest.approx(20 - i + 0.5) for i in range(1, 7)]
    assert len(capped_summary) <= 600

    # Content:-less doc with later Score: and Content: lines inside the body must keep
    # earlier body lines and ignore the body Score: line.
    contentless_with_later_markers = (
        "1. Account Closure Checklist\n"
        "   ID: doc_boundary_001\n"
        "   Earlier body line must be preserved.\n"
        "   Score: 999.0\n"
        "   Content: Later body text should not hijack header parsing."
    )
    boundary_snippets, _ = adapter.extract_kb_evidence_from_tool_message(
        {
            "role": "tool",
            "id": "call_boundary",
            "tool_name": "KB_search",
            "content": contentless_with_later_markers,
            "error": False,
        }
    )
    assert len(boundary_snippets) == 1
    assert boundary_snippets[0].doc_id == "doc_boundary_001"
    assert boundary_snippets[0].score == pytest.approx(1.0)
    assert boundary_snippets[0].excerpt.startswith("Earlier body line must be preserved.")


def test_post_handover_stops_looping_on_tool_and_followup_user_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    msg_mod = _install_fake_tau2_modules(monkeypatch)
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    tools = [_FakeToolObj("transfer_to_human_agents"), _FakeToolObj("KB_search")]
    fake_model = _FakeModelPort([])
    agent = adapter.create_resolvedesk_agent(tools, "Policy text.", model=fake_model)

    step_calls: list[Any] = []

    class _MockCore:
        def step(self, state: Any, event: Any) -> tuple[Any, Any]:
            step_calls.append(event)
            decision = HandoverDecision(
                reason_code="token_limit_exceeded",
                summary="Reached token budget.",
                customer_message="I am transferring you to a human specialist now.",
            )
            return decision, state.model_copy(update={"last_decision": decision, "done": True})

    agent._core = _MockCore()
    init_state = agent.get_init_state()

    # Turn 1: user message triggers HandoverDecision -> transfer_to_human_agents tool call.
    msg1, state1 = agent.generate_next_message(
        msg_mod.UserMessage(content="Help me close my account."), init_state
    )
    assert len(step_calls) == 1
    assert msg1.tool_calls is not None
    assert msg1.tool_calls[0].name == "transfer_to_human_agents"
    assert state1.handover_completed is True
    assert state1.handover_customer_message == "I am transferring you to a human specialist now."
    transfer_call_id = msg1.tool_calls[0].id

    # Turn 2: tau2 returns ToolMessage("Transfer successful...") -> must NOT call core.step again.
    msg2, state2 = agent.generate_next_message(
        msg_mod.ToolMessage(
            id=transfer_call_id,
            content="Transfer successful. A human agent will join shortly.",
            error=False,
        ),
        state1,
    )
    assert len(step_calls) == 1
    assert msg2.role == "assistant"
    assert msg2.tool_calls is None
    assert msg2.content == "I am transferring you to a human specialist now."
    assert state2.handover_completed is True

    # Turn 3: MultiToolMessage after handover also does NOT call core.step.
    msg3, state3 = agent.generate_next_message(
        msg_mod.MultiToolMessage(
            tool_messages=[
                msg_mod.ToolMessage(
                    id=transfer_call_id, content="Transfer successful.", error=False
                )
            ]
        ),
        state2,
    )
    assert len(step_calls) == 1
    assert msg3.tool_calls is None
    assert msg3.content == "I am transferring you to a human specialist now."

    # Turn 4: follow-up UserMessage after handover also does NOT re-call transfer_to_human_agents.
    msg4, _ = agent.generate_next_message(
        msg_mod.UserMessage(content="Are you still there?"), state3
    )
    assert len(step_calls) == 1
    assert msg4.tool_calls is None
    assert msg4.content == "I am transferring you to a human specialist now."

    # Empty handover_customer_message falls back cleanly.
    fallback_state = state1.model_copy(update={"handover_customer_message": ""})
    msg_fb, _ = agent.generate_next_message(
        msg_mod.ToolMessage(id=transfer_call_id, content="Transfer successful."),
        fallback_state,
    )
    assert msg_fb.tool_calls is None
    assert msg_fb.content == "A human specialist will assist you shortly."


def test_generate_next_message_merges_kb_evidence_and_caps_at_12(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    msg_mod = _install_fake_tau2_modules(monkeypatch)
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    tools = [_FakeToolObj("KB_search"), _FakeToolObj("transfer_to_human_agents")]
    agent = adapter.create_resolvedesk_agent(tools, "Policy text.", model=_FakeModelPort([]))

    captured: list[tuple[Any, Any]] = []

    class _CapturingCore:
        def step(self, state: Any, event: Any) -> tuple[Any, Any]:
            captured.append((state, event))
            return ReplyDecision(message="Got it."), state

    agent._core = _CapturingCore()
    state = agent.get_init_state()
    state = state.model_copy(
        update={"call_id_to_name": {"c1": "KB_search", "c2": "KB_search", "c3": "KB_search"}}
    )

    def _make_batch(batch_idx: int) -> str:
        items = [
            {
                "doc_id": f"b{batch_idx}_doc_{i}",
                "title": f"Batch {batch_idx} Doc {i}",
                "content": f"Content {batch_idx}-{i} " + ("Z" * 1000),
                "score": 0.9 - i * 0.05,
            }
            for i in range(6)
        ]
        return json.dumps({"results": items})

    for batch_idx, call_id in enumerate(("c1", "c2", "c3")):
        _, state = agent.generate_next_message(
            msg_mod.ToolMessage(id=call_id, content=_make_batch(batch_idx), error=False),
            state,
        )

    assert len(captured) == 3
    first_state, first_event = captured[0]
    assert isinstance(first_event, ToolResultEvent)
    assert len(first_event.summary) <= 600
    assert "KB_search returned 6 passages:" in first_event.summary
    assert len(first_state.evidence) == 6
    assert len(first_state.evidence_ids) == 6

    third_state, third_event = captured[2]
    assert isinstance(third_event, ToolResultEvent)
    assert len(third_event.summary) <= 600
    assert len(third_state.evidence) == 12
    assert len({e.chunk_id for e in third_state.evidence}) == 12
    assert len(third_state.evidence_ids) == len(set(third_state.evidence_ids))
    # Most recent batch (batch 2) must be present inside the 12 retained snippets.
    retained_docs = {e.doc_id for e in third_state.evidence}
    for i in range(6):
        assert f"b2_doc_{i}" in retained_docs


def test_create_resolvedesk_agent_default_and_override_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_tau2_modules(monkeypatch)
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")
    tools = [_FakeToolObj("KB_search")]

    default_agent = adapter.create_resolvedesk_agent(tools, "Policy.", model=_FakeModelPort([]))
    assert default_agent._core._limits == CaseLimits(
        max_steps=50,
        max_tokens=900_000,
        max_seconds=600.0,
    )

    custom_limits = CaseLimits(max_steps=7, max_tokens=15_000, max_seconds=45.0)
    custom_agent = adapter.create_resolvedesk_agent(
        tools, "Policy.", model=_FakeModelPort([]), limits=custom_limits
    )
    assert custom_agent._core._limits == custom_limits


def test_tool_is_write_and_spec_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_tau2_modules(monkeypatch)
    adapter = _load_script("rd_tau2_adapter", "tau2_resolvedesk_agent.py")

    class _FakeToolType(Enum):
        READ = "read"
        THINK = "think"
        WRITE = "write"
        GENERIC = "generic"

    class _ToolWithMeta(_FakeToolObj):
        def __init__(
            self,
            name: str,
            *,
            tool_type: Any = None,
            mutates: bool | None = None,
            has_func: bool = True,
        ) -> None:
            super().__init__(name)
            if has_func:
                def _fn() -> None:
                    return None

                if tool_type is not None:
                    _fn.__tool_type__ = tool_type  # type: ignore[attr-defined]
                if mutates is not None:
                    _fn.__mutates_state__ = mutates  # type: ignore[attr-defined]
                self._func = _fn

    read_str = _ToolWithMeta("read_str", tool_type="READ")
    think_str = _ToolWithMeta("think_str", tool_type="THINK")
    missing_meta = _ToolWithMeta("missing_meta")
    missing_func = _ToolWithMeta("missing_func", has_func=False)
    write_str = _ToolWithMeta("write_str", tool_type="WRITE")
    generic_str = _ToolWithMeta("generic_str", tool_type="GENERIC")
    write_enum = _ToolWithMeta("write_enum", tool_type=_FakeToolType.WRITE)
    read_enum = _ToolWithMeta("read_enum", tool_type=_FakeToolType.READ)
    mutates_flag = _ToolWithMeta("mutates_flag", tool_type=_FakeToolType.READ, mutates=True)

    assert adapter._tool_is_write(read_str) is False
    assert adapter._tool_is_write(think_str) is False
    assert adapter._tool_is_write(missing_meta) is False
    assert adapter._tool_is_write(missing_func) is False
    assert adapter._tool_is_write(read_enum) is False
    assert adapter._tool_is_write(write_str) is True
    assert adapter._tool_is_write(generic_str) is True
    assert adapter._tool_is_write(write_enum) is True
    assert adapter._tool_is_write(mutates_flag) is True

    default_spec = adapter._tool_spec_from_openai_schema(read_str.openai_schema)
    assert default_spec.is_write is False
    write_spec = adapter._tool_spec_from_openai_schema(write_str.openai_schema, is_write=True)
    assert write_spec.is_write is True

    agent = adapter.create_resolvedesk_agent(
        [read_enum, write_enum, generic_str, mutates_flag, missing_meta],
        "Policy.",
        model=_FakeModelPort([]),
    )
    assert agent._core._tools_by_name["read_enum"].is_write is False
    assert agent._core._tools_by_name["write_enum"].is_write is True
    assert agent._core._tools_by_name["generic_str"].is_write is True
    assert agent._core._tools_by_name["mutates_flag"].is_write is True
    assert agent._core._tools_by_name["missing_meta"].is_write is False
