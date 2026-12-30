"""Reproducible dev/val evaluation runner for ResolveDesk and baseline tau2 agents.

Hard guard: refuses all test-split task IDs and any ID outside the requested
split (dev or val) without echoing the blocked ID.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from resolvedesk_core.prompts import PROMPT_VERSION

DOMAIN = "banking_knowledge"
ALLOWED_SPLITS: tuple[str, ...] = ("dev", "val")
ALLOWED_AGENTS: tuple[str, ...] = ("resolvedesk", "llm_agent")
DEFAULT_SPLIT = "dev"
DEFAULT_AGENT = "resolvedesk"
DEFAULT_RETRIEVAL_CONFIG = "bm25"
DEFAULT_SEED = 42
DEFAULT_MAX_CONCURRENCY = 1
DEFAULT_COMMUNICATE_SCORER = "substring"
DEFAULT_PACE_RPM = 12
DEFAULT_PACE_TPM = 200_000
DEFAULT_PROMPT_VERSION = PROMPT_VERSION

SCRIPT_DIR = Path(__file__).resolve().parent
EVALS_DIR = SCRIPT_DIR.parent
REPO_ROOT = EVALS_DIR.parent
DEFAULT_SPLIT_PATH = EVALS_DIR / "splits" / "banking_knowledge_v1.json"
DEFAULT_DATA_DIR = EVALS_DIR / ".vendor" / "tau2-bench" / "data"
DEFAULT_OUTPUT_DIR = EVALS_DIR / "results" / "raw"

_SAVE_TO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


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


def load_split(split_path: Path = DEFAULT_SPLIT_PATH) -> dict[str, Any]:
    """Load and validate the split JSON file."""
    run_baseline = _load_script_module("_rd_run_baseline", "run_baseline.py")
    data: dict[str, Any] = run_baseline.load_split(split_path)
    return data


def select_split_task_ids(
    split: dict[str, Any],
    *,
    split_name: str = DEFAULT_SPLIT,
    num_tasks: int | None = None,
    task_ids: list[str] | None = None,
) -> list[str]:
    """Select task IDs from dev or val and block test/cross-split/unknown IDs."""
    if split_name not in ALLOWED_SPLITS:
        raise ValueError(f"split must be one of {ALLOWED_SPLITS}, got {split_name!r}")

    allowed_list = [str(task_id) for task_id in split[split_name]]
    allowed_set = set(allowed_list)
    test_set = {str(task_id) for task_id in split.get("test", [])}
    other_split = "val" if split_name == "dev" else "dev"
    other_set = {str(task_id) for task_id in split.get(other_split, [])}

    if task_ids is not None:
        if not task_ids:
            raise ValueError("task_ids must not be empty")
        selected: list[str] = []
        for task_id in task_ids:
            tid = str(task_id)
            if tid in test_set:
                raise ValueError("Refusing to run task ID from blocked test split")
            if tid in other_set:
                raise ValueError(
                    f"Refusing to run task ID outside requested '{split_name}' split"
                )
            if tid not in allowed_set:
                raise ValueError(f"Refusing to run unknown task ID not in '{split_name}' split")
            selected.append(tid)
        return selected

    if num_tasks is None:
        count = len(allowed_list)
    else:
        if num_tasks < 1 or num_tasks > len(allowed_list):
            raise ValueError(
                f"num_tasks must be between 1 and {len(allowed_list)}, got {num_tasks}"
            )
        count = num_tasks

    selected = allowed_list[:count]
    if any(tid in test_set or tid in other_set for tid in selected):
        raise ValueError(f"Split integrity error: '{split_name}' slice overlaps another split")
    return selected


def build_agent_eval_command(
    *,
    agent: str,
    task_ids: list[str],
    agent_llm: str,
    user_llm: str,
    retrieval_config: str = DEFAULT_RETRIEVAL_CONFIG,
    seed: int = DEFAULT_SEED,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    communicate_scorer: str = DEFAULT_COMMUNICATE_SCORER,
    save_to: str,
    dry_run: bool = False,
    pace_rpm: int = DEFAULT_PACE_RPM,
    executable: list[str] | None = None,
) -> list[str]:
    """Build the reproducible tau2 command for resolvedesk or llm_agent."""
    if agent not in ALLOWED_AGENTS:
        raise ValueError(f"agent must be one of {ALLOWED_AGENTS}, got {agent!r}")
    if not task_ids:
        raise ValueError("task_ids must not be empty")
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    if pace_rpm < 0:
        raise ValueError(f"pace_rpm must be >= 0, got {pace_rpm}")
    if communicate_scorer not in {"substring", "semantic"}:
        raise ValueError(f"Unsupported communicate_scorer: {communicate_scorer}")
    if not _SAVE_TO_RE.fullmatch(save_to) or ".." in save_to:
        raise ValueError("save_to must match [A-Za-z0-9][A-Za-z0-9._-]* without '..'")

    if executable is not None:
        prefix = list(executable)
    elif agent == "resolvedesk":
        prefix = [sys.executable, str(SCRIPT_DIR / "tau2_resolvedesk_agent.py")]
    elif pace_rpm > 0 and not dry_run:
        prefix = [sys.executable, str(SCRIPT_DIR / "tau2_paced.py")]
    else:
        prefix = ["tau2"]

    command = [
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
        *task_ids,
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
        command.append("--dry-run")
    return command


def _locate_results_file(env_data_dir: Path, fallback_data_dir: Path, save_to: str) -> Path:
    run_baseline = _load_script_module("_rd_run_baseline", "run_baseline.py")
    path: Path = run_baseline._locate_results_file(env_data_dir, fallback_data_dir, save_to)
    return path


def _count_clean_simulations(results_path: Path) -> tuple[int, int] | None:
    run_baseline = _load_script_module("_rd_run_baseline", "run_baseline.py")
    result: tuple[int, int] | None = run_baseline._count_clean_simulations(results_path)
    return result


def _get_git_commit() -> str:
    git_exe = shutil.which("git")
    if git_exe is None:
        return "unknown"
    result = subprocess.run(  # noqa: S603
        [git_exe, "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return "unknown"
    return result.stdout.strip() or "unknown"


def _default_save_to(agent: str, split_name: str, seed: int) -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{agent}_{split_name}_{seed}_{timestamp}"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_data_dir = os.getenv("TAU2_DATA_DIR")
    default_data_dir = Path(env_data_dir) if env_data_dir else DEFAULT_DATA_DIR

    parser = argparse.ArgumentParser(
        description="Run reproducible dev/val tau2 evaluation for resolvedesk or llm_agent."
    )
    parser.add_argument(
        "--split",
        choices=ALLOWED_SPLITS,
        default=DEFAULT_SPLIT,
        help=f"Evaluation split to run (default: {DEFAULT_SPLIT}). Test split is blocked.",
    )
    parser.add_argument(
        "--agent",
        choices=ALLOWED_AGENTS,
        default=DEFAULT_AGENT,
        help=f"Agent implementation to evaluate (default: {DEFAULT_AGENT}).",
    )
    parser.add_argument("--agent-llm", required=True, help="Agent LLM model identifier.")
    parser.add_argument("--user-llm", required=True, help="User simulator LLM model identifier.")
    parser.add_argument(
        "--num-tasks",
        type=int,
        default=None,
        help="Number of leading tasks from the requested split (default: all tasks in split).",
    )
    parser.add_argument(
        "--task-ids",
        nargs="+",
        default=None,
        help="Explicit task IDs (must all belong to the requested split).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Random seed (default: {DEFAULT_SEED}).",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=DEFAULT_MAX_CONCURRENCY,
        help=f"Max concurrent simulations (default: {DEFAULT_MAX_CONCURRENCY}).",
    )
    parser.add_argument(
        "--communicate-scorer",
        choices=("substring", "semantic"),
        default=DEFAULT_COMMUNICATE_SCORER,
        help=f"Communicate scorer (default: {DEFAULT_COMMUNICATE_SCORER}).",
    )
    parser.add_argument(
        "--retrieval-config",
        default=DEFAULT_RETRIEVAL_CONFIG,
        help=f"Knowledge retrieval config (default: {DEFAULT_RETRIEVAL_CONFIG}).",
    )
    parser.add_argument(
        "--pace-rpm",
        type=int,
        default=DEFAULT_PACE_RPM,
        help=f"Max LLM requests per minute (default: {DEFAULT_PACE_RPM}; 0 disables pacing).",
    )
    parser.add_argument(
        "--pace-tpm",
        type=int,
        default=DEFAULT_PACE_TPM,
        help=f"Max rolling 60s input tokens per minute (default: {DEFAULT_PACE_TPM}).",
    )
    parser.add_argument(
        "--prompt-version",
        default=DEFAULT_PROMPT_VERSION,
        help=f"Prompt version label for metadata (default: {DEFAULT_PROMPT_VERSION}).",
    )
    parser.add_argument(
        "--save-to",
        default=None,
        help="Run name passed to tau2 --save-to (default: timestamped <agent>_<split>_<seed>).",
    )
    parser.add_argument(
        "--split-path",
        type=Path,
        default=DEFAULT_SPLIT_PATH,
        help="Path to split JSON file.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir,
        help="Path to tau2 data dir (default: $TAU2_DATA_DIR or evals/.vendor/tau2-bench/data).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for run metadata JSON (default: evals/results/raw).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass --dry-run to tau2 (no provider calls or simulation writes).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    try:
        if args.pace_rpm < 0:
            raise ValueError(f"pace_rpm must be >= 0, got {args.pace_rpm}")
        if args.pace_tpm <= 0:
            raise ValueError(f"pace_tpm must be > 0, got {args.pace_tpm}")
        split = load_split(args.split_path)
        selected_ids = select_split_task_ids(
            split,
            split_name=args.split,
            num_tasks=args.num_tasks,
            task_ids=args.task_ids,
        )
        save_to = args.save_to or _default_save_to(args.agent, args.split, args.seed)
        command = build_agent_eval_command(
            agent=args.agent,
            task_ids=selected_ids,
            agent_llm=args.agent_llm,
            user_llm=args.user_llm,
            retrieval_config=args.retrieval_config,
            seed=args.seed,
            max_concurrency=args.max_concurrency,
            communicate_scorer=args.communicate_scorer,
            save_to=save_to,
            dry_run=args.dry_run,
            pace_rpm=args.pace_rpm,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if command[0] == "tau2":
        tau2_exe = shutil.which("tau2")
        if tau2_exe is None:
            print("Error: 'tau2' executable not found on PATH", file=sys.stderr)
            return 1
        exec_command = [tau2_exe, *command[1:]]
    else:
        exec_command = command

    started_at = datetime.now(UTC).isoformat()
    metadata: dict[str, Any] = {
        "git_commit": _get_git_commit(),
        "tau2_commit": str(split.get("tau2_commit", "unknown")),
        "domain": DOMAIN,
        "split": args.split,
        "agent": args.agent,
        "retrieval_config": args.retrieval_config,
        "agent_llm": args.agent_llm,
        "user_llm": args.user_llm,
        "communicate_scorer": args.communicate_scorer,
        "prompt_version": args.prompt_version,
        "seed": args.seed,
        "pace_rpm": args.pace_rpm,
        "pace_tpm": args.pace_tpm,
        "task_ids": selected_ids,
        "command": command,
        "dry_run": bool(args.dry_run),
        "started_at": started_at,
    }

    args.output_dir.mkdir(parents=True, exist_ok=True)
    meta_path = args.output_dir / f"{save_to}_meta.json"
    if meta_path.resolve().parent != args.output_dir.resolve():
        print("Error: metadata path escapes output directory", file=sys.stderr)
        return 1
    meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    env = dict(os.environ)
    env.setdefault("TAU2_DATA_DIR", str(args.data_dir))
    if args.agent == "resolvedesk" or (args.pace_rpm > 0 and not args.dry_run):
        env["TAU2_PACE_RPM"] = str(args.pace_rpm)
        env["TAU2_PACE_TPM"] = str(args.pace_tpm)

    proc = subprocess.run(exec_command, env=env, check=False)  # noqa: S603
    print(f"Metadata written to {meta_path}")

    if not args.dry_run:
        results_path = _locate_results_file(Path(env["TAU2_DATA_DIR"]), args.data_dir, save_to)
        if results_path.is_file():
            tau2_paced = _load_script_module("_rd_tau2_paced", "tau2_paced.py")
            if tau2_paced.sanitize_results_file(results_path):
                print(f"Redacted secret-like strings in {results_path}")
            counts = _count_clean_simulations(results_path)
            if counts is not None:
                clean_count, total_count = counts
                if total_count > 0 and clean_count == 0:
                    print(
                        f"Error: 0/{total_count} simulations evaluated cleanly "
                        "(all ended with error or infra_error)",
                        file=sys.stderr,
                    )
                    return 2

    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
