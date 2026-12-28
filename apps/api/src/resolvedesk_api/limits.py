"""Input size checks, sliding-window rate limiting, and daily spend caps."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from resolvedesk_api.errors import ApiError

DEFAULT_MAX_MESSAGE_LENGTH = 2000


def _is_non_negative_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def validate_message_length(
    content: str,
    *,
    max_length: int = DEFAULT_MAX_MESSAGE_LENGTH,
) -> str:
    """Strip surrounding whitespace and enforce non-empty and max-length bounds."""
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    stripped = content.strip()
    if not stripped:
        raise ApiError(400, "empty_message", "Message cannot be empty.")
    if len(stripped) > max_length:
        raise ApiError(
            400,
            "message_too_long",
            f"Message must be at most {max_length} characters.",
        )
    return stripped


class SlidingWindowRateLimiter:
    """Thread-safe per-actor in-memory sliding-window rate limiter."""

    def __init__(
        self,
        *,
        max_requests: int = 30,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(max_requests, bool) or max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if (
            isinstance(window_seconds, bool)
            or not math.isfinite(window_seconds)
            or window_seconds <= 0
        ):
            raise ValueError("window_seconds must be a positive finite number")
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = {}

    def check(self, actor_id: str) -> None:
        """Record a request for actor_id or raise HTTP 429 if the window cap is hit."""
        with self._lock:
            now = self._clock()
            cutoff = now - self._window_seconds
            bucket = self._events.setdefault(actor_id, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                retry_after = max(1, math.ceil((bucket[0] + self._window_seconds) - now))
                raise ApiError(
                    429,
                    "rate_limit_exceeded",
                    "Too many requests. Please slow down.",
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)


class DailyUsageStore(Protocol):
    """Persistence contract for daily spend (micro-USD) and request counts."""

    def get_daily_usage(self, *, usage_date: str) -> tuple[int, int]:
        """Return (spend_microusd, request_count) for the given UTC YYYY-MM-DD date."""
        ...

    def add_daily_usage(
        self,
        *,
        usage_date: str,
        spend_microusd: int,
        request_count: int,
    ) -> tuple[int, int]:
        """Atomically increment usage and return the updated (spend_microusd, request_count)."""
        ...


class InMemoryDailyUsageStore:
    """Thread-safe in-memory DailyUsageStore implementation for unit tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._usage: dict[str, tuple[int, int]] = {}

    def get_daily_usage(self, *, usage_date: str) -> tuple[int, int]:
        with self._lock:
            return self._usage.get(usage_date, (0, 0))

    def add_daily_usage(
        self,
        *,
        usage_date: str,
        spend_microusd: int,
        request_count: int,
    ) -> tuple[int, int]:
        if not _is_non_negative_int(spend_microusd):
            raise ValueError("spend_microusd must be a non-negative integer")
        if not _is_non_negative_int(request_count):
            raise ValueError("request_count must be a non-negative integer")
        with self._lock:
            prev_spend, prev_requests = self._usage.get(usage_date, (0, 0))
            updated = (prev_spend + spend_microusd, prev_requests + request_count)
            self._usage[usage_date] = updated
            return updated


class DailySpendLimiter:
    """Enforces daily UTC spend and request caps using a DailyUsageStore."""

    def __init__(
        self,
        *,
        max_daily_spend_microusd: int,
        max_daily_requests: int,
        store: DailyUsageStore,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not _is_non_negative_int(max_daily_spend_microusd):
            raise ValueError("max_daily_spend_microusd must be a non-negative integer")
        if not _is_non_negative_int(max_daily_requests):
            raise ValueError("max_daily_requests must be a non-negative integer")
        self._max_daily_spend_microusd = max_daily_spend_microusd
        self._max_daily_requests = max_daily_requests
        self._store = store
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))

    def _current_date(self) -> str:
        current = self._clock()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return current.astimezone(UTC).date().isoformat()

    def check_allowed(self) -> None:
        """Raise HTTP 429 if today's spend or request count has reached its cap."""
        spend_microusd, request_count = self._store.get_daily_usage(
            usage_date=self._current_date(),
        )
        if (
            spend_microusd >= self._max_daily_spend_microusd
            or request_count >= self._max_daily_requests
        ):
            raise ApiError(
                429,
                "daily_spend_limit_reached",
                "Daily demo limit reached. Please try again tomorrow.",
            )

    def record_usage(
        self,
        *,
        spend_microusd: int = 0,
        request_count: int = 1,
    ) -> tuple[int, int]:
        """Record usage for the current UTC day and return the updated totals."""
        if not _is_non_negative_int(spend_microusd):
            raise ValueError("spend_microusd must be a non-negative integer")
        if not _is_non_negative_int(request_count):
            raise ValueError("request_count must be a non-negative integer")
        return self._store.add_daily_usage(
            usage_date=self._current_date(),
            spend_microusd=spend_microusd,
            request_count=request_count,
        )
