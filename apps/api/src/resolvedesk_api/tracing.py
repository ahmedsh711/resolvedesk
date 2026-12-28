"""PII-masked case tracing with deterministic sampling and Langfuse v5 adapter."""

from __future__ import annotations

import copy
import hashlib
import logging
import math
import os
import re
import threading
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from resolvedesk_api.pii_masking import mask_pii_payload, mask_pii_text

logger = logging.getLogger(__name__)

_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")


class CaseTraceRecord(BaseModel):
    """Structured telemetry record for a single customer case turn."""

    model_config = ConfigDict(frozen=True)

    trace_id: str
    case_id: str
    conversation_id: str
    model: str
    prompt_version: str
    search_latency_ms: float = 0.0
    model_calls: int = 0
    gate_verdict: str | None = None
    reason_code: str | None = None
    cost_microusd: int = 0
    total_latency_ms: float = 0.0
    handover: bool = False
    spans: list[dict[str, Any]] = Field(default_factory=list)


@runtime_checkable
class CaseTracer(Protocol):
    """Port for emitting masked per-turn case traces."""

    def record_case_turn(
        self,
        record: CaseTraceRecord,
        *,
        known_names: Sequence[str] = (),
        known_emails: Sequence[str] = (),
    ) -> None: ...

    def flush(self) -> None: ...


def _validate_sample_rate(sample_rate: float) -> float:
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, (int, float)):
        raise ValueError("sample_rate must be a finite float between 0.0 and 1.0")
    rate = float(sample_rate)
    if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
        raise ValueError("sample_rate must be a finite float between 0.0 and 1.0")
    return rate


def should_sample(trace_id: str, sample_rate: float) -> bool:
    """Deterministically sample a trace ID in [0.0, 1.0] using SHA-256."""
    rate = _validate_sample_rate(sample_rate)
    if rate == 0.0:
        return False
    if rate == 1.0:
        return True
    digest = hashlib.sha256(trace_id.encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return bucket < rate


def _to_otel_trace_id(value: str) -> str:
    if _HEX_32_RE.fullmatch(value):
        return value
    return hashlib.sha256(value.encode("utf-8")).digest()[:16].hex()


class InMemoryCaseTracer:
    """Thread-safe in-memory tracer that masks all PII prior to storage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []

    def record_case_turn(
        self,
        record: CaseTraceRecord,
        *,
        known_names: Sequence[str] = (),
        known_emails: Sequence[str] = (),
    ) -> None:
        masked: dict[str, Any] = mask_pii_payload(
            record.model_dump(mode="python"),
            known_names=known_names,
            known_emails=known_emails,
        )
        with self._lock:
            self._records.append(masked)

    @property
    def records(self) -> list[dict[str, Any]]:
        """Return a deep-copied snapshot of stored masked trace records."""
        with self._lock:
            return copy.deepcopy(self._records)

    def clear(self) -> None:
        """Remove all stored trace records."""
        with self._lock:
            self._records.clear()

    def flush(self) -> None:
        """No-op flush for in-memory storage."""


class LangfuseCaseTracer:
    """Langfuse v5 adapter that samples deterministically and masks all fields before emit."""

    def __init__(
        self,
        *,
        public_key: str | None = None,
        secret_key: str | None = None,
        host: str | None = None,
        sample_rate: float = 1.0,
        client: Any | None = None,
    ) -> None:
        self._sample_rate = _validate_sample_rate(sample_rate)
        self._client: Any | None = client

        if self._client is None:
            clean_public = (public_key or "").strip()
            clean_secret = (secret_key or "").strip()
            clean_host = (host or "").strip() or None
            if clean_public and clean_secret:
                try:
                    from langfuse import Langfuse

                    kwargs: dict[str, Any] = {
                        "public_key": clean_public,
                        "secret_key": clean_secret,
                    }
                    if clean_host is not None:
                        kwargs["base_url"] = clean_host
                    self._client = Langfuse(**kwargs)
                except Exception as exc:
                    logger.warning("Langfuse client init failed: %s", mask_pii_text(str(exc)))
                    self._client = None

    def record_case_turn(
        self,
        record: CaseTraceRecord,
        *,
        known_names: Sequence[str] = (),
        known_emails: Sequence[str] = (),
    ) -> None:
        if self._client is None:
            return
        if not should_sample(record.trace_id, self._sample_rate):
            return

        masked: dict[str, Any] = mask_pii_payload(
            record.model_dump(mode="python"),
            known_names=known_names,
            known_emails=known_emails,
        )
        otel_trace_id = _to_otel_trace_id(str(masked["trace_id"]))
        spans: list[dict[str, Any]] = masked.get("spans", [])
        metadata = {
            "trace_id": masked["trace_id"],
            "case_id": masked["case_id"],
            "conversation_id": masked["conversation_id"],
            "model": masked["model"],
            "prompt_version": masked["prompt_version"],
            "search_latency_ms": masked["search_latency_ms"],
            "model_calls": masked["model_calls"],
            "gate_verdict": masked["gate_verdict"],
            "reason_code": masked["reason_code"],
            "cost_microusd": masked["cost_microusd"],
            "total_latency_ms": masked["total_latency_ms"],
            "handover": masked["handover"],
        }

        try:
            root_span = self._client.start_observation(
                trace_context={"trace_id": otel_trace_id},
                name="case_turn",
                as_type="span",
                version=masked["prompt_version"],
                metadata=metadata,
            )
            for span_data in spans:
                span_name = str(span_data.get("name", "span"))
                child = root_span.start_observation(
                    name=span_name,
                    as_type="span",
                    metadata=span_data,
                )
                child.end()
            root_span.end()
        except Exception as exc:
            logger.warning(
                "Langfuse trace emit failed: %s",
                mask_pii_text(
                    str(exc),
                    known_names=known_names,
                    known_emails=known_emails,
                ),
            )

    def flush(self) -> None:
        if self._client is None:
            return
        try:
            self._client.flush()
        except Exception as exc:
            logger.warning("Langfuse flush failed: %s", mask_pii_text(str(exc)))


def create_tracer_from_env() -> CaseTracer:
    """Create a LangfuseCaseTracer configured from environment variables."""
    raw_rate = os.getenv("LANGFUSE_SAMPLE_RATE", "").strip()
    if not raw_rate:
        sample_rate = 1.0
    else:
        try:
            parsed = float(raw_rate)
        except ValueError as exc:
            raise ValueError(f"Invalid LANGFUSE_SAMPLE_RATE: {raw_rate!r}") from exc
        sample_rate = _validate_sample_rate(parsed)

    return LangfuseCaseTracer(
        public_key=os.getenv("LANGFUSE_PUBLIC_KEY"),
        secret_key=os.getenv("LANGFUSE_SECRET_KEY"),
        host=os.getenv("LANGFUSE_HOST"),
        sample_rate=sample_rate,
    )
