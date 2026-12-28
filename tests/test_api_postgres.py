"""End-to-end ResolveDesk API integration tests against real Postgres 17 + pgvector."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from resolvedesk_api.app import ApiSettings, create_app
from resolvedesk_bank import (
    Account,
    ApiIdempotencyRecord,
    ConversationRecord,
    HandoverRecord,
    Transaction,
    create_bank_engine,
    create_session_factory,
    get_daily_usage,
    list_disputes,
    list_messages,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "packages" / "bank" / "alembic.ini"


def _alembic_config(database_url: str) -> Config:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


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


def _mint_auth_header(
    client: TestClient,
    *,
    role: str,
    customer_id: str | None = None,
    actor_id: str | None = None,
) -> dict[str, str]:
    body: dict[str, Any] = {"role": role}
    if customer_id is not None:
        body["customer_id"] = customer_id
    if actor_id is not None:
        body["actor_id"] = actor_id
    resp = client.post("/v1/dev/token", json=body)
    assert resp.status_code == 200
    data = resp.json()
    assert data["token_type"] == "bearer"  # noqa: S105
    assert data["role"] == role
    return {"Authorization": f"Bearer {data['access_token']}"}


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:1.0.0-pg17") as container:
        raw_url = container.get_connection_url()
        psycopg_url = (
            make_url(raw_url)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )
        command.upgrade(_alembic_config(psycopg_url), "head")
        yield psycopg_url


@pytest.mark.postgres
def test_api_end_to_end_postgres(postgres_url: str) -> None:
    engine = create_bank_engine(postgres_url)
    session_factory = create_session_factory(engine)
    with session_factory() as seed_session:
        seed_synthetic_bank(seed_session)

    app = create_app(
        ApiSettings(
            database_url=postgres_url,
            enable_local_auth=True,
            model_mode="demo",
            max_daily_requests=10,
        ),
        session_factory=session_factory,
    )

    verify_engine = create_bank_engine(postgres_url)
    verify_factory = create_session_factory(verify_engine)

    try:
        with TestClient(app) as client:
            # 1. Health and readiness probes.
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
            assert health.headers.get("X-Trace-Id")

            ready = client.get("/ready")
            assert ready.status_code == 200
            assert ready.json() == {"status": "ready", "database": "ok"}
            assert ready.headers.get("X-Trace-Id")

            # 2. Mint RS256 tokens via /v1/dev/token.
            maya_headers = _mint_auth_header(client, role="customer", customer_id="cust_001")
            omar_headers = _mint_auth_header(client, role="customer", customer_id="cust_002")
            staff_headers = _mint_auth_header(client, role="staff", actor_id="staff_pg_001")
            manager_headers = _mint_auth_header(client, role="manager", actor_id="mgr_pg_001")

            # 3. Success story: create conversation -> SSE dispute -> confirm -> verify in Postgres.
            conv_resp = client.post(
                "/v1/conversations",
                headers={**maya_headers, "Idempotency-Key": "pg-conv-maya-1"},
            )
            assert conv_resp.status_code == 201
            conv = conv_resp.json()
            conv_id = conv["id"]
            case_id = conv["case_id"]

            # Daily request #1
            dispute_msg = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya_headers, "Idempotency-Key": "pg-msg-dispute-1"},
                json={"content": "Please dispute the unauthorized charge txn_002."},
            )
            assert dispute_msg.status_code == 200
            assert "text/event-stream" in dispute_msg.headers["content-type"]
            assert dispute_msg.headers.get("X-Trace-Id")

            dispute_events = _parse_sse_events(dispute_msg.text)
            assert [name for name, _ in dispute_events] == [
                "delta",
                "confirmation_required",
                "done",
            ]
            confirmation_id = dispute_events[1][1]["confirmation_id"]
            assert dispute_events[1][1]["tool"] == "file_dispute"
            assert dispute_events[1][1]["arguments"]["transaction_id"] == "txn_002"

            detail = client.get(f"/v1/conversations/{conv_id}", headers=maya_headers)
            assert detail.status_code == 200
            detail_json = detail.json()
            assert detail_json["pending_confirmation"]["confirmation_id"] == confirmation_id
            assert len(detail_json["messages"]) == 2

            # 4. Cross-customer isolation before confirmation is answered.
            _assert_error_envelope(
                client.get(f"/v1/conversations/{conv_id}", headers=omar_headers),
                404,
                "not_found",
            )
            _assert_error_envelope(
                client.post(
                    f"/v1/conversations/{conv_id}/messages",
                    headers={**omar_headers, "Idempotency-Key": "pg-msg-omar-probe"},
                    json={"content": "Show me Maya's conversation."},
                ),
                404,
                "not_found",
            )
            _assert_error_envelope(
                client.post(
                    f"/v1/confirmations/{confirmation_id}",
                    headers={**omar_headers, "Idempotency-Key": "pg-conf-omar-probe"},
                    json={"answer": "accepted"},
                ),
                404,
                "not_found",
            )

            # Confirm dispute as Maya.
            confirmed = client.post(
                f"/v1/confirmations/{confirmation_id}",
                headers={**maya_headers, "Idempotency-Key": "pg-conf-maya-1"},
                json={"answer": "accepted"},
            )
            assert confirmed.status_code == 200
            conf_body = confirmed.json()
            assert conf_body["status"] == "executed"
            assert conf_body["executed"] is True
            assert conf_body["gate_result"] == "allow"
            ref_number = conf_body["result"]["reference_number"]
            assert isinstance(ref_number, str) and ref_number.startswith("DSP-")

            # Verify dispute persisted from a brand-new engine/session.
            with verify_factory() as session:
                conv_row = session.get(ConversationRecord, conv_id)
                assert conv_row is not None
                disputes = list_disputes(session, customer_id="cust_001")
                matching = [d for d in disputes if d.transaction_id == "txn_002"]
                assert len(matching) == 1
                assert matching[0].reference_number == ref_number
                txn = session.get(Transaction, "txn_002")
                assert txn is not None and txn.status == "disputed"
                assert session.get(ApiIdempotencyRecord, "pg-conf-maya-1") is not None
                acct_before = session.get(Account, "acct_001")
                assert acct_before is not None
                balance_before = acct_before.balance_minor

            # 5. Blocked action: $250 fee refund -> action_blocked, zero balance change.
            # Daily request #2
            blocked_msg = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya_headers, "Idempotency-Key": "pg-refund-1"},
                json={"content": "Please refund a $250 fee to acct_001."},
            )
            assert blocked_msg.status_code == 200
            blocked_events = _parse_sse_events(blocked_msg.text)
            assert [name for name, _ in blocked_events] == ["delta", "action_blocked", "done"]
            assert blocked_events[1][1]["reason_code"] == "amount_exceeds_limit"

            with verify_factory() as session:
                acct_after = session.get(Account, "acct_001")
                assert acct_after is not None
                assert acct_after.balance_minor == balance_before

            # 6. Handover + cursor pagination + staff decision + manager audit inspection.
            # Daily request #3
            hov_msg = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya_headers, "Idempotency-Key": "pg-msg-handover-maya"},
                json={"content": "I want to speak to a human specialist please."},
            )
            assert hov_msg.status_code == 200
            hov_events = _parse_sse_events(hov_msg.text)
            assert [name for name, _ in hov_events] == ["delta", "handover", "done"]
            assert hov_events[2][1]["status"] == "handed_over"
            maya_handover_id = hov_events[1][1]["handover_id"]

            with verify_factory() as session:
                conv_row = session.get(ConversationRecord, conv_id)
                assert conv_row is not None and conv_row.status == "handed_over"

            # Create a second handover for Omar so cursor pagination spans two pages.
            omar_conv_id = client.post(
                "/v1/conversations",
                headers={**omar_headers, "Idempotency-Key": "pg-conv-omar-1"},
            ).json()["id"]
            # Daily request #4
            omar_hov_msg = client.post(
                f"/v1/conversations/{omar_conv_id}/messages",
                headers={**omar_headers, "Idempotency-Key": "pg-msg-handover-omar"},
                json={"content": "Please transfer me to a human specialist."},
            )
            assert omar_hov_msg.status_code == 200
            omar_hov_events = _parse_sse_events(omar_hov_msg.text)
            assert [name for name, _ in omar_hov_events] == ["delta", "handover", "done"]
            omar_handover_id = omar_hov_events[1][1]["handover_id"]

            # Staff paginates pending handovers using cursor pagination.
            page1 = client.get("/v1/handovers?pending_only=true&limit=1", headers=staff_headers)
            assert page1.status_code == 200
            p1_body = page1.json()
            assert len(p1_body["items"]) == 1
            next_cursor = p1_body["next_cursor"]
            assert next_cursor is not None

            page2 = client.get(
                f"/v1/handovers?pending_only=true&limit=1&cursor={next_cursor}",
                headers=staff_headers,
            )
            assert page2.status_code == 200
            p2_body = page2.json()
            assert len(p2_body["items"]) == 1
            assert p2_body["next_cursor"] is None
            assert {p1_body["items"][0]["id"], p2_body["items"][0]["id"]} == {
                maya_handover_id,
                omar_handover_id,
            }

            # Staff approves Maya's handover.
            decision = client.post(
                f"/v1/handovers/{maya_handover_id}/decision",
                headers={**staff_headers, "Idempotency-Key": "pg-dec-maya-1"},
                json={"decision": "approved", "note": "Approved after manual review."},
            )
            assert decision.status_code == 200
            dec_body = decision.json()
            assert dec_body["decision"] == "approved"
            assert dec_body["assigned_to"] == "staff_pg_001"

            with verify_factory() as session:
                hov_row = session.get(HandoverRecord, maya_handover_id)
                assert hov_row is not None
                assert hov_row.decision == "approved"
                assert hov_row.assigned_to == "staff_pg_001"
                assert len(list_messages(session, conversation_id=conv_id)) >= 6

            # Manager inspects audit entries for Maya's case.
            audit_resp = client.get(f"/v1/audit?case_id={case_id}", headers=manager_headers)
            assert audit_resp.status_code == 200
            audit_items = audit_resp.json()["items"]
            dispute_audits = [
                item
                for item in audit_items
                if item["tool"] == "file_dispute" and item["execution_status"] == "executed"
            ]
            blocked_audits = [
                item
                for item in audit_items
                if item["tool"] == "issue_fee_refund"
                and item["gate_result"] == "block"
                and item["reason_code"] == "amount_exceeds_limit"
            ]
            assert len(dispute_audits) >= 1
            assert len(blocked_audits) >= 1

            # 7. Exhaust remaining daily requests up to max_daily_requests=10, then expect 429.
            limit_conv_id = client.post(
                "/v1/conversations",
                headers={**maya_headers, "Idempotency-Key": "pg-conv-limit"},
            ).json()["id"]
            # We already made 4 successful message turns (#1..#4); send #5..#10.
            for req_num in range(5, 11):
                ok_resp = client.post(
                    f"/v1/conversations/{limit_conv_id}/messages",
                    headers={**maya_headers, "Idempotency-Key": f"pg-msg-limit-{req_num}"},
                    json={"content": f"Hello, status check number {req_num}."},
                )
                assert ok_resp.status_code == 200

            with verify_factory() as session:
                _, request_count = get_daily_usage(session)
                assert request_count == 10

            limited_resp = client.post(
                f"/v1/conversations/{limit_conv_id}/messages",
                headers={**maya_headers, "Idempotency-Key": "pg-msg-limit-11"},
                json={"content": "One request over the daily limit."},
            )
            _assert_error_envelope(limited_resp, 429, "daily_spend_limit_reached")
    finally:
        verify_engine.dispose()
        engine.dispose()
