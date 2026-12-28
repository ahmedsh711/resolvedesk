"""Chaos, resilience, idempotency, and zero-PII tracing tests for the ResolveDesk API."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from resolvedesk_api import (
    ApiSettings,
    CaseTracer,
    CaseTraceRecord,
    DemoModelAdapter,
    DemoPolicyRetriever,
    InMemoryCaseTracer,
    LangfuseCaseTracer,
    ProductionTurnOrchestrator,
    create_app,
    create_tracer_from_env,
    mask_pii_payload,
    mask_pii_text,
)
from resolvedesk_api.local_auth import LocalJwtAuthority
from resolvedesk_api.orchestrator import _UsageTrackingModel
from resolvedesk_bank import (
    Base,
    ConversationRecord,
    HandoverRecord,
    NotFoundError,
    create_session_factory,
    list_disputes,
    list_handovers,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from resolvedesk_core.ports import ModelMessage, ModelResponse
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


class _FailingModel:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.calls = 0

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        _ = (messages, response_schema, temperature, timeout_s)
        self.calls += 1
        raise self._exc


class _FailingTracer:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.calls = 0

    def record_case_turn(
        self,
        record: CaseTraceRecord,
        *,
        known_names: Sequence[str] = (),
        known_emails: Sequence[str] = (),
    ) -> None:
        _ = (record, known_names, known_emails)
        self.calls += 1
        raise self._exc

    def flush(self) -> None:
        return None


def _build_app(
    *,
    session_factory: sessionmaker[Session] | None = None,
    orchestrator: ProductionTurnOrchestrator | None = None,
    tracer: CaseTracer | None = None,
) -> tuple[FastAPI, sessionmaker[Session], LocalJwtAuthority]:
    sf = session_factory if session_factory is not None else _make_sqlite_session_factory()
    authority = LocalJwtAuthority()
    settings = ApiSettings(
        database_url="sqlite:///:memory:",
        enable_local_auth=True,
        model_mode="demo",
    )
    app = create_app(
        settings,
        session_factory=sf,
        orchestrator=orchestrator,
        local_authority=authority,
        jwt_verifier=authority.build_verifier(),
        tracer=tracer,
    )
    return app, sf, authority


def test_public_tracing_and_masking_exports() -> None:
    assert CaseTraceRecord is not None
    assert CaseTracer is not None
    assert InMemoryCaseTracer is not None
    assert LangfuseCaseTracer is not None
    assert callable(create_tracer_from_env)
    assert callable(mask_pii_text)
    assert callable(mask_pii_payload)


@pytest.mark.parametrize(
    ("exc_factory", "expected_type_name", "secret_fragment"),
    [
        (
            lambda: TimeoutError("timed out calling key=secret-timeout-key"),
            "TimeoutError",
            "secret-timeout-key",
        ),
        (
            lambda: ConnectionError("refused for maya.carter@example.bank"),
            "ConnectionError",
            "maya.carter@example.bank",
        ),
        (
            lambda: RuntimeError("provider down sk-live-secret-1234567890"),
            "RuntimeError",
            "sk-live-secret-1234567890",
        ),
    ],
)
def test_chaos_model_offline_hands_over_cleanly(
    caplog: pytest.LogCaptureFixture,
    exc_factory: Any,
    expected_type_name: str,
    secret_fragment: str,
) -> None:
    failing_model = _FailingModel(exc_factory())
    tracer = InMemoryCaseTracer()
    orchestrator = ProductionTurnOrchestrator(
        model=failing_model,
        retriever=DemoPolicyRetriever(),
        tracer=tracer,
    )
    app, sf, authority = _build_app(orchestrator=orchestrator)
    maya = _auth_header(authority, role="customer", customer_id="cust_001")

    with caplog.at_level(logging.WARNING, logger="resolvedesk_api.orchestrator"):
        with TestClient(app) as client:
            conv_id = client.post(
                "/v1/conversations",
                headers={**maya, "Idempotency-Key": f"chaos-conv-{expected_type_name}"},
            ).json()["id"]

            resp = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya, "Idempotency-Key": f"chaos-msg-1-{expected_type_name}"},
                json={"content": "Please check my account balance."},
            )
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            trace_id = resp.headers["X-Trace-Id"]

            events = _parse_sse_events(resp.text)
            assert [name for name, _ in events] == ["delta", "handover", "done"]
            handover_data = events[1][1]
            assert handover_data["reason_code"] == "model_unavailable"
            assert isinstance(handover_data["handover_id"], str) and handover_data["handover_id"]
            assert isinstance(handover_data["evidence_ids"], list)
            assert secret_fragment not in resp.text
            assert events[2][1]["status"] == "handed_over"

            assert failing_model.calls == 1

            # Subsequent messages must return handover notice without calling the model again.
            follow_up = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya, "Idempotency-Key": f"chaos-msg-2-{expected_type_name}"},
                json={"content": "Are you back online?"},
            )
            assert follow_up.status_code == 200
            follow_events = _parse_sse_events(follow_up.text)
            assert [name for name, _ in follow_events] == ["delta", "handover", "done"]
            assert follow_events[1][1]["reason_code"] == "already_handed_over"
            assert follow_events[2][1]["status"] == "handed_over"
            assert failing_model.calls == 1

    with sf() as session:
        conv = session.get(ConversationRecord, conv_id)
        assert conv is not None
        assert conv.status == "handed_over"
        handovers = list_handovers(session, pending_only=True)
        assert len(handovers) == 1
        assert handovers[0].id == handover_data["handover_id"]
        assert handovers[0].reason_code == "model_unavailable"
        assert secret_fragment not in handovers[0].summary
        record = session.get(HandoverRecord, handover_data["handover_id"])
        assert record is not None

    assert len(tracer.records) == 2
    first_trace = tracer.records[0]
    assert first_trace["trace_id"] == trace_id
    assert first_trace["handover"] is True
    assert first_trace["reason_code"] == "model_unavailable"
    assert first_trace["gate_verdict"] == "needs_human"
    assert first_trace["model_calls"] == 1
    assert first_trace["total_latency_ms"] >= 0
    assert secret_fragment not in json.dumps(first_trace)

    assert any(
        trace_id in rec.getMessage() and expected_type_name in rec.getMessage()
        for rec in caplog.records
    )
    for rec in caplog.records:
        assert secret_fragment not in rec.getMessage()


def test_usage_tracking_model_propagates_bank_and_validation_errors() -> None:
    class _Dummy(BaseModel):
        count: int

    bank_model = _UsageTrackingModel(_FailingModel(NotFoundError("missing")))
    with pytest.raises(NotFoundError, match="missing"):
        bank_model.generate([ModelMessage(role="user", content="hi")])

    validation_exc: PydanticValidationError | None = None
    try:
        _Dummy.model_validate({"count": "not-an-int"})
    except PydanticValidationError as exc:
        validation_exc = exc
    assert validation_exc is not None

    val_model = _UsageTrackingModel(_FailingModel(validation_exc))
    with pytest.raises(PydanticValidationError):
        val_model.generate([ModelMessage(role="user", content="hi")])


def test_chaos_db_down_health_ok_and_ready_503() -> None:
    class _FailingSession:
        def __enter__(self) -> _FailingSession:
            raise RuntimeError("database connection refused")

        def __exit__(self, *args: object) -> None:
            return None

    failing_sf: Any = lambda: _FailingSession()  # noqa: E731
    app, _, _ = _build_app(session_factory=failing_sf)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        assert health.headers.get("X-Trace-Id")

        ready = client.get("/ready")
        _assert_error_envelope(ready, 503, "database_unavailable")


def test_chaos_duplicate_and_conflicting_confirmation_writes() -> None:
    app, sf, authority = _build_app()
    maya = _auth_header(authority, role="customer", customer_id="cust_001")

    with TestClient(app) as client:
        conv_id = client.post(
            "/v1/conversations",
            headers={**maya, "Idempotency-Key": "idem-conv-1"},
        ).json()["id"]

        msg_resp = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya, "Idempotency-Key": "idem-msg-1"},
            json={"content": "Please dispute txn_002."},
        )
        assert msg_resp.status_code == 200
        events = _parse_sse_events(msg_resp.text)
        conf_id = events[1][1]["confirmation_id"]

        first = client.post(
            f"/v1/confirmations/{conf_id}",
            headers={**maya, "Idempotency-Key": "idem-conf-1"},
            json={"answer": "accepted"},
        )
        assert first.status_code == 200
        assert first.json()["executed"] is True

        replay = client.post(
            f"/v1/confirmations/{conf_id}",
            headers={**maya, "Idempotency-Key": "idem-conf-1"},
            json={"answer": "accepted"},
        )
        assert replay.status_code == 200
        assert replay.json() == first.json()

        conflict = client.post(
            f"/v1/confirmations/{conf_id}",
            headers={**maya, "Idempotency-Key": "idem-conf-1"},
            json={"answer": "refused"},
        )
        _assert_error_envelope(conflict, 409, "idempotency_conflict")

    with sf() as session:
        disputes = [
            d
            for d in list_disputes(session, customer_id="cust_001")
            if d.transaction_id == "txn_002"
        ]
        assert len(disputes) == 1


def test_zero_pii_in_traces_and_logs_via_create_app_tracer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracer = InMemoryCaseTracer()
    app, _, authority = _build_app(tracer=tracer)
    maya = _auth_header(authority, role="customer", customer_id="cust_001")
    message = (
        "My name is Maya Carter, email maya.carter@example.bank, "
        "card 4532 0151 1283 0366, SSN 123-45-6789, please dispute txn_002"
    )
    forbidden_pii = (
        "Maya Carter",
        "maya.carter@example.bank",
        "4532",
        "1283",
        "0366",
        "123-45-6789",
    )

    with caplog.at_level(logging.DEBUG):
        with TestClient(app) as client:
            conv = client.post(
                "/v1/conversations",
                headers={**maya, "Idempotency-Key": "pii-conv-1"},
            ).json()

            resp = client.post(
                f"/v1/conversations/{conv['id']}/messages",
                headers={**maya, "Idempotency-Key": "pii-msg-1"},
                json={"content": message},
            )
            assert resp.status_code == 200
            trace_id = resp.headers["X-Trace-Id"]

    assert len(tracer.records) == 1
    record = tracer.records[0]
    assert record["trace_id"] == trace_id
    assert record["case_id"] == conv["case_id"]
    assert record["conversation_id"] == conv["id"]
    assert isinstance(record["model"], str) and record["model"]
    assert isinstance(record["prompt_version"], str) and record["prompt_version"]
    assert isinstance(record["cost_microusd"], int) and record["cost_microusd"] >= 0
    assert record["total_latency_ms"] >= 0

    serialized_traces = json.dumps(tracer.records)
    for token in forbidden_pii:
        assert token.lower() not in serialized_traces.lower()

    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for token in forbidden_pii:
        assert token.lower() not in combined_logs.lower()


def test_tracing_failure_does_not_break_customer_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failing_tracer = _FailingTracer(RuntimeError("langfuse down"))
    orchestrator = ProductionTurnOrchestrator(
        model=DemoModelAdapter(),
        retriever=DemoPolicyRetriever(),
        tracer=failing_tracer,
    )
    app, _, authority = _build_app(orchestrator=orchestrator)
    maya = _auth_header(authority, role="customer", customer_id="cust_001")

    with caplog.at_level(logging.WARNING, logger="resolvedesk_api.orchestrator"):
        with TestClient(app) as client:
            conv_id = client.post(
                "/v1/conversations",
                headers={**maya, "Idempotency-Key": "trace-fail-conv"},
            ).json()["id"]

            resp = client.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={**maya, "Idempotency-Key": "trace-fail-msg"},
                json={"content": "Please dispute txn_002."},
            )
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            events = _parse_sse_events(resp.text)
            assert [name for name, _ in events] == ["delta", "confirmation_required", "done"]

    assert failing_tracer.calls == 1
    assert any("RuntimeError" in rec.getMessage() for rec in caplog.records)
    for rec in caplog.records:
        assert "langfuse down" not in rec.getMessage()


def test_no_trace_emitted_when_post_orchestrator_commit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import resolvedesk_api.app as app_module

    tracer = InMemoryCaseTracer()
    app, _, authority = _build_app(tracer=tracer)
    maya = _auth_header(authority, role="customer", customer_id="cust_001")
    original_save = app_module.save_api_idempotency

    def _fail_on_message_save(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("endpoint") == "POST /v1/conversations/messages":
            raise RuntimeError("simulated idempotency commit failure")
        return original_save(*args, **kwargs)

    with TestClient(app, raise_server_exceptions=False) as client:
        conv_id = client.post(
            "/v1/conversations",
            headers={**maya, "Idempotency-Key": "rollback-conv-1"},
        ).json()["id"]

        monkeypatch.setattr(app_module, "save_api_idempotency", _fail_on_message_save)
        resp = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya, "Idempotency-Key": "rollback-msg-1"},
            json={"content": "Please dispute txn_002."},
        )
        _assert_error_envelope(resp, 500, "internal_error")

    assert tracer.records == []


def test_preview_masks_card_number_straddling_truncation_boundary() -> None:
    tracer = InMemoryCaseTracer()
    app, _, authority = _build_app(tracer=tracer)
    maya = _auth_header(authority, role="customer", customer_id="cust_001")
    message = ("x" * 195) + " 4532 0151 1283 0366 please dispute txn_002"

    with TestClient(app) as client:
        conv_id = client.post(
            "/v1/conversations",
            headers={**maya, "Idempotency-Key": "edge-c-1"},
        ).json()["id"]

        resp = client.post(
            f"/v1/conversations/{conv_id}/messages",
            headers={**maya, "Idempotency-Key": "edge-m-1"},
            json={"content": message},
        )
        assert resp.status_code == 200

    assert len(tracer.records) == 1
    serialized = json.dumps(tracer.records)
    for fragment in ("4532", "0151", "1283", "0366"):
        assert fragment not in serialized
    preview = tracer.records[0]["spans"][0]["preview"]
    assert len(preview) <= 200
    assert "<CREDIT_CARD>"[:4] in preview
