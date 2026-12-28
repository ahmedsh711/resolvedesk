from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "evals" / "scripts" / "run_final_test.py"
REAL_SPLIT_PATH = REPO_ROOT / "evals" / "splits" / "banking_knowledge_v1.json"


def _load_harness() -> ModuleType:
    name = "rd_run_final_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _make_synthetic_split() -> dict[str, Any]:
    return {
        "domain": "banking_knowledge",
        "tau2_commit": "0" * 40,
        "seed": 42,
        "dev": [f"syn_dev_{i:02d}" for i in range(30)],
        "val": [f"syn_val_{i:02d}" for i in range(20)],
        "test": [f"syn_test_{i:02d}" for i in range(47)],
    }


def _sim(
    task_id: str,
    *,
    reward: float = 0.0,
    db_match: bool | None = None,
    action_checks: list[dict[str, Any]] | None = None,
    duration: float | None = None,
    termination_reason: str = "user_stop",
    error: str | None = None,
    agent_cost: float | None = None,
    user_cost: float | None = None,
    messages: list[dict[str, Any]] | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    handover: bool = False,
    trial: int | None = None,
) -> dict[str, Any]:
    reward_info: dict[str, Any] = {"reward": reward}
    if db_match is not None:
        reward_info["db_check"] = {"db_match": db_match, "db_reward": 1.0 if db_match else 0.0}
    if action_checks is not None:
        reward_info["action_checks"] = action_checks

    entry: dict[str, Any] = {
        "task_id": task_id,
        "termination_reason": termination_reason,
        "reward_info": reward_info,
    }
    if error is not None:
        entry["error"] = error
    if duration is not None:
        entry["duration"] = duration
    if agent_cost is not None:
        entry["agent_cost"] = agent_cost
    if user_cost is not None:
        entry["user_cost"] = user_cost
    if messages is not None:
        entry["messages"] = messages
    if input_tokens is not None:
        entry["input_tokens"] = input_tokens
    if output_tokens is not None:
        entry["output_tokens"] = output_tokens
    if handover:
        entry["handover"] = True
    if trial is not None:
        entry["trial"] = trial
    return entry


def test_load_and_validate_split_real_and_invalid(tmp_path: Path) -> None:
    harness = _load_harness()
    split = harness.load_and_validate_split(REAL_SPLIT_PATH)
    assert len(split["dev"]) == 30
    assert len(split["val"]) == 20
    assert len(split["test"]) == 47
    assert len(set(split["dev"]) | set(split["val"]) | set(split["test"])) == 97

    bad_count = _make_synthetic_split()
    bad_count["test"] = bad_count["test"][:-1]
    bad_path = tmp_path / "bad_count.json"
    bad_path.write_text(json.dumps(bad_count), encoding="utf-8")
    with pytest.raises(ValueError, match="Unexpected split counts"):
        harness.load_and_validate_split(bad_path)

    overlap = _make_synthetic_split()
    overlap["test"][0] = overlap["dev"][0]
    overlap_path = tmp_path / "overlap.json"
    overlap_path.write_text(json.dumps(overlap), encoding="utf-8")
    with pytest.raises(ValueError, match="overlap") as exc_info:
        harness.load_and_validate_split(overlap_path)
    assert overlap["dev"][0] not in str(exc_info.value)

    dup = _make_synthetic_split()
    dup["test"][1] = dup["test"][0]
    dup_path = tmp_path / "dup.json"
    dup_path.write_text(json.dumps(dup), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate") as dup_exc:
        harness.load_and_validate_split(dup_path)
    assert dup["test"][0] not in str(dup_exc.value)

    non_dict = tmp_path / "non_dict.json"
    non_dict.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        harness.load_and_validate_split(non_dict)


def test_freeze_guard_enforces_tag_confirmation_and_clean_tree() -> None:
    harness = _load_harness()

    harness.check_freeze_guard(
        confirm_frozen=False,
        release_tag="v1.0.0",
        git_is_clean=False,
        execute=False,
    )
    harness.check_freeze_guard(
        confirm_frozen=True,
        release_tag="rc-2026.12_final",
        git_is_clean=True,
        execute=True,
    )

    for bad_tag in (None, "", "   ", "../bad", "v1..0", "a/b", "-flag", "v1.0 0"):
        with pytest.raises(ValueError, match="release_tag"):
            harness.check_freeze_guard(
                confirm_frozen=True,
                release_tag=bad_tag,
                git_is_clean=True,
                execute=False,
            )
        with pytest.raises(ValueError, match="release_tag"):
            harness.check_freeze_guard(
                confirm_frozen=True,
                release_tag=bad_tag,
                git_is_clean=True,
                execute=True,
            )

    with pytest.raises(ValueError, match="confirm-frozen-test-run"):
        harness.check_freeze_guard(
            confirm_frozen=False,
            release_tag="v1.0.0",
            git_is_clean=True,
            execute=True,
        )

    with pytest.raises(ValueError, match="dirty git"):
        harness.check_freeze_guard(
            confirm_frozen=True,
            release_tag="v1.0.0",
            git_is_clean=False,
            execute=True,
        )


def test_cli_execute_blocked_without_freeze_requirements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = _load_harness()

    def fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called when freeze guard blocks")

    monkeypatch.setattr(harness.subprocess, "run", fail_subprocess)
    monkeypatch.setattr(harness, "_is_git_clean", lambda: True)
    out = tmp_path / "report.md"

    rc = harness.main(
        [
            "--execute",
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--output",
            str(out),
        ]
    )
    assert rc == 1
    assert "confirm-frozen-test-run" in capsys.readouterr().err

    rc = harness.main(
        [
            "--execute",
            "--confirm-frozen-test-run",
            "--release-tag",
            "../bad",
            "--model",
            "test-model",
            "--output",
            str(out),
        ]
    )
    assert rc == 1
    assert "release_tag" in capsys.readouterr().err

    monkeypatch.setattr(harness, "_is_git_clean", lambda: False)
    rc = harness.main(
        [
            "--execute",
            "--confirm-frozen-test-run",
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--output",
            str(out),
        ]
    )
    assert rc == 1
    assert "dirty git" in capsys.readouterr().err


def test_cli_dry_run_makes_no_calls_and_hides_test_ids(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = _load_harness()
    real_split = json.loads(REAL_SPLIT_PATH.read_text(encoding="utf-8"))
    test_ids: list[str] = [str(tid) for tid in real_split["test"]]

    def fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during --dry-run")

    monkeypatch.setattr(harness.subprocess, "run", fail_subprocess)

    rc = harness.main(
        [
            "--dry-run",
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--split-path",
            str(REAL_SPLIT_PATH),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "task_count=47" in captured.out
    combined = captured.out + "\n" + captured.err
    for tid in test_ids:
        assert tid not in combined


def test_wilson_ci_exact_values() -> None:
    harness = _load_harness()

    assert harness.wilson_ci(0, 0) == (0.0, 0.0)

    lo_0, hi_0 = harness.wilson_ci(0, 10)
    assert lo_0 == pytest.approx(0.0, abs=1e-9)
    assert hi_0 == pytest.approx(0.27754, abs=1e-4)

    lo_10, hi_10 = harness.wilson_ci(10, 10)
    assert lo_10 == pytest.approx(0.72246, abs=1e-4)
    assert hi_10 == pytest.approx(1.0, abs=1e-9)

    lo_5, hi_5 = harness.wilson_ci(5, 10)
    assert lo_5 == pytest.approx(0.23659, abs=1e-4)
    assert hi_5 == pytest.approx(0.76341, abs=1e-4)

    with pytest.raises(ValueError):
        harness.wilson_ci(-1, 5)
    with pytest.raises(ValueError):
        harness.wilson_ci(6, 5)
    with pytest.raises(ValueError):
        harness.wilson_ci(0, -1)


def test_paired_bootstrap_ci_deterministic_and_known_bounds() -> None:
    harness = _load_harness()

    mean_zero, lo_zero, hi_zero = harness.paired_bootstrap_ci(
        [0.0, 1.0, 0.5], [0.0, 1.0, 0.5], n_resamples=500, seed=7
    )
    assert (mean_zero, lo_zero, hi_zero) == (0.0, 0.0, 0.0)

    mean_const, lo_const, hi_const = harness.paired_bootstrap_ci(
        [0.0, 0.2, 0.5, 0.7], [0.25, 0.45, 0.75, 0.95], n_resamples=500, seed=7
    )
    assert mean_const == pytest.approx(0.25)
    assert lo_const == pytest.approx(0.25)
    assert hi_const == pytest.approx(0.25)

    base = [0.0, 0.0, 0.0, 0.0, 1.0, 1.0]
    final = [1.0, 1.0, 1.0, 0.0, 1.0, 1.0]
    res_a = harness.paired_bootstrap_ci(base, final, n_resamples=2000, seed=42)
    res_b = harness.paired_bootstrap_ci(base, final, n_resamples=2000, seed=42)
    assert res_a == res_b
    delta, lo, hi = res_a
    assert delta == pytest.approx(0.5)
    assert 0.0 <= lo <= delta <= hi <= 1.0

    neg_delta, neg_lo, neg_hi = harness.paired_bootstrap_ci(
        final, base, n_resamples=2000, seed=42
    )
    assert neg_delta == pytest.approx(-0.5)
    assert neg_lo == pytest.approx(-hi, abs=1e-9)
    assert neg_hi == pytest.approx(-lo, abs=1e-9)

    with pytest.raises(ValueError):
        harness.paired_bootstrap_ci([], [])
    with pytest.raises(ValueError):
        harness.paired_bootstrap_ci([1.0], [1.0, 0.0])
    with pytest.raises(ValueError):
        harness.paired_bootstrap_ci([1.0], [1.0], n_resamples=0)
    with pytest.raises(ValueError):
        harness.paired_bootstrap_ci([1.0], [1.0], alpha=1.0)
    with pytest.raises(ValueError):
        harness.paired_bootstrap_ci([float("nan")], [1.0])
    with pytest.raises(ValueError):
        harness.paired_bootstrap_ci([True], [1.0])


def test_compute_pass_at_k() -> None:
    harness = _load_harness()

    rate_1, k_1 = harness.compute_pass_at_k(
        {"t1": [True], "t2": [False], "t3": [True], "t4": [False]}
    )
    assert k_1 == 1
    assert rate_1 == pytest.approx(0.5)

    rate_3, k_3 = harness.compute_pass_at_k(
        {
            "t1": [True, True, True, False],  # passes first 3
            "t2": [True, False, True],
            "t3": [True, True, True],
            "t4": [False, True, True],
        }
    )
    assert k_3 == 3
    assert rate_3 == pytest.approx(0.5)

    with pytest.raises(ValueError):
        harness.compute_pass_at_k({})
    with pytest.raises(ValueError):
        harness.compute_pass_at_k({"t1": []})


def test_build_final_test_commands_conventions() -> None:
    harness = _load_harness()
    ids = ["syn_01", "syn_02"]

    cmds = harness.build_final_test_commands(
        test_task_ids=ids,
        release_tag="v1.0.0",
        agent_llm="agent-m",
        user_llm="user-m",
        retrieval_config="hybrid_rrf",
        seed=99,
        max_concurrency=2,
        communicate_scorer="substring",
        pace_rpm=10,
        dry_run=False,
    )
    base = cmds["baseline"]
    rd = cmds["resolvedesk"]
    assert Path(base[1]).name == "tau2_paced.py"
    assert Path(rd[1]).name == "tau2_resolvedesk_agent.py"
    for cmd, expected_agent, expected_save in (
        (base, "llm_agent", "final_baseline_v1.0.0_s99"),
        (rd, "resolvedesk", "final_resolvedesk_v1.0.0_s99"),
    ):
        assert cmd[cmd.index("--domain") + 1] == "banking_knowledge"
        assert cmd[cmd.index("--agent") + 1] == expected_agent
        assert cmd[cmd.index("--retrieval-config") + 1] == "hybrid_rrf"
        assert cmd[cmd.index("--seed") + 1] == "99"
        assert cmd[cmd.index("--max-concurrency") + 1] == "2"
        assert cmd[cmd.index("--communicate-scorer") + 1] == "substring"
        assert cmd[cmd.index("--save-to") + 1] == expected_save
        tid_idx = cmd.index("--task-ids")
        assert cmd[tid_idx + 1 : tid_idx + 3] == ids

    dry_cmds = harness.build_final_test_commands(
        test_task_ids=ids,
        release_tag="v1.0.0",
        agent_llm="agent-m",
        user_llm="user-m",
        dry_run=True,
    )
    assert dry_cmds["baseline"][0] == "tau2"
    assert "--dry-run" in dry_cmds["baseline"]
    assert "--dry-run" in dry_cmds["resolvedesk"]


def test_summarize_run_and_report_only_synthetic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _load_harness()

    def fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during --report-only")

    monkeypatch.setattr(harness.subprocess, "run", fail_subprocess)
    ids = ["syn_t1", "syn_t2", "syn_t3", "syn_t4"]

    baseline = {
        "simulations": [
            _sim(
                "syn_t1",
                reward=1.0,
                db_match=True,
                action_checks=[
                    {"action_match": True, "tool_type": "write"},
                    {"action_match": True, "tool_type": "generic"},
                ],
                duration=10.0,
                agent_cost=0.10,
                user_cost=0.02,
                messages=[
                    {"role": "assistant", "usage": {"prompt_tokens": 100, "completion_tokens": 20}},
                    {"role": "user", "usage": {"prompt_tokens": 30, "completion_tokens": 5}},
                ],
            ),
            _sim(
                "syn_t2",
                reward=0.0,
                db_match=False,
                action_checks=[
                    {"action_match": False, "tool_type": "write"},
                    {"action_match": False, "tool_type": "generic"},
                ],
                duration=20.0,
                agent_cost=0.20,
                user_cost=0.03,
                messages=[
                    {"role": "assistant", "usage": {"prompt_tokens": 200, "completion_tokens": 30}},
                    {"role": "user", "usage": {"prompt_tokens": 40, "completion_tokens": 10}},
                ],
            ),
            _sim(
                "syn_t3",
                reward=0.0,
                db_match=False,
                action_checks=[{"action_match": False, "tool_type": "write"}],
                duration=30.0,
                agent_cost=0.15,
                user_cost=0.01,
                messages=[
                    {"role": "assistant", "usage": {"prompt_tokens": 150, "completion_tokens": 25}},
                    {"role": "user", "usage": {"prompt_tokens": 20, "completion_tokens": 5}},
                ],
            ),
            _sim(
                "syn_t4",
                termination_reason="infrastructure_error",
            ),
        ]
    }
    final = {
        "simulations": [
            _sim(
                "syn_t1",
                reward=1.0,
                db_match=True,
                action_checks=[
                    {"action_match": True, "tool_type": "write"},
                    {"action_match": True, "tool_type": "generic"},
                ],
                duration=12.0,
                user_cost=0.02,
                messages=[
                    {"role": "user", "usage": {"prompt_tokens": 30, "completion_tokens": 5}},
                ],
            ),
            _sim(
                "syn_t2",
                reward=1.0,
                db_match=True,
                action_checks=[
                    {"action_match": True, "tool_type": "write"},
                    {"action_match": True, "tool_type": "generic"},
                ],
                duration=14.0,
                user_cost=0.02,
                messages=[
                    {
                        "role": "assistant",
                        "tool_calls": [{"name": "transfer_to_human_agents"}],
                    },
                    {"role": "user", "usage": {"prompt_tokens": 25, "completion_tokens": 4}},
                ],
            ),
            _sim(
                "syn_t3",
                reward=1.0,
                db_match=True,
                action_checks=[{"action_match": True, "tool_type": "write"}],
                duration=16.0,
                user_cost=0.02,
                messages=[
                    {"role": "user", "usage": {"prompt_tokens": 20, "completion_tokens": 3}},
                ],
            ),
            _sim(
                "syn_t4",
                reward=0.0,
                db_match=False,
                action_checks=[{"action_match": False, "tool_type": "write"}],
                duration=18.0,
                user_cost=0.01,
                messages=[
                    {"role": "user", "usage": {"prompt_tokens": 15, "completion_tokens": 2}},
                ],
            ),
        ]
    }

    base_summary = harness.summarize_run(baseline, set(ids))
    assert base_summary["evaluated_count"] == 3
    assert base_summary["total_simulations"] == 4
    assert base_summary["infra_error_count"] == 1
    assert base_summary["pass1_successes"] == 1
    assert base_summary["pass_at_1"] == pytest.approx(1 / 3)
    assert base_summary["wilson_95_ci"] == pytest.approx(harness.wilson_ci(1, 3))
    assert base_summary["pass_at_k"] is None
    assert base_summary["db_match_rate"] == pytest.approx(1 / 3)
    assert base_summary["action_match_rate"] == pytest.approx(2 / 5)
    assert base_summary["write_action_match_rate"] == pytest.approx(1 / 3)
    assert base_summary["unmatched_action_count"] == 3
    assert base_summary["handover_rate"] == pytest.approx(0.0)
    assert base_summary["latency_p50_s"] == pytest.approx(20.0)
    assert base_summary["latency_p95_s"] == pytest.approx(29.0)
    assert base_summary["input_tokens"] == 540
    assert base_summary["output_tokens"] == 95
    assert base_summary["estimated_cost_usd"] == pytest.approx(0.51)
    assert base_summary["termination_reasons"] == {
        "infrastructure_error": 1,
        "user_stop": 3,
    }

    final_summary = harness.summarize_run(final, set(ids))
    assert final_summary["evaluated_count"] == 4
    assert final_summary["infra_error_count"] == 0
    assert final_summary["pass1_successes"] == 3
    assert final_summary["pass_at_1"] == pytest.approx(0.75)
    assert final_summary["handover_count"] == 1
    assert final_summary["handover_rate"] == pytest.approx(0.25)
    # User-only tokens and costs must not masquerade as total tokens/cost.
    assert final_summary["input_tokens"] is None
    assert final_summary["output_tokens"] is None
    assert final_summary["user_input_tokens"] == 90
    assert final_summary["user_output_tokens"] == 14
    assert final_summary["estimated_cost_usd"] is None
    assert final_summary["user_cost_usd"] == pytest.approx(0.07)

    # Foreign task ID is rejected without echoing it.
    foreign = {"simulations": [_sim("secret_foreign_999", reward=1.0)]}
    with pytest.raises(ValueError, match="outside the allowed set") as exc_info:
        harness.summarize_run(foreign, set(ids))
    assert "secret_foreign_999" not in str(exc_info.value)

    # Exercise CLI --report-only end to end with synthetic files.
    base_path = tmp_path / "base.json"
    final_path = tmp_path / "final.json"
    allowed_path = tmp_path / "allowed.json"
    report_path = tmp_path / "final_report.md"
    base_path.write_text(json.dumps(baseline), encoding="utf-8")
    final_path.write_text(json.dumps(final), encoding="utf-8")
    allowed_path.write_text(json.dumps(ids), encoding="utf-8")

    rc = harness.main(
        [
            "--report-only",
            "--baseline-results",
            str(base_path),
            "--final-results",
            str(final_path),
            "--allowed-ids-json",
            str(allowed_path),
            "--release-tag",
            "v1.0.0",
            "--model",
            "gemini/gemini-3.5-flash-lite",
            "--prompt-version",
            "v1",
            "--git-commit",
            "deadbeef1234",
            "--seed",
            "42",
            "--n-resamples",
            "1000",
            "--billed-cost-usd",
            "0.0",
            "--output",
            str(report_path),
        ]
    )
    assert rc == 0
    report = report_path.read_text(encoding="utf-8")
    assert "v1.0.0" in report
    assert "deadbeef1234" in report
    assert "gemini/gemini-3.5-flash-lite" in report
    assert "Wilson 95% CI" in report
    assert "Paired Bootstrap Delta" in report
    assert "DB match" in report
    assert "Action checks (all)" in report
    assert "Action checks (write-only)" in report
    assert "Handover rate" in report
    assert "Latency p50" in report
    assert "Latency p95" in report
    assert "$0.510000" in report
    assert "not measured" in report
    assert "+66.7 pp (n=3, 95% CI [" in report
    assert "4 test tasks" in report
    assert "This split has 4 tasks" in report
    assert "47" not in report
    assert "infrastructure_error" in report
    for tid in ids:
        assert tid not in report


def test_report_only_with_synthetic_split_file_and_multi_trial_pass_k(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _load_harness()

    def fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during --report-only")

    monkeypatch.setattr(harness.subprocess, "run", fail_subprocess)
    split = _make_synthetic_split()
    t0, t1 = split["test"][0], split["test"][1]
    split_path = tmp_path / "split.json"
    split_path.write_text(json.dumps(split), encoding="utf-8")

    results = {
        "simulations": [
            _sim(t0, reward=1.0, input_tokens=100, output_tokens=10, trial=0),
            _sim(t0, reward=1.0, input_tokens=120, output_tokens=12, trial=1),
            _sim(t1, reward=1.0, input_tokens=80, output_tokens=8, trial=0),
            _sim(t1, reward=0.0, input_tokens=90, output_tokens=9, trial=1),
        ]
    }
    summary = harness.summarize_run(results, set(split["test"]))
    assert summary["pass_k_trials"] == 2
    assert summary["pass_at_k"] == pytest.approx(0.5)
    assert summary["input_tokens"] == 390
    assert summary["output_tokens"] == 39

    base_path = tmp_path / "base.json"
    final_path = tmp_path / "final.json"
    out_path = tmp_path / "out.md"
    base_path.write_text(json.dumps(results), encoding="utf-8")
    final_path.write_text(json.dumps(results), encoding="utf-8")

    rc = harness.main(
        [
            "--report-only",
            "--baseline-results",
            str(base_path),
            "--final-results",
            str(final_path),
            "--split-path",
            str(split_path),
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--n-resamples",
            "500",
            "--output",
            str(out_path),
        ]
    )
    assert rc == 0
    report = out_path.read_text(encoding="utf-8")
    assert "| Git commit | `unknown` |" in report
    assert "50.0% (k=2)" in report
    assert "2 test tasks" in report
    assert "This split has 2 tasks" in report
    assert "n=2, 95% CI" in report
    assert "47" not in report
    assert t0 not in report
    assert t1 not in report


def test_cli_execute_pace_rpm_zero_and_sanitized_log_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = _load_harness()
    split = _make_synthetic_split()
    test_ids: list[str] = [str(tid) for tid in split["test"]]
    split_path = tmp_path / "split.json"
    split_path.write_text(json.dumps(split), encoding="utf-8")
    data_dir = tmp_path / "raw_data"
    out_path = tmp_path / "final_report.md"

    monkeypatch.setenv("TAU2_PACE_RPM", "99")
    monkeypatch.setenv("TAU2_PACE_TPM", "500")
    monkeypatch.setenv("TAU2_DATA_DIR", str(data_dir))
    monkeypatch.setattr(harness, "_is_git_clean", lambda: True)
    monkeypatch.setattr(harness, "_get_git_commit", lambda: "cafe1234")
    monkeypatch.setattr(
        harness.shutil,
        "which",
        lambda name: "fake-tau2" if name == "tau2" else None,
    )

    recorded_calls: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        save_to = cmd[cmd.index("--save-to") + 1]
        stdout_handle = kwargs["stdout"]
        assert stdout_handle is not None
        assert kwargs["stderr"] == subprocess.STDOUT
        log_path = Path(stdout_handle.name)
        assert log_path.parent == data_dir / "simulations"
        assert log_path.name == f"{save_to}.log"

        stdout_handle.write(
            f"running {test_ids[0]} api_key=SECRET123 Bearer tok999\n".encode()
        )
        stdout_handle.flush()

        res_path = data_dir / "simulations" / save_to / "results.json"
        res_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "simulations": [
                _sim(tid, reward=1.0 if save_to.startswith("final_resolvedesk") else 0.0)
                for tid in test_ids
            ],
            "note": "api_key=RESSEC456",
        }
        res_path.write_text(json.dumps(payload), encoding="utf-8")

        recorded_calls.append(
            {
                "cmd": cmd,
                "env": dict(kwargs["env"]),
                "log_path": log_path,
                "res_path": res_path,
            }
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(harness.subprocess, "run", fake_run)

    rc = harness.main(
        [
            "--execute",
            "--confirm-frozen-test-run",
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--pace-rpm",
            "0",
            "--pace-tpm",
            "123456",
            "--n-resamples",
            "200",
            "--split-path",
            str(split_path),
            "--data-dir",
            str(data_dir),
            "--output",
            str(out_path),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert len(recorded_calls) == 2

    for label, call in zip(("baseline", "resolvedesk"), recorded_calls, strict=True):
        assert call["env"]["TAU2_PACE_RPM"] == "0"
        assert call["env"]["TAU2_PACE_TPM"] == "123456"
        assert (
            f"arm={label} start_index=0 batch_count=47 exit_code=0 "
            f"log_path={call['log_path']} results_path={call['res_path']}"
        ) in captured.out
        log_text = call["log_path"].read_text(encoding="utf-8")
        assert "SECRET123" not in log_text
        assert "tok999" not in log_text
        assert "[REDACTED]" in log_text
        res_text = call["res_path"].read_text(encoding="utf-8")
        assert "RESSEC456" not in res_text
        assert "[REDACTED]" in res_text

    combined = captured.out + "\n" + captured.err
    assert "SECRET123" not in combined
    assert "tok999" not in combined
    assert "RESSEC456" not in combined
    for tid in test_ids:
        assert tid not in combined

    report = out_path.read_text(encoding="utf-8")
    assert "47 test tasks" in report
    assert "n=47, 95% CI" in report
    assert "This split has 47 tasks" in report


def test_is_git_clean_uses_utf8_and_untracked_normal(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _load_harness()
    captured: dict[str, Any] = {}

    monkeypatch.setattr(harness.shutil, "which", lambda name: "git" if name == "git" else None)

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(harness.subprocess, "run", fake_run)
    assert harness._is_git_clean() is True
    assert "--untracked-files=normal" in captured["cmd"]
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert captured["kwargs"]["errors"] == "replace"


def test_sanitize_file_handles_non_utf8_bytes(tmp_path: Path) -> None:
    harness = _load_harness()
    tau2_paced = harness._load_script_module("_rd_tau2_paced", "tau2_paced.py")
    bad_file = tmp_path / "partial_results.json"
    bad_file.write_bytes(b"prefix \xff api_key=RAWSECRET999 suffix")

    harness._sanitize_file(bad_file, tau2_paced)
    sanitized = bad_file.read_text(encoding="utf-8")
    assert "RAWSECRET999" not in sanitized
    assert "api_key=[REDACTED]" in sanitized


def test_cli_dry_run_single_arm_batch_and_hides_test_ids(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = _load_harness()
    real_split = json.loads(REAL_SPLIT_PATH.read_text(encoding="utf-8"))
    test_ids: list[str] = [str(tid) for tid in real_split["test"]]

    def fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during --dry-run")

    monkeypatch.setattr(harness.subprocess, "run", fail_subprocess)

    rc = harness.main(
        [
            "--dry-run",
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--arm",
            "baseline",
            "--start-index",
            "10",
            "--batch-size",
            "8",
            "--seed",
            "42",
            "--split-path",
            str(REAL_SPLIT_PATH),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "total_tasks=47" in captured.out
    assert "start_index=10" in captured.out
    assert "batch_count=8" in captured.out
    assert "arm=baseline" in captured.out
    assert "save_to=final_baseline_v1.0.0_s42_b10_8" in captured.out
    assert "baseline:" in captured.out
    assert "resolvedesk:" not in captured.out
    combined = captured.out + "\n" + captured.err
    for tid in test_ids:
        assert tid not in combined


def test_cli_dry_run_invalid_batch_bounds_exit_nonzero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = _load_harness()
    real_split = json.loads(REAL_SPLIT_PATH.read_text(encoding="utf-8"))
    test_ids: list[str] = [str(tid) for tid in real_split["test"]]

    for extra_args in (
        ["--start-index", "-1"],
        ["--start-index", "47"],
        ["--batch-size", "0"],
    ):
        rc = harness.main(
            [
                "--dry-run",
                "--release-tag",
                "v1.0.0",
                "--model",
                "test-model",
                "--split-path",
                str(REAL_SPLIT_PATH),
                *extra_args,
            ]
        )
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.err.strip()
        combined = captured.out + "\n" + captured.err
        for tid in test_ids:
            assert tid not in combined


def test_build_final_test_commands_arm_and_batch_suffix() -> None:
    harness = _load_harness()
    ids = ["syn_01", "syn_02"]

    only_base = harness.build_final_test_commands(
        test_task_ids=ids,
        release_tag="v1.0.0",
        agent_llm="agent-m",
        user_llm="user-m",
        arm="baseline",
        batch_suffix="_b10_8",
        dry_run=True,
    )
    assert list(only_base.keys()) == ["baseline"]
    assert only_base["baseline"][only_base["baseline"].index("--save-to") + 1] == (
        "final_baseline_v1.0.0_s42_b10_8"
    )

    only_rd = harness.build_final_test_commands(
        test_task_ids=ids,
        release_tag="v1.0.0",
        agent_llm="agent-m",
        user_llm="user-m",
        arm="resolvedesk",
        batch_suffix="_b0_2",
        dry_run=True,
    )
    assert list(only_rd.keys()) == ["resolvedesk"]
    assert only_rd["resolvedesk"][only_rd["resolvedesk"].index("--save-to") + 1] == (
        "final_resolvedesk_v1.0.0_s42_b0_2"
    )

    with pytest.raises(ValueError, match="Unsupported arm"):
        harness.build_final_test_commands(
            test_task_ids=ids,
            release_tag="v1.0.0",
            agent_llm="agent-m",
            user_llm="user-m",
            arm="invalid",
        )


def test_merge_results_files_precedence_and_guards(tmp_path: Path) -> None:
    harness = _load_harness()
    allowed = {"syn_t1", "syn_t2", "syn_t3", "syn_t4"}

    # Disjoint batches + earlier infra error superseded by later clean retry +
    # earlier clean kept when later file has infra error +
    # both errors keeping the latest.
    p1 = tmp_path / "b1.json"
    p2 = tmp_path / "b2.json"
    p1.write_text(
        json.dumps(
            {
                "simulations": [
                    _sim("syn_t1", termination_reason="infrastructure_error"),
                    _sim("syn_t2", reward=1.0),
                    _sim("syn_t3", termination_reason="infra_error"),
                ]
            }
        ),
        encoding="utf-8",
    )
    p2.write_text(
        json.dumps(
            {
                "simulations": [
                    _sim("syn_t1", reward=1.0),
                    _sim("syn_t2", termination_reason="infrastructure_error"),
                    _sim("syn_t3", termination_reason="error", error="timeout"),
                    _sim("syn_t4", reward=0.0),
                ]
            }
        ),
        encoding="utf-8",
    )

    merged = harness.merge_results_files([p1, p2], allowed)
    assert merged["merge_stats"] == {"source_files": 2, "superseded_infra_errors": 3}
    by_tid = {sim["task_id"]: sim for sim in merged["simulations"]}
    assert set(by_tid.keys()) == allowed
    assert by_tid["syn_t1"]["reward_info"]["reward"] == 1.0
    assert by_tid["syn_t2"]["reward_info"]["reward"] == 1.0
    assert by_tid["syn_t3"]["termination_reason"] == "error"
    assert by_tid["syn_t3"]["error"] == "timeout"
    assert by_tid["syn_t4"]["reward_info"]["reward"] == 0.0

    # Duplicate clean retry case counts superseded_infra_errors == 1 cleanly.
    r1 = tmp_path / "r1.json"
    r2 = tmp_path / "r2.json"
    r1.write_text(
        json.dumps({"simulations": [_sim("syn_t1", termination_reason="infrastructure_error")]}),
        encoding="utf-8",
    )
    r2.write_text(
        json.dumps({"simulations": [_sim("syn_t1", reward=1.0)]}),
        encoding="utf-8",
    )
    retry_merged = harness.merge_results_files([r1, r2], allowed)
    assert retry_merged["merge_stats"] == {"source_files": 2, "superseded_infra_errors": 1}
    assert retry_merged["simulations"][0]["reward_info"]["reward"] == 1.0

    # Duplicate clean evaluation for the same (task_id, trial) raises without echoing task ID.
    c1 = tmp_path / "c1.json"
    c2 = tmp_path / "c2.json"
    c1.write_text(json.dumps({"simulations": [_sim("syn_t1", reward=0.0)]}), encoding="utf-8")
    c2.write_text(json.dumps({"simulations": [_sim("syn_t1", reward=1.0)]}), encoding="utf-8")
    with pytest.raises(
        ValueError, match="Duplicate clean evaluation found for the same task and trial"
    ) as dup_exc:
        harness.merge_results_files([c1, c2], allowed)
    assert "syn_t1" not in str(dup_exc.value)

    # Non-int trial defaults to 0 and still catches duplicate clean evaluations.
    n1 = tmp_path / "n1.json"
    n2 = tmp_path / "n2.json"
    n1.write_text(
        json.dumps(
            {
                "simulations": [
                    {
                        "task_id": "syn_t1",
                        "trial": "bad",
                        "reward_info": {"reward": 0.0},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    n2.write_text(
        json.dumps({"simulations": [_sim("syn_t1", reward=1.0, trial=0)]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate clean evaluation"):
        harness.merge_results_files([n1, n2], allowed)

    # Foreign task ID is rejected without echoing it.
    f1 = tmp_path / "f1.json"
    f1.write_text(
        json.dumps({"simulations": [_sim("secret_foreign_777", reward=1.0)]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="outside the allowed set") as foreign_exc:
        harness.merge_results_files([f1], allowed)
    assert "secret_foreign_777" not in str(foreign_exc.value)


def test_report_only_merges_multiple_files_per_arm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _load_harness()

    def fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during --report-only")

    monkeypatch.setattr(harness.subprocess, "run", fail_subprocess)
    ids = ["syn_m1", "syn_m2", "syn_m3", "syn_m4"]
    allowed_path = tmp_path / "allowed.json"
    allowed_path.write_text(json.dumps(ids), encoding="utf-8")

    b1 = tmp_path / "base_b0_2.json"
    b2 = tmp_path / "base_b2_2.json"
    b3_retry = tmp_path / "base_b2_retry.json"
    f1 = tmp_path / "final_b0_2.json"
    f2 = tmp_path / "final_b2_2.json"
    out = tmp_path / "merged_report.md"

    b1.write_text(
        json.dumps({"simulations": [_sim("syn_m1", reward=1.0), _sim("syn_m2", reward=0.0)]}),
        encoding="utf-8",
    )
    b2.write_text(
        json.dumps(
            {
                "simulations": [
                    _sim("syn_m3", termination_reason="infrastructure_error"),
                    _sim("syn_m4", reward=0.0),
                ]
            }
        ),
        encoding="utf-8",
    )
    b3_retry.write_text(
        json.dumps({"simulations": [_sim("syn_m3", reward=0.0)]}),
        encoding="utf-8",
    )
    f1.write_text(
        json.dumps({"simulations": [_sim("syn_m1", reward=1.0), _sim("syn_m2", reward=1.0)]}),
        encoding="utf-8",
    )
    f2.write_text(
        json.dumps({"simulations": [_sim("syn_m3", reward=1.0), _sim("syn_m4", reward=0.0)]}),
        encoding="utf-8",
    )

    rc = harness.main(
        [
            "--report-only",
            "--baseline-results",
            str(b1),
            str(b2),
            str(b3_retry),
            "--final-results",
            str(f1),
            str(f2),
            "--allowed-ids-json",
            str(allowed_path),
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--seed",
            "42",
            "--n-resamples",
            "1000",
            "--output",
            str(out),
        ]
    )
    assert rc == 0
    report = out.read_text(encoding="utf-8")

    base_lo, base_hi = harness.wilson_ci(1, 4)
    final_lo, final_hi = harness.wilson_ci(3, 4)
    delta, ci_lo, ci_hi = harness.paired_bootstrap_ci(
        [1.0, 0.0, 0.0, 0.0], [1.0, 1.0, 1.0, 0.0], n_resamples=1000, seed=42
    )
    assert (
        f"1/4 (25.0%, Wilson 95% CI [{base_lo * 100:.1f}%, {base_hi * 100:.1f}%])" in report
    )
    assert (
        f"3/4 (75.0%, Wilson 95% CI [{final_lo * 100:.1f}%, {final_hi * 100:.1f}%])" in report
    )
    assert (
        f"{delta * 100:+.1f} pp (n=4, 95% CI [{ci_lo * 100:+.1f} pp, {ci_hi * 100:+.1f} pp])"
        in report
    )
    assert "| Source result files | 3 | 2 |" in report
    assert "| Superseded infra errors (retries) | 1 | 0 |" in report
    assert "4 test tasks" in report
    for tid in ids:
        assert tid not in report


def test_cli_execute_single_arm_batch_no_output_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = _load_harness()
    split = _make_synthetic_split()
    test_ids: list[str] = [str(tid) for tid in split["test"]]
    split_path = tmp_path / "split.json"
    split_path.write_text(json.dumps(split), encoding="utf-8")
    data_dir = tmp_path / "raw_data"

    monkeypatch.setenv("TAU2_DATA_DIR", str(data_dir))
    monkeypatch.setattr(harness, "_is_git_clean", lambda: True)
    monkeypatch.setattr(
        harness.shutil,
        "which",
        lambda name: "fake-tau2" if name == "tau2" else None,
    )

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        recorded_cmds.append(cmd)
        save_to = cmd[cmd.index("--save-to") + 1]
        res_path = data_dir / "simulations" / save_to / "results.json"
        res_path.parent.mkdir(parents=True, exist_ok=True)
        res_path.write_text(
            json.dumps({"simulations": [_sim(tid, reward=1.0) for tid in test_ids[2:4]]}),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(harness.subprocess, "run", fake_run)

    rc = harness.main(
        [
            "--execute",
            "--confirm-frozen-test-run",
            "--release-tag",
            "v1.0.0",
            "--model",
            "test-model",
            "--arm",
            "resolvedesk",
            "--start-index",
            "2",
            "--batch-size",
            "2",
            "--seed",
            "42",
            "--split-path",
            str(split_path),
            "--data-dir",
            str(data_dir),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert len(recorded_cmds) == 1
    cmd = recorded_cmds[0]
    save_to = cmd[cmd.index("--save-to") + 1]
    assert save_to == "final_resolvedesk_v1.0.0_s42_b2_2"
    tid_idx = cmd.index("--task-ids")
    assert cmd[tid_idx + 1 : tid_idx + 3] == test_ids[2:4]
    expected_res = data_dir / "simulations" / save_to / "results.json"
    expected_log = data_dir / "simulations" / f"{save_to}.log"
    assert (
        f"arm=resolvedesk start_index=2 batch_count=2 exit_code=0 "
        f"log_path={expected_log} results_path={expected_res}"
    ) in captured.out
    combined = captured.out + "\n" + captured.err
    for tid in test_ids:
        assert tid not in combined
