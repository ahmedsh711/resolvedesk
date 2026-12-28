from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCUSTFILE_PATH = REPO_ROOT / "evals" / "load" / "locustfile.py"
RUNNER_PATH = REPO_ROOT / "scripts" / "run_local_load_test.py"


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _run_in_clean_python(code: str) -> dict[str, Any]:
    # Locust calls gevent.monkey.patch_all() on import, which breaks pytest
    # processes that already imported ssl/urllib3. Run locustfile checks in a
    # fresh interpreter just as `locust -f` executes it.
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(LOCUSTFILE_PATH)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (
        f"Clean subprocess failed (exit {completed.returncode}):\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    data: dict[str, Any] = json.loads(completed.stdout)
    return data


def test_locustfile_exports_user_and_sse_parser() -> None:
    result = _run_in_clean_python(
        """
import importlib.util, json, sys
from locust import HttpUser

path = sys.argv[1]
spec = importlib.util.spec_from_file_location("rd_locustfile", path)
module = importlib.util.module_from_spec(spec)
sys.modules["rd_locustfile"] = module
spec.loader.exec_module(module)

user_cls = module.ResolveDeskUser
task_names = sorted({fn.__name__ for fn in user_cls.tasks})
print(json.dumps({
    "is_http_user": issubclass(user_cls, HttpUser),
    "has_parser": callable(getattr(module, "parse_sse_events", None)),
    "task_count": len(user_cls.tasks),
    "task_names": task_names,
}))
"""
    )

    assert result["is_http_user"] is True
    assert result["has_parser"] is True
    assert result["task_count"] == 7
    assert result["task_names"] == [
        "chat_fee_refund_confirmation_flow",
        "chat_over_cap_block",
        "check_health",
        "check_ready",
    ]


def test_parse_sse_events_multi_event_stream_and_blank_lines() -> None:
    result = _run_in_clean_python(
        """
import importlib.util, json, sys

path = sys.argv[1]
spec = importlib.util.spec_from_file_location("rd_locustfile", path)
module = importlib.util.module_from_spec(spec)
sys.modules["rd_locustfile"] = module
spec.loader.exec_module(module)

raw = (
    ": keep-alive comment\\r\\n"
    "\\r\\n"
    'event: delta\\r\\n'
    'data: {"text":"Please confirm"}\\r\\n'
    "\\r\\n"
    "event: confirmation_required\\n"
    'data: {"confirmation_id":"conf_123","tool":"issue_fee_refund"}\\n'
    "\\n\\n"
    "event: done\\n"
    'data: {"conversation_id":"conv_abc","status":"open"}\\n'
)
print(json.dumps({"events": module.parse_sse_events(raw)}))
"""
    )

    assert result["events"] == [
        ["delta", {"text": "Please confirm"}],
        ["confirmation_required", {"confirmation_id": "conf_123", "tool": "issue_fee_refund"}],
        ["done", {"conversation_id": "conv_abc", "status": "open"}],
    ]


def test_parse_sse_events_handles_multiline_data_and_invalid_json() -> None:
    result = _run_in_clean_python(
        """
import importlib.util, json, sys

path = sys.argv[1]
spec = importlib.util.spec_from_file_location("rd_locustfile", path)
module = importlib.util.module_from_spec(spec)
sys.modules["rd_locustfile"] = module
spec.loader.exec_module(module)

raw = (
    "event: delta\\n"
    'data: {"text":\\n'
    'data: "hello"}\\n'
    "\\n"
    "event: broken\\n"
    "data: not-json\\n"
    "\\n"
    "event: empty\\n"
    "\\n"
)
print(json.dumps({"events": module.parse_sse_events(raw)}))
"""
    )

    assert result["events"] == [
        ["delta", {"text": "hello"}],
        ["broken", {"raw": "not-json"}],
    ]


def test_summarize_locust_stats_csv_computes_exact_metrics(tmp_path: Path) -> None:
    runner = _load_module("rd_load_runner", RUNNER_PATH)
    csv_path = tmp_path / "stats_stats.csv"
    csv_path.write_text(
        "\n".join(
            [
                (
                    "Type,Name,Request Count,Failure Count,Median Response Time,"
                    "Average Response Time,Min Response Time,Max Response Time,"
                    "Average Content Size,Requests/s,Failures/s,50%,66%,75%,80%,90%,95%,98%,99%,"
                    "99.9%,99.99%,100%"
                ),
                (
                    "GET,/health,40,0,5,6.5,2,20,15,2.0,0.0,"
                    "5,6,7,8,10,12,15,18,20,20,20"
                ),
                (
                    "POST,/v1/conversations/{id}/messages,60,3,45,52.25,15,210,300,3.0,0.15,"
                    "45,50,60,65,80,95,150,180,210,210,210"
                ),
                (
                    ",Aggregated,100,3,30,33.95,2,210,186,5.0,0.15,"
                    "30,38,44,48,70,90,140,175,210,210,210"
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    summary = runner.summarize_locust_stats_csv(csv_path)

    assert summary["total_requests"] == 100
    assert summary["failure_count"] == 3
    assert summary["failure_rate"] == pytest.approx(0.03)
    assert summary["rps"] == pytest.approx(5.0)
    assert summary["p50_ms"] == pytest.approx(30.0)
    assert summary["p95_ms"] == pytest.approx(90.0)
    assert summary["p99_ms"] == pytest.approx(175.0)
    assert summary["avg_ms"] == pytest.approx(33.95)
    assert summary["max_ms"] == pytest.approx(210.0)
    assert len(summary["endpoints"]) == 2
    health_ep = summary["endpoints"][0]
    assert health_ep["method"] == "GET"
    assert health_ep["name"] == "/health"
    assert health_ep["requests"] == 40
    assert health_ep["failures"] == 0
    assert health_ep["failure_rate"] == pytest.approx(0.0)
    assert health_ep["p95_ms"] == pytest.approx(12.0)


def test_summarize_locust_stats_csv_handles_zero_requests(tmp_path: Path) -> None:
    runner = _load_module("rd_load_runner_zero", RUNNER_PATH)
    csv_path = tmp_path / "stats_stats.csv"
    csv_path.write_text(
        "\n".join(
            [
                (
                    "Type,Name,Request Count,Failure Count,Median Response Time,"
                    "Average Response Time,Min Response Time,Max Response Time,"
                    "Average Content Size,Requests/s,Failures/s,50%,95%,99%"
                ),
                ",Aggregated,0,0,0,0,0,0,0,0,0,0,0,0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    summary = runner.summarize_locust_stats_csv(csv_path)

    assert summary["total_requests"] == 0
    assert summary["failure_count"] == 0
    assert summary["failure_rate"] == 0.0
    assert summary["rps"] == 0.0
    assert summary["endpoints"] == []


def test_summarize_locust_stats_csv_raises_when_aggregated_missing(tmp_path: Path) -> None:
    runner = _load_module("rd_load_runner_missing", RUNNER_PATH)
    csv_path = tmp_path / "stats_stats.csv"
    csv_path.write_text(
        "\n".join(
            [
                (
                    "Type,Name,Request Count,Failure Count,Median Response Time,"
                    "Average Response Time,Min Response Time,Max Response Time,"
                    "Average Content Size,Requests/s,Failures/s,50%,95%,99%"
                ),
                "GET,/health,10,0,5,5,2,10,15,1.0,0.0,5,8,10",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Aggregated"):
        runner.summarize_locust_stats_csv(csv_path)
