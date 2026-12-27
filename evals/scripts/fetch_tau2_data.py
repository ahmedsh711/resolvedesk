"""Fetch tau2-bench benchmark data at a pinned commit without reading task contents."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

TAU2_REPO_URL = "https://github.com/sierra-research/tau2-bench.git"
TAU2_COMMIT = "989d3285ae669e49503324bdb9981bf14fccedeb"

EVALS_DIR = Path(__file__).resolve().parents[1]
VENDOR_DIR = EVALS_DIR / ".vendor" / "tau2-bench"
COMMIT_MARKER = VENDOR_DIR / ".tau2_commit"
TASKS_RELATIVE_PATH = Path("data") / "tau2" / "domains" / "banking_knowledge" / "tasks.json"
TASKS_FILE = VENDOR_DIR / TASKS_RELATIVE_PATH


def _remove_readonly(func: Callable[[str], Any], path: str, _exc: BaseException) -> None:
    """Clear read-only flags on Windows git pack files before removing them."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _run_git(git_exe: str, args: list[str], cwd: Path) -> str:
    result = subprocess.run(  # noqa: S603
        [git_exe, *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git {' '.join(args)} failed ({result.returncode}): {detail}")
    return result.stdout.strip()


def _is_already_fetched() -> bool:
    if not COMMIT_MARKER.is_file() or not TASKS_FILE.is_file():
        return False
    return COMMIT_MARKER.read_text(encoding="utf-8").strip() == TAU2_COMMIT


def fetch_tau2_data() -> None:
    """Download tau2-bench at TAU2_COMMIT into evals/.vendor/tau2-bench idempotently."""
    if _is_already_fetched():
        print(f"tau2-bench data already present at commit {TAU2_COMMIT}: {VENDOR_DIR}")
        return

    git_exe = shutil.which("git")
    if git_exe is None:
        raise RuntimeError("git executable not found on PATH")

    if VENDOR_DIR.exists():
        shutil.rmtree(VENDOR_DIR, onexc=_remove_readonly)

    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    _run_git(git_exe, ["init", "--quiet"], cwd=VENDOR_DIR)
    _run_git(git_exe, ["remote", "add", "origin", TAU2_REPO_URL], cwd=VENDOR_DIR)
    _run_git(
        git_exe,
        ["fetch", "--depth", "1", "origin", TAU2_COMMIT],
        cwd=VENDOR_DIR,
    )
    _run_git(git_exe, ["checkout", "--quiet", "--detach", "FETCH_HEAD"], cwd=VENDOR_DIR)

    resolved_commit = _run_git(git_exe, ["rev-parse", "HEAD"], cwd=VENDOR_DIR)
    if resolved_commit != TAU2_COMMIT:
        raise RuntimeError(
            f"Fetched commit mismatch: expected {TAU2_COMMIT}, got {resolved_commit}"
        )

    if not TASKS_FILE.is_file():
        raise RuntimeError(f"Expected benchmark file not found: {TASKS_FILE}")

    COMMIT_MARKER.write_text(f"{TAU2_COMMIT}\n", encoding="utf-8")
    print(f"Fetched tau2-bench at commit {TAU2_COMMIT}: {VENDOR_DIR}")
    print(f"Verified existence of {TASKS_RELATIVE_PATH} (contents not read).")


def main() -> int:
    try:
        fetch_tau2_data()
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
