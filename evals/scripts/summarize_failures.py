"""Summarize dev-only tau2 simulation results with Wilson 95% CI and failure checklist.

Hard guard: refuses any task ID belonging to val/test or outside dev.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_SPLIT_PATH = EVALS_DIR / "splits" / "banking_knowledge_v1.json"

FAILURE_GROUPS: tuple[str, ...] = (
    "search",
    "reasoning",
    "wrong tool",
    "extra action",
    "missing question",
    "simulator problem",
)


def load_split(split_path: Path = DEFAULT_SPLIT_PATH) -> dict[str, Any]:
    """Load and minimally validate the split JSON file."""
    raw: object = json.loads(split_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in split file: {split_path}")
    for key in ("dev", "val", "test"):
        value = raw.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"Split file field '{key}' must be a list of strings")
    return raw


def wilson_ci(successes: int, total: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Return exact Wilson score confidence interval bounds in [0.0, 1.0]."""
    if total < 0:
        raise ValueError(f"total must be >= 0, got {total}")
    if total == 0:
        return (0.0, 0.0)
    if successes < 0 or successes > total:
        raise ValueError(f"successes must be in [0, {total}], got {successes}")

    p = successes / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    half_width = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return (max(0.0, center - half_width), min(1.0, center + half_width))


def validate_only_dev_tasks(task_ids: list[str], split: dict[str, Any]) -> None:
    """Raise ValueError if any task ID is in val/test or missing from dev."""
    dev_set = {str(task_id) for task_id in split["dev"]}
    blocked_set = {str(task_id) for task_id in split.get("val", [])} | {
        str(task_id) for task_id in split.get("test", [])
    }

    for task_id in task_ids:
        tid = str(task_id)
        if tid in blocked_set:
            raise ValueError("Refusing to summarize non-dev task ID (belongs to val/test split)")
        if tid not in dev_set:
            raise ValueError("Refusing to summarize task ID not in dev split")


def _as_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _extract_sim_cost(sim: dict[str, Any], reward_info: dict[str, Any]) -> float | None:
    for container in (sim, reward_info):
        for key in ("total_cost", "cost"):
            val = _as_number(container.get(key))
            if val is not None:
                return val

    agent_cost = _as_number(sim.get("agent_cost"))
    user_cost = _as_number(sim.get("user_cost"))
    if agent_cost is not None or user_cost is not None:
        return (agent_cost or 0.0) + (user_cost or 0.0)

    ri_agent_cost = _as_number(reward_info.get("agent_cost"))
    ri_user_cost = _as_number(reward_info.get("user_cost"))
    if ri_agent_cost is not None or ri_user_cost is not None:
        return (ri_agent_cost or 0.0) + (ri_user_cost or 0.0)

    return None


def _extract_sim_tokens(sim: dict[str, Any], reward_info: dict[str, Any]) -> int | None:
    for container in (sim, reward_info):
        for key in ("total_tokens", "tokens"):
            val = _as_number(container.get(key))
            if val is not None:
                return int(val)
        usage = container.get("usage")
        if isinstance(usage, dict):
            usage_total = _as_number(usage.get("total_tokens"))
            if usage_total is not None:
                return int(usage_total)

    agent_tokens = _as_number(sim.get("agent_tokens"))
    user_tokens = _as_number(sim.get("user_tokens"))
    if agent_tokens is not None or user_tokens is not None:
        return int((agent_tokens or 0.0) + (user_tokens or 0.0))

    return None


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def summarize_results(
    results: dict[str, Any],
    split: dict[str, Any],
    *,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute honest dev-only evaluation metrics from tau2 results JSON."""
    raw_sims = results.get("simulations", [])
    if not isinstance(raw_sims, list):
        raise ValueError("Expected 'simulations' to be a list")

    simulations: list[dict[str, Any]] = []
    task_ids: list[str] = []
    for index, item in enumerate(raw_sims):
        if not isinstance(item, dict) or "task_id" not in item or item["task_id"] is None:
            raise ValueError(f"Simulation at index {index} is missing 'task_id'")
        tid = str(item["task_id"])
        task_ids.append(tid)
        simulations.append(item)

    validate_only_dev_tasks(task_ids, split)

    passed = 0
    failed_task_ids: list[str] = []
    costs: list[float] = []
    tokens: list[int] = []
    durations: list[float] = []

    for sim, tid in zip(simulations, task_ids, strict=True):
        raw_reward_info = sim.get("reward_info")
        reward_info = raw_reward_info if isinstance(raw_reward_info, dict) else {}
        reward = _as_number(reward_info.get("reward"))
        if reward is not None and reward >= 1.0:
            passed += 1
        else:
            failed_task_ids.append(tid)

        cost = _extract_sim_cost(sim, reward_info)
        if cost is not None:
            costs.append(cost)

        sim_tokens = _extract_sim_tokens(sim, reward_info)
        if sim_tokens is not None:
            tokens.append(sim_tokens)

        duration = _as_number(sim.get("duration"))
        if duration is not None:
            durations.append(duration)

    n = len(simulations)
    pass_at_1 = (passed / n) if n > 0 else 0.0
    ci_low, ci_high = wilson_ci(passed, n)

    total_cost: float | str = round(sum(costs), 6) if n > 0 and len(costs) == n else "not measured"
    total_tokens: int | str = sum(tokens) if n > 0 and len(tokens) == n else "not measured"
    if n > 0 and len(durations) == n:
        latency_p50_s: float | str = round(_percentile(durations, 50.0), 3)
        latency_p95_s: float | str = round(_percentile(durations, 95.0), 3)
    else:
        latency_p50_s = "not measured"
        latency_p95_s = "not measured"

    meta = metadata or {}
    return {
        "n": n,
        "passed": passed,
        "pass_at_1": pass_at_1,
        "wilson_ci_low": ci_low,
        "wilson_ci_high": ci_high,
        "total_cost": total_cost,
        "total_tokens": total_tokens,
        "latency_p50_s": latency_p50_s,
        "latency_p95_s": latency_p95_s,
        "failed_task_ids": failed_task_ids,
        "agent_llm": meta.get("agent_llm", "not measured"),
        "user_llm": meta.get("user_llm", "not measured"),
        "prompt_version": meta.get("prompt_version", "not measured"),
        "git_commit": meta.get("git_commit", "not measured"),
        "tau2_commit": meta.get("tau2_commit", split.get("tau2_commit", "not measured")),
        "retrieval_config": meta.get("retrieval_config", "not measured"),
        "communicate_scorer": meta.get("communicate_scorer", "not measured"),
        "seed": meta.get("seed", "not measured"),
    }


def _format_cost(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"${value:.6f}"
    return str(value)


def _format_latency(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.3f}s"
    return str(value)


def render_markdown_report(summary: dict[str, Any]) -> str:
    """Render a concise Markdown baseline summary with failure-group checklist."""
    n = int(summary["n"])
    passed = int(summary["passed"])
    pass_at_1 = float(summary["pass_at_1"])
    ci_low = float(summary["wilson_ci_low"])
    ci_high = float(summary["wilson_ci_high"])
    agent_llm = summary.get("agent_llm", "not measured")
    user_llm = summary.get("user_llm", "not measured")
    model_str = f"{agent_llm} / {user_llm}"

    lines = [
        "# Evaluation Summary (Dev Only)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Model (agent / user) | {model_str} |",
        f"| Prompt version | {summary.get('prompt_version', 'not measured')} |",
        f"| Commit | {summary.get('git_commit', 'not measured')} |",
        f"| Retrieval config | {summary.get('retrieval_config', 'not measured')} |",
        f"| Communicate scorer | {summary.get('communicate_scorer', 'not measured')} |",
        f"| Seed | {summary.get('seed', 'not measured')} |",
        f"| Pass^1 | {passed}/{n} ({pass_at_1 * 100:.1f}%) |",
        f"| Wilson 95% CI | [{ci_low * 100:.1f}%, {ci_high * 100:.1f}%] |",
        f"| Total cost | {_format_cost(summary.get('total_cost', 'not measured'))} |",
        f"| Total tokens | {summary.get('total_tokens', 'not measured')} |",
        f"| Latency p50 | {_format_latency(summary.get('latency_p50_s', 'not measured'))} |",
        f"| Latency p95 | {_format_latency(summary.get('latency_p95_s', 'not measured'))} |",
        "",
        "## Failed Dev Task IDs",
        "",
    ]

    failed_ids: list[str] = list(summary.get("failed_task_ids", []))
    if failed_ids:
        for task_id in failed_ids:
            lines.append(f"- `{task_id}`")
    else:
        lines.append("- None")

    lines.extend(
        [
            "",
            "## Failure-Group Checklist (Manual Review)",
            "",
            *[f"- [ ] {group}" for group in FAILURE_GROUPS],
            "",
        ]
    )
    return "\n".join(lines)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Summarize dev-only tau2 results with Wilson 95% CI."
    )
    parser.add_argument(
        "--results",
        type=Path,
        required=True,
        help="Path to tau2 results.json file.",
    )
    parser.add_argument(
        "--split-path",
        type=Path,
        default=DEFAULT_SPLIT_PATH,
        help="Path to split JSON file.",
    )
    parser.add_argument(
        "--meta",
        type=Path,
        default=None,
        help="Optional metadata JSON written by run_baseline.py.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write Markdown summary report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        split = load_split(args.split_path)
        raw_results: object = json.loads(args.results.read_text(encoding="utf-8"))
        if not isinstance(raw_results, dict):
            raise ValueError("Expected JSON object in results file")

        metadata: dict[str, Any] | None = None
        if args.meta is not None:
            raw_meta: object = json.loads(args.meta.read_text(encoding="utf-8"))
            if not isinstance(raw_meta, dict):
                raise ValueError("Expected JSON object in metadata file")
            metadata = raw_meta

        summary = summarize_results(raw_results, split, metadata=metadata)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    report = render_markdown_report(summary)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
        print(f"Wrote summary report to {args.output}")
    else:
        print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
