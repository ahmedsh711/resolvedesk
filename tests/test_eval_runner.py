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


def test_redact_secrets_scrubs_query_keys_bearer_and_aiza() -> None:
    paced = _load_script("rd_tau2_paced", "tau2_paced.py")
    query_val = "".join(["tok", "_", "qval", "_", "12345"])
    api_val = "".join(["tok", "_", "aval", "_", "67890"])
    bare_api_val = "".join(["tok", "_", "bare", "_", "24680"])
    bearer_val = ".".join(["hdr", "body", "sig99"])
    google_val = "AI" + "za" + ("AbCdEf1234" * 3) + "XYZ"

    raw = (
        f"GET https://example.invalid/v1/models?key={query_val}&sort_key=created_at "
        f"and https://example.invalid/x?api_key={api_val} "
        f"env api_key={bare_api_val}; "
        f"Authorization: Bearer {bearer_val} token={google_val}"
    )
    scrubbed = paced.redact_secrets(raw)

    assert query_val not in scrubbed
    assert api_val not in scrubbed
    assert bare_api_val not in scrubbed
    assert bearer_val not in scrubbed
    assert google_val not in scrubbed
    assert "?key=[REDACTED]&sort_key=created_at" in scrubbed
    assert "?api_key=[REDACTED]" in scrubbed
    assert "api_key=[REDACTED];" in scrubbed
    assert "Authorization: Bearer [REDACTED]" in scrubbed
    assert "token=[REDACTED]" in scrubbed

    start_scrubbed = paced.redact_secrets(f"api_key={bare_api_val}")
    assert start_scrubbed == "api_key=[REDACTED]"


def test_parse_retry_delay_seconds() -> None:
    paced = _load_script("rd_tau2_paced", "tau2_paced.py")

    assert paced.parse_retry_delay_seconds('{"retryDelay": "15s"}') == pytest.approx(15.0)
    assert paced.parse_retry_delay_seconds('{"retryDelay": "15.5s"}') == pytest.approx(15.5)
    assert paced.parse_retry_delay_seconds("retryDelay=9.25s") == pytest.approx(9.25)
    assert paced.parse_retry_delay_seconds("Please retry in 12.3s.") == pytest.approx(12.3)
    assert paced.parse_retry_delay_seconds("plain server error with no delay") is None


def test_is_daily_quota_error() -> None:
    paced = _load_script("rd_tau2_paced", "tau2_paced.py")

    assert paced.is_daily_quota_error("Quota exceeded: GenerateRequestsPerDayPerProject")
    assert paced.is_daily_quota_error("limit RequestsPerDay reached")
    assert paced.is_daily_quota_error("InputTokensPerModelPerDay exhausted")
    assert paced.is_daily_quota_error("perday cap hit")
    assert not paced.is_daily_quota_error("RequestsPerMinute limit exceeded")
    assert not paced.is_daily_quota_error("429 RESOURCE_EXHAUSTED retry in 5s")


def test_rate_pacer_enforces_rpm_and_tpm() -> None:
    paced = _load_script("rd_tau2_paced", "tau2_paced.py")
    now = [0.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    # RPM=6 -> 10.0s min interval between calls
    rpm_pacer = paced.RatePacer(6, 100_000, clock=fake_clock, sleeper=fake_sleep)
    assert rpm_pacer.wait_before_call(100) == pytest.approx(0.0)
    slept = rpm_pacer.wait_before_call(100)
    assert slept == pytest.approx(10.0)
    assert sleeps == [pytest.approx(10.0)]

    # TPM=1000, high RPM so only TPM gates
    now[0] = 0.0
    sleeps.clear()
    tpm_pacer = paced.RatePacer(600, 1000, clock=fake_clock, sleeper=fake_sleep)
    assert tpm_pacer.wait_before_call(700) == pytest.approx(0.0)
    now[0] = 10.0
    # 700 + 500 > 1000 -> wait until first entry at t=0 expires at t=60 (sleep 50s)
    assert tpm_pacer.wait_before_call(500) == pytest.approx(50.0)
    assert now[0] == pytest.approx(60.0)

    # Single call exceeding max_tpm waits until deque drains then proceeds without looping forever
    oversized_slept = tpm_pacer.wait_before_call(2500)
    assert oversized_slept == pytest.approx(60.0)
    assert now[0] == pytest.approx(120.0)


def test_sanitize_results_file_in_place(tmp_path: Path) -> None:
    paced = _load_script("rd_tau2_paced", "tau2_paced.py")
    secret_val = "".join(["fake", "_", "secret", "_", "98765"])
    results_file = tmp_path / "results.json"
    results_file.write_text(
        json.dumps({"error": f"https://example.invalid/ep?key={secret_val}"}),
        encoding="utf-8",
    )

    assert paced.sanitize_results_file(results_file) is True
    content = results_file.read_text(encoding="utf-8")
    assert secret_val not in content
    assert "?key=[REDACTED]" in content
    assert paced.sanitize_results_file(results_file) is False
    assert paced.sanitize_results_file(tmp_path / "does_not_exist.json") is False


def test_build_tau2_command_uses_paced_wrapper_when_enabled() -> None:
    run_baseline = _load_script("rd_run_baseline", "run_baseline.py")
    split = _load_split()
    selected = run_baseline.select_dev_task_ids(split, num_tasks=2)

    paced_cmd = run_baseline.build_tau2_command(
        task_ids=selected,
        agent_llm="test-agent-model",
        user_llm="test-user-model",
        save_to="baseline_bm25_42_paced",
        dry_run=False,
        pace_rpm=12,
    )
    assert paced_cmd[0] == sys.executable
    assert Path(paced_cmd[1]).name == "tau2_paced.py"
    assert paced_cmd[2] == "run"
    assert "--dry-run" not in paced_cmd

    unpaced_cmd = run_baseline.build_tau2_command(
        task_ids=selected,
        agent_llm="test-agent-model",
        user_llm="test-user-model",
        save_to="baseline_bm25_42_unpaced",
        dry_run=False,
        pace_rpm=0,
    )
    assert unpaced_cmd[:2] == ["tau2", "run"]

    dry_cmd = run_baseline.build_tau2_command(
        task_ids=selected,
        agent_llm="test-agent-model",
        user_llm="test-user-model",
        save_to="baseline_bm25_42_dry",
        dry_run=True,
        pace_rpm=12,
    )
    assert dry_cmd[:2] == ["tau2", "run"]
    assert "--dry-run" in dry_cmd

    custom_cmd = run_baseline.build_tau2_command(
        task_ids=selected,
        agent_llm="test-agent-model",
        user_llm="test-user-model",
        save_to="baseline_bm25_42_custom",
        dry_run=False,
        executable=["/custom/tau2"],
    )
    assert custom_cmd[:2] == ["/custom/tau2", "run"]


def test_run_baseline_post_run_sanitizes_and_exits_2_when_all_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_baseline = _load_script("rd_run_baseline", "run_baseline.py")
    split = _load_split()
    secret_val = "".join(["fake", "_", "post", "_", "54321"])
    data_dir = tmp_path / "tau2_data"
    out_dir = tmp_path / "raw"
    save_to = "baseline_bm25_42_allfail"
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
                    },
                    {
                        "task_id": split["dev"][1],
                        "termination_reason": "infra_error",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    recorded: dict[str, Any] = {}

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = False,
        **kwargs: Any,
    ) -> Any:
        recorded["args"] = args
        recorded["env"] = env

        class _Proc:
            returncode = 0
            stdout = ""

        return _Proc()

    monkeypatch.setattr(run_baseline.subprocess, "run", fake_run)
    monkeypatch.setattr(run_baseline, "_get_git_commit", lambda: "abc123def456")
    monkeypatch.delenv("TAU2_DATA_DIR", raising=False)

    exit_code = run_baseline.main(
        [
            "--agent-llm",
            "test-agent-model",
            "--user-llm",
            "test-user-model",
            "--num-tasks",
            "2",
            "--pace-rpm",
            "10",
            "--pace-tpm",
            "150000",
            "--save-to",
            save_to,
            "--output-dir",
            str(out_dir),
            "--data-dir",
            str(data_dir),
            "--split-path",
            str(SPLIT_PATH),
        ]
    )

    assert exit_code == 2
    assert Path(recorded["args"][1]).name == "tau2_paced.py"
    assert recorded["env"]["TAU2_PACE_RPM"] == "10"
    assert recorded["env"]["TAU2_PACE_TPM"] == "150000"
    scrubbed = results_file.read_text(encoding="utf-8")
    assert secret_val not in scrubbed
    assert "?key=[REDACTED]" in scrubbed

    meta = json.loads((out_dir / f"{save_to}_meta.json").read_text(encoding="utf-8"))
    assert meta["pace_rpm"] == 10
    assert meta["pace_tpm"] == 150000


def test_install_litellm_pacer_retries_redacts_and_forces_zero_num_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    paced = _load_script("rd_tau2_paced", "tau2_paced.py")
    fake_secret = "".join(["wrap", "_", "tok", "_", "77777"])
    sync_sleeps: list[float] = []
    async_sleeps: list[float] = []
    sync_calls: list[dict[str, Any]] = []
    async_calls: list[dict[str, Any]] = []

    def fake_sync_sleep(seconds: float) -> None:
        sync_sleeps.append(seconds)

    async def fake_async_sleep(seconds: float) -> None:
        async_sleeps.append(seconds)

    class _RateLimitError(Exception):
        pass

    _RateLimitError.__name__ = "RateLimitError"

    def fake_completion(*args: Any, **kwargs: Any) -> Any:
        sync_calls.append(dict(kwargs))
        mode = kwargs.get("mode", "retry")
        if mode == "daily":
            cause = RuntimeError(f"GET https://example.invalid/x?key={fake_secret}")
            outer = _RateLimitError(
                f"429 RequestsPerDay exceeded api_key={fake_secret}"
            )
            outer.__cause__ = cause
            raise outer
        if len(sync_calls) == 1:
            raise _RateLimitError(
                f'429 RESOURCE_EXHAUSTED {{"retryDelay": "5s"}} ?key={fake_secret}'
            )
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=42))

    async def fake_acompletion(*args: Any, **kwargs: Any) -> Any:
        async_calls.append(dict(kwargs))
        mode = kwargs.get("mode", "retry")
        if mode == "daily":
            cause = RuntimeError(f"GET https://example.invalid/y?key={fake_secret}")
            outer = _RateLimitError(
                f"429 RequestsPerDay exceeded api_key={fake_secret}"
            )
            outer.__cause__ = cause
            raise outer
        if len(async_calls) == 1:
            raise _RateLimitError(
                f'429 RESOURCE_EXHAUSTED {{"retryDelay": "3s"}} ?key={fake_secret}'
            )
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=21))

    fake_litellm = ModuleType("litellm")
    fake_litellm.completion = fake_completion  # type: ignore[attr-defined]
    fake_litellm.acompletion = fake_acompletion  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "litellm", fake_litellm)
    monkeypatch.setattr(paced.time, "sleep", fake_sync_sleep)
    monkeypatch.setattr(asyncio, "sleep", fake_async_sleep)

    paced.install_litellm_pacer(max_rpm=600, max_tpm=100_000, max_429_retries=3)

    # Sync: 429 retry sleeps retryDelay + 2.0s and forwards num_retries=0
    resp = fake_litellm.completion(messages=[{"role": "user", "content": "hi"}], num_retries=3)
    assert resp.usage.prompt_tokens == 42
    assert len(sync_calls) == 2
    assert all(call["num_retries"] == 0 for call in sync_calls)
    assert sync_sleeps == [pytest.approx(7.0)]

    # Sync: daily quota raises immediately after 1 call and redacts outer + __cause__
    sync_calls.clear()
    sync_sleeps.clear()
    with pytest.raises(_RateLimitError) as sync_exc_info:
        fake_litellm.completion(messages=[{"role": "user", "content": "hi"}], mode="daily")
    assert len(sync_calls) == 1
    assert sync_calls[0]["num_retries"] == 0
    assert sync_sleeps == []
    assert fake_secret not in str(sync_exc_info.value)
    assert "api_key=[REDACTED]" in str(sync_exc_info.value)
    assert sync_exc_info.value.__cause__ is not None
    assert fake_secret not in str(sync_exc_info.value.__cause__)
    assert "?key=[REDACTED]" in str(sync_exc_info.value.__cause__)

    # Async: 429 retry awaits asyncio.sleep(retryDelay + 2.0s) and forwards num_retries=0
    aresp = asyncio.run(
        fake_litellm.acompletion(messages=[{"role": "user", "content": "hi"}], num_retries=3)
    )
    assert aresp.usage.prompt_tokens == 21
    assert len(async_calls) == 2
    assert all(call["num_retries"] == 0 for call in async_calls)
    assert async_sleeps == [pytest.approx(5.0)]

    # Async: daily quota raises immediately after 1 call and redacts outer + __cause__
    async_calls.clear()
    async_sleeps.clear()
    with pytest.raises(_RateLimitError) as async_exc_info:
        asyncio.run(
            fake_litellm.acompletion(messages=[{"role": "user", "content": "hi"}], mode="daily")
        )
    assert len(async_calls) == 1
    assert async_calls[0]["num_retries"] == 0
    assert async_sleeps == []
    assert fake_secret not in str(async_exc_info.value)
    assert "api_key=[REDACTED]" in str(async_exc_info.value)
    assert async_exc_info.value.__cause__ is not None
    assert fake_secret not in str(async_exc_info.value.__cause__)
    assert "?key=[REDACTED]" in str(async_exc_info.value.__cause__)


def test_is_transient_network_error() -> None:
    paced = _load_script("rd_tau2_paced", "tau2_paced.py")

    class _APIConnectionError(Exception):
        pass

    _APIConnectionError.__name__ = "APIConnectionError"

    class _ServiceUnavailableError(Exception):
        pass

    _ServiceUnavailableError.__name__ = "ServiceUnavailableError"

    class _InternalServerError(Exception):
        pass

    _InternalServerError.__name__ = "InternalServerError"

    assert paced.is_transient_network_error(_APIConnectionError("network down"), "network down")
    assert paced.is_transient_network_error(
        _ServiceUnavailableError("high demand"), "high demand"
    )
    assert paced.is_transient_network_error(_InternalServerError("backend error"), "backend error")
    assert paced.is_transient_network_error(
        RuntimeError("dns"), "[Errno 11001] getaddrinfo failed"
    )
    assert paced.is_transient_network_error(RuntimeError("tcp"), "Connection reset by peer")
    assert paced.is_transient_network_error(
        RuntimeError("dns"), "Temporary failure: temporarily unavailable"
    )
    assert paced.is_transient_network_error(RuntimeError("dns"), "Name or service not known")
    assert paced.is_transient_network_error(
        RuntimeError("disconnect"), "Server disconnected without sending a response."
    )
    assert paced.is_transient_network_error(
        RuntimeError("gemini"), '{"error": {"code": 503, "message": "high demand"}}'
    )
    assert paced.is_transient_network_error(
        RuntimeError("gemini"), '{"error": {"status": "UNAVAILABLE"}}'
    )
    assert paced.is_transient_network_error(RuntimeError("http"), "HTTP 503 Bad Gateway")
    assert paced.is_transient_network_error(RuntimeError("http"), "503 Service Unavailable")

    assert not paced.is_transient_network_error(ValueError("bad input"), "bad input")
    assert not paced.is_transient_network_error(
        RuntimeError("401 Unauthorized"), "401 Unauthorized: invalid api key"
    )
    assert not paced.is_transient_network_error(
        RuntimeError("task_503"), "failed on task_503"
    )


def test_install_litellm_pacer_retries_transient_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    paced = _load_script("rd_tau2_paced", "tau2_paced.py")
    fake_secret = "".join(["net", "_", "tok", "_", "55555"])
    sync_sleeps: list[float] = []
    async_sleeps: list[float] = []
    sync_calls: list[dict[str, Any]] = []
    async_calls: list[dict[str, Any]] = []

    def fake_sync_sleep(seconds: float) -> None:
        sync_sleeps.append(seconds)

    async def fake_async_sleep(seconds: float) -> None:
        async_sleeps.append(seconds)

    class _APIConnectionError(Exception):
        pass

    _APIConnectionError.__name__ = "APIConnectionError"

    def fake_completion(*args: Any, **kwargs: Any) -> Any:
        sync_calls.append(dict(kwargs))
        if len(sync_calls) == 1:
            raise _APIConnectionError(
                f"[Errno 11001] getaddrinfo failed https://example.invalid?key={fake_secret}"
            )
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=19))

    async def fake_acompletion(*args: Any, **kwargs: Any) -> Any:
        async_calls.append(dict(kwargs))
        raise _APIConnectionError(
            f"[Errno 11001] getaddrinfo failed https://example.invalid?key={fake_secret}"
        )

    fake_litellm = ModuleType("litellm")
    fake_litellm.completion = fake_completion  # type: ignore[attr-defined]
    fake_litellm.acompletion = fake_acompletion  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "litellm", fake_litellm)
    monkeypatch.setattr(paced.time, "sleep", fake_sync_sleep)
    monkeypatch.setattr(asyncio, "sleep", fake_async_sleep)

    paced.install_litellm_pacer(max_rpm=600, max_tpm=100_000, max_429_retries=3)

    # Sync: retries transient network error once with 5.0s wait and succeeds on second call
    resp = fake_litellm.completion(messages=[{"role": "user", "content": "hi"}], num_retries=3)
    assert resp.usage.prompt_tokens == 19
    assert len(sync_calls) == 2
    assert all(call["num_retries"] == 0 for call in sync_calls)
    assert sync_sleeps == [pytest.approx(5.0)]

    # Async: exhausts 3 retries ([5.0, 10.0, 20.0], 4 total calls) and raises sanitized error
    with pytest.raises(_APIConnectionError) as exc_info:
        asyncio.run(
            fake_litellm.acompletion(messages=[{"role": "user", "content": "hi"}], num_retries=3)
        )
    assert len(async_calls) == 4
    assert all(call["num_retries"] == 0 for call in async_calls)
    assert async_sleeps == [pytest.approx(5.0), pytest.approx(10.0), pytest.approx(20.0)]
    assert fake_secret not in str(exc_info.value)
    assert "?key=[REDACTED]" in str(exc_info.value)


def test_run_baseline_exits_2_on_infrastructure_error_termination_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_baseline = _load_script("rd_run_baseline", "run_baseline.py")
    split = _load_split()
    data_dir = tmp_path / "tau2_data"
    out_dir = tmp_path / "raw"
    save_to = "baseline_bm25_42_infra_err"
    results_dir = data_dir / "simulations" / save_to
    results_dir.mkdir(parents=True)
    results_file = results_dir / "results.json"
    results_file.write_text(
        json.dumps(
            {
                "simulations": [
                    {
                        "task_id": split["dev"][0],
                        "termination_reason": "infrastructure_error",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    assert run_baseline._count_clean_simulations(results_file) == (0, 1)

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = False,
        **kwargs: Any,
    ) -> Any:
        class _Proc:
            returncode = 0
            stdout = ""

        return _Proc()

    monkeypatch.setattr(run_baseline.subprocess, "run", fake_run)
    monkeypatch.setattr(run_baseline, "_get_git_commit", lambda: "abc123def456")
    monkeypatch.delenv("TAU2_DATA_DIR", raising=False)

    exit_code = run_baseline.main(
        [
            "--agent-llm",
            "test-agent-model",
            "--user-llm",
            "test-user-model",
            "--num-tasks",
            "1",
            "--save-to",
            save_to,
            "--output-dir",
            str(out_dir),
            "--data-dir",
            str(data_dir),
            "--split-path",
            str(SPLIT_PATH),
        ]
    )

    assert exit_code == 2
