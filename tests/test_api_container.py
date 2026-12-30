"""Container security checks and smoke script tests for the ResolveDesk API."""

from __future__ import annotations

import importlib.util
import inspect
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
        "scripts",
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


def test_smoke_uses_explicit_bearer_token_when_dev_token_returns_404(
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    sentinel = "explicit-smoke-token-secret"
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-3"})
        if request.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready", "database": "ok"})
        if request.url.path == "/v1/dev/token":
            return httpx.Response(404)
        if request.url.path == "/v1/conversations":
            assert request.headers.get("Authorization") == f"Bearer {sentinel}"
            assert request.headers.get("Idempotency-Key")
            return httpx.Response(201, json={"id": "conv_2"})
        if request.url.path == "/v1/conversations/conv_2/messages":
            assert request.headers.get("Authorization") == f"Bearer {sentinel}"
            assert request.headers.get("Idempotency-Key")
            body = (
                'event: delta\ndata: {"text":"Checking"}\n\n'
                'event: confirmation_required\ndata: {"confirmation_id":"conf_2"}\n\n'
                'event: done\ndata: {"status":"ok"}\n\n'
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                text=body,
            )
        return httpx.Response(404)

    result = smoke.run_smoke_checks(
        "http://example.test",
        check_sse=True,
        bearer_token=sentinel,
        transport=httpx.MockTransport(handler),
    )
    assert result.checked_sse is True
    assert result.sse_events == ("delta", "confirmation_required", "done")
    assert "/v1/dev/token" not in seen_paths
    assert sentinel not in repr(result)

    exit_code = smoke.main(
        ["--base-url", "http://example.test", "--check-sse", "--bearer-token", sentinel],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert "SMOKE OK:" in captured.out
    assert sentinel not in captured.out
    assert sentinel not in captured.err


def test_smoke_uses_env_bearer_token_and_never_leaks_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    sentinel = "env-smoke-token-secret"
    seen_paths: list[str] = []

    def success_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-4"})
        if request.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready", "database": "ok"})
        if request.url.path == "/v1/dev/token":
            return httpx.Response(404)
        if request.url.path == "/v1/conversations":
            assert request.headers.get("Authorization") == f"Bearer {sentinel}"
            return httpx.Response(201, json={"id": "conv_3"})
        if request.url.path == "/v1/conversations/conv_3/messages":
            assert request.headers.get("Authorization") == f"Bearer {sentinel}"
            body = (
                'event: delta\ndata: {"text":"Checking"}\n\n'
                'event: confirmation_required\ndata: {"confirmation_id":"conf_3"}\n\n'
                'event: done\ndata: {"status":"ok"}\n\n'
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                text=body,
            )
        return httpx.Response(404)

    monkeypatch.setenv("RESOLVEDESK_SMOKE_TOKEN", sentinel)
    exit_code = smoke.main(
        ["--base-url", "http://example.test", "--check-sse"],
        transport=httpx.MockTransport(success_handler),
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert "/v1/dev/token" not in seen_paths
    assert sentinel not in captured.out
    assert sentinel not in captured.err

    def failure_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-5"})
        if request.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready", "database": "ok"})
        if request.url.path == "/v1/conversations":
            return httpx.Response(200, content=b"not-json:" + sentinel.encode("ascii"))
        return httpx.Response(404)

    fail_exit = smoke.main(
        ["--base-url", "http://example.test", "--check-sse"],
        transport=httpx.MockTransport(failure_handler),
    )
    fail_captured = capsys.readouterr()
    assert fail_exit == 1
    assert "SMOKE FAIL:" in fail_captured.err
    assert sentinel not in fail_captured.out
    assert sentinel not in fail_captured.err

    def status_failure_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-6"})
        if request.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready", "database": "ok"})
        if request.url.path == "/v1/conversations":
            return httpx.Response(401, text=f"unauthorized {sentinel}")
        return httpx.Response(404)

    auth_fail_exit = smoke.main(
        ["--base-url", "http://example.test", "--check-sse"],
        transport=httpx.MockTransport(status_failure_handler),
    )
    auth_fail_captured = capsys.readouterr()
    assert auth_fail_exit == 1
    assert "returned status 401" in auth_fail_captured.err
    assert sentinel not in auth_fail_captured.out
    assert sentinel not in auth_fail_captured.err


def test_smoke_default_timeout_is_30_seconds() -> None:
    smoke = _load_smoke_module()
    args = smoke.build_parser().parse_args(["--base-url", "http://example.test"])
    assert args.timeout == 30.0
    sig = inspect.signature(smoke.run_smoke_checks)
    assert sig.parameters["timeout"].default == 30.0


def test_smoke_retries_health_once_on_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    sleep_calls: list[float] = []
    attempts = {"health": 0}
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            attempts["health"] += 1
            if attempts["health"] == 1:
                raise httpx.ReadTimeout("cold start timeout", request=request)
            return httpx.Response(200, json={"status": "ok"}, headers={"X-Trace-Id": "tr-retry"})
        if request.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready", "database": "ok"})
        return httpx.Response(404)

    exit_code = smoke.main(
        ["--base-url", "http://example.test"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert attempts["health"] == 2
    assert sleep_calls == [2.0]
    assert "SMOKE OK:" in captured.out
    assert "trace_id=tr-retry" in captured.out


def test_smoke_fails_when_health_times_out_twice(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    sleep_calls: list[float] = []
    attempts = {"health": 0}
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            attempts["health"] += 1
            raise httpx.ReadTimeout("still starting", request=request)
        return httpx.Response(404)

    exit_code = smoke.main(
        ["--base-url", "http://example.test"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert attempts["health"] == 2
    assert sleep_calls == [2.0]
    assert "SMOKE FAIL:" in captured.err
    assert "ReadTimeout" in captured.err


def test_smoke_does_not_retry_non_timeout_health_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke = _load_smoke_module()
    sleep_calls: list[float] = []
    attempts = {"health": 0}
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            attempts["health"] += 1
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(404)

    exit_code = smoke.main(
        ["--base-url", "http://example.test"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert attempts["health"] == 1
    assert sleep_calls == []
    assert "ConnectError" in captured.err
