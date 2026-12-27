"""LiteLLM RPM/TPM rate pacer, single-call 429 retry, and secret redactor for tau2.

Top-level imports are intentionally stdlib-only so pure helpers can be imported
and unit-tested without benchmark dependencies installed.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_PACE_RPM = 12
DEFAULT_PACE_TPM = 200_000
DEFAULT_MAX_429_RETRIES = 6
DEFAULT_MAX_NETWORK_RETRIES = 3
_WINDOW_SECONDS = 60.0
_FALLBACK_BACKOFFS: tuple[float, ...] = (15.0, 30.0, 60.0, 60.0, 60.0, 60.0)
_NETWORK_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 10.0, 20.0)
_RETRY_BUFFER_SECONDS = 2.0

_NETWORK_ERROR_NAMES: frozenset[str] = frozenset(
    {
        "APIConnectionError",
        "ConnectError",
        "InternalServerError",
        "ReadTimeout",
        "ServiceUnavailableError",
        "TimeoutException",
    }
)
_NETWORK_ERROR_SUBSTRINGS: tuple[str, ...] = (
    "getaddrinfo failed",
    "connection reset",
    "temporarily unavailable",
    "name or service not known",
    "service unavailable",
    "server disconnected",
    "http 503",
    '"code": 503',
    '"status": "unavailable"',
)

_QUERY_KEY_RE = re.compile(r"([?&]key=)[^&\s\"'<>\\]+", re.IGNORECASE)
_API_KEY_RE = re.compile(r"((?:^|[\s?&,;\"'])api_key=)[^&\s\"'<>\\,;]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE)
_GOOGLE_KEY_RE = re.compile(r"AIza[A-Za-z0-9_-]{20,}")

_RETRY_DELAY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'"retryDelay"\s*:\s*"([0-9]+(?:\.[0-9]+)?)s"', re.IGNORECASE),
    re.compile(r"""retryDelay['"]?\s*[:=]\s*['"]?([0-9]+(?:\.[0-9]+)?)s""", re.IGNORECASE),
    re.compile(r"Please retry in\s+([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE),
)

_DAILY_QUOTA_RE = re.compile(
    r"PerDay|RequestsPerDay|InputTokensPerModelPerDay",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Scrub query-string API keys, bare api_key=, Bearer tokens, and Google API key patterns."""
    redacted = _QUERY_KEY_RE.sub(r"\1[REDACTED]", text)
    redacted = _API_KEY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)
    return _GOOGLE_KEY_RE.sub("[REDACTED]", redacted)


def parse_retry_delay_seconds(error_text: str) -> float | None:
    """Extract a retry delay in seconds from provider error text, if present."""
    for pattern in _RETRY_DELAY_PATTERNS:
        match = pattern.search(error_text)
        if match is not None:
            return float(match.group(1))
    return None


def is_daily_quota_error(error_text: str) -> bool:
    """Return True when error text indicates a daily quota exhaustion."""
    return _DAILY_QUOTA_RE.search(error_text) is not None


def is_rate_limit_error(exc: Exception, error_text: str) -> bool:
    """Return True when an exception represents a rate-limit or 429 error."""
    if type(exc).__name__ == "RateLimitError":
        return True
    lowered = error_text.lower()
    return "429" in lowered or "resource_exhausted" in lowered or "rate limit" in lowered


def is_transient_network_error(exc: BaseException, error_text: str) -> bool:
    """Return True when an exception represents a transient network or DNS error."""
    if type(exc).__name__ in _NETWORK_ERROR_NAMES:
        return True
    lowered = error_text.lower()
    return any(substring in lowered for substring in _NETWORK_ERROR_SUBSTRINGS)


def estimate_input_tokens(kwargs: dict[str, Any]) -> int:
    """Compute a conservative input-token estimate from completion kwargs."""
    payload = {
        "messages": kwargs.get("messages", ""),
        "tools": kwargs.get("tools", ""),
    }
    try:
        text = json.dumps(payload, default=str)
    except (TypeError, ValueError):
        text = str(payload)
    return max(1, len(text) // 4)


class RatePacer:
    """Thread-safe RPM spacer and rolling 60-second TPM budget tracker."""

    def __init__(
        self,
        max_rpm: int,
        max_tpm: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_rpm < 1:
            raise ValueError(f"max_rpm must be >= 1, got {max_rpm}")
        if max_tpm < 1:
            raise ValueError(f"max_tpm must be >= 1, got {max_tpm}")
        self.max_rpm = max_rpm
        self.max_tpm = max_tpm
        self._min_interval = _WINDOW_SECONDS / max_rpm
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._last_call_ts: float | None = None
        self._token_history: deque[tuple[float, int]] = deque()

    def _prune(self, now: float) -> None:
        while self._token_history and now - self._token_history[0][0] >= _WINDOW_SECONDS:
            self._token_history.popleft()

    def _compute_wait_locked(self, now: float, tokens: int) -> float:
        rpm_wait = 0.0
        if self._last_call_ts is not None:
            rpm_wait = max(0.0, self._min_interval - (now - self._last_call_ts))

        tpm_wait = 0.0
        if self._token_history:
            used_tokens = sum(count for _, count in self._token_history)
            if used_tokens + tokens > self.max_tpm:
                remaining = used_tokens
                for ts, count in self._token_history:
                    remaining -= count
                    tpm_wait = max(0.0, (ts + _WINDOW_SECONDS) - now)
                    if remaining + tokens <= self.max_tpm:
                        break
        return max(rpm_wait, tpm_wait)

    def wait_before_call(self, estimated_tokens: int) -> float:
        """Sleep until RPM and rolling 60s TPM limits allow the call, then reserve tokens."""
        tokens = max(0, estimated_tokens)
        total_slept = 0.0
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                wait = self._compute_wait_locked(now, tokens)
                if wait <= 0.0:
                    self._last_call_ts = now
                    self._token_history.append((now, tokens))
                    return total_slept
            self._sleeper(wait)
            total_slept += wait

    def record_tokens(self, actual_tokens: int, reserved_tokens: int = 0) -> None:
        """Adjust the rolling 60-second window with actual prompt token usage."""
        actual = max(0, actual_tokens)
        reserved = max(0, reserved_tokens)
        with self._lock:
            now = self._clock()
            self._prune(now)
            if reserved > 0:
                delta = actual - reserved
                if delta > 0:
                    self._token_history.append((now, delta))
                elif delta < 0:
                    for idx in range(len(self._token_history) - 1, -1, -1):
                        ts, count = self._token_history[idx]
                        if count == reserved:
                            self._token_history[idx] = (ts, actual)
                            break
            elif actual > 0:
                self._token_history.append((now, actual))


def sanitize_results_file(path: Path) -> bool:
    """Redact secrets in-place inside a UTF-8 file. Return True if modified."""
    if not path.is_file():
        return False
    original = path.read_text(encoding="utf-8")
    redacted = redact_secrets(original)
    if redacted == original:
        return False
    path.write_text(redacted, encoding="utf-8")
    return True


def _sanitize_exception_in_place(exc: BaseException) -> None:
    """Redact secrets on an exception and all chained __cause__/__context__ exceptions."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if current.args:
            current.args = tuple(
                redact_secrets(arg) if isinstance(arg, str) else arg for arg in current.args
            )
        message = getattr(current, "message", None)
        if isinstance(message, str):
            try:
                current.message = redact_secrets(message)  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                pass
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)


def _compute_retry_delay(error_text: str, attempt: int) -> float:
    parsed = parse_retry_delay_seconds(error_text)
    fallback = _FALLBACK_BACKOFFS[min(attempt, len(_FALLBACK_BACKOFFS) - 1)]
    base = parsed if parsed is not None else fallback
    return base + _RETRY_BUFFER_SECONDS


def _extract_prompt_tokens(response: Any) -> int | None:
    usage = getattr(response, "usage", None)
    prompt_tokens = getattr(usage, "prompt_tokens", None)
    if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool):
        return prompt_tokens
    return None


def install_litellm_pacer(
    max_rpm: int,
    max_tpm: int,
    max_429_retries: int = DEFAULT_MAX_429_RETRIES,
    max_network_retries: int = DEFAULT_MAX_NETWORK_RETRIES,
) -> None:
    """Patch litellm.completion and litellm.acompletion with pacing and retries.

    Must be called before importing tau2.cli because tau2.utils.llm_utils imports
    litellm.completion directly at module import time.
    """
    if max_429_retries < 0:
        raise ValueError(f"max_429_retries must be >= 0, got {max_429_retries}")
    if max_network_retries < 0:
        raise ValueError(f"max_network_retries must be >= 0, got {max_network_retries}")

    litellm: Any = importlib.import_module("litellm")
    orig_completion = litellm.completion
    orig_acompletion = litellm.acompletion
    pacer = RatePacer(max_rpm, max_tpm)

    def paced_completion(*args: Any, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        call_kwargs["num_retries"] = 0
        estimated = estimate_input_tokens(call_kwargs)
        rate_limit_attempt = 0
        network_attempt = 0
        while True:
            pacer.wait_before_call(estimated)
            try:
                response = orig_completion(*args, **call_kwargs)
            except Exception as exc:
                msg = redact_secrets(str(exc))
                _sanitize_exception_in_place(exc)
                if is_rate_limit_error(exc, msg):
                    if not is_daily_quota_error(msg) and rate_limit_attempt < max_429_retries:
                        delay = _compute_retry_delay(msg, rate_limit_attempt)
                        rate_limit_attempt += 1
                        print(
                            f"[tau2_paced] 429 rate limit, retrying call in {delay:.1f}s "
                            f"(attempt {rate_limit_attempt}/{max_429_retries})",
                            file=sys.stderr,
                            flush=True,
                        )
                        time.sleep(delay)
                        continue
                    raise
                if is_transient_network_error(exc, msg) and network_attempt < max_network_retries:
                    network_attempt += 1
                    delay = _NETWORK_BACKOFF_SECONDS[
                        min(network_attempt - 1, len(_NETWORK_BACKOFF_SECONDS) - 1)
                    ]
                    print(
                        f"[tau2_paced] transient network error, retrying call in {delay:.1f}s "
                        f"(attempt {network_attempt}/{max_network_retries})",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise
            actual = _extract_prompt_tokens(response)
            if actual is not None:
                pacer.record_tokens(actual, reserved_tokens=estimated)
            return response

    async def paced_acompletion(*args: Any, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        call_kwargs["num_retries"] = 0
        estimated = estimate_input_tokens(call_kwargs)
        rate_limit_attempt = 0
        network_attempt = 0
        while True:
            await asyncio.to_thread(pacer.wait_before_call, estimated)
            try:
                response = await orig_acompletion(*args, **call_kwargs)
            except Exception as exc:
                msg = redact_secrets(str(exc))
                _sanitize_exception_in_place(exc)
                if is_rate_limit_error(exc, msg):
                    if not is_daily_quota_error(msg) and rate_limit_attempt < max_429_retries:
                        delay = _compute_retry_delay(msg, rate_limit_attempt)
                        rate_limit_attempt += 1
                        print(
                            f"[tau2_paced] 429 rate limit, retrying call in {delay:.1f}s "
                            f"(attempt {rate_limit_attempt}/{max_429_retries})",
                            file=sys.stderr,
                            flush=True,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise
                if is_transient_network_error(exc, msg) and network_attempt < max_network_retries:
                    network_attempt += 1
                    delay = _NETWORK_BACKOFF_SECONDS[
                        min(network_attempt - 1, len(_NETWORK_BACKOFF_SECONDS) - 1)
                    ]
                    print(
                        f"[tau2_paced] transient network error, retrying call in {delay:.1f}s "
                        f"(attempt {network_attempt}/{max_network_retries})",
                        file=sys.stderr,
                        flush=True,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
            actual = _extract_prompt_tokens(response)
            if actual is not None:
                pacer.record_tokens(actual, reserved_tokens=estimated)
            return response

    litellm.completion = paced_completion
    litellm.acompletion = paced_acompletion


def main() -> None:
    """Install LiteLLM rate pacing from env vars, then delegate to tau2.cli.main."""
    max_rpm = int(os.getenv("TAU2_PACE_RPM", str(DEFAULT_PACE_RPM)))
    max_tpm = int(os.getenv("TAU2_PACE_TPM", str(DEFAULT_PACE_TPM)))
    max_429_retries = int(os.getenv("TAU2_MAX_429_RETRIES", str(DEFAULT_MAX_429_RETRIES)))
    install_litellm_pacer(max_rpm, max_tpm, max_429_retries)
    tau2_cli: Any = importlib.import_module("tau2.cli")
    tau2_cli.main()


if __name__ == "__main__":
    main()
