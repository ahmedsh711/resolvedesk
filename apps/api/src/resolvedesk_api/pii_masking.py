"""Deterministic PII and secret masking backed by lazily loaded Presidio AnonymizerEngine."""

from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any


@dataclass(frozen=True, slots=True)
class _Span:
    start: int
    end: int
    entity_type: str
    score: float


_PRESIDIO_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _load_presidio_unlocked() -> tuple[Any, dict[str, Any], type[Any]]:
    from presidio_anonymizer import AnonymizerEngine
    from presidio_anonymizer.entities import OperatorConfig, RecognizerResult

    operators: dict[str, Any] = {
        "PERSON": OperatorConfig("replace", {"new_value": "<PERSON>"}),
        "EMAIL_ADDRESS": OperatorConfig("replace", {"new_value": "<EMAIL_ADDRESS>"}),
        "PHONE_NUMBER": OperatorConfig("replace", {"new_value": "<PHONE_NUMBER>"}),
        "CREDIT_CARD": OperatorConfig("replace", {"new_value": "<CREDIT_CARD>"}),
        "US_SSN": OperatorConfig("replace", {"new_value": "<US_SSN>"}),
        "BANK_ACCOUNT": OperatorConfig("replace", {"new_value": "<BANK_ACCOUNT>"}),
        "SECRET": OperatorConfig("replace", {"new_value": "<SECRET>"}),
    }
    engine = AnonymizerEngine()  # type: ignore[no-untyped-call]
    return engine, operators, RecognizerResult


def _get_presidio() -> tuple[Any, dict[str, Any], type[Any]]:
    """Lazily import and initialize Presidio once per process in a thread-safe manner."""
    if _load_presidio_unlocked.cache_info().currsize:
        return _load_presidio_unlocked()
    with _PRESIDIO_LOCK:
        return _load_presidio_unlocked()

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-~+/]+=*", re.IGNORECASE),
    re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{8,}", re.IGNORECASE),
    re.compile(r"\b(?:pk|sk)-lf-[A-Za-z0-9_-]+"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAQ\.[A-Za-z0-9_-]{12,}|\bAQ[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"""(?i)\b(?:api_)?key=(?:"[^"]*"|'[^']*'|[^&\s"'<>\\,;)]+)"""),
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9._%+-])"
)
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_IBAN_RE = re.compile(
    r"\b[A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}(?: (?=[A-Z0-9]*\d)[A-Z0-9]{1,4})?)\b"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<![\dA-Za-z])(?:\d[ -]?){12,18}\d(?![\dA-Za-z])")
_PHONE_PATTERNS: tuple[tuple[re.Pattern[str], int, int], ...] = (
    (re.compile(r"(?<!\w)\+\d{1,3}(?:[\s.-]?\(?\d{1,4}\)?){2,5}(?!\w)"), 7, 15),
    (
        re.compile(
            r"(?<![\dA-Za-z])(?:\(\d{3}\)[\s.-]?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?![\dA-Za-z])"
        ),
        10,
        10,
    ),
    (re.compile(r"(?<![\dA-Za-z])00\d{1,3}[\s.-](?:\d[\s.-]?){6,12}\d(?![\dA-Za-z])"), 9, 16),
)

def _digit_count(value: str) -> int:
    return sum(ch.isdigit() for ch in value)


def _normalize_known_values(values: Sequence[str], *, param_name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray)):
        raise TypeError(f"{param_name} must be a sequence of strings, not {type(values).__name__}")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise TypeError(f"{param_name} entries must be strings, not {type(item).__name__}")
        stripped = item.strip()
        if not stripped:
            continue
        key = stripped.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(stripped)
    cleaned.sort(key=len, reverse=True)
    return tuple(cleaned)


def _resolve_overlaps(results: list[_Span]) -> list[_Span]:
    """Merge overlapping spans while keeping the highest-priority entity label."""
    if len(results) <= 1:
        return results

    prioritized = sorted(
        results,
        key=lambda r: (-r.score, -(r.end - r.start), r.start),
    )
    accepted: list[_Span] = []
    for candidate in prioritized:
        start = candidate.start
        end = candidate.end
        score = candidate.score
        entity_type = candidate.entity_type

        overlapping_indices: list[int] = []
        for idx, existing in enumerate(accepted):
            if start < existing.end and end > existing.start:
                overlapping_indices.append(idx)

        if not overlapping_indices:
            accepted.append(candidate)
            continue

        # Extend the highest-priority existing span to cover the entire overlap union
        # so no partial characters leak between conflicting regex matches.
        target_idx = overlapping_indices[0]
        target = accepted[target_idx]
        merged_start = min(start, target.start)
        merged_end = max(end, target.end)
        merged_type = target.entity_type
        merged_score = target.score

        for extra_idx in reversed(overlapping_indices[1:]):
            extra = accepted.pop(extra_idx)
            merged_start = min(merged_start, extra.start)
            merged_end = max(merged_end, extra.end)

        if score > merged_score:
            merged_type = entity_type
            merged_score = score

        accepted[target_idx] = _Span(
            start=merged_start,
            end=merged_end,
            entity_type=merged_type,
            score=merged_score,
        )

    accepted.sort(key=lambda r: (r.start, r.end))
    return accepted


def _detect_entities(
    text: str,
    *,
    known_names: tuple[str, ...],
    known_emails: tuple[str, ...],
) -> list[_Span]:
    results: list[_Span] = []

    for name in known_names:
        pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.IGNORECASE)
        for match in pattern.finditer(text):
            results.append(_Span(match.start(), match.end(), "PERSON", 1.0))

    for email in known_emails:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9._%+-]){re.escape(email)}(?![A-Za-z0-9._%+-])",
            re.IGNORECASE,
        )
        for match in pattern.finditer(text):
            results.append(_Span(match.start(), match.end(), "EMAIL_ADDRESS", 1.0))

    for secret_re in _SECRET_PATTERNS:
        for match in secret_re.finditer(text):
            results.append(_Span(match.start(), match.end(), "SECRET", 1.0))

    for match in _EMAIL_RE.finditer(text):
        results.append(_Span(match.start(), match.end(), "EMAIL_ADDRESS", 0.95))

    for match in _SSN_RE.finditer(text):
        results.append(_Span(match.start(), match.end(), "US_SSN", 0.95))

    for match in _IBAN_RE.finditer(text):
        compact_len = len(match.group(0).replace(" ", ""))
        if 15 <= compact_len <= 34:
            results.append(_Span(match.start(), match.end(), "BANK_ACCOUNT", 0.95))

    for match in _CARD_CANDIDATE_RE.finditer(text):
        digits = _digit_count(match.group(0))
        if 13 <= digits <= 19:
            results.append(_Span(match.start(), match.end(), "CREDIT_CARD", 0.92))

    for phone_re, min_digits, max_digits in _PHONE_PATTERNS:
        for match in phone_re.finditer(text):
            digits = _digit_count(match.group(0))
            if min_digits <= digits <= max_digits:
                results.append(_Span(match.start(), match.end(), "PHONE_NUMBER", 0.80))

    return _resolve_overlaps(results)


def _mask_text_normalized(
    text: str,
    *,
    known_names: tuple[str, ...],
    known_emails: tuple[str, ...],
) -> str:
    if not text:
        return text
    detections = _detect_entities(
        text,
        known_names=known_names,
        known_emails=known_emails,
    )
    if not detections:
        return text
    anonymizer, operators, recognizer_result_cls = _get_presidio()
    analyzer_results = [
        recognizer_result_cls(span.entity_type, span.start, span.end, span.score)
        for span in detections
    ]
    anonymized = anonymizer.anonymize(
        text=text,
        analyzer_results=analyzer_results,
        operators=operators,
    )
    return str(anonymized.text)


def mask_pii_text(
    text: str,
    *,
    known_names: Sequence[str] = (),
    known_emails: Sequence[str] = (),
) -> str:
    """Redact known PII, contact details, payment identifiers, and secrets from text."""
    normalized_names = _normalize_known_values(known_names, param_name="known_names")
    normalized_emails = _normalize_known_values(known_emails, param_name="known_emails")
    if not isinstance(text, str):
        raise TypeError(f"text must be a string, not {type(text).__name__}")
    return _mask_text_normalized(
        text,
        known_names=normalized_names,
        known_emails=normalized_emails,
    )


def _mask_payload_normalized(
    payload: Any,
    *,
    known_names: tuple[str, ...],
    known_emails: tuple[str, ...],
) -> Any:
    if isinstance(payload, str):
        return _mask_text_normalized(
            payload,
            known_names=known_names,
            known_emails=known_emails,
        )
    if isinstance(payload, list):
        return [
            _mask_payload_normalized(item, known_names=known_names, known_emails=known_emails)
            for item in payload
        ]
    if isinstance(payload, tuple):
        return tuple(
            _mask_payload_normalized(item, known_names=known_names, known_emails=known_emails)
            for item in payload
        )
    if isinstance(payload, dict):
        return {
            _mask_payload_normalized(key, known_names=known_names, known_emails=known_emails): (
                _mask_payload_normalized(value, known_names=known_names, known_emails=known_emails)
            )
            for key, value in payload.items()
        }
    return payload


def mask_pii_payload(
    payload: Any,
    *,
    known_names: Sequence[str] = (),
    known_emails: Sequence[str] = (),
) -> Any:
    """Recursively mask strings in nested containers without mutating caller objects."""
    normalized_names = _normalize_known_values(known_names, param_name="known_names")
    normalized_emails = _normalize_known_values(known_emails, param_name="known_emails")
    return _mask_payload_normalized(
        payload,
        known_names=normalized_names,
        known_emails=normalized_emails,
    )
