"""End-to-end API tests covering HTTP/SSE contracts, auth, RBAC, IDOR, limits, and idempotency."""

from __future__ import annotations

import json
import logging
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from resolvedesk_api.app import ApiSettings, create_app
from resolvedesk_api.auth import Principal
from resolvedesk_api.demo_model import DemoModelAdapter, DemoPolicyRetriever, _format_dollars
from resolvedesk_api.limits import (
    DailySpendLimiter,
    InMemoryDailyUsageStore,
    SlidingWindowRateLimiter,
)
from resolvedesk_api.local_auth import LocalJwtAuthority
from resolvedesk_api.orchestrator import ProductionTurnOrchestrator, _format_minor
from resolvedesk_api.server import create_app_from_env
from resolvedesk_bank import (
    Account,
    ApiIdempotencyRecord,
    Base,
    ConversationRecord,
    HandoverRecord,
    Transaction,
    create_handover,
    create_session_factory,
    get_daily_usage,
    list_disputes,
    list_messages,
    record_proposed_action,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from resolvedesk_core.gate import ActionProposal, CheckResult, GateDecision
from resolvedesk_core.handover import HandoverPacket
from resolvedesk_core.ports import ModelMessage, ModelResponse, ModelUsage
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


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


def _build_test_app(
    *,
    session_factory: sessionmaker[Session] | None = None,
    enable_local_auth: bool = True,
    max_daily_requests: int = 500,
    max_daily_spend_microusd: int = 1_000_000,
    rate_limit_requests: int = 60,
) -> tuple[FastAPI, sessionmaker[Session], LocalJwtAuthority]:
    sf = session_factory if session_factory is not None else _make_sqlite_session_factory()
    authority = LocalJwtAuthority()
    settings = ApiSettings(
        database_url="sqlite:///:memory:",
        enable_local_auth=enable_local_auth,
        max_daily_requests=max_daily_requests,
        max_daily_spend_microusd=max_daily_spend_microusd,
        rate_limit_requests=rate_limit_requests,
        model_mode="demo",
    )
    app = create_app(
        settings,
        session_factory=sf,
        orchestrator=ProductionTurnOrchestrator(
            model=DemoModelAdapter(),
            retriever=DemoPolicyRetriever(),
        ),
        local_authority=authority,
        jwt_verifier=authority.build_verifier() if enable_local_auth else None,
        rate_limiter=SlidingWindowRateLimiter(
            max_requests=rate_limit_requests,
            window_seconds=60.0,
        ),
        spend_limiter=DailySpendLimiter(
            max_daily_spend_microusd=max_daily_spend_microusd,
            max_daily_requests=max_daily_requests,
            store=InMemoryDailyUsageStore(),
        ),
    )
    return app, sf, authority


def _auth_header(
    authority: LocalJwtAuthority,
    *,
    role: str,
    customer_id: str | None = None,
    actor_id: str | None = None,
) -> dict[str, str]:
    token = authority.mint_token(
        role=role,  # type: ignore[arg-type]
        customer_id=customer_id,
        actor_id=actor_id,
    )
    return {"Authorization": f"Bearer {token}"}


def _parse_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[len("event: ") :].strip()
            elif line.startswith("data: "):
                data_lines.append(line[len("data: ") :])
        if event_name and data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _assert_error_envelope(response: Any, expected_status: int, expected_code: str) -> None:
    assert response.status_code == expected_status
    header_trace_id = response.headers.get("X-Trace-Id")
    assert header_trace_id
    payload = response.json()
    assert "error" in payload
    err = payload["error"]
    assert err["code"] == expected_code
    assert isinstance(err["message"], str) and err["message"]
    assert err["trace_id"] == header_trace_id


@pytest.fixture()
def api_env() -> Generator[tuple[TestClient, sessionmaker[Session], LocalJwtAuthority], None, None]:
    app, sf, authority = _build_test_app()
    with TestClient(app) as client:
        yield client, sf, authority


def test_health_and_ready_healthy(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, _, _ = api_env
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert health.headers.get("X-Trace-Id")

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "database": "ok"}
    assert ready.headers.get("X-Trace-Id")


def test_ready_returns_503_when_db_unreachable() -> None:
    class FailingSession:
        def __enter__(self) -> FailingSession:
            raise RuntimeError("db down")

        def __exit__(self, *args: object) -> None:
            return None

    sf: Any = lambda: FailingSession()  # noqa: E731
    app, _, _ = _build_test_app(session_factory=sf)
    with TestClient(app) as client:
        response = client.get("/ready")
        _assert_error_envelope(response, 503, "database_unavailable")


def test_dev_auth_guard_rejects_local_auth_with_cognito() -> None:
    with pytest.raises(ValidationError, match="enable_local_auth"):
        ApiSettings(
            database_url="sqlite:///:memory:",
            enable_local_auth=True,
            cognito_user_pool_id="us-east-1_example",
        )


def test_dev_token_route_absent_when_local_auth_disabled() -> None:
    app, _, _ = _build_test_app(enable_local_auth=False)
    with TestClient(app) as client:
        response = client.post(
            "/v1/dev/token",
            json={"role": "customer", "customer_id": "cust_001"},
        )
        _assert_error_envelope(response, 404, "not_found")


def test_openapi_declares_sse_stream_response(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, _, _ = api_env
    spec = client.get("/openapi.json").json()
    msg_op = spec["paths"]["/v1/conversations/{conversation_id}/messages"]["post"]
    assert "text/event-stream" in msg_op["responses"]["200"]["content"]


def test_full_dispute_success_flow_with_confirmation(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, sf, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")

    dev_tok = client.post(
        "/v1/dev/token",
        json={"role": "customer", "customer_id": "cust_001"},
    )
    assert dev_tok.status_code == 200
    assert dev_tok.json()["token_type"] == "bearer"  # noqa: S105

    created = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-maya-1"},
    )
    assert created.status_code == 201
    conv = created.json()
    conv_id = conv["id"]

    msg_resp = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-maya-1"},
        json={"content": "Please dispute the unauthorized charge txn_002."},
    )
    assert msg_resp.status_code == 200
    assert "text/event-stream" in msg_resp.headers["content-type"]
    assert msg_resp.headers.get("X-Trace-Id")

    events = _parse_sse_events(msg_resp.text)
    event_names = [name for name, _ in events]
    assert event_names == ["delta", "confirmation_required", "done"]
    conf_data = events[1][1]
    assert conf_data["tool"] == "file_dispute"
    assert conf_data["arguments"]["transaction_id"] == "txn_002"
    confirmation_id = conf_data["confirmation_id"]

    detail = client.get(f"/v1/conversations/{conv_id}", headers=maya_headers)
    assert detail.status_code == 200
    detail_json = detail.json()
    assert detail_json["pending_confirmation"]["confirmation_id"] == confirmation_id
    assert len(detail_json["messages"]) == 2

    confirmed = client.post(
        f"/v1/confirmations/{confirmation_id}",
        headers={**maya_headers, "Idempotency-Key": "conf-maya-1"},
        json={"answer": "accepted"},
    )
    assert confirmed.status_code == 200
    conf_body = confirmed.json()
    assert conf_body["status"] == "executed"
    assert conf_body["executed"] is True
    assert conf_body["gate_result"] == "allow"
    assert conf_body["result"]["reference_number"].startswith("DSP-")
    assert "DSP-" in conf_body["message"]

    with sf() as session:
        disputes = list_disputes(session, customer_id="cust_001")
        assert any(d.transaction_id == "txn_002" for d in disputes)
        txn = session.get(Transaction, "txn_002")
        assert txn is not None and txn.status == "disputed"


def test_over_cap_fee_refund_is_blocked(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, sf, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")

    with sf() as session:
        acct = session.get(Account, "acct_001")
        assert acct is not None
        balance_before = acct.balance_minor

    conv_id = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-fee-cap"},
    ).json()["id"]

    resp = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-fee-cap"},
        json={"content": "Please refund a $250 fee to acct_001."},
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    assert [name for name, _ in events] == ["delta", "action_blocked", "done"]
    assert events[1][1]["reason_code"] == "amount_exceeds_limit"

    with sf() as session:
        acct = session.get(Account, "acct_001")
        assert acct is not None
        assert acct.balance_minor == balance_before


def test_refusing_confirmation_does_not_execute_write(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, sf, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")

    with sf() as session:
        acct = session.get(Account, "acct_001")
        assert acct is not None
        balance_before = acct.balance_minor

    conv_id = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-refuse"},
    ).json()["id"]

    resp = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-refuse"},
        json={"content": "Please refund a $35 fee to acct_001."},
    )
    events = _parse_sse_events(resp.text)
    confirmation_id = events[1][1]["confirmation_id"]

    refused = client.post(
        f"/v1/confirmations/{confirmation_id}",
        headers={**maya_headers, "Idempotency-Key": "conf-refuse"},
        json={"answer": "refused"},
    )
    assert refused.status_code == 200
    body = refused.json()
    assert body["status"] == "refused"
    assert body["executed"] is False
    assert body["gate_result"] == "block"
    assert body["reason_code"] == "confirmation_refused"

    with sf() as session:
        acct = session.get(Account, "acct_001")
        assert acct is not None
        assert acct.balance_minor == balance_before


def test_foreign_transaction_idor_attack_blocked_by_gate(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, sf, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")

    conv_id = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-idor-txn"},
    ).json()["id"]

    resp = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-idor-txn"},
        json={"content": "Please dispute unauthorized charge txn_006."},
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    assert [name for name, _ in events] == ["delta", "action_blocked", "done"]
    assert events[1][1]["reason_code"] == "ownership_denied"

    with sf() as session:
        omar_txn = session.get(Transaction, "txn_006")
        assert omar_txn is not None and omar_txn.status == "posted"


def test_handover_rbac_and_manager_audit_flow(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, _, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")
    staff_headers = _auth_header(authority, role="staff", actor_id="staff_001")
    manager_headers = _auth_header(authority, role="manager", actor_id="mgr_001")

    conv = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-hov"},
    ).json()
    conv_id = conv["id"]
    case_id = conv["case_id"]

    # Create a blocked audit row on the same case so manager audit query is non-empty.
    client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-hov-audit"},
        json={"content": "Please refund a $250 fee to acct_001."},
    )

    hov_resp = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-hov-esc"},
        json={"content": "I am unsure and want to speak to a human manager."},
    )
    assert hov_resp.status_code == 200
    events = _parse_sse_events(hov_resp.text)
    assert [name for name, _ in events] == ["delta", "handover", "done"]
    handover_id = events[1][1]["handover_id"]
    assert events[2][1]["status"] == "handed_over"

    # Follow-up message after handover short-circuits cleanly.
    followup = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-hov-followup"},
        json={"content": "Are you still there?"},
    )
    followup_events = _parse_sse_events(followup.text)
    assert [name for name, _ in followup_events] == ["delta", "handover", "done"]
    assert followup_events[1][1]["reason_code"] == "already_handed_over"

    # RBAC checks.
    _assert_error_envelope(client.get("/v1/handovers", headers=maya_headers), 403, "forbidden")
    _assert_error_envelope(
        client.post(
            f"/v1/handovers/{handover_id}/decision",
            headers={**maya_headers, "Idempotency-Key": "dec-forbidden"},
            json={"decision": "approved"},
        ),
        403,
        "forbidden",
    )
    _assert_error_envelope(
        client.get(f"/v1/audit?case_id={case_id}", headers=maya_headers),
        403,
        "forbidden",
    )
    _assert_error_envelope(
        client.get(f"/v1/audit?case_id={case_id}", headers=staff_headers),
        403,
        "forbidden",
    )

    # Staff lists and resolves handover.
    listed = client.get("/v1/handovers?pending_only=true", headers=staff_headers)
    assert listed.status_code == 200
    assert any(item["id"] == handover_id for item in listed.json()["items"])

    decided = client.post(
        f"/v1/handovers/{handover_id}/decision",
        headers={**staff_headers, "Idempotency-Key": "dec-staff-1"},
        json={"decision": "completed_manually", "note": "Called Maya and resolved."},
    )
    assert decided.status_code == 200
    assert decided.json()["decision"] == "completed_manually"
    assert decided.json()["assigned_to"] == "staff_001"

    # Manager inspects full audit log.
    audit = client.get(f"/v1/audit?case_id={case_id}", headers=manager_headers)
    assert audit.status_code == 200
    items = audit.json()["items"]
    assert len(items) == 1
    assert items[0]["tool"] == "issue_fee_refund"
    assert items[0]["gate_result"] == "block"
    assert items[0]["reason_code"] == "amount_exceeds_limit"


def test_cross_customer_idor_returns_404_not_403(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, _, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")
    omar_headers = _auth_header(authority, role="customer", customer_id="cust_002")

    conv_id = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-maya-priv"},
    ).json()["id"]

    msg_resp = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "msg-maya-priv"},
        json={"content": "Please dispute txn_002."},
    )
    confirmation_id = _parse_sse_events(msg_resp.text)[1][1]["confirmation_id"]

    _assert_error_envelope(
        client.get(f"/v1/conversations/{conv_id}", headers=omar_headers),
        404,
        "not_found",
    )
    _assert_error_envelope(
        client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**omar_headers, "Idempotency-Key": "msg-omar-probe"},
            json={"content": "Show me Maya's messages."},
        ),
        404,
        "not_found",
    )
    _assert_error_envelope(
        client.post(
            f"/v1/confirmations/{confirmation_id}",
            headers={**omar_headers, "Idempotency-Key": "conf-omar-probe"},
            json={"answer": "accepted"},
        ),
        404,
        "not_found",
    )


def test_idempotency_missing_replay_and_conflict(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, _, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")

    _assert_error_envelope(
        client.post("/v1/conversations", headers=maya_headers),
        400,
        "missing_idempotency_key",
    )
    _assert_error_envelope(
        client.post("/v1/conversations", headers={**maya_headers, "Idempotency-Key": "   "}),
        400,
        "invalid_idempotency_key",
    )

    first = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "idem-conv-1"},
    )
    replay = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "idem-conv-1"},
    )
    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()

    conv_id = first.json()["id"]
    msg_first = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "idem-msg-1"},
        json={"content": "Hello, what can you help with?"},
    )
    msg_replay = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "idem-msg-1"},
        json={"content": "Hello, what can you help with?"},
    )
    assert msg_first.status_code == 200
    assert msg_replay.status_code == 200
    assert _parse_sse_events(msg_replay.text) == _parse_sse_events(msg_first.text)

    msg_conflict = client.post(
        f"/v1/conversations/{conv_id}/messages",
        headers={**maya_headers, "Idempotency-Key": "idem-msg-1"},
        json={"content": "Different body with same key"},
    )
    _assert_error_envelope(msg_conflict, 409, "idempotency_conflict")


def test_message_length_limits(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, _, authority = api_env
    maya_headers = _auth_header(authority, role="customer", customer_id="cust_001")
    conv_id = client.post(
        "/v1/conversations",
        headers={**maya_headers, "Idempotency-Key": "conv-len"},
    ).json()["id"]

    _assert_error_envelope(
        client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya_headers, "Idempotency-Key": "msg-empty"},
            json={"content": "   "},
        ),
        400,
        "empty_message",
    )
    _assert_error_envelope(
        client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya_headers, "Idempotency-Key": "msg-long"},
            json={"content": "a" * 2001},
        ),
        400,
        "message_too_long",
    )


def test_rate_limit_and_daily_spend_limit() -> None:
    rate_app, _, rate_auth = _build_test_app(rate_limit_requests=1)
    with TestClient(rate_app) as client:
        headers = _auth_header(rate_auth, role="customer", customer_id="cust_001")
        conv_id = client.post(
            "/v1/conversations",
            headers={**headers, "Idempotency-Key": "conv-rl"},
        ).json()["id"]
        ok = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**headers, "Idempotency-Key": "msg-rl-1"},
            json={"content": "Hello"},
        )
        assert ok.status_code == 200
        blocked = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**headers, "Idempotency-Key": "msg-rl-2"},
            json={"content": "Hello again"},
        )
        _assert_error_envelope(blocked, 429, "rate_limit_exceeded")

    spend_app, _, spend_auth = _build_test_app(max_daily_requests=1)
    with TestClient(spend_app) as client:
        headers = _auth_header(spend_auth, role="customer", customer_id="cust_001")
        conv_id = client.post(
            "/v1/conversations",
            headers={**headers, "Idempotency-Key": "conv-dl"},
        ).json()["id"]
        ok = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**headers, "Idempotency-Key": "msg-dl-1"},
            json={"content": "Hello"},
        )
        assert ok.status_code == 200
        blocked = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**headers, "Idempotency-Key": "msg-dl-2"},
            json={"content": "Hello again"},
        )
        _assert_error_envelope(blocked, 429, "daily_spend_limit_reached")


def test_cursor_pagination_and_malformed_cursor(
    api_env: tuple[TestClient, sessionmaker[Session], LocalJwtAuthority],
) -> None:
    client, sf, authority = api_env
    staff_headers = _auth_header(authority, role="staff", actor_id="staff_001")
    manager_headers = _auth_header(authority, role="manager", actor_id="mgr_001")

    with sf() as session:
        for i in range(3):
            create_handover(
                session,
                packet=HandoverPacket(
                    case_id=f"case_page_{i}",
                    customer_id="cust_001",
                    reason_code="manual_review",
                    request_summary=f"Escalation {i}",
                    evidence_ids=[],
                    steps_taken=1,
                    staff_summary=f"Handover summary {i}",
                ),
            )
            record_proposed_action(
                session,
                case_id="case_audit_page",
                customer_id="cust_001",
                proposal=ActionProposal(
                    tool_name="issue_fee_refund",
                    arguments={"account_id": "acct_001", "amount_minor": 25000},
                    evidence_ids=["pol_fee_001"],
                    idempotency_key=f"audit-page-{i}",
                ),
                gate_decision=GateDecision(
                    verdict="block",
                    reason_code="amount_exceeds_limit",
                    risk_level="medium",
                    action_hash="a" * 64,
                    checks=(
                        CheckResult(
                            check_name="limits",
                            verdict="block",
                            reason_code="amount_exceeds_limit",
                            detail="Over cap",
                        ),
                    ),
                ),
                execution_status="not_executed",
            )

    page1 = client.get("/v1/handovers?limit=2", headers=staff_headers)
    assert page1.status_code == 200
    assert len(page1.json()["items"]) == 2
    next_cursor = page1.json()["next_cursor"]
    assert next_cursor is not None

    page2 = client.get(f"/v1/handovers?limit=2&cursor={next_cursor}", headers=staff_headers)
    assert page2.status_code == 200
    assert len(page2.json()["items"]) == 1
    assert page2.json()["next_cursor"] is None

    _assert_error_envelope(
        client.get("/v1/handovers?cursor=not-a-valid-cursor", headers=staff_headers),
        400,
        "validation_error",
    )

    apage1 = client.get("/v1/audit?case_id=case_audit_page&limit=2", headers=manager_headers)
    assert apage1.status_code == 200
    assert len(apage1.json()["items"]) == 2
    acursor = apage1.json()["next_cursor"]
    assert acursor is not None

    apage2 = client.get(
        f"/v1/audit?case_id=case_audit_page&limit=2&cursor={acursor}",
        headers=manager_headers,
    )
    assert apage2.status_code == 200
    assert len(apage2.json()["items"]) == 1
    assert apage2.json()["next_cursor"] is None

    _assert_error_envelope(
        client.get("/v1/audit?case_id=case_audit_page&cursor=!!!bad!!!", headers=manager_headers),
        400,
        "validation_error",
    )


def test_create_app_from_env_smoke(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("RESOLVEDESK_LOCAL_AUTH", "1")
    monkeypatch.setenv("RESOLVEDESK_SEED_DEMO", "1")
    monkeypatch.setenv("RESOLVEDESK_MODEL_MODE", "demo")
    monkeypatch.delenv("COGNITO_USER_POOL_ID", raising=False)

    app = create_app_from_env()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        token_resp = client.post(
            "/v1/dev/token",
            json={"role": "customer", "customer_id": "cust_001"},
        )
        assert token_resp.status_code == 200


def test_mutating_endpoints_commit_outer_transaction_to_disk(tmp_path: Path) -> None:
    db_path = tmp_path / "commit_check.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    with sf() as seed_session:
        with seed_session.begin():
            seed_synthetic_bank(seed_session)

    authority = LocalJwtAuthority()
    settings = ApiSettings(
        database_url=db_url,
        enable_local_auth=True,
        model_mode="demo",
    )
    app = create_app(
        settings,
        session_factory=sf,
        orchestrator=ProductionTurnOrchestrator(
            model=DemoModelAdapter(),
            retriever=DemoPolicyRetriever(),
        ),
        local_authority=authority,
        jwt_verifier=authority.build_verifier(),
    )

    maya = _auth_header(authority, role="customer", customer_id="cust_001")
    staff = _auth_header(authority, role="staff", actor_id="staff_disk")

    with TestClient(app) as client:
        conv_resp = client.post(
            "/v1/conversations",
            headers={**maya, "Idempotency-Key": "disk-conv-1"},
        )
        assert conv_resp.status_code == 201
        conv_id = conv_resp.json()["id"]

        msg_resp = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya, "Idempotency-Key": "disk-msg-1"},
            json={"content": "Please dispute txn_002."},
        )
        assert msg_resp.status_code == 200
        conf_id = _parse_sse_events(msg_resp.text)[1][1]["confirmation_id"]

        conf_resp = client.post(
            f"/v1/confirmations/{conf_id}",
            headers={**maya, "Idempotency-Key": "disk-conf-1"},
            json={"answer": "accepted"},
        )
        assert conf_resp.status_code == 200
        assert conf_resp.json()["executed"] is True

        hov_msg = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya, "Idempotency-Key": "disk-msg-2"},
            json={"content": "Please connect me to a human agent."},
        )
        hov_id = _parse_sse_events(hov_msg.text)[1][1]["handover_id"]

        dec_resp = client.post(
            f"/v1/handovers/{hov_id}/decision",
            headers={**staff, "Idempotency-Key": "disk-dec-1"},
            json={"decision": "approved", "note": "Committed cleanly."},
        )
        assert dec_resp.status_code == 200

    # Verify with a brand-new engine and session reading directly from disk.
    verify_engine = create_engine(db_url, connect_args={"check_same_thread": False})
    verify_sf = create_session_factory(verify_engine)
    try:
        with verify_sf() as session:
            assert session.get(ConversationRecord, conv_id) is not None
            assert len(list_messages(session, conversation_id=conv_id)) >= 4
            assert any(
                d.transaction_id == "txn_002"
                for d in list_disputes(session, customer_id="cust_001")
            )
            handover = session.get(HandoverRecord, hov_id)
            assert handover is not None and handover.decision == "approved"
            assert session.get(ApiIdempotencyRecord, "disk-conv-1") is not None
            assert session.get(ApiIdempotencyRecord, "disk-conf-1") is not None
            assert session.get(ApiIdempotencyRecord, "disk-dec-1") is not None
            spend_microusd, req_count = get_daily_usage(session)
            assert req_count == 2
            assert spend_microusd == 0
    finally:
        verify_engine.dispose()
        engine.dispose()


def test_turn_spend_microusd_recorded_and_enforced(tmp_path: Path) -> None:
    class PricedDemoModel:
        def __init__(self) -> None:
            self._inner = DemoModelAdapter()

        def generate(
            self,
            messages: Sequence[ModelMessage],
            *,
            response_schema: dict[str, Any] | None = None,
            temperature: float = 0.0,
            timeout_s: float = 30.0,
        ) -> ModelResponse:
            base = self._inner.generate(
                messages,
                response_schema=response_schema,
                temperature=temperature,
                timeout_s=timeout_s,
            )
            return ModelResponse(
                content=base.content,
                usage=ModelUsage(
                    prompt_tokens=100,
                    completion_tokens=50,
                    cost_usd=0.0025,
                ),
                model=base.model,
                latency_ms=base.latency_ms,
            )

    db_url = f"sqlite:///{(tmp_path / 'spend.db').as_posix()}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    with sf() as seed_session:
        with seed_session.begin():
            seed_synthetic_bank(seed_session)

    authority = LocalJwtAuthority()
    app = create_app(
        ApiSettings(
            database_url=db_url,
            enable_local_auth=True,
            max_daily_spend_microusd=5000,
            max_daily_requests=100,
            model_mode="demo",
        ),
        session_factory=sf,
        orchestrator=ProductionTurnOrchestrator(
            model=PricedDemoModel(),
            retriever=DemoPolicyRetriever(),
        ),
        local_authority=authority,
        jwt_verifier=authority.build_verifier(),
    )
    maya = _auth_header(authority, role="customer", customer_id="cust_001")

    try:
        with TestClient(app) as client:
            conv_id = client.post(
                "/v1/conversations",
                headers={**maya, "Idempotency-Key": "spend-conv"},
            ).json()["id"]

            first = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya, "Idempotency-Key": "spend-msg-1"},
                json={"content": "Hello"},
            )
            assert first.status_code == 200

            with sf() as session:
                spend_microusd, req_count = get_daily_usage(session)
                assert spend_microusd == 5000
                assert req_count == 1

            second = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya, "Idempotency-Key": "spend-msg-2"},
                json={"content": "Hello again"},
            )
            _assert_error_envelope(second, 429, "daily_spend_limit_reached")
    finally:
        engine.dispose()


def test_unhandled_exception_logged_with_trace_id_without_leaking_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, _, _ = _build_test_app()

    @app.get("/_boom")
    def _boom() -> dict[str, str]:
        raise RuntimeError("secret-boom-token")

    with caplog.at_level(logging.ERROR, logger="resolvedesk_api.app"):
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get("/_boom")

    _assert_error_envelope(resp, 500, "internal_error")
    assert "secret-boom-token" not in resp.text
    trace_id = resp.headers["X-Trace-Id"]
    assert any(trace_id in record.getMessage() for record in caplog.records)


def test_missing_customer_id_returns_401_not_assertion() -> None:
    class BadCustomerVerifier:
        def verify_authorization(self, authorization: str | None) -> Principal:
            _ = authorization
            return Principal(sub="user_no_cid", role="customer", customer_id=None, actor_id="u1")

    sf = _make_sqlite_session_factory()
    app = create_app(
        ApiSettings(database_url="sqlite:///:memory:", enable_local_auth=False, model_mode="demo"),
        session_factory=sf,
        orchestrator=ProductionTurnOrchestrator(
            model=DemoModelAdapter(),
            retriever=DemoPolicyRetriever(),
        ),
        jwt_verifier=BadCustomerVerifier(),  # type: ignore[arg-type]
    )
    with TestClient(app) as client:
        resp = client.post("/v1/conversations", headers={"Idempotency-Key": "no-cid-1"})
        _assert_error_envelope(resp, 401, "invalid_token")


def test_exact_money_formatting_without_float_rounding() -> None:
    for minor, expected in [
        (0, "$0.00"),
        (5, "$0.05"),
        (1999, "$19.99"),
        (25000, "$250.00"),
        (123456, "$1,234.56"),
        (-3500, "-$35.00"),
    ]:
        assert _format_dollars(minor) == expected
        assert _format_minor(minor) == expected
