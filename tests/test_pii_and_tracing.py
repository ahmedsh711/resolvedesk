"""Offline unit tests for Presidio PII masking and Langfuse case tracing."""

from __future__ import annotations

import copy
import math
import subprocess
import sys
import threading
from typing import Any

import pytest
from resolvedesk_api.pii_masking import mask_pii_payload, mask_pii_text
from resolvedesk_api.tracing import (
    CaseTracer,
    CaseTraceRecord,
    InMemoryCaseTracer,
    LangfuseCaseTracer,
    create_tracer_from_env,
    should_sample,
)


class _FakeObservation:
    def __init__(self, kwargs: dict[str, Any]) -> None:
        self.kwargs = kwargs
        self.children: list[_FakeObservation] = []
        self.ended = False

    def start_observation(self, **kwargs: Any) -> _FakeObservation:
        child = _FakeObservation(kwargs)
        self.children.append(child)
        return child

    def end(self, *, end_time: int | None = None) -> _FakeObservation:
        self.ended = True
        return self


class _FakeLangfuseClient:
    def __init__(
        self,
        *,
        raise_on_start: Exception | None = None,
        raise_on_flush: Exception | None = None,
    ) -> None:
        self.observations: list[_FakeObservation] = []
        self.flush_calls = 0
        self._raise_on_start = raise_on_start
        self._raise_on_flush = raise_on_flush

    def start_observation(self, **kwargs: Any) -> _FakeObservation:
        if self._raise_on_start is not None:
            raise self._raise_on_start
        obs = _FakeObservation(kwargs)
        self.observations.append(obs)
        return obs

    def flush(self) -> None:
        self.flush_calls += 1
        if self._raise_on_flush is not None:
            raise self._raise_on_flush


def test_pii_masking_lazy_loads_presidio_only_when_redacting() -> None:
    script = """
import sys
from resolvedesk_api.pii_masking import mask_pii_text

assert "presidio_anonymizer" not in sys.modules
clean = "Hello, how can I check my balance?"
assert mask_pii_text(clean) == clean
assert "presidio_anonymizer" not in sys.modules

sample = (
    "Customer Maya Carter email maya.carter@example.bank "
    "card 4532-0151-1283-0366 ssn 123-45-6789 token Bearer superSecretTok123"
)
masked = mask_pii_text(
    sample,
    known_names=["Maya Carter"],
    known_emails=["maya.carter@example.bank"],
)
assert masked == (
    "Customer <PERSON> email <EMAIL_ADDRESS> "
    "card <CREDIT_CARD> ssn <US_SSN> token <SECRET>"
)
assert "presidio_anonymizer" in sys.modules
"""
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_mask_known_names_case_insensitive_word_boundary() -> None:
    text = "Customer Maya Carter spoke with maya carter. Mayan history is unrelated."
    masked = mask_pii_text(text, known_names=["Maya Carter"])
    assert "Maya Carter" not in masked
    assert "maya carter" not in masked
    assert masked.count("<PERSON>") == 2
    assert "Mayan" in masked


def test_mask_known_names_and_emails_exact() -> None:
    text = "Reach maya.carter@example.bank or MAYA.CARTER@EXAMPLE.BANK about Maya."
    masked = mask_pii_text(
        text,
        known_names=["Maya"],
        known_emails=["maya.carter@example.bank"],
    )
    assert "maya.carter@example.bank" not in masked.lower()
    assert masked.count("<EMAIL_ADDRESS>") == 2
    assert "<PERSON>" in masked


def test_mask_generic_emails() -> None:
    text = "Forward receipt to alice.smith+bank@sub.example.org today."
    masked = mask_pii_text(text)
    assert "alice.smith+bank@sub.example.org" not in masked
    assert "<EMAIL_ADDRESS>" in masked


@pytest.mark.parametrize(
    "phone",
    [
        "+1 (415) 555-0199",
        "+44 20 7946 0958",
        "+20 10 1234 5678",
        "555-123-4567",
        "(555) 123-4567",
        "555.123.4567",
    ],
)
def test_mask_phone_numbers(phone: str) -> None:
    masked = mask_pii_text(f"Please call {phone} soon.")
    assert phone not in masked
    assert "<PHONE_NUMBER>" in masked


def test_phone_masking_avoids_short_ids_dates_and_amounts() -> None:
    text = "Case 12345 on 2026-12-28 for $1,234.56 (ref TX-987654, order 445566)."
    assert mask_pii_text(text) == text


@pytest.mark.parametrize(
    "card",
    [
        "4532015112830366",
        "4532 0151 1283 0366",
        "4532-0151-1283-0366",
        "3412 345678 90123",
        "1234 5678 9012 3456 789",
    ],
)
def test_mask_card_numbers(card: str) -> None:
    masked = mask_pii_text(f"Card used: {card}.")
    assert card not in masked
    assert "<CREDIT_CARD>" in masked


def test_mask_ssn_and_iban() -> None:
    ssn = "123-45-6789"
    iban = "GB82WEST12345698765432"
    masked = mask_pii_text(f"SSN {ssn} and IBAN {iban}")
    assert ssn not in masked
    assert iban not in masked
    assert "<US_SSN>" in masked
    assert "<BANK_ACCOUNT>" in masked


@pytest.mark.parametrize(
    "iban",
    [
        "GB82 WEST 1234 5698 7654 32",
        "DE89 3704 0044 0532 0130 00",
        "FR14 2004 1010 0505 0001 3M02 606",
    ],
)
def test_mask_spaced_iban(iban: str) -> None:
    masked = mask_pii_text(f"IBAN {iban} END")
    assert masked == "IBAN <BANK_ACCOUNT> END"
    assert not any(ch.isdigit() for ch in masked)


@pytest.mark.parametrize(
    ("secret", "raw_fragment"),
    [
        ("Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig", "eyJhbGciOiJSUzI1NiJ9.payload.sig"),
        ("Basic dXNlcjpzZWNyZXQ=", "dXNlcjpzZWNyZXQ="),
        ("pk-" + "lf-dummyPublicToken1234", "dummyPublicToken1234"),
        ("sk-" + "lf-dummyPrivateToken1234", "dummyPrivateToken1234"),
        ("AIza" + "SyDummy" + "1234" * 5, "1234" * 5),
        ("AQ." + "AbCdEfGhIjKlMnOpQrSt1234", "AbCdEfGhIjKlMnOpQrSt1234"),
        ("sk-" + "dummySecretValue1234567890", "dummySecretValue1234567890"),
        ("key=super_secret_query_val", "super_secret_query_val"),
        ("api_key=another_secret_val", "another_secret_val"),
        ('key="quoted secret value"', "quoted secret value"),
        ("api_key='single quoted secret'", "single quoted secret"),
    ],
)
def test_mask_secrets_and_tokens(secret: str, raw_fragment: str) -> None:
    masked = mask_pii_text(f"Header: {secret} done")
    assert raw_fragment not in masked
    assert "<SECRET>" in masked


def test_mask_overlapping_spans_cleanly() -> None:
    text = "Maya Carter card 4532-0151-1283-0366 email maya.carter@example.bank"
    masked = mask_pii_text(
        text,
        known_names=["Maya", "Maya Carter"],
        known_emails=["maya.carter@example.bank"],
    )
    assert "Maya" not in masked
    assert "Carter" not in masked
    assert "4532" not in masked
    assert "0366" not in masked
    assert "maya.carter@example.bank" not in masked
    assert masked == "<PERSON> card <CREDIT_CARD> email <EMAIL_ADDRESS>"


def test_mask_partial_overlap_phone_and_card_leaks_zero_digits() -> None:
    overlapping = mask_pii_text("Ref +1 4532-0151-1283 end")
    assert overlapping == "Ref <CREDIT_CARD> end"
    assert not any(ch.isdigit() for ch in overlapping)

    with_plus_and_card = mask_pii_text("Ref +1 4532-0151-1283-0366 end")
    assert "<CREDIT_CARD>" in with_plus_and_card
    assert not any(ch.isdigit() for ch in with_plus_and_card)


def test_mask_empty_and_known_sequence_validation() -> None:
    assert mask_pii_text("") == ""
    assert mask_pii_text("No PII here.") == "No PII here."
    with pytest.raises(TypeError):
        mask_pii_text("Maya", known_names="Maya")
    with pytest.raises(TypeError):
        mask_pii_text("a@b.com", known_emails="a@b.com")
    assert mask_pii_text("Maya", known_names=["  ", ""]) == "Maya"


def test_mask_pii_payload_nested_and_immutable() -> None:
    original: dict[str, Any] = {
        "maya.carter@example.bank": "Maya Carter",
        "nested": [
            {"card": "4532 0151 1283 0366", "count": 3, "ratio": 0.5, "ok": True, "err": None},
            ("call +1-555-234-5678", "Bearer secretTokenValue12345"),
        ],
        "amount_minor": 3500,
    }
    snapshot = copy.deepcopy(original)

    masked = mask_pii_payload(
        original,
        known_names=["Maya Carter"],
        known_emails=["maya.carter@example.bank"],
    )

    assert original == snapshot
    assert masked is not original
    assert "maya.carter@example.bank" not in masked
    assert masked["<EMAIL_ADDRESS>"] == "<PERSON>"
    assert masked["nested"][0]["card"] == "<CREDIT_CARD>"
    assert masked["nested"][0]["count"] == 3
    assert masked["nested"][0]["ratio"] == 0.5
    assert masked["nested"][0]["ok"] is True
    assert masked["nested"][0]["err"] is None
    assert isinstance(masked["nested"][1], tuple)
    assert masked["nested"][1][0] == "call <PHONE_NUMBER>"
    assert masked["nested"][1][1] == "<SECRET>"
    assert masked["amount_minor"] == 3500


def test_should_sample_determinism_and_validation() -> None:
    assert should_sample("trace-1", 0.0) is False
    assert should_sample("trace-1", 1.0) is True
    first = should_sample("trace-deterministic-abc", 0.5)
    assert all(should_sample("trace-deterministic-abc", 0.5) == first for _ in range(10))

    picked = sum(should_sample(f"trace-{i}", 0.25) for i in range(400))
    assert 60 <= picked <= 140

    for bad in (True, False, -0.01, 1.01, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            should_sample("trace-1", bad)


def _sample_record() -> CaseTraceRecord:
    return CaseTraceRecord(
        trace_id="0123456789abcdef0123456789abcdef",
        case_id="CASE-100",
        conversation_id="conv-1",
        model="gemini-3.5-flash-lite",
        prompt_version="agent_v1",
        search_latency_ms=42.5,
        model_calls=2,
        gate_verdict="needs_human",
        reason_code="amount_limit",
        cost_microusd=1250,
        total_latency_ms=410.0,
        handover=True,
        spans=[
            {
                "name": "policy_search",
                "query": "Refund for Maya Carter card 4532-0151-1283-0366",
                "email": "maya.carter@example.bank",
                "token": "Bearer superSecretToken999",
            }
        ],
    )


def test_in_memory_case_tracer_masks_and_snapshots() -> None:
    tracer = InMemoryCaseTracer()
    assert isinstance(tracer, CaseTracer)
    tracer.record_case_turn(
        _sample_record(),
        known_names=["Maya Carter"],
        known_emails=["maya.carter@example.bank"],
    )
    tracer.flush()

    records = tracer.records
    assert len(records) == 1
    serialized = repr(records)
    for forbidden in (
        "Maya Carter",
        "maya.carter@example.bank",
        "4532-0151-1283-0366",
        "superSecretToken999",
    ):
        assert forbidden not in serialized

    records[0]["case_id"] = "MUTATED"
    assert tracer.records[0]["case_id"] == "CASE-100"

    tracer.clear()
    assert tracer.records == []


def test_in_memory_case_tracer_thread_safety() -> None:
    tracer = InMemoryCaseTracer()
    base = _sample_record()

    def _worker(idx: int) -> None:
        rec = base.model_copy(update={"trace_id": f"{idx:032x}"})
        tracer.record_case_turn(rec, known_names=["Maya Carter"])

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(tracer.records) == 16


def test_langfuse_tracer_noop_without_keys() -> None:
    tracer = LangfuseCaseTracer(public_key="", secret_key=None, host="https://cloud.langfuse.com")
    tracer.record_case_turn(_sample_record(), known_names=["Maya Carter"])
    tracer.flush()


def test_langfuse_tracer_respects_sample_rate() -> None:
    fake = _FakeLangfuseClient()
    off = LangfuseCaseTracer(client=fake, sample_rate=0.0)
    off.record_case_turn(_sample_record())
    assert fake.observations == []

    on = LangfuseCaseTracer(client=fake, sample_rate=1.0)
    on.record_case_turn(_sample_record(), known_names=["Maya Carter"])
    assert len(fake.observations) == 1
    assert fake.observations[0].ended is True
    assert len(fake.observations[0].children) == 1
    assert fake.observations[0].children[0].ended is True


def test_langfuse_tracer_masks_entire_payload_before_emit() -> None:
    fake = _FakeLangfuseClient()
    tracer = LangfuseCaseTracer(client=fake, sample_rate=1.0)
    rec = _sample_record().model_copy(
        update={"reason_code": "Caller Maya Carter email maya.carter@example.bank"}
    )
    tracer.record_case_turn(
        rec,
        known_names=["Maya Carter"],
        known_emails=["maya.carter@example.bank"],
    )
    tracer.flush()

    assert fake.flush_calls == 1
    assert len(fake.observations) == 1
    obs = fake.observations[0]
    payload_repr = repr(obs.kwargs) + repr([c.kwargs for c in obs.children])
    for forbidden in (
        "Maya Carter",
        "maya.carter@example.bank",
        "4532-0151-1283-0366",
        "superSecretToken999",
    ):
        assert forbidden not in payload_repr
    assert "<PERSON>" in payload_repr
    assert "<EMAIL_ADDRESS>" in payload_repr
    assert "<CREDIT_CARD>" in payload_repr
    assert "<SECRET>" in payload_repr
    assert obs.kwargs["trace_context"] == {"trace_id": "0123456789abcdef0123456789abcdef"}


def test_langfuse_tracer_swallows_sdk_errors(caplog: pytest.LogCaptureFixture) -> None:
    basic_token = "dXNlcjp" + "zZWNyZXQ="
    auth_header = f"Basic {basic_token}"
    pk_key = "pk-" + "lf-shouldNotAppearInLogs"
    fake = _FakeLangfuseClient(
        raise_on_start=RuntimeError(f"network down {auth_header} {pk_key} Maya Carter"),
        raise_on_flush=RuntimeError(f"flush timeout {auth_header}"),
    )
    tracer = LangfuseCaseTracer(client=fake, sample_rate=1.0)
    with caplog.at_level("WARNING", logger="resolvedesk_api.tracing"):
        tracer.record_case_turn(_sample_record(), known_names=["Maya Carter"])
        tracer.flush()
    assert fake.flush_calls == 1
    assert "RuntimeError" in caplog.text
    for forbidden in (auth_header, basic_token, pk_key, "Maya Carter", "network down"):
        assert forbidden not in caplog.text


def test_langfuse_tracer_derives_valid_otel_trace_id_for_non_hex_id() -> None:
    fake = _FakeLangfuseClient()
    tracer = LangfuseCaseTracer(client=fake, sample_rate=1.0)
    rec = _sample_record().model_copy(update={"trace_id": "case-turn-maya.carter@example.bank"})
    tracer.record_case_turn(rec, known_emails=["maya.carter@example.bank"])

    obs = fake.observations[0]
    otel_id = obs.kwargs["trace_context"]["trace_id"]
    assert len(otel_id) == 32
    assert all(ch in "0123456789abcdef" for ch in otel_id)
    assert "maya.carter@example.bank" not in repr(obs.kwargs)


def test_langfuse_tracer_with_real_sdk_and_in_memory_exporter() -> None:
    from langfuse import Langfuse
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    local_public = "-".join(("local", "test", "pub"))
    local_secret = "-".join(("local", "test", "sec"))
    client = Langfuse(
        public_key=local_public,
        secret_key=local_secret,
        span_exporter=exporter,
        tracing_enabled=True,
    )
    try:
        tracer = LangfuseCaseTracer(client=client, sample_rate=1.0)
        rec = _sample_record().model_copy(
            update={"reason_code": "Caller Maya Carter email maya.carter@example.bank"}
        )
        tracer.record_case_turn(
            rec,
            known_names=["Maya Carter"],
            known_emails=["maya.carter@example.bank"],
        )
        tracer.flush()
        spans = exporter.get_finished_spans()
        assert len(spans) == 2
        exported = repr([dict(span.attributes or {}) for span in spans])
        for forbidden in (
            "Maya Carter",
            "maya.carter@example.bank",
            "4532-0151-1283-0366",
            "superSecretToken999",
        ):
            assert forbidden not in exported
        assert "<PERSON>" in exported
        assert "<EMAIL_ADDRESS>" in exported
        assert "<CREDIT_CARD>" in exported
        assert "<SECRET>" in exported
    finally:
        client.shutdown()


def test_create_tracer_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.25")

    tracer = create_tracer_from_env()
    assert isinstance(tracer, LangfuseCaseTracer)
    tracer.record_case_turn(_sample_record())

    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "not-a-number-secret")
    with pytest.raises(ValueError) as exc_info:
        create_tracer_from_env()
    assert "not-a-number-secret" not in str(exc_info.value)

    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1.5")
    with pytest.raises(ValueError):
        create_tracer_from_env()
