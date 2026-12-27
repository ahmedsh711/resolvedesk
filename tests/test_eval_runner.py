from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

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


def test_run_baseline_blocks_val_and_test_ids() -> None:
    run_baseline = _load_script("rd_run_baseline", "run_baseline.py")
    split = _load_split()
    val_id = str(split["val"][0])
    test_id = str(split["test"][0])

    with pytest.raises(ValueError, match="val/test") as val_exc:
        run_baseline.select_dev_task_ids(split, task_ids=[val_id])
    assert val_id not in str(val_exc.value)

    with pytest.raises(ValueError, match="val/test") as test_exc:
        run_baseline.select_dev_task_ids(split, task_ids=[test_id])
    assert test_id not in str(test_exc.value)

    with pytest.raises(ValueError, match="val/test") as mixed_exc:
        run_baseline.select_dev_task_ids(split, task_ids=[split["dev"][0], val_id])
    assert val_id not in str(mixed_exc.value)

    with pytest.raises(ValueError, match="not in dev"):
        run_baseline.select_dev_task_ids(split, task_ids=["nonexistent_task_id_999"])

    selected = run_baseline.select_dev_task_ids(split, num_tasks=5)
    assert selected == split["dev"][:5]

    with pytest.raises(ValueError):
        run_baseline.select_dev_task_ids(split, num_tasks=0)

    with pytest.raises(ValueError):
        run_baseline.select_dev_task_ids(split, num_tasks=len(split["dev"]) + 1)


def test_run_baseline_dry_run_command_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_baseline = _load_script("rd_run_baseline", "run_baseline.py")
    split = _load_split()
    selected = run_baseline.select_dev_task_ids(split, num_tasks=3)

    cmd = run_baseline.build_tau2_command(
        task_ids=selected,
        agent_llm="test-agent-model",
        user_llm="test-user-model",
        retrieval_config="bm25",
        seed=42,
        max_concurrency=1,
        communicate_scorer="substring",
        save_to="baseline_bm25_42_test",
        dry_run=True,
    )

    assert cmd[:2] == ["tau2", "run"]
    assert cmd[cmd.index("--domain") + 1] == "banking_knowledge"
    assert cmd[cmd.index("--retrieval-config") + 1] == "bm25"
    assert cmd[cmd.index("--agent-llm") + 1] == "test-agent-model"
    assert cmd[cmd.index("--user-llm") + 1] == "test-user-model"
    assert cmd[cmd.index("--seed") + 1] == "42"
    assert cmd[cmd.index("--max-concurrency") + 1] == "1"
    assert cmd[cmd.index("--communicate-scorer") + 1] == "substring"
    assert cmd[cmd.index("--save-to") + 1] == "baseline_bm25_42_test"
    assert "--dry-run" in cmd

    task_ids_flag = cmd.index("--task-ids")
    assert cmd[task_ids_flag + 1 : task_ids_flag + 4] == selected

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

    monkeypatch.setattr(run_baseline.shutil, "which", fake_which)
    monkeypatch.setattr(run_baseline.subprocess, "run", fake_run)
    monkeypatch.setattr(run_baseline, "_get_git_commit", lambda: "abc123def456")
    monkeypatch.delenv("TAU2_DATA_DIR", raising=False)

    out_dir = tmp_path / "raw"
    data_dir = tmp_path / "tau2_data"
    exit_code = run_baseline.main(
        [
            "--agent-llm",
            "test-agent-model",
            "--user-llm",
            "test-user-model",
            "--num-tasks",
            "3",
            "--save-to",
            "baseline_bm25_42_test",
            "--output-dir",
            str(out_dir),
            "--data-dir",
            str(data_dir),
            "--split-path",
            str(SPLIT_PATH),
            "--dry-run",
        ]
    )

    assert exit_code == 0
    assert recorded["env"]["TAU2_DATA_DIR"] == str(data_dir)
    assert recorded["args"][0] == "/fake/bin/tau2"
    assert "--dry-run" in recorded["args"]

    meta_path = out_dir / "baseline_bm25_42_test_meta.json"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for key in (
        "git_commit",
        "tau2_commit",
        "domain",
        "retrieval_config",
        "agent_llm",
        "user_llm",
        "communicate_scorer",
        "prompt_version",
        "seed",
        "task_ids",
        "command",
        "dry_run",
        "started_at",
    ):
        assert key in meta
    assert meta["git_commit"] == "abc123def456"
    assert meta["tau2_commit"] == split["tau2_commit"]
    assert meta["domain"] == "banking_knowledge"
    assert meta["retrieval_config"] == "bm25"
    assert meta["communicate_scorer"] == "substring"
    assert meta["prompt_version"] == "tau2-default-bm25"
    assert meta["seed"] == 42
    assert meta["task_ids"] == selected
    assert meta["dry_run"] is True


def test_save_to_rejects_traversal_and_flags() -> None:
    run_baseline = _load_script("rd_run_baseline", "run_baseline.py")
    split = _load_split()
    selected = run_baseline.select_dev_task_ids(split, num_tasks=1)

    for bad_name in ("../x", "a/b", "a\\b", "D:evil", "foo:bar", "-flag", ""):
        with pytest.raises(ValueError, match="save_to"):
            run_baseline.build_tau2_command(
                task_ids=selected,
                agent_llm="test-agent-model",
                user_llm="test-user-model",
                save_to=bad_name,
                dry_run=True,
            )


def test_summarize_blocks_val_and_test_ids() -> None:
    summarizer = _load_script("rd_summarize_failures", "summarize_failures.py")
    split = _load_split()
    val_id = str(split["val"][0])
    test_id = str(split["test"][0])

    val_results = {
        "simulations": [
            {"task_id": split["dev"][0], "reward_info": {"reward": 1.0}},
            {"task_id": val_id, "reward_info": {"reward": 0.0}},
        ]
    }
    with pytest.raises(ValueError, match="val/test") as val_exc:
        summarizer.summarize_results(val_results, split)
    assert val_id not in str(val_exc.value)

    test_results = {
        "simulations": [
            {"task_id": test_id, "reward_info": {"reward": 1.0}},
        ]
    }
    with pytest.raises(ValueError, match="val/test") as test_exc:
        summarizer.summarize_results(test_results, split)
    assert test_id not in str(test_exc.value)

    unknown_results = {
        "simulations": [
            {"task_id": "unknown_id_999", "reward_info": {"reward": 1.0}},
        ]
    }
    with pytest.raises(ValueError, match="not in dev"):
        summarizer.summarize_results(unknown_results, split)


def test_wilson_ci_known_values() -> None:
    summarizer = _load_script("rd_summarize_failures", "summarize_failures.py")

    assert summarizer.wilson_ci(0, 0) == (0.0, 0.0)

    lo_0, hi_0 = summarizer.wilson_ci(0, 10)
    assert lo_0 == pytest.approx(0.0, abs=1e-9)
    assert hi_0 == pytest.approx(0.27754, abs=1e-4)

    lo_10, hi_10 = summarizer.wilson_ci(10, 10)
    assert lo_10 == pytest.approx(0.72246, abs=1e-4)
    assert hi_10 == pytest.approx(1.0, abs=1e-9)

    lo_5, hi_5 = summarizer.wilson_ci(5, 10)
    assert lo_5 == pytest.approx(0.23659, abs=1e-4)
    assert hi_5 == pytest.approx(0.76341, abs=1e-4)


def test_summarize_metrics_and_markdown_report() -> None:
    summarizer = _load_script("rd_summarize_failures", "summarize_failures.py")
    split = _load_split()
    dev = split["dev"]

    results_with_metrics = {
        "simulations": [
            {
                "task_id": dev[0],
                "reward_info": {"reward": 1.0},
                "agent_cost": 0.02,
                "user_cost": 0.01,
                "total_tokens": 1000,
                "duration": 10.0,
            },
            {
                "task_id": dev[1],
                "reward_info": {"reward": 0.0},
                "agent_cost": 0.03,
                "user_cost": 0.02,
                "total_tokens": 1500,
                "duration": 20.0,
            },
            {
                "task_id": dev[2],
                "reward_info": {"reward": 1.0},
                "agent_cost": 0.04,
                "user_cost": 0.01,
                "total_tokens": 2000,
                "duration": 30.0,
            },
            {
                "task_id": dev[3],
                "reward_info": {},
                "agent_cost": 0.01,
                "user_cost": 0.01,
                "total_tokens": 500,
                "duration": 40.0,
            },
        ]
    }
    metadata = {
        "agent_llm": "test-agent-model",
        "user_llm": "test-user-model",
        "prompt_version": "tau2-default-bm25",
        "git_commit": "abc123def456",
        "seed": 42,
        "retrieval_config": "bm25",
        "communicate_scorer": "substring",
    }

    summary = summarizer.summarize_results(results_with_metrics, split, metadata=metadata)
    assert summary["n"] == 4
    assert summary["passed"] == 2
    assert summary["pass_at_1"] == pytest.approx(0.5)
    lo, hi = summarizer.wilson_ci(2, 4)
    assert summary["wilson_ci_low"] == pytest.approx(lo)
    assert summary["wilson_ci_high"] == pytest.approx(hi)
    assert summary["total_cost"] == pytest.approx(0.15)
    assert summary["total_tokens"] == 5000
    assert summary["latency_p50_s"] == pytest.approx(25.0)
    assert summary["latency_p95_s"] == pytest.approx(38.5)
    assert summary["failed_task_ids"] == [dev[1], dev[3]]

    md = summarizer.render_markdown_report(summary)
    assert "test-agent-model" in md
    assert "tau2-default-bm25" in md
    assert "abc123def456" in md
    assert "42" in md
    assert "50.0%" in md or "0.500" in md
    assert str(dev[1]) in md
    assert str(dev[3]) in md
    for group in (
        "search",
        "reasoning",
        "wrong tool",
        "extra action",
        "missing question",
        "simulator problem",
    ):
        assert group in md

    minimal_results = {
        "simulations": [
            {"task_id": dev[0], "reward_info": {"reward": 1.0}},
            {"task_id": dev[1], "reward_info": {"reward": 0.0}},
        ]
    }
    minimal_summary = summarizer.summarize_results(minimal_results, split)
    assert minimal_summary["total_cost"] == "not measured"
    assert minimal_summary["total_tokens"] == "not measured"
    assert minimal_summary["latency_p50_s"] == "not measured"
    assert minimal_summary["latency_p95_s"] == "not measured"
    assert minimal_summary["failed_task_ids"] == [dev[1]]

    minimal_md = summarizer.render_markdown_report(minimal_summary)
    assert "not measured" in minimal_md
