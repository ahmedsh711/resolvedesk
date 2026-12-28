"""Headless runner for the local ResolveDesk Locust load test."""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCUSTFILE_PATH = REPO_ROOT / "evals" / "load" / "locustfile.py"


def _parse_int(value: str | None) -> int:
    if value is None:
        return 0
    cleaned = value.strip()
    if not cleaned or cleaned.upper() == "N/A":
        return 0
    return int(float(cleaned))


def _parse_float(value: str | None) -> float:
    if value is None:
        return 0.0
    cleaned = value.strip()
    if not cleaned or cleaned.upper() == "N/A":
        return 0.0
    return float(cleaned)


def summarize_locust_stats_csv(csv_path: Path) -> dict[str, Any]:
    """Summarize Locust's *_stats.csv output into structured latency/error metrics."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"Locust stats CSV not found: {csv_path}")

    aggregated_row: dict[str, str] | None = None
    endpoints: list[dict[str, Any]] = []

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            name = (row.get("Name") or "").strip()
            if name == "Aggregated":
                aggregated_row = row
                continue
            if not name:
                continue
            req_count = _parse_int(row.get("Request Count"))
            fail_count = _parse_int(row.get("Failure Count"))
            endpoints.append(
                {
                    "method": (row.get("Type") or "").strip(),
                    "name": name,
                    "requests": req_count,
                    "failures": fail_count,
                    "failure_rate": (fail_count / req_count) if req_count > 0 else 0.0,
                    "rps": _parse_float(row.get("Requests/s")),
                    "p50_ms": _parse_float(row.get("50%")),
                    "p95_ms": _parse_float(row.get("95%")),
                    "p99_ms": _parse_float(row.get("99%")),
                    "avg_ms": _parse_float(row.get("Average Response Time")),
                    "max_ms": _parse_float(row.get("Max Response Time")),
                }
            )

    if aggregated_row is None:
        raise ValueError(f"Missing 'Aggregated' row in Locust stats CSV: {csv_path}")

    total_requests = _parse_int(aggregated_row.get("Request Count"))
    failure_count = _parse_int(aggregated_row.get("Failure Count"))
    failure_rate = (failure_count / total_requests) if total_requests > 0 else 0.0

    return {
        "total_requests": total_requests,
        "failure_count": failure_count,
        "failure_rate": failure_rate,
        "rps": _parse_float(aggregated_row.get("Requests/s")),
        "p50_ms": _parse_float(aggregated_row.get("50%")),
        "p95_ms": _parse_float(aggregated_row.get("95%")),
        "p99_ms": _parse_float(aggregated_row.get("99%")),
        "avg_ms": _parse_float(aggregated_row.get("Average Response Time")),
        "max_ms": _parse_float(aggregated_row.get("Max Response Time")),
        "endpoints": endpoints,
    }


def _wait_for_ready(base_url: str, *, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_error: str = "not started"
    with httpx.Client(timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                response = client.get(f"{base_url}/ready")
                if response.status_code == 200:
                    return
                last_error = f"HTTP {response.status_code}"
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
            time.sleep(0.25)
    raise RuntimeError(f"API at {base_url} did not become ready within {timeout_s}s ({last_error})")


def _init_sqlite_wal(db_path: Path) -> None:
    """Enable persistent WAL journaling on the temporary SQLite load-test DB."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
    finally:
        conn.close()


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        taskkill = shutil.which("taskkill")
        if taskkill is not None:
            subprocess.run(  # noqa: S603
                [taskkill, "/F", "/T", "/PID", str(proc.pid)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            proc.wait(timeout=5.0)
            return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)


def _run_against_dir(
    *,
    users: int,
    spawn_rate: int,
    run_time: str,
    port: int,
    stats_dir: Path,
    output_json: Path | None,
) -> dict[str, Any]:
    stats_dir.mkdir(parents=True, exist_ok=True)
    csv_prefix = stats_dir / "stats"
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory(prefix="resolvedesk-load-db-") as db_dir:
        db_path = Path(db_dir) / "resolvedesk_load.db"
        _init_sqlite_wal(db_path)
        env = os.environ.copy()
        env.pop("COGNITO_USER_POOL_ID", None)
        env.pop("COGNITO_CLIENT_ID", None)
        env.update(
            {
                "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
                "RESOLVEDESK_LOCAL_AUTH": "1",
                "RESOLVEDESK_SEED_DEMO": "1",
                "RESOLVEDESK_MODEL_MODE": "demo",
                "RESOLVEDESK_MAX_DAILY_REQUESTS": "100000",
                "RESOLVEDESK_MAX_DAILY_SPEND_MICROUSD": "100000000",
            }
        )

        uvicorn_cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "--factory",
            "resolvedesk_api.server:create_app_from_env",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ]
        server = subprocess.Popen(uvicorn_cmd, cwd=REPO_ROOT, env=env)  # noqa: S603
        try:
            _wait_for_ready(base_url)
            locust_cmd = [
                "uv",
                "run",
                "--no-sync",
                "locust",
                "-f",
                str(LOCUSTFILE_PATH),
                "--headless",
                "--host",
                base_url,
                "--users",
                str(users),
                "--spawn-rate",
                str(spawn_rate),
                "--run-time",
                run_time,
                "--csv",
                str(csv_prefix),
                "--only-summary",
            ]
            completed = subprocess.run(locust_cmd, cwd=REPO_ROOT, check=False)  # noqa: S603
        finally:
            _terminate_process(server)

    stats_csv = stats_dir / "stats_stats.csv"
    summary = summarize_locust_stats_csv(stats_csv)
    summary["locust_exit_code"] = completed.returncode
    summary["config"] = {
        "users": users,
        "spawn_rate": spawn_rate,
        "run_time": run_time,
        "port": port,
    }

    if output_json is not None:
        output_json.parent.mkdir(parents=True, exist_ok=True)
        output_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    return summary


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the local load test runner."""
    parser = argparse.ArgumentParser(
        description="Run a headless Locust load test against a fresh local demo ResolveDesk API."
    )
    parser.add_argument("--users", type=int, default=10, help="Concurrent Locust users")
    parser.add_argument("--spawn-rate", type=int, default=5, help="Users spawned per second")
    parser.add_argument("--run-time", default="20s", help="Load test duration (e.g. 20s, 1m)")
    parser.add_argument("--port", type=int, default=18090, help="Local API port")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional directory for Locust CSV outputs (uses a temp dir when omitted)",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the summarized JSON report",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning Locust's exit code (0 on clean load run)."""
    args = build_parser().parse_args(argv)
    if args.users <= 0:
        raise ValueError("--users must be positive")
    if args.spawn_rate <= 0:
        raise ValueError("--spawn-rate must be positive")
    if args.port <= 0 or args.port > 65535:
        raise ValueError("--port must be between 1 and 65535")

    if args.output_dir is not None:
        summary = _run_against_dir(
            users=args.users,
            spawn_rate=args.spawn_rate,
            run_time=args.run_time,
            port=args.port,
            stats_dir=args.output_dir,
            output_json=args.output_json,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="resolvedesk-load-csv-") as tmp_csv_dir:
            summary = _run_against_dir(
                users=args.users,
                spawn_rate=args.spawn_rate,
                run_time=args.run_time,
                port=args.port,
                stats_dir=Path(tmp_csv_dir),
                output_json=args.output_json,
            )

    print(json.dumps(summary, indent=2))
    return int(summary["locust_exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
