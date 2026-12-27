"""Create a deterministic 30/20/47 task-ID split for tau2 banking_knowledge.

Reads only item["id"] from tasks.json and never logs or stores task contents.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from pathlib import Path

DOMAIN = "banking_knowledge"
TAU2_COMMIT = "989d3285ae669e49503324bdb9981bf14fccedeb"
DEFAULT_SEED = 42
DEV_COUNT = 30
VAL_COUNT = 20
TEST_COUNT = 47
EXPECTED_TOTAL = DEV_COUNT + VAL_COUNT + TEST_COUNT

EVALS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = EVALS_DIR / ".vendor" / "tau2-bench" / "data"
DEFAULT_OUTPUT = EVALS_DIR / "splits" / "banking_knowledge_v1.json"
TASKS_RELATIVE_PATH = Path("tau2") / "domains" / DOMAIN / "tasks.json"


def _extract_task_ids(tasks_path: Path) -> list[str]:
    """Load tasks.json and return only string task IDs without inspecting other fields."""
    if not tasks_path.is_file():
        raise RuntimeError(f"tasks.json not found at {tasks_path}")

    with tasks_path.open(encoding="utf-8") as handle:
        raw: object = json.load(handle)

    if not isinstance(raw, list):
        if isinstance(raw, dict):
            top_keys = sorted(str(key) for key in raw.keys())
            raise RuntimeError(f"Expected JSON list in tasks.json, got dict with keys: {top_keys}")
        raise RuntimeError(f"Expected JSON list in tasks.json, got {type(raw).__name__}")

    task_ids: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or "id" not in item or item["id"] is None:
            raise RuntimeError(f"Task entry at index {index} is missing a valid 'id' field")
        task_id = str(item["id"])
        if task_id == "":
            raise RuntimeError(f"Task entry at index {index} has an empty 'id' field")
        task_ids.append(task_id)

    unique_count = len(set(task_ids))
    if unique_count != len(task_ids):
        duplicate_count = len(task_ids) - unique_count
        raise RuntimeError(f"Duplicate task IDs detected: {duplicate_count}")

    if len(task_ids) != EXPECTED_TOTAL:
        raise RuntimeError(f"Expected {EXPECTED_TOTAL} tasks, got {len(task_ids)}")

    return task_ids


def build_split(task_ids: list[str], seed: int) -> dict[str, object]:
    """Build deterministic dev/val/test split payload from validated unique IDs."""
    ordered = sorted(task_ids)
    random.Random(seed).shuffle(ordered)  # noqa: S311

    dev = ordered[:DEV_COUNT]
    val = ordered[DEV_COUNT : DEV_COUNT + VAL_COUNT]
    test = ordered[DEV_COUNT + VAL_COUNT : EXPECTED_TOTAL]

    return {
        "domain": DOMAIN,
        "tau2_commit": TAU2_COMMIT,
        "seed": seed,
        "counts": {
            "dev": len(dev),
            "val": len(val),
            "test": len(test),
            "total": len(ordered),
        },
        "dev": dev,
        "val": val,
        "test": test,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_data_dir = os.getenv("TAU2_DATA_DIR")
    default_data_dir = Path(env_data_dir) if env_data_dir else DEFAULT_DATA_DIR

    parser = argparse.ArgumentParser(
        description="Create deterministic 30/20/47 task-ID split for tau2 banking_knowledge."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir,
        help="Path to tau2 data directory (default: $TAU2_DATA_DIR or vendor data dir).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Output split JSON path.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Random seed for deterministic shuffle (default: {DEFAULT_SEED}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    tasks_path = args.data_dir / TASKS_RELATIVE_PATH

    try:
        task_ids = _extract_task_ids(tasks_path)
    except (OSError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    payload = build_split(task_ids, args.seed)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(
        f"Wrote split to {args.output}: "
        f"dev={DEV_COUNT}, val={VAL_COUNT}, test={TEST_COUNT}, "
        f"total={EXPECTED_TOTAL} (seed={args.seed})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
