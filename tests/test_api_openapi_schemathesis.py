"""OpenAPI contract and Schemathesis property-based tests for the ResolveDesk API."""

from __future__ import annotations

import json
from collections.abc import Generator

import pytest
import schemathesis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from resolvedesk_api.app import ApiSettings, create_app
from resolvedesk_api.demo_model import DemoModelAdapter, DemoPolicyRetriever
from resolvedesk_api.limits import (
    DailySpendLimiter,
    InMemoryDailyUsageStore,
    SlidingWindowRateLimiter,
)
from resolvedesk_api.local_auth import LocalJwtAuthority
from resolvedesk_api.orchestrator import ProductionTurnOrchestrator
from resolvedesk_bank import Base, create_session_factory
from resolvedesk_bank.seed import seed_synthetic_bank
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

_EXPECTED_PATHS = frozenset(
    {
        "/health",
        "/ready",
        "/v1/dev/token",
        "/v1/conversations",
        "/v1/conversations/{conversation_id}",
        "/v1/conversations/{conversation_id}/messages",
        "/v1/confirmations/{confirmation_id}",
        "/v1/handovers",
        "/v1/handovers/{handover_id}/decision",
        "/v1/audit",
    }
)

_PUBLIC_PATHS = frozenset({"/health", "/ready", "/v1/dev/token"})
_KNOWN_SSE_EVENTS = frozenset(
    {"delta", "confirmation_required", "action_blocked", "handover", "done"}
)

_BASE_CHECKS = (
    schemathesis.checks.not_a_server_error,
    schemathesis.checks.status_code_conformance,
    schemathesis.checks.content_type_conformance,
)

_STRICT_CHECKS = (
    *_BASE_CHECKS,
    schemathesis.checks.response_schema_conformance,
)

_MAX_EXAMPLES = 12


def _make_sqlite_session_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        seed_synthetic_bank(session)
    return session_factory


def _build_test_app() -> tuple[FastAPI, LocalJwtAuthority]:
    sf = _make_sqlite_session_factory()
    authority = LocalJwtAuthority()
    settings_obj = ApiSettings(
        database_url="sqlite:///:memory:",
        enable_local_auth=True,
        max_daily_requests=10_000,
        max_daily_spend_microusd=100_000_000,
        rate_limit_requests=10_000,
        model_mode="demo",
    )
    app = create_app(
        settings_obj,
        session_factory=sf,
        orchestrator=ProductionTurnOrchestrator(
            model=DemoModelAdapter(),
            retriever=DemoPolicyRetriever(),
        ),
        local_authority=authority,
        jwt_verifier=authority.build_verifier(),
        rate_limiter=SlidingWindowRateLimiter(
            max_requests=10_000,
            window_seconds=60.0,
        ),
        spend_limiter=DailySpendLimiter(
            max_daily_spend_microusd=100_000_000,
            max_daily_requests=10_000,
            store=InMemoryDailyUsageStore(),
        ),
    )
    return app, authority


def _auth_header(
    authority: LocalJwtAuthority,
    *,
    role: str,
    customer_id: str | None = None,
    actor_id: str | None = None,
) -> str:
    token = authority.mint_token(
        role=role,  # type: ignore[arg-type]
        customer_id=customer_id,
        actor_id=actor_id,
    )
    return f"Bearer {token}"


def _token_for_operation(authority: LocalJwtAuthority, path: str) -> str | None:
    if path in _PUBLIC_PATHS:
        return None
    if path == "/v1/audit":
        return _auth_header(authority, role="manager", actor_id="mgr_schema")
    if path.startswith("/v1/handovers"):
        return _auth_header(authority, role="staff", actor_id="staff_schema")
    return _auth_header(authority, role="customer", customer_id="cust_001")


def _strip_header_ci(case: schemathesis.Case, header_name: str) -> None:
    if not case.headers:
        return
    target = header_name.lower()
    for key in [k for k in case.headers if k.lower() == target]:
        del case.headers[key]


def _get_header(response: schemathesis.Response, name: str) -> str | None:
    values = response.headers.get(name.lower())
    if not values:
        return None
    return values[0]


def _assert_uniform_error_envelope(response: schemathesis.Response) -> None:
    trace_header = _get_header(response, "X-Trace-Id")
    assert trace_header, f"Missing X-Trace-Id header on {response.status_code} response"
    payload = response.json()
    assert isinstance(payload, dict) and "error" in payload, (
        f"Unexpected error body for {response.status_code}: {payload!r}"
    )
    err = payload["error"]
    assert isinstance(err["code"], str) and err["code"]
    assert isinstance(err["message"], str) and err["message"]
    assert err["trace_id"] == trace_header


def _assert_valid_sse_stream(body: str) -> None:
    blocks = [b for b in body.strip().split("\n\n") if b.strip()]
    assert blocks, "Expected non-empty SSE event stream"
    event_names: list[str] = []
    for block in blocks:
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[len("event: ") :].strip()
            elif line.startswith("data: "):
                data_lines.append(line[len("data: ") :])
        assert event_name in _KNOWN_SSE_EVENTS, f"Unexpected SSE event: {event_name!r}"
        assert data_lines, f"Missing data payload for SSE event {event_name!r}"
        parsed = json.loads("\n".join(data_lines))
        assert isinstance(parsed, dict), f"Expected JSON object in SSE event {event_name!r}"
        event_names.append(event_name)
    assert event_names[-1] == "done", f"SSE stream did not end with done: {event_names}"


def _run_unauthenticated_operation(operation: schemathesis.APIOperation) -> None:
    op_path = operation.path

    @given(case=operation.as_strategy())
    @settings(
        max_examples=_MAX_EXAMPLES,
        deadline=None,
        database=None,
        derandomize=True,
        suppress_health_check=[HealthCheck.too_slow],
    )
    def run_case(case: schemathesis.Case) -> None:
        _strip_header_ci(case, "Authorization")
        response = case.call_and_validate(checks=_STRICT_CHECKS)
        assert response.status_code < 500
        if op_path not in _PUBLIC_PATHS:
            assert response.status_code in {401, 403, 422}, (
                f"Unauthenticated {case.method} {op_path} returned {response.status_code}: "
                f"{response.text}"
            )
            _assert_uniform_error_envelope(response)
        elif response.status_code >= 400:
            _assert_uniform_error_envelope(response)

    run_case()


def _run_authenticated_operation(
    operation: schemathesis.APIOperation,
    auth_value: str | None,
) -> None:
    op_path = operation.path

    @given(case=operation.as_strategy())
    @settings(
        max_examples=_MAX_EXAMPLES,
        deadline=None,
        database=None,
        derandomize=True,
        suppress_health_check=[HealthCheck.too_slow],
    )
    def run_case(case: schemathesis.Case) -> None:
        _strip_header_ci(case, "Authorization")
        headers = {"Authorization": auth_value} if auth_value is not None else None
        response = case.call_and_validate(headers=headers, checks=_STRICT_CHECKS)
        assert response.status_code < 500
        if op_path == "/v1/conversations/{conversation_id}/messages" and (
            response.status_code == 200
        ):
            content_type = _get_header(response, "content-type") or ""
            assert "text/event-stream" in content_type
        if response.status_code >= 400:
            _assert_uniform_error_envelope(response)

    run_case()


SchemathesisEnv = tuple[FastAPI, schemathesis.schemas.BaseSchema, LocalJwtAuthority]


@pytest.fixture()
def schemathesis_env() -> Generator[SchemathesisEnv, None, None]:
    app, authority = _build_test_app()
    schema = schemathesis.openapi.from_asgi("/openapi.json", app=app)
    yield app, schema, authority


def test_openapi_document_declares_all_paths_and_sse(
    schemathesis_env: SchemathesisEnv,
) -> None:
    app, _, _ = schemathesis_env
    with TestClient(app) as client:
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        spec = resp.json()

    assert isinstance(spec.get("openapi"), str)
    assert spec["openapi"].startswith("3.")
    paths = set(spec.get("paths", {}).keys())
    assert paths == _EXPECTED_PATHS

    msg_post = spec["paths"]["/v1/conversations/{conversation_id}/messages"]["post"]
    content_types = msg_post["responses"]["200"]["content"]
    assert "text/event-stream" in content_types


def test_schemathesis_unauthenticated_all_operations(
    schemathesis_env: SchemathesisEnv,
) -> None:
    _, schema, _ = schemathesis_env
    operations = [op.ok() for op in schema.get_all_operations() if op.ok() is not None]
    assert len(operations) == len(_EXPECTED_PATHS)

    for operation in operations:
        assert operation is not None
        _run_unauthenticated_operation(operation)


def test_schemathesis_authenticated_all_operations(
    schemathesis_env: SchemathesisEnv,
) -> None:
    _, schema, authority = schemathesis_env
    operations = [op.ok() for op in schema.get_all_operations() if op.ok() is not None]
    assert len(operations) == len(_EXPECTED_PATHS)

    for operation in operations:
        assert operation is not None
        auth_value = _token_for_operation(authority, operation.path)
        _run_authenticated_operation(operation, auth_value)


def test_schemathesis_authenticated_sse_message_stream(
    schemathesis_env: SchemathesisEnv,
) -> None:
    app, schema, authority = schemathesis_env
    customer_auth = _auth_header(authority, role="customer", customer_id="cust_001")

    with TestClient(app) as client:
        created = client.post(
            "/v1/conversations",
            headers={
                "Authorization": customer_auth,
                "Idempotency-Key": "schema-sse-conv-1",
            },
        )
        assert created.status_code == 201
        conv_id = created.json()["id"]

    operation = schema["/v1/conversations/{conversation_id}/messages"]["POST"]
    counter = 0

    @given(
        case=operation.as_strategy(
            path_parameters={"conversation_id": conv_id},
        )
    )
    @settings(
        max_examples=_MAX_EXAMPLES,
        deadline=None,
        database=None,
        derandomize=True,
        suppress_health_check=[HealthCheck.too_slow],
    )
    def run_sse_case(case: schemathesis.Case) -> None:
        nonlocal counter
        counter += 1
        _strip_header_ci(case, "Authorization")
        _strip_header_ci(case, "Idempotency-Key")
        headers = {
            "Authorization": customer_auth,
            "Idempotency-Key": f"schema-sse-msg-{counter}",
        }
        # OpenAPI 3.1 lacks SSE itemSchema; Schemathesis 4.x validates each parsed
        # {event, data} dict against schema {"type": "string"} (ST108). Run full
        # base checks on all responses, response_schema_conformance on JSON errors,
        # and explicit frame-level validation on 200 text/event-stream responses.
        response = case.call_and_validate(headers=headers, checks=_BASE_CHECKS)
        assert response.status_code in {200, 400, 422}
        if response.status_code == 200:
            content_type = _get_header(response, "content-type") or ""
            assert "text/event-stream" in content_type
            assert _get_header(response, "X-Trace-Id")
            _assert_valid_sse_stream(response.text)
        else:
            case.validate_response(
                response,
                headers=headers,
                checks=(schemathesis.checks.response_schema_conformance,),
            )
            _assert_uniform_error_envelope(response)

    run_sse_case()
