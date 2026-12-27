"""Reproducible dev-only baseline runner for tau2 banking_knowledge.

Hard guard: refuses any task ID belonging to val/test or outside dev.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DOMAIN = "banking_knowledge"
DEFAULT_RETRIEVAL_CONFIG = "bm25"
DEFAULT_SEED = 42
DEFAULT_MAX_CONCURRENCY = 1
DEFAULT_COMMUNICATE_SCORER = "substring"
DEFAULT_PROMPT_VERSION = "tau2-default-bm25"
DEFAULT_NUM_TASKS = 10

EVALS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = EVALS_DIR.parent
DEFAULT_SPLIT_PATH = EVALS_DIR / "splits" / "banking_knowledge_v1.json"
DEFAULT_DATA_DIR = EVALS_DIR / ".vendor" / "tau2-bench" / "data"
DEFAULT_OUTPUT_DIR = EVALS_DIR / "results" / "raw"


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


def select_dev_task_ids(
    split: dict[str, Any],
    *,
    num_tasks: int = DEFAULT_NUM_TASKS,
    task_ids: list[str] | None = None,
) -> list[str]:
    """Select dev task IDs and raise ValueError for any val, test, or unknown ID."""
    dev_list = [str(task_id) for task_id in split["dev"]]
    dev_set = set(dev_list)
    blocked_set = {str(task_id) for task_id in split.get("val", [])} | {
        str(task_id) for task_id in split.get("test", [])
    }

    if task_ids is not None:
        if not task_ids:
            raise ValueError("task_ids must not be empty")
        selected: list[str] = []
        for task_id in task_ids:
            tid = str(task_id)
            if tid in blocked_set:
                raise ValueError("Refusing to run non-dev task ID (belongs to val/test split)")
            if tid not in dev_set:
                raise ValueError("Refusing to run task ID not in dev split")
            selected.append(tid)
        return selected

    if num_tasks < 1 or num_tasks > len(dev_list):
        raise ValueError(f"num_tasks must be between 1 and {len(dev_list)}, got {num_tasks}")

    selected = dev_list[:num_tasks]
    if any(tid in blocked_set for tid in selected):
        raise ValueError("Split integrity error: dev slice overlaps val/test split")
    return selected


def build_tau2_command(
    *,
    task_ids: list[str],
    agent_llm: str,
    user_llm: str,
    retrieval_config: str = DEFAULT_RETRIEVAL_CONFIG,
    seed: int = DEFAULT_SEED,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    communicate_scorer: str = DEFAULT_COMMUNICATE_SCORER,
    save_to: str,
    dry_run: bool = False,
) -> list[str]:
    """Build the reproducible tau2 run v2.0.0 command list."""
    if not task_ids:
        raise ValueError("task_ids must not be empty")
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    if communicate_scorer not in {"substring", "semantic"}:
        raise ValueError(f"Unsupported communicate_scorer: {communicate_scorer}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", save_to) or ".." in save_to:
        raise ValueError("save_to must match [A-Za-z0-9][A-Za-z0-9._-]* without '..'")

    command = [
        "tau2",
        "run",
        "--domain",
        DOMAIN,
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


def _default_save_to(retrieval_config: str, seed: int) -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"baseline_{retrieval_config}_{seed}_{timestamp}"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_data_dir = os.getenv("TAU2_DATA_DIR")
    default_data_dir = Path(env_data_dir) if env_data_dir else DEFAULT_DATA_DIR

    parser = argparse.ArgumentParser(
        description="Run reproducible dev-only tau2 banking_knowledge baseline evaluation."
    )
    parser.add_argument("--agent-llm", required=True, help="Agent LLM model identifier.")
    parser.add_argument("--user-llm", required=True, help="User simulator LLM model identifier.")
    parser.add_argument(
        "--num-tasks",
        type=int,
        default=DEFAULT_NUM_TASKS,
        help=f"Number of leading dev tasks to run (default: {DEFAULT_NUM_TASKS}).",
    )
    parser.add_argument(
        "--task-ids",
        nargs="+",
        default=None,
        help="Explicit dev task IDs to run (must all belong to dev split).",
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
        "--prompt-version",
        default=DEFAULT_PROMPT_VERSION,
        help=f"Prompt version label for metadata (default: {DEFAULT_PROMPT_VERSION}).",
    )
    parser.add_argument(
        "--save-to",
        default=None,
        help="Run name passed to tau2 --save-to (default: timestamped baseline_<cfg>_<seed>).",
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
        split = load_split(args.split_path)
        selected_ids = select_dev_task_ids(
            split,
            num_tasks=args.num_tasks,
            task_ids=args.task_ids,
        )
        save_to = args.save_to or _default_save_to(args.retrieval_config, args.seed)
        command = build_tau2_command(
            task_ids=selected_ids,
            agent_llm=args.agent_llm,
            user_llm=args.user_llm,
            retrieval_config=args.retrieval_config,
            seed=args.seed,
            max_concurrency=args.max_concurrency,
            communicate_scorer=args.communicate_scorer,
            save_to=save_to,
            dry_run=args.dry_run,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    tau2_exe = shutil.which("tau2")
    if tau2_exe is None:
        print("Error: 'tau2' executable not found on PATH", file=sys.stderr)
        return 1

    started_at = datetime.now(UTC).isoformat()
    metadata: dict[str, Any] = {
        "git_commit": _get_git_commit(),
        "tau2_commit": str(split.get("tau2_commit", "unknown")),
        "domain": DOMAIN,
        "retrieval_config": args.retrieval_config,
        "agent_llm": args.agent_llm,
        "user_llm": args.user_llm,
        "communicate_scorer": args.communicate_scorer,
        "prompt_version": args.prompt_version,
        "seed": args.seed,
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

    exec_command = [tau2_exe, *command[1:]]
    proc = subprocess.run(exec_command, env=env, check=False)  # noqa: S603
    print(f"Metadata written to {meta_path}")
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
