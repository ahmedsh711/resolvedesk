"""Offline tests for the SQS-driven policy ingestion Lambda handler."""

from __future__ import annotations

import io
import json
import logging
import sys
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from resolvedesk_api.ingestion_handler import handle_sqs_event, lambda_handler
from resolvedesk_bank.models import Base
from resolvedesk_bank.policy_models import PolicyChunk, PolicyDocument
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker


class _TrackingBody:
    def __init__(self, data: bytes, *, read_error: Exception | None = None) -> None:
        self._stream = io.BytesIO(data)
        self._read_error = read_error
        self.closed = False

    def read(self) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._stream.read()

    def close(self) -> None:
        self.closed = True
        self._stream.close()


class _FakeS3Client:
    def __init__(
        self,
        objects: Mapping[tuple[str, str], bytes | str | Exception],
        *,
        body_errors: Mapping[tuple[str, str], Exception] | None = None,
    ) -> None:
        self._objects = dict(objects)
        self._body_errors = dict(body_errors or {})
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[_TrackingBody] = []

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append((Bucket, Key))
        if (Bucket, Key) in self._body_errors:
            body = _TrackingBody(b"", read_error=self._body_errors[(Bucket, Key)])
            self.bodies.append(body)
            return {"Body": body}
        entry = self._objects[(Bucket, Key)]
        if isinstance(entry, Exception):
            raise entry
        raw = entry.encode("utf-8") if isinstance(entry, str) else entry
        body = _TrackingBody(raw)
        self.bodies.append(body)
        return {"Body": body}


class _FakeEmbedder:
    def __init__(self, model_name: str = "fake-bge-small") -> None:
        self._model_name = model_name
        self.calls: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return 3

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        batch = list(texts)
        self.calls.append(batch)
        return [[float(idx + 1), float(len(text)), 0.25] for idx, text in enumerate(batch)]

    def embed_query(self, query: str) -> list[float]:
        return [float(len(query)), 0.0, 0.0]


def _make_sqs_record(message_id: str, body: str | Mapping[str, Any]) -> dict[str, str]:
    serialized = body if isinstance(body, str) else json.dumps(body)
    return {"messageId": message_id, "body": serialized}


def _make_s3_notification(bucket: str, key: str) -> dict[str, Any]:
    return {
        "Records": [
            {
                "eventName": "ObjectCreated:Put",
                "s3": {
                    "bucket": {"name": bucket},
                    "object": {"key": key},
                },
            }
        ]
    }


@pytest.fixture
def session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def test_single_and_multi_doc_ingestion_and_idempotent_replay(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "boto3", raising=False)
    bucket = "resolvedesk-policies"
    long_body = " ".join(f"term{i}" for i in range(260))

    single_doc = {
        "id": "policy-single",
        "title": "Card Limits",
        "content": long_body,
        "valid_from": "2026-10-01T12:00:00Z",
    }
    multi_docs = [
        {
            "doc_id": "policy-multi-1",
            "title": "Dispute Window",
            "content": "Customers can dispute unauthorized card charges within 60 days.",
        },
        {
            "id": "policy-multi-2",
            "title": "Fee Waivers",
            "content": "First overdraft fee per calendar year may be refunded.",
        },
    ]

    s3_client = _FakeS3Client(
        {
            (bucket, "policies/single.json"): json.dumps(single_doc),
            (bucket, "policies/batch.json"): json.dumps(multi_docs),
        }
    )
    embedder = _FakeEmbedder()
    event = {
        "Records": [
            _make_sqs_record("msg-single", _make_s3_notification(bucket, "policies/single.json")),
            _make_sqs_record("msg-multi", _make_s3_notification(bucket, "policies/batch.json")),
        ]
    }

    result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        embedder=embedder,
        expected_bucket=bucket,
    )

    assert result == {"batchItemFailures": []}
    assert "boto3" not in sys.modules
    assert len(s3_client.bodies) == 2
    assert all(body.closed for body in s3_client.bodies)
    assert len(embedder.calls) == 2
    assert len(embedder.calls[0]) >= 2

    with session_factory() as session:
        docs = {
            row.doc_id: row
            for row in session.scalars(select(PolicyDocument)).all()
        }
        chunks = session.scalars(select(PolicyChunk)).all()

    assert set(docs) == {"policy-single", "policy-multi-1", "policy-multi-2"}
    assert docs["policy-single"].version == 1
    assert docs["policy-single"].valid_from.replace(tzinfo=UTC) == datetime(
        2026, 10, 1, 12, 0, 0, tzinfo=UTC
    )
    single_chunks = [c for c in chunks if c.doc_id == "policy-single"]
    assert len(single_chunks) >= 2
    assert all(c.embedding_model == "fake-bge-small" for c in chunks)
    assert all(c.embedding is not None for c in chunks)

    # Idempotent replay skips unchanged documents without re-embedding or bumping version.
    embedder.calls.clear()
    replay_result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        embedder=embedder,
        expected_bucket=bucket,
    )

    assert replay_result == {"batchItemFailures": []}
    assert embedder.calls == []
    with session_factory() as session:
        versions = {
            row.doc_id: row.version
            for row in session.scalars(select(PolicyDocument)).all()
        }
    assert versions == {
        "policy-single": 1,
        "policy-multi-1": 1,
        "policy-multi-2": 1,
    }


def test_url_encoded_s3_key_is_decoded_before_get_object(
    session_factory: sessionmaker[Session],
) -> None:
    bucket = "resolvedesk-policies"
    encoded_key = "policies/card+freeze%20rules.json"
    decoded_key = "policies/card freeze rules.json"

    s3_client = _FakeS3Client(
        {
            (bucket, decoded_key): json.dumps(
                {
                    "id": "card-freeze",
                    "title": "Card Freeze Rules",
                    "content": "Customers may freeze lost or stolen cards immediately.",
                }
            )
        }
    )
    event = {
        "Records": [
            _make_sqs_record("msg-encoded", _make_s3_notification(bucket, encoded_key)),
        ]
    }

    result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        expected_bucket=bucket,
    )

    assert result == {"batchItemFailures": []}
    assert s3_client.calls == [(bucket, decoded_key)]
    with session_factory() as session:
        doc = session.get(PolicyDocument, "card-freeze")
        assert doc is not None
        assert doc.title == "Card Freeze Rules"


def test_s3_test_event_is_skipped_cleanly(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "boto3", raising=False)
    s3_client = _FakeS3Client({})
    test_event = {
        "Service": "Amazon S3",
        "Event": "s3:TestEvent",
        "Time": "2026-10-01T00:00:00.000Z",
        "Bucket": "resolvedesk-policies",
    }

    result = handle_sqs_event(
        {"Records": [_make_sqs_record("msg-test", test_event)]},
        session_factory=session_factory,
        s3_client=s3_client,
        expected_bucket="resolvedesk-policies",
    )

    assert result == {"batchItemFailures": []}
    assert s3_client.calls == []
    assert "boto3" not in sys.modules
    with session_factory() as session:
        assert session.scalars(select(PolicyDocument)).all() == []


def test_foreign_bucket_rejected_without_calling_get_object(
    session_factory: sessionmaker[Session],
) -> None:
    s3_client = _FakeS3Client(
        {
            ("other-bucket", "policies/evil.json"): json.dumps(
                {
                    "id": "evil-doc",
                    "title": "Evil",
                    "content": "Should never be fetched.",
                }
            )
        }
    )
    event = {
        "Records": [
            _make_sqs_record(
                "msg-foreign",
                _make_s3_notification("other-bucket", "policies/evil.json"),
            )
        ]
    }

    result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        expected_bucket="resolvedesk-policies",
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-foreign"}]}
    assert s3_client.calls == []
    with session_factory() as session:
        assert session.scalars(select(PolicyDocument)).all() == []


def test_malformed_json_reports_failure_while_healthy_record_commits(
    session_factory: sessionmaker[Session],
) -> None:
    bucket = "resolvedesk-policies"
    s3_client = _FakeS3Client(
        {
            (bucket, "policies/good.json"): json.dumps(
                {
                    "id": "good-doc",
                    "title": "Good Policy",
                    "content": "This healthy document should commit cleanly.",
                }
            )
        }
    )
    event = {
        "Records": [
            _make_sqs_record("msg-bad-json", "{not valid json"),
            _make_sqs_record("msg-good", _make_s3_notification(bucket, "policies/good.json")),
        ]
    }

    result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        expected_bucket=bucket,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-bad-json"}]}
    with session_factory() as session:
        docs = session.scalars(select(PolicyDocument)).all()
    assert [doc.doc_id for doc in docs] == ["good-doc"]


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"title": "Missing ID", "content": "Valid content"},
        {"id": "   ", "title": "Blank ID", "content": "Valid content"},
        {"doc_id": 123, "title": "Numeric ID", "content": "Valid content"},
        {"id": "p1", "doc_id": "p2", "title": "Mismatched ID", "content": "Valid content"},
        {"id": "p1", "content": "Missing title"},
        {"id": "p1", "title": "", "content": "Blank title"},
        {"id": "p1", "title": "Bad content", "content": None},
        {"id": "p1", "title": "Blank content", "content": "   "},
        {"id": "p1", "title": "Bad date", "content": "Valid content", "valid_from": "not-a-date"},
        [],
        "not-an-object",
    ],
)
def test_invalid_policy_document_fields_report_failure_without_crashing_batch(
    session_factory: sessionmaker[Session],
    bad_payload: Any,
) -> None:
    bucket = "resolvedesk-policies"
    s3_client = _FakeS3Client(
        {
            (bucket, "policies/bad.json"): json.dumps(bad_payload),
            (bucket, "policies/ok.json"): json.dumps(
                {
                    "id": "ok-doc",
                    "title": "Healthy Policy",
                    "content": "Valid content stays committed.",
                }
            ),
        }
    )
    event = {
        "Records": [
            _make_sqs_record("msg-bad-doc", _make_s3_notification(bucket, "policies/bad.json")),
            _make_sqs_record("msg-ok-doc", _make_s3_notification(bucket, "policies/ok.json")),
        ]
    }

    result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        expected_bucket=bucket,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-bad-doc"}]}
    with session_factory() as session:
        docs = session.scalars(select(PolicyDocument)).all()
    assert [doc.doc_id for doc in docs] == ["ok-doc"]


def test_error_logging_does_not_leak_exception_message_or_secrets(
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_marker = "".join(["unit", "-", "test", "-", "db", "-", "secret", "-", "4242"])
    bucket = "resolvedesk-policies"
    s3_client = _FakeS3Client(
        {
            (bucket, "policies/fail.json"): RuntimeError(
                f"Connection failed postgres://user:{secret_marker}@host/db"
            )
        }
    )
    event = {
        "Records": [
            _make_sqs_record("msg-secret-err", _make_s3_notification(bucket, "policies/fail.json"))
        ]
    }

    with caplog.at_level(logging.ERROR):
        result = handle_sqs_event(
            event,
            session_factory=session_factory,
            s3_client=s3_client,
            expected_bucket=bucket,
        )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-secret-err"}]}
    assert "msg-secret-err" in caplog.text
    assert "RuntimeError" in caplog.text
    assert secret_marker not in caplog.text
    assert "postgres://" not in caplog.text


def test_lambda_handler_reads_env_and_disables_embedder_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "ingest.db"
    database_url = f"sqlite:///{db_path}"
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()

    bucket = "resolvedesk-policies"
    fake_s3 = _FakeS3Client(
        {
            (bucket, "policies/lambda.json"): json.dumps(
                {
                    "id": "lambda-doc",
                    "title": "Lambda Policy",
                    "content": "Ingested through lambda_handler.",
                }
            )
        }
    )
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("POLICY_BUCKET_NAME", bucket)
    monkeypatch.setenv("RESOLVEDESK_INGEST_EMBED", "false")
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        SimpleNamespace(client=lambda service_name: fake_s3 if service_name == "s3" else None),
    )

    event = {
        "Records": [
            _make_sqs_record("msg-lambda", _make_s3_notification(bucket, "policies/lambda.json"))
        ]
    }
    result = lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    verify_engine = create_engine(database_url)
    try:
        with Session(verify_engine) as session:
            doc = session.get(PolicyDocument, "lambda-doc")
            chunks = session.scalars(select(PolicyChunk)).all()
    finally:
        verify_engine.dispose()

    assert doc is not None
    assert len(chunks) == 1
    assert chunks[0].embedding is None
    assert chunks[0].embedding_model is None
    assert len(fake_s3.bodies) == 1
    assert fake_s3.bodies[0].closed


def test_s3_body_is_closed_when_read_raises(
    session_factory: sessionmaker[Session],
) -> None:
    bucket = "resolvedesk-policies"
    s3_client = _FakeS3Client(
        {},
        body_errors={(bucket, "policies/broken.json"): OSError("stream reset")},
    )
    event = {
        "Records": [
            _make_sqs_record("msg-read-err", _make_s3_notification(bucket, "policies/broken.json"))
        ]
    }

    result = handle_sqs_event(
        event,
        session_factory=session_factory,
        s3_client=s3_client,
        expected_bucket=bucket,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-read-err"}]}
    assert len(s3_client.bodies) == 1
    assert s3_client.bodies[0].closed


@pytest.mark.parametrize("bucket_env", [None, "", "   "])
def test_lambda_handler_fails_closed_when_policy_bucket_missing_or_blank(
    monkeypatch: pytest.MonkeyPatch,
    bucket_env: str | None,
) -> None:
    if bucket_env is None:
        monkeypatch.delenv("POLICY_BUCKET_NAME", raising=False)
    else:
        monkeypatch.setenv("POLICY_BUCKET_NAME", bucket_env)

    with pytest.raises(RuntimeError, match="POLICY_BUCKET_NAME must be configured"):
        lambda_handler({"Records": []}, None)
