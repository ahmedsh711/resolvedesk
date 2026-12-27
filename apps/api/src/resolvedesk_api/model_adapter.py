"""OpenAI-compatible model adapter with bounded retries and secret redaction."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import openai
from resolvedesk_core.ports import ModelMessage, ModelResponse, ModelUsage

GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

_RETRY_DELAY_BUFFER_S = 2.0
_MAX_BACKOFF_S = 60.0
_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_QUERY_KEY_RE = re.compile(r"([?&]key=)[^&\s\"'<>\\]+", re.IGNORECASE)
_API_KEY_RE = re.compile(r"((?:^|[\s?&,;\"'(])api_key=)[^&\s\"'<>\\,;)]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE)
_GOOGLE_KEY_RE = re.compile(r"AIza[A-Za-z0-9_-]{20,}")
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")

_DAILY_QUOTA_RE = re.compile(
    r"PerDay|RequestsPerDay|InputTokensPerModelPerDay",
    re.IGNORECASE,
)

_RETRY_DELAY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'"retryDelay"\s*:\s*"([0-9]+(?:\.[0-9]+)?)s"', re.IGNORECASE),
    re.compile(r"""retryDelay['"]?\s*[:=]\s*['"]?([0-9]+(?:\.[0-9]+)?)s""", re.IGNORECASE),
    re.compile(r"Please retry in\s+([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE),
)

_CONNECTION_ERROR_NAMES: frozenset[str] = frozenset(
    {
        "APIConnectionError",
        "APITimeoutError",
        "ConnectError",
        "ReadTimeout",
        "TimeoutException",
    }
)
_CONNECTION_ERROR_SUBSTRINGS: tuple[str, ...] = (
    "connection reset",
    "getaddrinfo failed",
    "name or service not known",
    "server disconnected",
    "temporarily unavailable",
)


def redact_model_secrets(text: str) -> str:
    """Scrub bearer tokens, query/api_key params, and common API key prefixes."""
    redacted = _QUERY_KEY_RE.sub(r"\1[REDACTED]", text)
    redacted = _API_KEY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _GOOGLE_KEY_RE.sub("[REDACTED]", redacted)
    return _OPENAI_KEY_RE.sub("[REDACTED]", redacted)


def _parse_retry_delay_seconds(error_text: str) -> float | None:
    for pattern in _RETRY_DELAY_PATTERNS:
        match = pattern.search(error_text)
        if match is not None:
            return float(match.group(1))
    return None


def _is_daily_quota_error(error_text: str) -> bool:
    return _DAILY_QUOTA_RE.search(error_text) is not None


def _is_retryable_error(exc: BaseException, error_text: str) -> bool:
    if _is_daily_quota_error(error_text):
        return False

    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return status_code in _TRANSIENT_STATUS_CODES

    if isinstance(
        exc,
        (openai.APIConnectionError, openai.APITimeoutError, TimeoutError, ConnectionError),
    ):
        return True
    if type(exc).__name__ in _CONNECTION_ERROR_NAMES:
        return True

    lowered = error_text.lower()
    return any(substring in lowered for substring in _CONNECTION_ERROR_SUBSTRINGS)


def _compute_backoff_seconds(attempt: int, error_text: str) -> float:
    parsed_delay = _parse_retry_delay_seconds(error_text)
    if parsed_delay is not None:
        return min(_MAX_BACKOFF_S, parsed_delay + _RETRY_DELAY_BUFFER_S)
    return min(_MAX_BACKOFF_S, float(2.0**attempt))


def _is_real_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


@dataclass(frozen=True, slots=True)
class OpenAIModelConfig:
    """Validated configuration for an OpenAI-compatible chat completions provider."""

    model: str
    api_key: str = field(repr=False)
    base_url: str | None = None
    input_cost_per_million: float = 0.0
    output_cost_per_million: float = 0.0
    max_retries: int = 3
    default_timeout_s: float = 30.0

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise ValueError("model must be a non-empty string")
        if not self.api_key.strip():
            raise ValueError("api_key must be a non-empty string")
        if (
            not _is_real_number(self.input_cost_per_million)
            or not math.isfinite(self.input_cost_per_million)
            or self.input_cost_per_million < 0
        ):
            raise ValueError("input_cost_per_million must be a non-negative finite number")
        if (
            not _is_real_number(self.output_cost_per_million)
            or not math.isfinite(self.output_cost_per_million)
            or self.output_cost_per_million < 0
        ):
            raise ValueError("output_cost_per_million must be a non-negative finite number")
        if (
            isinstance(self.max_retries, bool)
            or not isinstance(self.max_retries, int)
            or self.max_retries < 0
        ):
            raise ValueError("max_retries must be a non-negative integer")
        if (
            not _is_real_number(self.default_timeout_s)
            or not math.isfinite(self.default_timeout_s)
            or self.default_timeout_s <= 0
        ):
            raise ValueError("default_timeout_s must be a positive finite number")


def create_gemini_openai_config(
    model: str,
    api_key: str,
    *,
    max_retries: int = 3,
    default_timeout_s: float = 30.0,
) -> OpenAIModelConfig:
    """Create a configuration targeting Gemini's OpenAI-compatible endpoint."""
    return OpenAIModelConfig(
        model=model,
        api_key=api_key,
        base_url=GEMINI_OPENAI_BASE_URL,
        max_retries=max_retries,
        default_timeout_s=default_timeout_s,
    )


def create_openrouter_config(
    model: str,
    api_key: str,
    *,
    input_cost_per_million: float = 0.0,
    output_cost_per_million: float = 0.0,
    max_retries: int = 3,
    default_timeout_s: float = 30.0,
) -> OpenAIModelConfig:
    """Create a configuration targeting OpenRouter's OpenAI-compatible endpoint."""
    return OpenAIModelConfig(
        model=model,
        api_key=api_key,
        base_url=OPENROUTER_BASE_URL,
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
        max_retries=max_retries,
        default_timeout_s=default_timeout_s,
    )


class OpenAIModelAdapter:
    """ModelPort implementation backed by an OpenAI-compatible chat completions API."""

    def __init__(
        self,
        config: OpenAIModelConfig,
        *,
        client: Any | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._client = client
        self._sleeper = sleeper
        self._clock = clock

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = openai.OpenAI(
                api_key=self._config.api_key,
                base_url=self._config.base_url,
                max_retries=0,
            )
        return self._client

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float | None = None,
    ) -> ModelResponse:
        effective_timeout = self._config.default_timeout_s if timeout_s is None else timeout_s
        if (
            not _is_real_number(effective_timeout)
            or not math.isfinite(effective_timeout)
            or effective_timeout <= 0
        ):
            raise ValueError("timeout_s must be a positive finite number")

        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "timeout": effective_timeout,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}

        client = self._get_client()
        max_attempts = self._config.max_retries + 1
        start_ts = self._clock()

        for attempt in range(max_attempts):
            try:
                response = client.chat.completions.create(**payload)
            except Exception as exc:
                error_text = str(exc)
                redacted_error = redact_model_secrets(error_text)
                if attempt + 1 >= max_attempts or not _is_retryable_error(exc, error_text):
                    raise RuntimeError(
                        f"Model request failed after {attempt + 1} attempt(s): {redacted_error}"
                    ) from None
                self._sleeper(_compute_backoff_seconds(attempt, error_text))
                continue

            end_ts = self._clock()
            choices = getattr(response, "choices", None)
            if not choices:
                raise RuntimeError("Model response contained no choices")

            raw_content = choices[0].message.content
            content = raw_content if isinstance(raw_content, str) else ""

            usage = getattr(response, "usage", None)
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            cost_usd = (
                prompt_tokens * self._config.input_cost_per_million
                + completion_tokens * self._config.output_cost_per_million
            ) / 1_000_000.0
            model_name = str(getattr(response, "model", None) or self._config.model)
            latency_ms = max(0.0, (end_ts - start_ts) * 1000.0)

            return ModelResponse(
                content=content,
                usage=ModelUsage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                ),
                model=model_name,
                latency_ms=latency_ms,
            )

        raise RuntimeError(f"Model request failed after {max_attempts} attempt(s)")
