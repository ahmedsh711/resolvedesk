"""Freeze-gated final test evaluation runner and paired bootstrap report generator.

Hard guards:
- Never executes the 47 held-out test tasks unless --confirm-frozen-test-run,
  a valid --release-tag, and a clean git working tree are all present.
- Never prints or echoes any individual test task ID to stdout, stderr, errors,
  or rendered reports.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

DOMAIN = "banking_knowledge"
EXPECTED_DEV_COUNT = 30
EXPECTED_VAL_COUNT = 20
EXPECTED_TEST_COUNT = 47
EXPECTED_TOTAL_COUNT = EXPECTED_DEV_COUNT + EXPECTED_VAL_COUNT + EXPECTED_TEST_COUNT

DEFAULT_RETRIEVAL_CONFIG = "bm25"
DEFAULT_SEED = 42
DEFAULT_MAX_CONCURRENCY = 1
DEFAULT_COMMUNICATE_SCORER = "substring"
DEFAULT_PACE_RPM = 12
DEFAULT_PACE_TPM = 200_000
DEFAULT_PROMPT_VERSION = "v1"
DEFAULT_BOOTSTRAP_RESAMPLES = 10_000
DEFAULT_ALPHA = 0.05

SCRIPT_DIR = Path(__file__).resolve().parent
EVALS_DIR = SCRIPT_DIR.parent
REPO_ROOT = EVALS_DIR.parent
DEFAULT_SPLIT_PATH = EVALS_DIR / "splits" / "banking_knowledge_v1.json"
DEFAULT_DATA_DIR = EVALS_DIR / ".vendor" / "tau2-bench" / "data"

_RELEASE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BATCH_SUFFIX_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VALID_ARMS = ("both", "baseline", "resolvedesk")
_INFRA_TERMINATION_REASONS = frozenset({"error", "infra_error", "infrastructure_error"})


def _is_infra_or_error(sim: Mapping[str, Any]) -> bool:
    """Return True when a simulation represents an execution or infra error."""
    term_raw = sim.get("termination_reason")
    term = str(term_raw) if term_raw not in (None, "") else "unknown"
    return bool(sim.get("error")) or term in _INFRA_TERMINATION_REASONS


def _select_batch_slice(
    test_ids: Sequence[str],
    *,
    start_index: int = 0,
    batch_size: int | None = None,
) -> tuple[list[str], str, bool]:
    """Slice test IDs by opaque index bounds and return (selected, suffix, is_slice)."""
    total = len(test_ids)
    if total == 0:
        raise ValueError("test split must not be empty")
    if start_index < 0 or start_index >= total:
        raise ValueError(f"start_index must be in [0, {total - 1}], got {start_index}")
    if batch_size is not None and batch_size < 1:
        raise ValueError(f"batch_size must be >= 1, got {batch_size}")

    is_slice = start_index > 0 or batch_size is not None
    if batch_size is None:
        selected = list(test_ids[start_index:])
    else:
        selected = list(test_ids[start_index : start_index + batch_size])
    suffix = f"_b{start_index}_{len(selected)}" if is_slice else ""
    return (selected, suffix, is_slice)


def _load_script_module(module_name: str, filename: str) -> ModuleType:
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT_DIR / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _validate_release_tag(release_tag: str | None) -> str:
    if release_tag is None or not release_tag.strip():
        raise ValueError("release_tag is required and must be non-empty")
    if release_tag != release_tag.strip():
        raise ValueError("release_tag must not have leading or trailing whitespace")
    if ".." in release_tag or not _RELEASE_TAG_RE.fullmatch(release_tag):
        raise ValueError(
            "release_tag must match ^[A-Za-z0-9][A-Za-z0-9._-]*$ and must not contain '..'"
        )
    return release_tag


def check_freeze_guard(
    *,
    confirm_frozen: bool,
    release_tag: str | None,
    git_is_clean: bool,
    execute: bool,
) -> None:
    """Validate release tag and enforce the freeze gate before test execution."""
    _validate_release_tag(release_tag)
    if not execute:
        return
    if not confirm_frozen:
        raise ValueError(
            "Refusing to execute final test run without --confirm-frozen-test-run"
        )
    if not git_is_clean:
        raise ValueError(
            "Refusing to execute final test run with a dirty git working tree"
        )


def load_and_validate_split(
    split_path: Path = DEFAULT_SPLIT_PATH,
    *,
    expected_counts: tuple[int, int, int] = (
        EXPECTED_DEV_COUNT,
        EXPECTED_VAL_COUNT,
        EXPECTED_TEST_COUNT,
    ),
) -> dict[str, Any]:
    """Load split JSON and verify exact disjoint dev/val/test counts without echoing IDs."""
    raw: object = json.loads(split_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Split file must contain a JSON object")

    split_sets: dict[str, set[str]] = {}
    split_counts: dict[str, int] = {}
    for key in ("dev", "val", "test"):
        value = raw.get(key)
        if not isinstance(value, list) or not all(
            isinstance(item, str) and bool(item.strip()) for item in value
        ):
            raise ValueError(f"Split field '{key}' must be a list of non-empty strings")
        seen = set(value)
        if len(seen) != len(value):
            raise ValueError(f"Split field '{key}' contains duplicate task IDs")
        split_sets[key] = seen
        split_counts[key] = len(value)

    if split_sets["dev"] & split_sets["val"]:
        raise ValueError("Split integrity error: dev and val overlap")
    if split_sets["dev"] & split_sets["test"]:
        raise ValueError("Split integrity error: dev and test overlap")
    if split_sets["val"] & split_sets["test"]:
        raise ValueError("Split integrity error: val and test overlap")

    exp_dev, exp_val, exp_test = expected_counts
    exp_total = exp_dev + exp_val + exp_test
    actual_total = split_counts["dev"] + split_counts["val"] + split_counts["test"]
    if (
        split_counts["dev"] != exp_dev
        or split_counts["val"] != exp_val
        or split_counts["test"] != exp_test
        or actual_total != exp_total
    ):
        raise ValueError(
            "Unexpected split counts: "
            f"expected dev={exp_dev}, val={exp_val}, test={exp_test}, total={exp_total}; "
            f"got dev={split_counts['dev']}, val={split_counts['val']}, "
            f"test={split_counts['test']}, total={actual_total}"
        )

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


def _percentile(values: Sequence[float], pct: float) -> float:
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


def _as_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def paired_bootstrap_ci(
    baseline_scores: Sequence[float],
    final_scores: Sequence[float],
    *,
    n_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_SEED,
    alpha: float = DEFAULT_ALPHA,
) -> tuple[float, float, float]:
    """Compute paired bootstrap mean delta and percentile CI for (final - baseline)."""
    if len(baseline_scores) != len(final_scores):
        raise ValueError(
            f"Paired score sequences must have equal length, got "
            f"{len(baseline_scores)} and {len(final_scores)}"
        )
    if not baseline_scores:
        raise ValueError("Paired score sequences must be non-empty")
    if n_resamples < 1:
        raise ValueError(f"n_resamples must be >= 1, got {n_resamples}")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must be strictly between 0 and 1, got {alpha}")

    deltas: list[float] = []
    for base_val, final_val in zip(baseline_scores, final_scores, strict=True):
        b = _as_number(base_val)
        f = _as_number(final_val)
        if b is None or f is None:
            raise ValueError("All scores must be finite numbers")
        deltas.append(f - b)

    n = len(deltas)
    mean_delta = sum(deltas) / n
    rng = random.Random(seed)  # noqa: S311
    bootstrap_means: list[float] = []
    for _ in range(n_resamples):
        sample_sum = 0.0
        for _ in range(n):
            sample_sum += deltas[rng.randrange(n)]
        bootstrap_means.append(sample_sum / n)

    low = _percentile(bootstrap_means, (alpha / 2.0) * 100.0)
    high = _percentile(bootstrap_means, (1.0 - alpha / 2.0) * 100.0)
    return (mean_delta, low, high)


def compute_pass_at_k(per_task_trials: Mapping[str, Sequence[bool]]) -> tuple[float, int]:
    """Compute Pass^k rate and k across tasks using the first k trials per task."""
    if not per_task_trials:
        raise ValueError("per_task_trials must be non-empty")
    lengths: list[int] = []
    for trials in per_task_trials.values():
        if not trials:
            raise ValueError("Every task must have at least one trial")
        lengths.append(len(trials))
    k = min(lengths)
    passed = sum(1 for trials in per_task_trials.values() if all(bool(t) for t in trials[:k]))
    return (passed / len(per_task_trials), k)


def _extract_token_pair(usage: Mapping[str, Any]) -> tuple[int | None, int | None]:
    in_tok = _as_int(usage.get("prompt_tokens"))
    if in_tok is None:
        in_tok = _as_int(usage.get("input_tokens"))
    out_tok = _as_int(usage.get("completion_tokens"))
    if out_tok is None:
        out_tok = _as_int(usage.get("output_tokens"))
    return (in_tok, out_tok)


def _extract_sim_tokens(
    sim: Mapping[str, Any],
    reward_info: Mapping[str, Any],
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None]:
    """Return (in, out, agent_in, agent_out, user_in, user_out) tokens for one simulation."""
    direct_in = _as_int(sim.get("input_tokens"))
    direct_out = _as_int(sim.get("output_tokens"))
    if direct_in is not None or direct_out is not None:
        return (direct_in, direct_out, None, None, None, None)

    for container in (sim, reward_info):
        usage = container.get("usage")
        if isinstance(usage, Mapping):
            u_in, u_out = _extract_token_pair(usage)
            if u_in is not None or u_out is not None:
                return (u_in, u_out, None, None, None, None)

    agent_in = 0
    agent_out = 0
    has_agent = False
    user_in = 0
    user_out = 0
    has_user = False

    agent_usage = sim.get("agent_usage")
    if isinstance(agent_usage, Mapping):
        a_in, a_out = _extract_token_pair(agent_usage)
        if a_in is not None or a_out is not None:
            agent_in = a_in or 0
            agent_out = a_out or 0
            has_agent = True

    messages = sim.get("messages")
    if isinstance(messages, list):
        msg_agent_in = 0
        msg_agent_out = 0
        msg_has_agent = False
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            usage = msg.get("usage")
            if not isinstance(usage, Mapping):
                continue
            m_in, m_out = _extract_token_pair(usage)
            if m_in is None and m_out is None:
                continue
            role = msg.get("role")
            if role == "assistant":
                msg_agent_in += m_in or 0
                msg_agent_out += m_out or 0
                msg_has_agent = True
            elif role == "user":
                user_in += m_in or 0
                user_out += m_out or 0
                has_user = True
        if not has_agent and msg_has_agent:
            agent_in = msg_agent_in
            agent_out = msg_agent_out
            has_agent = True

    user_usage = sim.get("user_usage")
    if not has_user and isinstance(user_usage, Mapping):
        u_in, u_out = _extract_token_pair(user_usage)
        if u_in is not None or u_out is not None:
            user_in = u_in or 0
            user_out = u_out or 0
            has_user = True

    total_in: int | None = None
    total_out: int | None = None
    if has_agent:
        total_in = agent_in + (user_in if has_user else 0)
        total_out = agent_out + (user_out if has_user else 0)

    return (
        total_in,
        total_out,
        agent_in if has_agent else None,
        agent_out if has_agent else None,
        user_in if has_user else None,
        user_out if has_user else None,
    )


def _sim_has_handover(sim: Mapping[str, Any]) -> bool:
    if sim.get("handover") is True:
        return True
    if sim.get("termination_reason") == "transfer_to_human_agents":
        return True
    messages = sim.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            tool_calls = msg.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for call in tool_calls:
                if isinstance(call, Mapping) and call.get("name") == "transfer_to_human_agents":
                    return True
    return False


def _extract_sim_costs(
    sim: Mapping[str, Any],
    reward_info: Mapping[str, Any],
) -> tuple[float | None, float | None, float | None]:
    """Return (total_estimated_cost, agent_cost, user_cost) for one simulation."""
    agent_cost = _as_number(sim.get("agent_cost"))
    if agent_cost is None:
        agent_cost = _as_number(reward_info.get("agent_cost"))

    user_cost = _as_number(sim.get("user_cost"))
    if user_cost is None:
        user_cost = _as_number(reward_info.get("user_cost"))

    total_cost: float | None = None
    for container in (sim, reward_info):
        for key in ("total_cost", "cost"):
            val = _as_number(container.get(key))
            if val is not None:
                total_cost = val
                break
        if total_cost is not None:
            break

    if total_cost is None and agent_cost is not None:
        total_cost = agent_cost + (user_cost or 0.0)

    return (total_cost, agent_cost, user_cost)


def summarize_run(
    results: dict[str, Any],
    allowed_task_ids: set[str],
) -> dict[str, Any]:
    """Summarize tau2 results strictly within allowed_task_ids without echoing any ID."""
    raw_sims = results.get("simulations", [])
    if not isinstance(raw_sims, list):
        raise ValueError("Expected 'simulations' to be a list")

    validated_sims: list[tuple[str, dict[str, Any]]] = []
    for index, item in enumerate(raw_sims):
        if not isinstance(item, dict) or "task_id" not in item or item["task_id"] is None:
            raise ValueError(f"Simulation at index {index} is missing 'task_id'")
        tid = str(item["task_id"])
        if tid not in allowed_task_ids:
            raise ValueError(
                "Refusing to summarize results containing a task ID outside the allowed set"
            )
        validated_sims.append((tid, item))

    total_simulations = len(validated_sims)
    evaluated_count = 0
    infra_error_count = 0
    pass1_successes = 0
    per_task_trials: dict[str, list[bool]] = {}
    per_task_action_rates: dict[str, list[float]] = {}

    db_match_passed = 0
    db_match_total = 0
    action_matched = 0
    action_total = 0
    write_action_matched = 0
    write_action_total = 0
    handover_count = 0

    durations: list[float] = []
    all_have_durations = True

    input_tokens_list: list[int] = []
    output_tokens_list: list[int] = []
    agent_in_list: list[int] = []
    agent_out_list: list[int] = []
    user_in_list: list[int] = []
    user_out_list: list[int] = []

    total_costs: list[float] = []
    agent_costs: list[float] = []
    user_costs: list[float] = []

    termination_counts: Counter[str] = Counter()

    for tid, sim in validated_sims:
        term_raw = sim.get("termination_reason")
        term = str(term_raw) if term_raw not in (None, "") else "unknown"
        termination_counts[term] += 1

        if _is_infra_or_error(sim):
            infra_error_count += 1
            continue

        evaluated_count += 1
        raw_reward_info = sim.get("reward_info")
        reward_info = raw_reward_info if isinstance(raw_reward_info, dict) else {}

        reward = _as_number(reward_info.get("reward"))
        passed = reward is not None and reward >= 1.0
        if passed:
            pass1_successes += 1
        per_task_trials.setdefault(tid, []).append(passed)

        db_check = reward_info.get("db_check")
        if isinstance(db_check, Mapping) and isinstance(db_check.get("db_match"), bool):
            db_match_total += 1
            if db_check["db_match"]:
                db_match_passed += 1

        raw_checks = reward_info.get("action_checks")
        if isinstance(raw_checks, list):
            sim_action_total = 0
            sim_action_matched = 0
            for check in raw_checks:
                if not isinstance(check, Mapping):
                    continue
                matched = bool(check.get("action_match"))
                sim_action_total += 1
                if matched:
                    sim_action_matched += 1
                if check.get("tool_type") == "write":
                    write_action_total += 1
                    if matched:
                        write_action_matched += 1
            action_total += sim_action_total
            action_matched += sim_action_matched
            if sim_action_total > 0:
                per_task_action_rates.setdefault(tid, []).append(
                    sim_action_matched / sim_action_total
                )

        if _sim_has_handover(sim):
            handover_count += 1

        duration = _as_number(sim.get("duration"))
        if duration is None:
            all_have_durations = False
        else:
            durations.append(duration)

        t_in, t_out, a_in, a_out, u_in, u_out = _extract_sim_tokens(sim, reward_info)
        if t_in is not None:
            input_tokens_list.append(t_in)
        if t_out is not None:
            output_tokens_list.append(t_out)
        if a_in is not None:
            agent_in_list.append(a_in)
        if a_out is not None:
            agent_out_list.append(a_out)
        if u_in is not None:
            user_in_list.append(u_in)
        if u_out is not None:
            user_out_list.append(u_out)

        tot_c, ag_c, us_c = _extract_sim_costs(sim, reward_info)
        if tot_c is not None:
            total_costs.append(tot_c)
        if ag_c is not None:
            agent_costs.append(ag_c)
        if us_c is not None:
            user_costs.append(us_c)

    pass_at_1: float | None = (
        (pass1_successes / evaluated_count) if evaluated_count > 0 else None
    )
    wilson_95_ci: tuple[float, float] | None = (
        wilson_ci(pass1_successes, evaluated_count) if evaluated_count > 0 else None
    )

    pass_at_k: float | None = None
    pass_k_trials: int | None = None
    if per_task_trials:
        computed_rate, computed_k = compute_pass_at_k(per_task_trials)
        if computed_k > 1:
            pass_at_k = computed_rate
            pass_k_trials = computed_k

    db_match_rate: float | None = (
        (db_match_passed / db_match_total) if db_match_total > 0 else None
    )
    action_match_rate: float | None = (
        (action_matched / action_total) if action_total > 0 else None
    )
    write_action_match_rate: float | None = (
        (write_action_matched / write_action_total) if write_action_total > 0 else None
    )
    unmatched_action_count: int | None = (
        (action_total - action_matched) if action_total > 0 else None
    )
    handover_rate: float | None = (
        (handover_count / evaluated_count) if evaluated_count > 0 else None
    )

    latency_p50_s: float | None = None
    latency_p95_s: float | None = None
    if evaluated_count > 0 and all_have_durations and len(durations) == evaluated_count:
        latency_p50_s = _percentile(durations, 50.0)
        latency_p95_s = _percentile(durations, 95.0)

    input_tokens = (
        sum(input_tokens_list)
        if evaluated_count > 0 and len(input_tokens_list) == evaluated_count
        else None
    )
    output_tokens = (
        sum(output_tokens_list)
        if evaluated_count > 0 and len(output_tokens_list) == evaluated_count
        else None
    )
    agent_input_tokens = (
        sum(agent_in_list)
        if evaluated_count > 0 and len(agent_in_list) == evaluated_count
        else None
    )
    agent_output_tokens = (
        sum(agent_out_list)
        if evaluated_count > 0 and len(agent_out_list) == evaluated_count
        else None
    )
    user_input_tokens = (
        sum(user_in_list)
        if evaluated_count > 0 and len(user_in_list) == evaluated_count
        else None
    )
    user_output_tokens = (
        sum(user_out_list)
        if evaluated_count > 0 and len(user_out_list) == evaluated_count
        else None
    )

    estimated_cost_usd = (
        sum(total_costs)
        if evaluated_count > 0 and len(total_costs) == evaluated_count
        else None
    )
    agent_cost_usd = (
        sum(agent_costs)
        if evaluated_count > 0 and len(agent_costs) == evaluated_count
        else None
    )
    user_cost_usd = (
        sum(user_costs)
        if evaluated_count > 0 and len(user_costs) == evaluated_count
        else None
    )

    task_pass1: dict[str, float] = {
        tid: (sum(1.0 for ok in trials if ok) / len(trials))
        for tid, trials in sorted(per_task_trials.items())
    }
    task_action_rate: dict[str, float] = {
        tid: (sum(rates) / len(rates))
        for tid, rates in sorted(per_task_action_rates.items())
    }

    return {
        "evaluated_count": evaluated_count,
        "total_simulations": total_simulations,
        "unique_task_count": len({tid for tid, _ in validated_sims}),
        "infra_error_count": infra_error_count,
        "pass1_successes": pass1_successes,
        "pass_at_1": pass_at_1,
        "wilson_95_ci": wilson_95_ci,
        "pass_at_k": pass_at_k,
        "pass_k_trials": pass_k_trials,
        "db_match_passed": db_match_passed,
        "db_match_total": db_match_total,
        "db_match_rate": db_match_rate,
        "action_matched": action_matched,
        "action_total": action_total,
        "action_match_rate": action_match_rate,
        "write_action_matched": write_action_matched,
        "write_action_total": write_action_total,
        "write_action_match_rate": write_action_match_rate,
        "unmatched_action_count": unmatched_action_count,
        "handover_count": handover_count,
        "handover_rate": handover_rate,
        "latency_p50_s": latency_p50_s,
        "latency_p95_s": latency_p95_s,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "agent_input_tokens": agent_input_tokens,
        "agent_output_tokens": agent_output_tokens,
        "user_input_tokens": user_input_tokens,
        "user_output_tokens": user_output_tokens,
        "estimated_cost_usd": estimated_cost_usd,
        "agent_cost_usd": agent_cost_usd,
        "user_cost_usd": user_cost_usd,
        "termination_reasons": dict(sorted(termination_counts.items())),
        "task_pass1": task_pass1,
        "task_action_rate": task_action_rate,
    }


def _fmt_ratio(passed: object, total: object, rate: object) -> str:
    rate_num = _as_number(rate)
    if rate_num is None or not isinstance(passed, int) or not isinstance(total, int):
        return "not measured"
    return f"{passed}/{total} ({rate_num * 100:.1f}%)"


def _fmt_pass1(summary: Mapping[str, Any]) -> str:
    rate = _as_number(summary.get("pass_at_1"))
    ci = summary.get("wilson_95_ci")
    passed = summary.get("pass1_successes")
    total = summary.get("evaluated_count")
    if (
        rate is None
        or not isinstance(passed, int)
        or not isinstance(total, int)
        or not isinstance(ci, (tuple, list))
        or len(ci) != 2
    ):
        return "not measured"
    lo, hi = float(ci[0]), float(ci[1])
    return f"{passed}/{total} ({rate * 100:.1f}%, Wilson 95% CI [{lo * 100:.1f}%, {hi * 100:.1f}%])"


def _fmt_passk(summary: Mapping[str, Any]) -> str:
    rate = _as_number(summary.get("pass_at_k"))
    k = summary.get("pass_k_trials")
    if rate is None or not isinstance(k, int):
        return "not measured"
    return f"{rate * 100:.1f}% (k={k})"


def _fmt_latency(value: object) -> str:
    num = _as_number(value)
    if num is None:
        return "not measured"
    return f"{num:.2f}s"


def _fmt_tokens(in_tok: object, out_tok: object, summary: Mapping[str, Any]) -> str:
    i_val = _as_int(in_tok)
    o_val = _as_int(out_tok)
    if i_val is not None and o_val is not None:
        return f"{i_val:,} in / {o_val:,} out"
    if i_val is not None:
        return f"{i_val:,} in / not measured out"
    if o_val is not None:
        return f"not measured in / {o_val:,} out"
    user_in = _as_int(summary.get("user_input_tokens"))
    user_out = _as_int(summary.get("user_output_tokens"))
    if user_in is not None or user_out is not None:
        u_in_s = f"{user_in:,}" if user_in is not None else "not measured"
        u_out_s = f"{user_out:,}" if user_out is not None else "not measured"
        return f"not measured (user sim only: {u_in_s} in / {u_out_s} out)"
    return "not measured"


def _fmt_cost(summary: Mapping[str, Any]) -> str:
    total = _as_number(summary.get("estimated_cost_usd"))
    if total is not None:
        return f"${total:.6f}"
    user_cost = _as_number(summary.get("user_cost_usd"))
    if user_cost is not None:
        return f"not measured (user sim est. ${user_cost:.6f})"
    return "not measured"


def _fmt_bootstrap(
    ci: tuple[float, float, float] | None,
    n: int | None = None,
) -> str:
    if ci is None:
        return "not measured"
    delta, low, high = ci
    n_part = f"n={n}, " if n is not None else ""
    return f"{delta * 100:+.1f} pp ({n_part}95% CI [{low * 100:+.1f} pp, {high * 100:+.1f} pp])"


def _paired_common_count(
    baseline_summary: Mapping[str, Any],
    final_summary: Mapping[str, Any],
    key: str,
) -> int | None:
    base_map = baseline_summary.get(key)
    final_map = final_summary.get(key)
    if not isinstance(base_map, Mapping) or not isinstance(final_map, Mapping):
        return None
    return len(set(base_map.keys()) & set(final_map.keys()))


def _extract_merge_stat(summary: Mapping[str, Any], field: str) -> int:
    stats = summary.get("merge_stats")
    if not isinstance(stats, Mapping):
        return 0
    val = _as_int(stats.get(field))
    return val if val is not None else 0


def render_final_report(
    *,
    release_tag: str,
    git_commit: str,
    model: str,
    prompt_version: str,
    seed: int,
    baseline_summary: dict[str, Any],
    final_summary: dict[str, Any],
    paired_pass1_ci: tuple[float, float, float] | None,
    paired_action_ci: tuple[float, float, float] | None,
    billed_cost_usd: float,
    paired_pass1_n: int | None = None,
    paired_action_n: int | None = None,
) -> str:
    """Render an honest Markdown report comparing baseline and final held-out runs."""
    base_unmatched = baseline_summary.get("unmatched_action_count")
    final_unmatched = final_summary.get("unmatched_action_count")

    base_db = _fmt_ratio(
        baseline_summary.get("db_match_passed"),
        baseline_summary.get("db_match_total"),
        baseline_summary.get("db_match_rate"),
    )
    final_db = _fmt_ratio(
        final_summary.get("db_match_passed"),
        final_summary.get("db_match_total"),
        final_summary.get("db_match_rate"),
    )
    base_actions = _fmt_ratio(
        baseline_summary.get("action_matched"),
        baseline_summary.get("action_total"),
        baseline_summary.get("action_match_rate"),
    )
    final_actions = _fmt_ratio(
        final_summary.get("action_matched"),
        final_summary.get("action_total"),
        final_summary.get("action_match_rate"),
    )
    base_writes = _fmt_ratio(
        baseline_summary.get("write_action_matched"),
        baseline_summary.get("write_action_total"),
        baseline_summary.get("write_action_match_rate"),
    )
    final_writes = _fmt_ratio(
        final_summary.get("write_action_matched"),
        final_summary.get("write_action_total"),
        final_summary.get("write_action_match_rate"),
    )
    base_handover = _fmt_ratio(
        baseline_summary.get("handover_count"),
        baseline_summary.get("evaluated_count"),
        baseline_summary.get("handover_rate"),
    )
    final_handover = _fmt_ratio(
        final_summary.get("handover_count"),
        final_summary.get("evaluated_count"),
        final_summary.get("handover_rate"),
    )
    base_tokens = _fmt_tokens(
        baseline_summary.get("input_tokens"),
        baseline_summary.get("output_tokens"),
        baseline_summary,
    )
    final_tokens = _fmt_tokens(
        final_summary.get("input_tokens"),
        final_summary.get("output_tokens"),
        final_summary,
    )

    base_term = baseline_summary.get("termination_reasons", {})
    final_term = final_summary.get("termination_reasons", {})
    all_reasons = sorted(set(base_term.keys()) | set(final_term.keys()))

    task_counts = [
        count
        for summary in (baseline_summary, final_summary)
        if (
            count := _as_int(
                summary.get("total_tasks")
                if summary.get("total_tasks") is not None
                else summary.get("unique_task_count")
            )
        )
        is not None
        and count > 0
    ]
    total_tasks = max(task_counts) if task_counts else EXPECTED_TEST_COUNT
    task_noun = "task" if total_tasks == 1 else "tasks"
    pass1_n = (
        paired_pass1_n
        if paired_pass1_n is not None
        else _paired_common_count(baseline_summary, final_summary, "task_pass1")
    )
    action_n = (
        paired_action_n
        if paired_action_n is not None
        else _paired_common_count(baseline_summary, final_summary, "task_action_rate")
    )

    lines = [
        f"# Final Evaluation Report ({release_tag})",
        "",
        f"Held-out evaluation on the {total_tasks} test {task_noun} from `banking_knowledge`.",
        "Individual task IDs and transcripts are omitted from this report.",
        "",
        "## Run Metadata",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Release tag | `{release_tag}` |",
        f"| Git commit | `{git_commit}` |",
        f"| Model | `{model}` |",
        f"| Prompt version | `{prompt_version}` |",
        f"| Seed | `{seed}` |",
        f"| Billed cost | ${billed_cost_usd:.6f} |",
        "",
        "## Results Comparison",
        "",
        "| Metric | Baseline (`llm_agent`) | ResolveDesk (final) |",
        "|---|---|---|",
        (
            f"| Evaluated / total simulations | "
            f"{baseline_summary.get('evaluated_count', 0)}/"
            f"{baseline_summary.get('total_simulations', 0)} | "
            f"{final_summary.get('evaluated_count', 0)}/"
            f"{final_summary.get('total_simulations', 0)} |"
        ),
        (
            f"| Infra errors | {baseline_summary.get('infra_error_count', 0)} | "
            f"{final_summary.get('infra_error_count', 0)} |"
        ),
    ]

    base_sources = _extract_merge_stat(baseline_summary, "source_files")
    final_sources = _extract_merge_stat(final_summary, "source_files")
    if base_sources > 1 or final_sources > 1:
        lines.append(f"| Source result files | {base_sources} | {final_sources} |")

    base_superseded = _extract_merge_stat(baseline_summary, "superseded_infra_errors")
    final_superseded = _extract_merge_stat(final_summary, "superseded_infra_errors")
    if base_superseded > 0 or final_superseded > 0:
        lines.append(
            f"| Superseded infra errors (retries) | {base_superseded} | {final_superseded} |"
        )

    lines.extend(
        [
            f"| Pass^1 | {_fmt_pass1(baseline_summary)} | {_fmt_pass1(final_summary)} |",
            f"| Pass^k | {_fmt_passk(baseline_summary)} | {_fmt_passk(final_summary)} |",
            f"| DB match | {base_db} | {final_db} |",
            f"| Action checks (all) | {base_actions} | {final_actions} |",
            f"| Action checks (write-only) | {base_writes} | {final_writes} |",
            (
                f"| Unmatched actions | "
                f"{base_unmatched if base_unmatched is not None else 'not measured'} | "
                f"{final_unmatched if final_unmatched is not None else 'not measured'} |"
            ),
            f"| Handover rate | {base_handover} | {final_handover} |",
            (
                f"| Latency p50 | {_fmt_latency(baseline_summary.get('latency_p50_s'))} | "
                f"{_fmt_latency(final_summary.get('latency_p50_s'))} |"
            ),
            (
                f"| Latency p95 | {_fmt_latency(baseline_summary.get('latency_p95_s'))} | "
                f"{_fmt_latency(final_summary.get('latency_p95_s'))} |"
            ),
            f"| Tokens | {base_tokens} | {final_tokens} |",
            f"| Estimated cost | {_fmt_cost(baseline_summary)} | {_fmt_cost(final_summary)} |",
        ]
    )
    lines.extend(
        [
            "",
            "## Paired Bootstrap Delta (Final minus Baseline)",
            "",
            "| Metric | Delta and 95% CI |",
            "|---|---|",
            f"| Pass^1 | {_fmt_bootstrap(paired_pass1_ci, pass1_n)} |",
            f"| Action check rate | {_fmt_bootstrap(paired_action_ci, action_n)} |",
            "",
            "## Termination Reasons",
            "",
            "| Reason | Baseline | ResolveDesk |",
            "|---|---|---|",
        ]
    )

    if all_reasons:
        for reason in all_reasons:
            lines.append(
                f"| `{reason}` | {base_term.get(reason, 0)} | {final_term.get(reason, 0)} |"
            )
    else:
        lines.append("| none | 0 | 0 |")

    lines.extend(
        [
            "",
            "## Limits",
            "",
            f"- This split has {total_tasks} {task_noun}, so confidence intervals are wide.",
            "- `tau2-bench` is a public benchmark; task patterns may be in training data.",
            "- Do not tune prompts, retrieval, or agent code after viewing these results.",
            "",
        ]
    )
    return "\n".join(lines)


def build_final_test_commands(
    *,
    test_task_ids: Sequence[str],
    release_tag: str,
    agent_llm: str,
    user_llm: str,
    retrieval_config: str = DEFAULT_RETRIEVAL_CONFIG,
    seed: int = DEFAULT_SEED,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    communicate_scorer: str = DEFAULT_COMMUNICATE_SCORER,
    pace_rpm: int = DEFAULT_PACE_RPM,
    dry_run: bool = False,
    arm: str = "both",
    batch_suffix: str = "",
    executable_baseline: list[str] | None = None,
    executable_resolvedesk: list[str] | None = None,
) -> dict[str, list[str]]:
    """Build tau2 commands for baseline llm_agent and/or ResolveDesk on test tasks."""
    tag = _validate_release_tag(release_tag)
    if not test_task_ids:
        raise ValueError("test_task_ids must not be empty")
    if not agent_llm.strip() or not user_llm.strip():
        raise ValueError("agent_llm and user_llm must be non-empty")
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    if pace_rpm < 0:
        raise ValueError(f"pace_rpm must be >= 0, got {pace_rpm}")
    if communicate_scorer not in {"substring", "semantic"}:
        raise ValueError(f"Unsupported communicate_scorer: {communicate_scorer}")
    if arm not in _VALID_ARMS:
        raise ValueError(f"Unsupported arm: {arm}")
    if batch_suffix and (".." in batch_suffix or not _BATCH_SUFFIX_RE.fullmatch(batch_suffix)):
        raise ValueError(
            "batch_suffix must match ^[A-Za-z0-9._-]+$ and must not contain '..'"
        )

    if executable_baseline is not None:
        base_prefix = list(executable_baseline)
    elif pace_rpm > 0 and not dry_run:
        base_prefix = [sys.executable, str(SCRIPT_DIR / "tau2_paced.py")]
    else:
        base_prefix = ["tau2"]

    if executable_resolvedesk is not None:
        rd_prefix = list(executable_resolvedesk)
    else:
        rd_prefix = [sys.executable, str(SCRIPT_DIR / "tau2_resolvedesk_agent.py")]

    task_args = [str(tid) for tid in test_task_ids]

    def _assemble(prefix: list[str], agent: str, save_to: str) -> list[str]:
        cmd = [
            *prefix,
            "run",
            "--domain",
            DOMAIN,
            "--agent",
            agent,
            "--retrieval-config",
            retrieval_config,
            "--agent-llm",
            agent_llm,
            "--user-llm",
            user_llm,
            "--task-ids",
            *task_args,
            "--seed",
            str(seed),
            "--max-concurrency",
            str(max_concurrency),
            "--communicate-scorer",
            communicate_scorer,
            "--save-to",
            save_to,
        ]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    all_specs = (
        ("baseline", base_prefix, "llm_agent", f"final_baseline_{tag}_s{seed}{batch_suffix}"),
        (
            "resolvedesk",
            rd_prefix,
            "resolvedesk",
            f"final_resolvedesk_{tag}_s{seed}{batch_suffix}",
        ),
    )
    return {
        label: _assemble(prefix, agent, save_to)
        for label, prefix, agent, save_to in all_specs
        if arm == "both" or arm == label
    }


def _compute_paired_ci(
    baseline_map: Mapping[str, float],
    final_map: Mapping[str, float],
    *,
    n_resamples: int,
    seed: int,
    alpha: float = DEFAULT_ALPHA,
) -> tuple[float, float, float] | None:
    common_ids = sorted(set(baseline_map.keys()) & set(final_map.keys()))
    if not common_ids:
        return None
    base_scores = [baseline_map[tid] for tid in common_ids]
    final_scores = [final_map[tid] for tid in common_ids]
    return paired_bootstrap_ci(
        base_scores,
        final_scores,
        n_resamples=n_resamples,
        seed=seed,
        alpha=alpha,
    )


def _is_git_clean(repo_root: Path = REPO_ROOT) -> bool:
    git_exe = shutil.which("git")
    if git_exe is None:
        return False
    proc = subprocess.run(  # noqa: S603
        [git_exe, "status", "--porcelain", "--untracked-files=normal"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return False
    return proc.stdout.strip() == ""


def _get_git_commit(repo_root: Path = REPO_ROOT) -> str:
    git_exe = shutil.which("git")
    if git_exe is None:
        return "unknown"
    proc = subprocess.run(  # noqa: S603
        [git_exe, "rev-parse", "HEAD"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return "unknown"
    return proc.stdout.strip() or "unknown"


def _sanitize_file(path: Path, tau2_paced: ModuleType) -> None:
    if not path.is_file():
        return
    try:
        tau2_paced.sanitize_results_file(path)
    except UnicodeDecodeError:
        raw = path.read_text(encoding="utf-8", errors="replace")
        path.write_text(tau2_paced.redact_secrets(raw), encoding="utf-8")


def _locate_results_file(env_data_dir: Path, fallback_data_dir: Path, save_to: str) -> Path:
    primary = env_data_dir / "simulations" / save_to / "results.json"
    if primary.is_file():
        return primary
    fallback = fallback_data_dir / "simulations" / save_to / "results.json"
    if fallback.is_file():
        return fallback
    return primary


def _load_allowed_ids(
    *,
    allowed_ids_json: Path | None,
    split_path: Path,
) -> set[str]:
    if allowed_ids_json is not None:
        raw: object = json.loads(allowed_ids_json.read_text(encoding="utf-8"))
        if not isinstance(raw, list) or not all(
            isinstance(item, str) and bool(item.strip()) for item in raw
        ):
            raise ValueError("allowed-ids JSON must be a list of non-empty strings")
        return set(raw)
    split = load_and_validate_split(split_path)
    return {str(tid) for tid in split["test"]}


def _load_results_json(path: Path) -> dict[str, Any]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in results file: {path}")
    return raw


def merge_results_files(
    paths: Sequence[Path],
    allowed_ids: set[str],
) -> dict[str, Any]:
    """Merge one or more tau2 results JSON files with strict duplicate-clean rejection."""
    if not paths:
        raise ValueError("At least one results file is required")

    merged: dict[tuple[str, int], tuple[dict[str, Any], bool]] = {}
    superseded_infra_errors = 0

    for path in paths:
        data = _load_results_json(path)
        raw_sims = data.get("simulations")
        if not isinstance(raw_sims, list):
            raise ValueError(f"Expected 'simulations' to be a list in results file: {path}")

        for index, item in enumerate(raw_sims):
            if not isinstance(item, dict):
                raise ValueError(f"Simulation at index {index} in {path} must be a JSON object")
            raw_tid = item.get("task_id")
            if raw_tid is None or isinstance(raw_tid, bool) or not str(raw_tid).strip():
                raise ValueError(f"Simulation at index {index} in {path} is missing 'task_id'")
            tid = str(raw_tid)
            if tid not in allowed_ids:
                raise ValueError(
                    "Refusing to merge results containing a task ID outside the allowed set"
                )
            raw_trial = item.get("trial")
            trial = (
                raw_trial
                if isinstance(raw_trial, int) and not isinstance(raw_trial, bool)
                else 0
            )
            key = (tid, trial)
            is_err = _is_infra_or_error(item)

            existing = merged.get(key)
            if existing is None:
                merged[key] = (item, is_err)
                continue

            _, prev_is_err = existing
            if not prev_is_err and not is_err:
                raise ValueError(
                    "Duplicate clean evaluation found for the same task and trial"
                )
            if prev_is_err and not is_err:
                merged[key] = (item, False)
                superseded_infra_errors += 1
            elif prev_is_err and is_err:
                merged[key] = (item, True)
                superseded_infra_errors += 1
            else:
                superseded_infra_errors += 1

    return {
        "simulations": [sim for sim, _ in merged.values()],
        "merge_stats": {
            "source_files": len(paths),
            "superseded_infra_errors": superseded_infra_errors,
        },
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_data_dir = os.getenv("TAU2_DATA_DIR")
    default_data_dir = Path(env_data_dir) if env_data_dir else DEFAULT_DATA_DIR

    parser = argparse.ArgumentParser(
        description="Freeze-gated final evaluation harness for ResolveDesk."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate split and release tag and print command summary without executing.",
    )
    mode.add_argument(
        "--report-only",
        action="store_true",
        help="Build the Markdown comparison report from two existing results JSON files.",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Run baseline and final evaluation on the frozen held-out test split.",
    )

    parser.add_argument(
        "--confirm-frozen-test-run",
        action="store_true",
        help="Explicit acknowledgement required to execute the held-out test split.",
    )
    parser.add_argument("--release-tag", default=None, help="Frozen release tag (e.g. v1.0.0).")
    parser.add_argument("--model", default=None, help="Model identifier for metadata/report.")
    parser.add_argument("--agent-llm", default=None, help="Agent LLM identifier override.")
    parser.add_argument("--user-llm", default=None, help="User simulator LLM identifier.")
    parser.add_argument("--prompt-version", default=DEFAULT_PROMPT_VERSION)
    parser.add_argument("--git-commit", default=None)
    parser.add_argument("--retrieval-config", default=DEFAULT_RETRIEVAL_CONFIG)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--max-concurrency", type=int, default=DEFAULT_MAX_CONCURRENCY)
    parser.add_argument(
        "--communicate-scorer",
        choices=("substring", "semantic"),
        default=DEFAULT_COMMUNICATE_SCORER,
    )
    parser.add_argument("--pace-rpm", type=int, default=DEFAULT_PACE_RPM)
    parser.add_argument("--pace-tpm", type=int, default=DEFAULT_PACE_TPM)
    parser.add_argument("--n-resamples", type=int, default=DEFAULT_BOOTSTRAP_RESAMPLES)
    parser.add_argument("--billed-cost-usd", type=float, default=0.0)
    parser.add_argument("--split-path", type=Path, default=DEFAULT_SPLIT_PATH)
    parser.add_argument(
        "--allowed-ids-json",
        type=Path,
        default=None,
        help="Optional JSON list of allowed task IDs for --report-only synthetic runs.",
    )
    parser.add_argument(
        "--arm",
        choices=_VALID_ARMS,
        default="both",
        help="Which evaluation arm(s) to prepare or run.",
    )
    parser.add_argument(
        "--start-index",
        type=int,
        default=0,
        help="Zero-based start index into the held-out split for batched runs.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Maximum number of tasks to include starting from --start-index.",
    )
    parser.add_argument("--baseline-results", type=Path, nargs="+", default=None)
    parser.add_argument("--final-results", type=Path, nargs="+", default=None)
    parser.add_argument("--data-dir", type=Path, default=default_data_dir)
    parser.add_argument("--output", type=Path, default=None, help="Output Markdown report path.")
    return parser.parse_args(argv)


def _write_report_from_files(
    *,
    baseline_paths: Sequence[Path],
    final_paths: Sequence[Path],
    allowed_ids: set[str],
    release_tag: str,
    git_commit: str,
    model: str,
    prompt_version: str,
    seed: int,
    n_resamples: int,
    billed_cost_usd: float,
    output_path: Path,
) -> None:
    base_results = merge_results_files(baseline_paths, allowed_ids)
    final_results = merge_results_files(final_paths, allowed_ids)

    baseline_summary = summarize_run(base_results, allowed_ids)
    final_summary = summarize_run(final_results, allowed_ids)
    baseline_summary["merge_stats"] = base_results["merge_stats"]
    final_summary["merge_stats"] = final_results["merge_stats"]

    paired_pass1_ci = _compute_paired_ci(
        baseline_summary["task_pass1"],
        final_summary["task_pass1"],
        n_resamples=n_resamples,
        seed=seed,
    )
    paired_action_ci = _compute_paired_ci(
        baseline_summary["task_action_rate"],
        final_summary["task_action_rate"],
        n_resamples=n_resamples,
        seed=seed,
    )

    report = render_final_report(
        release_tag=release_tag,
        git_commit=git_commit,
        model=model,
        prompt_version=prompt_version,
        seed=seed,
        baseline_summary=baseline_summary,
        final_summary=final_summary,
        paired_pass1_ci=paired_pass1_ci,
        paired_action_ci=paired_action_ci,
        billed_cost_usd=billed_cost_usd,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(report, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.dry_run:
            check_freeze_guard(
                confirm_frozen=args.confirm_frozen_test_run,
                release_tag=args.release_tag,
                git_is_clean=True,
                execute=False,
            )
            split = load_and_validate_split(args.split_path)
            test_ids = [str(tid) for tid in split["test"]]
            selected_ids, batch_suffix, _ = _select_batch_slice(
                test_ids,
                start_index=args.start_index,
                batch_size=args.batch_size,
            )
            agent_llm = args.agent_llm or args.model or "unspecified-model"
            user_llm = args.user_llm or agent_llm
            commands = build_final_test_commands(
                test_task_ids=selected_ids,
                release_tag=args.release_tag,
                agent_llm=agent_llm,
                user_llm=user_llm,
                retrieval_config=args.retrieval_config,
                seed=args.seed,
                max_concurrency=args.max_concurrency,
                communicate_scorer=args.communicate_scorer,
                pace_rpm=args.pace_rpm,
                dry_run=True,
                arm=args.arm,
                batch_suffix=batch_suffix,
            )
            print(
                f"Dry run OK: release_tag={args.release_tag} total_tasks={len(test_ids)} "
                f"start_index={args.start_index} batch_count={len(selected_ids)} "
                f"task_count={len(selected_ids)} arm={args.arm}"
            )
            for label, cmd in commands.items():
                save_to = cmd[cmd.index("--save-to") + 1]
                print(
                    f"  {label}: agent={cmd[cmd.index('--agent') + 1]} "
                    f"retrieval={args.retrieval_config} seed={args.seed} "
                    f"scorer={args.communicate_scorer} save_to={save_to} "
                    f"batch_count={len(selected_ids)} task_count={len(selected_ids)}"
                )
            return 0

        if args.report_only:
            _validate_release_tag(args.release_tag)
            if not args.baseline_results or not args.final_results:
                raise ValueError(
                    "--report-only requires both --baseline-results and --final-results"
                )
            if not args.model or not args.model.strip():
                raise ValueError("--report-only requires --model")
            if args.output is None:
                raise ValueError("--report-only requires --output")
            allowed_ids = _load_allowed_ids(
                allowed_ids_json=args.allowed_ids_json,
                split_path=args.split_path,
            )
            git_commit = args.git_commit or "unknown"
            _write_report_from_files(
                baseline_paths=args.baseline_results,
                final_paths=args.final_results,
                allowed_ids=allowed_ids,
                release_tag=args.release_tag,
                git_commit=git_commit,
                model=args.model,
                prompt_version=args.prompt_version,
                seed=args.seed,
                n_resamples=args.n_resamples,
                billed_cost_usd=args.billed_cost_usd,
                output_path=args.output,
            )
            print(f"Wrote final evaluation report to {args.output}")
            return 0

        # --execute mode
        check_freeze_guard(
            confirm_frozen=args.confirm_frozen_test_run,
            release_tag=args.release_tag,
            git_is_clean=_is_git_clean(),
            execute=True,
        )
        agent_llm = args.agent_llm or args.model
        if not agent_llm or not agent_llm.strip():
            raise ValueError("--execute requires --model or --agent-llm")
        user_llm = args.user_llm or agent_llm
        if args.pace_rpm < 0:
            raise ValueError(f"pace_rpm must be >= 0, got {args.pace_rpm}")
        if args.pace_tpm <= 0:
            raise ValueError(f"pace_tpm must be > 0, got {args.pace_tpm}")

        split = load_and_validate_split(args.split_path)
        test_ids = [str(tid) for tid in split["test"]]
        selected_ids, batch_suffix, is_slice = _select_batch_slice(
            test_ids,
            start_index=args.start_index,
            batch_size=args.batch_size,
        )
        if args.arm == "both" and not is_slice and args.output is None:
            raise ValueError("--execute requires --output for full-split runs with --arm both")

        commands = build_final_test_commands(
            test_task_ids=selected_ids,
            release_tag=args.release_tag,
            agent_llm=agent_llm,
            user_llm=user_llm,
            retrieval_config=args.retrieval_config,
            seed=args.seed,
            max_concurrency=args.max_concurrency,
            communicate_scorer=args.communicate_scorer,
            pace_rpm=args.pace_rpm,
            dry_run=False,
            arm=args.arm,
            batch_suffix=batch_suffix,
        )

        env = dict(os.environ)
        env.setdefault("TAU2_DATA_DIR", str(args.data_dir))
        env["TAU2_PACE_RPM"] = str(args.pace_rpm)
        env["TAU2_PACE_TPM"] = str(args.pace_tpm)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        tau2_paced = _load_script_module("_rd_tau2_paced", "tau2_paced.py")
        data_dir_env = Path(env["TAU2_DATA_DIR"])
        log_dir = data_dir_env / "simulations"
        log_dir.mkdir(parents=True, exist_ok=True)
        result_paths: dict[str, Path] = {}
        selected_arms = ("baseline", "resolvedesk") if args.arm == "both" else (args.arm,)

        for label in selected_arms:
            cmd = commands[label]
            save_to = cmd[cmd.index("--save-to") + 1]
            if cmd[0] == "tau2":
                tau2_exe = shutil.which("tau2")
                if tau2_exe is None:
                    raise RuntimeError("'tau2' executable not found on PATH")
                exec_cmd = [tau2_exe, *cmd[1:]]
            else:
                exec_cmd = cmd
            log_path = log_dir / f"{save_to}.log"
            results_path = _locate_results_file(data_dir_env, args.data_dir, save_to)
            try:
                with log_path.open("wb") as log_file:
                    proc = subprocess.run(  # noqa: S603
                        exec_cmd,
                        env=env,
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
            finally:
                results_path = _locate_results_file(data_dir_env, args.data_dir, save_to)
                _sanitize_file(log_path, tau2_paced)
                _sanitize_file(results_path, tau2_paced)
            print(
                f"arm={label} start_index={args.start_index} batch_count={len(selected_ids)} "
                f"exit_code={proc.returncode} log_path={log_path} results_path={results_path}"
            )
            if proc.returncode != 0:
                print(
                    f"Error: {label} run exited with code {proc.returncode} (log: {log_path})",
                    file=sys.stderr,
                )
                return proc.returncode
            result_paths[label] = results_path

        if args.output is not None and args.arm == "both":
            git_commit = args.git_commit or _get_git_commit()
            _write_report_from_files(
                baseline_paths=[result_paths["baseline"]],
                final_paths=[result_paths["resolvedesk"]],
                allowed_ids=set(selected_ids),
                release_tag=args.release_tag,
                git_commit=git_commit,
                model=args.model or agent_llm,
                prompt_version=args.prompt_version,
                seed=args.seed,
                n_resamples=args.n_resamples,
                billed_cost_usd=args.billed_cost_usd,
                output_path=args.output,
            )
            print(f"Wrote final evaluation report to {args.output}")
        return 0
    except (OSError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
