"""Tests for conversation, message, API idempotency, daily usage, handover, and cursor stores."""

import base64
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from resolvedesk_bank import (
    ApiIdempotencyRecord,
    Base,
    ConfirmationRecord,
    ConversationRecord,
    Customer,
    IdempotencyConflictError,
    InvalidStateError,
    MessageRecord,
    NotFoundError,
    ValidationError,
    add_daily_usage,
    answer_confirmation,
    append_message,
    compute_request_hash,
    create_bank_engine,
    create_confirmation,
    create_conversation,
    create_handover,
    create_session_factory,
    decode_cursor,
    encode_cursor,
    get_confirmation_for_customer,
    get_conversation,
    get_conversation_by_case_id,
    get_daily_usage,
    get_pending_confirmation_for_case,
    list_audit_records_page,
    list_handovers_page,
    list_messages,
    lookup_api_idempotency,
    record_proposed_action,
    resolve_handover,
    save_api_idempotency,
    update_conversation,
)
from resolvedesk_bank.seed import seed_synthetic_bank
from resolvedesk_core.gate import ActionProposal, GateDecision
from resolvedesk_core.handover import HandoverPacket
from sqlalchemy import Engine, event, select, text
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "packages" / "bank" / "alembic.ini"
_BASE_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
_NEW_TABLES = {"conversations", "messages", "api_idempotency", "daily_usage"}


def _alembic_config(database_url: str) -> Config:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


def _sqlite_engine_with_fks(database_url: str) -> Engine:
    engine = create_bank_engine(database_url)

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: object, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


def _seed_sqlite_customers(engine: Engine) -> None:
    factory = create_session_factory(engine)
    with factory() as session, session.begin():
        session.add_all(
            [
                Customer(id="cust_alice", full_name="Alice Example", email="alice@example.test"),
                Customer(id="cust_bob", full_name="Bob Example", email="bob@example.test"),
            ]
        )


def _make_handover_packet(case_id: str, customer_id: str = "cust_alice") -> HandoverPacket:
    return HandoverPacket(
        case_id=case_id,
        customer_id=customer_id,
        reason_code="amount_requires_human",
        request_summary=f"Help with {case_id}",
        steps_taken=2,
        staff_summary=f"Review {case_id}",
        evidence_ids=["pol_ev_1"],
    )


def _make_gate_decision(action_hash: str) -> GateDecision:
    return GateDecision(
        verdict="block",
        reason_code="confirmation_missing",
        risk_level="medium",
        action_hash=action_hash,
        checks=[],
    )


def _exercise_store_contract(engine: Engine, *, alice_id: str, bob_id: str) -> None:
    factory = create_session_factory(engine)

    with factory() as session:
        # Conversation CRUD + auto-generated IDs
        conv = create_conversation(
            session,
            customer_id=alice_id,
            agent_version="agent-v1",
            prompt_version="v1",
            state_json={"step": 1},
            now=_BASE_TIME,
        )
        assert conv.id.startswith("conv_")
        assert len(conv.id) == 17
        assert conv.status == "open"
        assert conv.pending_proposal_json is None
        assert conv.case_id
        assert conv.thread_id

        # Explicit case_id/thread_id lookup
        conv2 = create_conversation(
            session,
            customer_id=bob_id,
            agent_version="agent-v1",
            prompt_version="v1",
            state_json={"step": 0},
            case_id="case_bob_explicit",
            thread_id="thread_bob_explicit",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        found_by_case = get_conversation_by_case_id(session, case_id="case_bob_explicit")
        assert found_by_case is not None
        assert found_by_case.id == conv2.id
        assert get_conversation_by_case_id(session, case_id="case_missing") is None

        # Strict ownership isolation
        assert get_conversation(session, conversation_id=conv.id) is not None
        assert get_conversation(session, conversation_id=conv.id, customer_id=alice_id) is not None
        assert get_conversation(session, conversation_id=conv.id, customer_id=bob_id) is None

        # Update with sentinel: set proposal, update status without clearing proposal, then clear
        updated = update_conversation(
            session,
            conversation_id=conv.id,
            state_json={"step": 2},
            pending_proposal_json={"tool": "freeze_card"},
            now=_BASE_TIME + timedelta(seconds=10),
        )
        assert updated.pending_proposal_json == {"tool": "freeze_card"}
        assert updated.state_json == {"step": 2}

        status_only = update_conversation(
            session,
            conversation_id=conv.id,
            status="handed_over",
            now=_BASE_TIME + timedelta(seconds=20),
        )
        assert status_only.status == "handed_over"
        assert status_only.pending_proposal_json == {"tool": "freeze_card"}

        cleared = update_conversation(
            session,
            conversation_id=conv.id,
            status="closed",
            pending_proposal_json=None,
            now=_BASE_TIME + timedelta(seconds=30),
        )
        assert cleared.status == "closed"
        assert cleared.pending_proposal_json is None

        with pytest.raises(ValidationError):
            update_conversation(
                session,
                conversation_id=conv.id,
                status="archived",  # type: ignore[arg-type]
            )
        with pytest.raises(NotFoundError):
            update_conversation(session, conversation_id="conv_missing", status="closed")

        # Confirmation lookups + ownership isolation
        conf_old = create_confirmation(
            session,
            case_id=conv.case_id,
            customer_id=alice_id,
            tool="freeze_card",
            arguments={"card_id": "card_1", "reason": "lost"},
            shown_text="Freeze card 1?",
            now=_BASE_TIME,
        )
        conf_new = create_confirmation(
            session,
            case_id=conv.case_id,
            customer_id=alice_id,
            tool="freeze_card",
            arguments={"card_id": "card_1", "reason": "lost again"},
            shown_text="Freeze card 1 again?",
            now=_BASE_TIME + timedelta(seconds=5),
        )
        conf_done = create_confirmation(
            session,
            case_id=conv.case_id,
            customer_id=alice_id,
            tool="freeze_card",
            arguments={"card_id": "card_1", "reason": "done"},
            shown_text="Freeze done?",
            now=_BASE_TIME + timedelta(seconds=10),
        )
        answer_confirmation(
            session,
            confirmation_id=conf_done.id,
            customer_id=alice_id,
            answer="accepted",
            now=_BASE_TIME + timedelta(seconds=11),
        )

        assert (
            get_confirmation_for_customer(
                session, confirmation_id=conf_new.id, customer_id=alice_id
            )
            is not None
        )
        assert (
            get_confirmation_for_customer(
                session, confirmation_id=conf_new.id, customer_id=bob_id
            )
            is None
        )
        latest_pending = get_pending_confirmation_for_case(
            session, case_id=conv.case_id, customer_id=alice_id
        )
        assert latest_pending is not None
        assert latest_pending.id == conf_new.id
        assert (
            get_pending_confirmation_for_case(
                session, case_id=conv.case_id, customer_id=bob_id
            )
            is None
        )

        # Reject bare str / bytes passed as evidence_ids
        with pytest.raises(ValidationError):
            append_message(
                session,
                conversation_id=conv.id,
                role="assistant",
                content="Bad evidence container",
                evidence_ids="pol_ev_1",
                now=_BASE_TIME,
            )
        with pytest.raises(ValidationError):
            append_message(
                session,
                conversation_id=conv.id,
                role="assistant",
                content="Bad evidence bytes",
                evidence_ids=b"pol_ev_1",  # type: ignore[arg-type]
                now=_BASE_TIME,
            )

        # Messages ordering (including identical timestamp tie-breaker)
        msg_a = append_message(
            session,
            conversation_id=conv.id,
            role="customer",
            content="My card is missing",
            evidence_ids=[],
            now=_BASE_TIME,
        )
        msg_b = append_message(
            session,
            conversation_id=conv.id,
            role="assistant",
            content="Please confirm freezing your card.",
            evidence_ids=["pol_ev_1"],
            confirmation_id=conf_old.id,
            now=_BASE_TIME,
        )
        msg_c = append_message(
            session,
            conversation_id=conv.id,
            role="system",
            content="Escalated to human queue.",
            now=_BASE_TIME + timedelta(seconds=2),
        )
        listed = list_messages(session, conversation_id=conv.id)
        assert [m.id for m in listed] == sorted([msg_a.id, msg_b.id]) + [msg_c.id]
        assert listed[0].id.startswith("msg_")

        # Deleting confirmation sets message.confirmation_id to NULL
        conf_row = session.get(ConfirmationRecord, conf_old.id)
        assert conf_row is not None
        session.delete(conf_row)
        session.commit()
        session.expire_all()
        msg_b_reloaded = session.get(MessageRecord, msg_b.id)
        assert msg_b_reloaded is not None
        assert msg_b_reloaded.confirmation_id is None

        # Deleting conversation cascades to its messages
        conv_row = session.get(ConversationRecord, conv.id)
        assert conv_row is not None
        session.delete(conv_row)
        session.commit()
        session.expire_all()
        assert list_messages(session, conversation_id=conv.id) == []

        # API idempotency replay & conflict
        req_hash = compute_request_hash("POST /messages", alice_id, {"b": 2, "a": 1})
        req_hash_same = compute_request_hash("POST /messages", alice_id, {"a": 1, "b": 2})
        assert req_hash == req_hash_same
        assert (
            lookup_api_idempotency(
                session,
                idempotency_key="api_key_1",
                endpoint="POST /messages",
                actor_id=alice_id,
                request_hash=req_hash,
            )
            is None
        )
        saved = save_api_idempotency(
            session,
            idempotency_key="api_key_1",
            endpoint="POST /messages",
            actor_id=alice_id,
            request_hash=req_hash,
            status_code=201,
            response_json={"message_id": "msg_abc"},
            now=_BASE_TIME,
        )
        assert saved.status_code == 201
        replayed = lookup_api_idempotency(
            session,
            idempotency_key="api_key_1",
            endpoint="POST /messages",
            actor_id=alice_id,
            request_hash=req_hash,
        )
        assert replayed is not None
        assert replayed.response_json == {"message_id": "msg_abc"}

        saved_again = save_api_idempotency(
            session,
            idempotency_key="api_key_1",
            endpoint="POST /messages",
            actor_id=alice_id,
            request_hash=req_hash,
            status_code=201,
            response_json={"message_id": "msg_abc"},
            now=_BASE_TIME,
        )
        assert saved_again.idempotency_key == "api_key_1"

        for bad_endpoint, bad_actor, bad_hash in [
            ("POST /other", alice_id, req_hash),
            ("POST /messages", bob_id, req_hash),
            ("POST /messages", alice_id, "0" * 64),
        ]:
            with pytest.raises(IdempotencyConflictError):
                lookup_api_idempotency(
                    session,
                    idempotency_key="api_key_1",
                    endpoint=bad_endpoint,
                    actor_id=bad_actor,
                    request_hash=bad_hash,
                )
            with pytest.raises(IdempotencyConflictError):
                save_api_idempotency(
                    session,
                    idempotency_key="api_key_1",
                    endpoint=bad_endpoint,
                    actor_id=bad_actor,
                    request_hash=bad_hash,
                    status_code=201,
                    response_json={"message_id": "msg_conflict"},
                    now=_BASE_TIME,
                )

        with pytest.raises(ValidationError):
            save_api_idempotency(
                session,
                idempotency_key="api_key_bad_status",
                endpoint="POST /messages",
                actor_id=alice_id,
                request_hash=req_hash,
                status_code=True,  # type: ignore[arg-type]
                response_json={},
            )

        # Verify standalone save_api_idempotency commits cleanly on a fresh session
        fresh_key = f"api_key_fresh_{alice_id}"
        fresh_hash = compute_request_hash("POST /fresh", alice_id, {"ok": True})
        with factory() as writer_session:
            save_api_idempotency(
                writer_session,
                idempotency_key=fresh_key,
                endpoint="POST /fresh",
                actor_id=alice_id,
                request_hash=fresh_hash,
                status_code=202,
                response_json={"accepted": True},
                now=_BASE_TIME,
            )
        with factory() as reader_session:
            persisted = reader_session.get(ApiIdempotencyRecord, fresh_key)
            assert persisted is not None
            assert persisted.status_code == 202
            assert persisted.request_hash == fresh_hash
            assert persisted.response_json == {"accepted": True}

        # Daily usage
        assert get_daily_usage(session, usage_date="2026-12-27") == (0, 0)
        assert add_daily_usage(
            session, spend_microusd=1_250, request_count=1, now=_BASE_TIME
        ) == (1_250, 1)
        assert add_daily_usage(
            session, spend_microusd=750, request_count=2, usage_date="2026-12-27", now=_BASE_TIME
        ) == (2_000, 3)
        assert get_daily_usage(session, usage_date="2026-12-27") == (2_000, 3)
        assert get_daily_usage(session, usage_date="2026-12-28") == (0, 0)

        with pytest.raises(ValidationError):
            add_daily_usage(session, spend_microusd=True, request_count=1)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            add_daily_usage(session, spend_microusd=0, request_count=False)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            add_daily_usage(session, spend_microusd=-1, request_count=1)
        with pytest.raises(ValidationError):
            add_daily_usage(session, spend_microusd=0, request_count=-1)
        with pytest.raises(ValidationError):
            get_daily_usage(session, usage_date="2026-13-01")
        with pytest.raises(ValidationError):
            get_daily_usage(session, usage_date="bad-date")

        # Handover resolution & cursor pagination (including tie-breaking identical timestamps)
        h1 = create_handover(
            session, packet=_make_handover_packet("case_h1", alice_id), now=_BASE_TIME
        )
        h2 = create_handover(
            session, packet=_make_handover_packet("case_h2", alice_id), now=_BASE_TIME
        )
        h3 = create_handover(
            session,
            packet=_make_handover_packet("case_h3", alice_id),
            now=_BASE_TIME + timedelta(seconds=5),
        )
        expected_h_order = sorted(
            [(h1.created_at, h1.id), (h2.created_at, h2.id), (h3.created_at, h3.id)],
            key=lambda pair: (pair[0].replace(tzinfo=UTC), pair[1]),
        )
        expected_h_ids = [item[1] for item in expected_h_order]

        collected_h_ids: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            page, cursor = list_handovers_page(session, pending_only=True, limit=2, cursor=cursor)
            collected_h_ids.extend(row.id for row in page)
            pages += 1
            if cursor is None:
                break
        assert pages == 2
        assert collected_h_ids == expected_h_ids

        # Exact limit boundary returns next_cursor=None
        full_page, full_next = list_handovers_page(session, pending_only=True, limit=3)
        assert len(full_page) == 3
        assert full_next is None

        with pytest.raises(ValidationError):
            list_handovers_page(session, limit=0)
        with pytest.raises(ValidationError):
            list_handovers_page(session, limit=101)
        with pytest.raises(ValidationError):
            list_handovers_page(session, limit=True)  # type: ignore[arg-type]

        # resolve_handover lifecycle
        with pytest.raises(NotFoundError):
            resolve_handover(
                session,
                handover_id="hov_missing",
                staff_id="staff_1",
                decision="approved",
                now=_BASE_TIME,
            )
        with pytest.raises(ValidationError):
            resolve_handover(
                session,
                handover_id=h1.id,
                staff_id="staff_1",
                decision="maybe",  # type: ignore[arg-type]
                now=_BASE_TIME,
            )
        resolved = resolve_handover(
            session,
            handover_id=h1.id,
            staff_id="staff_1",
            decision="approved",
            note="Reviewed receipt",
            now=_BASE_TIME + timedelta(minutes=1),
        )
        assert resolved.assigned_to == "staff_1"
        assert resolved.decision == "approved"
        assert resolved.decision_note == "Reviewed receipt"
        assert resolved.decided_at is not None

        replayed_h = resolve_handover(
            session,
            handover_id=h1.id,
            staff_id="staff_1",
            decision="approved",
            note="Reviewed receipt",
            now=_BASE_TIME + timedelta(minutes=10),
        )
        assert replayed_h.decided_at == resolved.decided_at

        with pytest.raises(InvalidStateError):
            resolve_handover(
                session,
                handover_id=h1.id,
                staff_id="staff_1",
                decision="rejected",
                note="Reviewed receipt",
            )
        with pytest.raises(InvalidStateError):
            resolve_handover(
                session,
                handover_id=h1.id,
                staff_id="staff_2",
                decision="approved",
                note="Reviewed receipt",
            )

        pending_after, _ = list_handovers_page(session, pending_only=True, limit=10)
        assert h1.id not in [row.id for row in pending_after]
        all_after, _ = list_handovers_page(session, pending_only=False, limit=10)
        assert len(all_after) == 3

        # Audit record cursor pagination (with identical timestamp tie-breaker)
        a_pairs: list[tuple[datetime, str]] = []
        for idx, offset_s in enumerate((0, 0, 0, 5)):
            ts = _BASE_TIME + timedelta(seconds=offset_s)
            rec = record_proposed_action(
                session,
                case_id="case_audit_page",
                customer_id=alice_id,
                proposal=ActionProposal(
                    tool_name="freeze_card",
                    arguments={"card_id": f"c_{idx}"},
                    evidence_ids=["pol_ev_1"],
                    idempotency_key=f"idem_audit_page_{idx}",
                ),
                gate_decision=_make_gate_decision(f"{idx}" * 64),
                execution_status="not_executed",
                now=ts,
            )
            a_pairs.append((ts, rec.id))

        expected_audit_ids = [item[1] for item in sorted(a_pairs)]
        a_page_1, a_cur_1 = list_audit_records_page(
            session, case_id="case_audit_page", limit=2
        )
        assert len(a_page_1) == 2
        assert a_cur_1 is not None
        a_page_2, a_cur_2 = list_audit_records_page(
            session, case_id="case_audit_page", limit=2, cursor=a_cur_1
        )
        assert len(a_page_2) == 2
        assert a_cur_2 is None
        seen_audit_ids = [r.id for r in a_page_1] + [r.id for r in a_page_2]
        assert seen_audit_ids == expected_audit_ids


def test_cursor_encode_decode_validation() -> None:
    encoded = encode_cursor(_BASE_TIME, "hov_123")
    decoded_ts, decoded_id = decode_cursor(encoded)
    assert decoded_ts == _BASE_TIME
    assert decoded_id == "hov_123"

    with pytest.raises(ValidationError):
        encode_cursor(datetime(2026, 12, 27, 12, 0, 0), "hov_123")
    with pytest.raises(ValidationError):
        encode_cursor(_BASE_TIME, "   ")

    def _b64_json(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")

    for bad_cursor in [
        "",
        "not-valid-base64!!!",
        _b64_json({}),
        _b64_json([1, 2]),
        _b64_json({"ts": "2026-12-27T12:00:00", "id": "hov_1"}),  # naive ts
        _b64_json({"ts": "not-a-date", "id": "hov_1"}),  # invalid ts
        _b64_json({"ts": 123, "id": "hov_1"}),  # non-string ts
        _b64_json({"ts": "2026-12-27T12:00:00Z", "id": 123}),  # non-string id
        _b64_json({"ts": "2026-12-27T12:00:00Z"}),  # missing id
        _b64_json({"id": "hov_1"}),  # missing ts
        _b64_json({"ts": "2026-12-27T12:00:00Z", "id": "hov_1", "extra": "x"}),  # extra key
        _b64_json({"ts": "2026-12-27T12:00:00Z", "id": " hov_1 "}),  # unstripped id
    ]:
        with pytest.raises(ValidationError):
            decode_cursor(bad_cursor)


def test_sqlite_migration_round_trip(tmp_path: Path) -> None:
    db_file = tmp_path / "conv_test.sqlite3"
    url = f"sqlite:///{db_file.as_posix()}"
    cfg = _alembic_config(url)

    command.upgrade(cfg, "head")
    engine = _sqlite_engine_with_fks(url)
    try:
        with engine.connect() as conn:
            tables = set(
                conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).scalars()
            )
        assert _NEW_TABLES.issubset(tables)

        command.downgrade(cfg, "0003")
        with engine.connect() as conn:
            tables_down = set(
                conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).scalars()
            )
        assert _NEW_TABLES.isdisjoint(tables_down)

        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            tables_up = set(
                conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).scalars()
            )
        assert _NEW_TABLES.issubset(tables_up)
    finally:
        engine.dispose()


def test_sqlite_conversation_store_contract() -> None:
    engine = _sqlite_engine_with_fks("sqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        _seed_sqlite_customers(engine)
        _exercise_store_contract(engine, alice_id="cust_alice", bob_id="cust_bob")
    finally:
        engine.dispose()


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
def test_postgres_migration_round_trip_and_store_contract(postgres_url: str) -> None:
    cfg = _alembic_config(postgres_url)
    engine = create_bank_engine(postgres_url)
    try:
        with engine.connect() as conn:
            tables_up = set(
                conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                ).scalars()
            )
        assert _NEW_TABLES.issubset(tables_up)

        try:
            command.downgrade(cfg, "0003")
            with engine.connect() as conn:
                tables_down = set(
                    conn.execute(
                        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                    ).scalars()
                )
            assert _NEW_TABLES.isdisjoint(tables_down)
        finally:
            command.upgrade(cfg, "head")

        factory = create_session_factory(engine)
        with factory() as session:
            seed_synthetic_bank(session)

        _exercise_store_contract(engine, alice_id="cust_001", bob_id="cust_002")

        # Concurrent atomic increments on daily_usage must not lose updates.
        def _increment(_i: int) -> tuple[int, int]:
            with factory() as worker_session:
                return add_daily_usage(
                    worker_session,
                    spend_microusd=100,
                    request_count=1,
                    usage_date="2026-12-31",
                    now=_BASE_TIME,
                )

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_increment, range(24)))

        with factory() as session:
            assert get_daily_usage(session, usage_date="2026-12-31") == (2_400, 24)

        # Concurrent save_api_idempotency race resolves cleanly.
        race_hash = compute_request_hash("POST /race", "cust_001", {"x": 1})

        def _save_race(_i: int) -> int:
            with factory() as worker_session:
                rec = save_api_idempotency(
                    worker_session,
                    idempotency_key="race_key_1",
                    endpoint="POST /race",
                    actor_id="cust_001",
                    request_hash=race_hash,
                    status_code=200,
                    response_json={"ok": True},
                    now=_BASE_TIME,
                )
                return rec.status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(_save_race, range(6)))
        assert codes == [200] * 6

        # Verify persisted row from a brand-new session and conflict on mismatched hash.
        with factory() as verify_session:
            row = verify_session.get(ApiIdempotencyRecord, "race_key_1")
            assert row is not None
            assert row.status_code == 200
            assert row.request_hash == race_hash
            assert row.response_json == {"ok": True}

            with pytest.raises(IdempotencyConflictError):
                save_api_idempotency(
                    verify_session,
                    idempotency_key="race_key_1",
                    endpoint="POST /race",
                    actor_id="cust_001",
                    request_hash="f" * 64,
                    status_code=200,
                    response_json={"ok": False},
                    now=_BASE_TIME,
                )

        # Concurrent race with mismatched hash: one succeeds, mismatched call raises conflict.
        mismatch_hash_a = compute_request_hash("POST /race-conflict", "cust_001", {"v": "a"})
        mismatch_hash_b = compute_request_hash("POST /race-conflict", "cust_001", {"v": "b"})

        def _save_mismatch(i: int) -> str:
            h = mismatch_hash_a if i % 2 == 0 else mismatch_hash_b
            with factory() as worker_session:
                try:
                    rec = save_api_idempotency(
                        worker_session,
                        idempotency_key="race_conflict_key",
                        endpoint="POST /race-conflict",
                        actor_id="cust_001",
                        request_hash=h,
                        status_code=201,
                        response_json={"hash": h},
                        now=_BASE_TIME,
                    )
                    return f"ok:{rec.request_hash}"
                except IdempotencyConflictError:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(_save_mismatch, range(6)))
        assert "conflict" in outcomes
        ok_outcomes = [o for o in outcomes if o.startswith("ok:")]
        assert len(ok_outcomes) == 3
        assert len(set(ok_outcomes)) == 1
        winning_hash = ok_outcomes[0].removeprefix("ok:")
        with factory() as verify_session:
            row = verify_session.get(ApiIdempotencyRecord, "race_conflict_key")
            assert row is not None
            assert row.status_code == 201
            assert row.request_hash == winning_hash
            assert row.response_json == {"hash": winning_hash}

        with factory() as session:
            rows = list(session.scalars(select(ConversationRecord)).all())
            assert all(row.customer_id == "cust_002" for row in rows)
    finally:
        engine.dispose()
