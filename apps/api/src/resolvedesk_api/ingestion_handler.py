"""AWS Lambda handler for SQS-driven S3 policy document ingestion."""

from __future__ import annotations

import importlib
import json
import logging
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast
from urllib.parse import unquote_plus

from resolvedesk_bank import (
    FastEmbedTextEmbedder,
    PolicyDocumentInput,
    create_session_factory,
    ingest_policy_documents,
)
from resolvedesk_core.ports import TextEmbedder
from sqlalchemy.orm import Session, sessionmaker

from resolvedesk_api.server import _build_engine, resolve_database_url

logger = logging.getLogger(__name__)

_DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
_CHUNK_STRATEGY: Literal["split"] = "split"
_MAX_WORDS = 220
_OVERLAP_WORDS = 40


class S3ObjectClient(Protocol):
    """Minimal protocol for reading policy JSON objects from Amazon S3."""

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, Any]: ...


def _default_s3_client() -> S3ObjectClient:
    boto3_module = importlib.import_module("boto3")
    return cast(S3ObjectClient, boto3_module.client("s3"))


def _read_s3_object_text(response: Mapping[str, Any]) -> str:
    body = response.get("Body")
    if body is None:
        raise ValueError("S3 get_object response is missing 'Body'")
    close = getattr(body, "close", None)
    try:
        raw = body.read() if callable(getattr(body, "read", None)) else body
    finally:
        if callable(close):
            close()
    if isinstance(raw, bytes | bytearray):
        return raw.decode("utf-8")
    if isinstance(raw, str):
        return raw
    raise ValueError("S3 object body must be bytes or str")


def _parse_valid_from(raw_value: Any) -> datetime | None:
    if raw_value is None:
        return None
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError("Field 'valid_from' must be an ISO-8601 string")
    parsed = datetime.fromisoformat(raw_value.strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _parse_required_text(raw: Mapping[str, Any], field: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Policy document field {field!r} must be a non-empty string")
    return value


def _parse_doc_id(raw: Mapping[str, Any]) -> str:
    has_doc_id = "doc_id" in raw
    has_id = "id" in raw
    if not has_doc_id and not has_id:
        raise ValueError("Policy document must include 'doc_id' or 'id'")

    doc_id_value: str | None = None
    if has_doc_id:
        val = raw["doc_id"]
        if not isinstance(val, str) or not val.strip():
            raise ValueError("Policy document field 'doc_id' must be a non-empty string")
        doc_id_value = val.strip()

    id_value: str | None = None
    if has_id:
        val = raw["id"]
        if not isinstance(val, str) or not val.strip():
            raise ValueError("Policy document field 'id' must be a non-empty string")
        id_value = val.strip()

    if doc_id_value is not None and id_value is not None and doc_id_value != id_value:
        raise ValueError("Policy document fields 'doc_id' and 'id' do not match")

    resolved = doc_id_value if doc_id_value is not None else id_value
    if resolved is None:
        raise ValueError("Policy document must include a non-empty 'doc_id' or 'id'")
    return resolved


def _parse_policy_document(raw: Any) -> PolicyDocumentInput:
    if not isinstance(raw, Mapping):
        raise ValueError("Policy document entry must be a JSON object")
    doc_id = _parse_doc_id(raw)
    title = _parse_required_text(raw, "title")
    content = _parse_required_text(raw, "content")
    valid_from = _parse_valid_from(raw.get("valid_from"))
    return PolicyDocumentInput(
        doc_id=doc_id,
        title=title,
        content=content,
        valid_from=valid_from,
    )


def _parse_policy_payload(text: str) -> list[PolicyDocumentInput]:
    payload = json.loads(text)
    if isinstance(payload, Mapping):
        return [_parse_policy_document(payload)]
    if isinstance(payload, list):
        if not payload:
            raise ValueError("Policy payload list must not be empty")
        return [_parse_policy_document(entry) for entry in payload]
    raise ValueError("Policy payload must be a JSON object or non-empty list of objects")


def _extract_s3_locations(payload: Any) -> list[tuple[str, str]]:
    if not isinstance(payload, Mapping):
        raise ValueError("SQS message body must be a JSON object")
    s3_records = payload.get("Records")
    if not isinstance(s3_records, list) or not s3_records:
        raise ValueError("S3 event notification must contain a non-empty 'Records' list")

    locations: list[tuple[str, str]] = []
    for entry in s3_records:
        if not isinstance(entry, Mapping):
            raise ValueError("S3 event record must be a JSON object")
        s3_info = entry.get("s3")
        if not isinstance(s3_info, Mapping):
            raise ValueError("S3 event record is missing 's3' metadata")
        bucket_info = s3_info.get("bucket")
        object_info = s3_info.get("object")
        if not isinstance(bucket_info, Mapping) or not isinstance(object_info, Mapping):
            raise ValueError("S3 event record is missing bucket or object metadata")
        bucket_name = bucket_info.get("name")
        object_key = object_info.get("key")
        if not isinstance(bucket_name, str) or not bucket_name.strip():
            raise ValueError("S3 event record has an invalid bucket name")
        if not isinstance(object_key, str) or not object_key.strip():
            raise ValueError("S3 event record has an invalid object key")
        locations.append((bucket_name.strip(), unquote_plus(object_key)))
    return locations


def _build_embedder_from_env() -> TextEmbedder | None:
    raw_flag = os.environ.get("RESOLVEDESK_INGEST_EMBED")
    if raw_flag is not None and raw_flag.strip().lower() in {"0", "false"}:
        return None
    model_name = (
        os.environ.get("RESOLVEDESK_EMBEDDING_MODEL", "").strip() or _DEFAULT_EMBEDDING_MODEL
    )
    return FastEmbedTextEmbedder(model_name=model_name)


def handle_sqs_event(
    event: Mapping[str, Any],
    *,
    session_factory: sessionmaker[Session],
    s3_client: S3ObjectClient | None = None,
    embedder: TextEmbedder | None = None,
    expected_bucket: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Process an SQS batch of S3 policy notifications with partial failure reporting."""
    raw_records = event.get("Records")
    if not isinstance(raw_records, list):
        raise ValueError("SQS event must contain a 'Records' list")

    normalized_expected_bucket = expected_bucket.strip() if expected_bucket else None
    client = s3_client
    failures: list[dict[str, str]] = []

    for record in raw_records:
        if not isinstance(record, Mapping):
            raise ValueError("SQS record must be a JSON object")
        message_id = record.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip():
            raise ValueError("SQS record is missing a valid 'messageId'")

        try:
            body = record.get("body")
            if not isinstance(body, str):
                raise ValueError("SQS record body must be a JSON string")
            payload = json.loads(body)
            if isinstance(payload, Mapping) and payload.get("Event") == "s3:TestEvent":
                continue

            locations = _extract_s3_locations(payload)
            documents: list[PolicyDocumentInput] = []
            for bucket_name, object_key in locations:
                if (
                    normalized_expected_bucket is not None
                    and bucket_name != normalized_expected_bucket
                ):
                    raise ValueError("S3 event bucket does not match expected policy bucket")
                if client is None:
                    client = _default_s3_client()
                response = client.get_object(Bucket=bucket_name, Key=object_key)
                documents.extend(_parse_policy_payload(_read_s3_object_text(response)))

            with session_factory() as session:
                with session.begin():
                    ingest_policy_documents(
                        session,
                        documents,
                        chunk_strategy=_CHUNK_STRATEGY,
                        max_words=_MAX_WORDS,
                        overlap_words=_OVERLAP_WORDS,
                        embedder=embedder,
                    )
        except Exception as exc:
            logger.error(
                "Policy ingestion record failed message_id=%s error_type=%s",
                message_id,
                type(exc).__name__,
                extra={"message_id": message_id, "error_type": type(exc).__name__},
            )
            failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": failures}


def lambda_handler(
    event: Mapping[str, Any],
    context: object = None,
) -> dict[str, list[dict[str, str]]]:
    """AWS Lambda entrypoint for SQS policy ingestion."""
    del context
    expected_bucket = os.environ.get("POLICY_BUCKET_NAME", "").strip()
    if not expected_bucket:
        raise RuntimeError("POLICY_BUCKET_NAME must be configured for policy ingestion")
    database_url = resolve_database_url()
    embedder = _build_embedder_from_env()
    engine = _build_engine(database_url)
    try:
        session_factory = create_session_factory(engine)
        return handle_sqs_event(
            event,
            session_factory=session_factory,
            embedder=embedder,
            expected_bucket=expected_bucket,
        )
    finally:
        engine.dispose()
