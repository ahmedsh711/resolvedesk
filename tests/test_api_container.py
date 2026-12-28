"""Container security checks and smoke script tests for the ResolveDesk API."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi.testclient import TestClient
from resolvedesk_api.app import ApiSettings, create_app
from resolvedesk_bank import Base, create_session_factory
from resolvedesk_bank.seed import seed_synthetic_bank
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DOCKERFILE_PATH = _REPO_ROOT / "apps" / "api" / "Dockerfile"
_DOCKERIGNORE_PATH = _REPO_ROOT / ".dockerignore"
_SMOKE_SCRIPT_PATH = _REPO_ROOT / "scripts" / "smoke_live_api.py"


def _load_smoke_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("smoke_live_api", _SMOKE_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_demo_client() -> TestClient:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        seed_synthetic_bank(session)

    app = create_app(
        ApiSettings(
            database_url="sqlite:///:memory:",
            enable_local_auth=True,
            model_mode="demo",
        ),
        session_factory=session_factory,
    )
    return TestClient(app)


def test_dockerfile_security_and_lambda_adapter_settings() -> None:
    content = _DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0" in content
    assert "/opt/extensions/lambda-adapter" in content
    assert "ghcr.io/astral-sh/uv:0.12.8" in content
    assert "python:3.12-slim" in content
    assert "uv sync --locked --no-dev --package resolvedesk-api" in content
    assert "COPY --from=builder /app/prompts /app/prompts" in content
    assert "groupadd --system --gid 10001 resolvedesk" in content
    assert "useradd --system --uid 10001 --gid 10001" in content
    assert "USER 10001" in content
    assert "AWS_LWA_INVOKE_MODE=response_stream" in content
    assert "AWS_LWA_READINESS_CHECK_PATH=/health" in content
    assert "PORT=8080" in content
    assert "resolvedesk_api.server:create_app_from_env" in content

    assert not re.search(
        r"(?im)^\s*(?:ENV|ARG)\s+\S*(?:SECRET|PASSWORD|API_KEY|TOKEN)\s*=",
        content,
    ), "Dockerfile must not define hardcoded secrets"


def test_dockerignore_excludes_sensitive_and_non_runtime_paths() -> None:
    lines = {
        line.strip()
        for line in _DOCKERIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    expected = {
        ".git",
        ".venv",
        "**/__pycache__",
        "*.pyc",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "apps/web",
        "evals",
        "infra",
        "docs",
        "tests",
        ".env",
        ".env.*",
        "*.db",
        "*.sqlite3",
        "node_modules",
        "logs",
        "AGENTS.md",
        ".agents",
        "scripts/ralph-loop.ps1",
    }
    missing = sorted(expected - lines)
    assert not missing, f".dockerignore missing entries: {missing}"


def test_smoke_parse_sse_event_names() -> None:
    smoke = _load_smoke_module()
    raw_lines = [
        ": keep-alive",
        "event: delta",
        'data: {"text":"Checking"}',
        "",
        "event: confirmation_required",
        'data: {"confirmation_id":"conf_1"}',
        "",
        "event: done",
        'data: {"status":"ok"}',
        "",
    ]
    assert smoke.parse_sse_event_names(raw_lines) == ["delta", "confirmation_required", "done"]


def test_smoke_cli_succeeds_against_in_process_demo_api(
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    with _make_demo_client() as client:

        def forward(request: httpx.Request) -> httpx.Response:
            res = client.request(
                request.method,
                request.url.raw_path.decode("ascii"),
                headers=dict(request.headers),
                content=request.read(),
            )
            return httpx.Response(
                status_code=res.status_code,
                headers=res.headers,
                content=res.content,
            )

        exit_code = smoke.main(
            ["--base-url", "http://testserver", "--check-sse"],
            transport=httpx.MockTransport(forward),
        )

    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert "SMOKE OK:" in captured.out
    assert "ready=ok" in captured.out
    assert "confirmation_required" in captured.out
    assert "access_token" not in captured.out
    assert "Bearer " not in captured.out


def test_smoke_fails_when_ready_returns_503(capsys: pytest.CaptureFixture[str]) -> None:
    smoke = _load_smoke_module()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-1"})
        if request.url.path == "/ready":
            return httpx.Response(503, json={"error": {"code": "database_unavailable"}})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    exit_code = smoke.main(["--base-url", "http://example.test"], transport=transport)
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "GET /ready returned status 503" in captured.err

    skip_exit = smoke.main(
        ["--base-url", "http://example.test", "--skip-ready"],
        transport=transport,
    )
    assert skip_exit == 0


def test_smoke_fails_when_sse_missing_required_event(
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    sentinel = "marker-not-to-be-printed"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-2"})
        if request.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready", "database": "ok"})
        if request.url.path == "/v1/dev/token":
            return httpx.Response(200, json={"access_token": sentinel, "role": "customer"})
        if request.url.path == "/v1/conversations":
            assert request.headers.get("Idempotency-Key")
            return httpx.Response(201, json={"id": "conv_1"})
        if request.url.path == "/v1/conversations/conv_1/messages":
            assert request.headers.get("Idempotency-Key")
            body = 'event: delta\ndata: {"text":"hi"}\n\nevent: done\ndata: {}\n\n'
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                text=body,
            )
        return httpx.Response(404)

    exit_code = smoke.main(
        ["--base-url", "http://example.test", "--check-sse"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "confirmation_required" in captured.err
    assert sentinel not in captured.err
    assert sentinel not in captured.out
