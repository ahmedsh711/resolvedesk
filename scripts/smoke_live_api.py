"""Smoke-check a running ResolveDesk API instance without logging secrets."""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from uuid import uuid4

import httpx

_REQUIRED_SSE_EVENTS = frozenset({"delta", "confirmation_required", "done"})
_SMOKE_CUSTOMER_ID = "cust_001"
_SMOKE_MESSAGE = "Please dispute unauthorized charge txn_002"
_HEALTH_RETRY_DELAY_SECONDS = 2.0


class SmokeCheckError(RuntimeError):
    """Raised when any live API smoke check fails."""


@dataclass(frozen=True)
class SmokeResult:
    """Non-secret summary of a completed smoke check."""

    base_url: str
    trace_id: str
    checked_ready: bool
    checked_sse: bool
    sse_events: tuple[str, ...] = ()


def parse_sse_event_names(lines: Iterable[str]) -> list[str]:
    """Parse SSE event names from raw response lines."""
    events: list[str] = []
    current_event: str | None = None
    has_data = False

    def flush() -> None:
        nonlocal current_event, has_data
        if has_data or current_event is not None:
            events.append(current_event or "message")
        current_event = None
        has_data = False

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            flush()
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            current_event = value.strip() or None
        elif field == "data":
            has_data = True

    flush()
    return events


def _validate_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        raise SmokeCheckError("base_url must start with http:// or https://")
    return cleaned


def _check_health(client: httpx.Client, base_url: str) -> str:
    try:
        response = client.get(f"{base_url}/health")
    except httpx.TimeoutException:
        time.sleep(_HEALTH_RETRY_DELAY_SECONDS)
        response = client.get(f"{base_url}/health")
    if response.status_code != 200:
        raise SmokeCheckError(f"GET /health returned status {response.status_code}")
    payload = response.json()
    if payload != {"status": "ok"}:
        raise SmokeCheckError(f"GET /health returned unexpected body: {payload!r}")
    trace_id = response.headers.get("X-Trace-Id", "").strip()
    if not trace_id:
        raise SmokeCheckError("GET /health missing X-Trace-Id header")
    return trace_id


def _check_ready(client: httpx.Client, base_url: str) -> None:
    response = client.get(f"{base_url}/ready")
    if response.status_code != 200:
        raise SmokeCheckError(f"GET /ready returned status {response.status_code}")
    payload = response.json()
    if payload != {"status": "ready", "database": "ok"}:
        raise SmokeCheckError(f"GET /ready returned unexpected body: {payload!r}")


def _resolve_bearer_token(bearer_token: str | None) -> str | None:
    if bearer_token is None:
        return None
    cleaned = bearer_token.strip()
    return cleaned or None


def _scrub_token(message: str, token: str | None) -> str:
    if not token:
        return message
    return message.replace(token, "[REDACTED]")


def _check_sse_turn(
    client: httpx.Client,
    base_url: str,
    *,
    bearer_token: str | None = None,
) -> tuple[str, ...]:
    access_token = _resolve_bearer_token(bearer_token)
    if access_token is None:
        token_resp = client.post(
            f"{base_url}/v1/dev/token",
            json={"role": "customer", "customer_id": _SMOKE_CUSTOMER_ID},
        )
        if token_resp.status_code != 200:
            raise SmokeCheckError(f"POST /v1/dev/token returned status {token_resp.status_code}")
        token_payload = token_resp.json()
        raw_token = token_payload.get("access_token")
        if not isinstance(raw_token, str) or not raw_token.strip():
            raise SmokeCheckError("POST /v1/dev/token did not return an access token")
        access_token = raw_token.strip()

    auth_headers = {"Authorization": f"Bearer {access_token}"}

    conv_resp = client.post(
        f"{base_url}/v1/conversations",
        headers={**auth_headers, "Idempotency-Key": f"smoke-conv-{uuid4().hex}"},
    )
    if conv_resp.status_code not in {200, 201}:
        raise SmokeCheckError(f"POST /v1/conversations returned status {conv_resp.status_code}")
    conv_id = conv_resp.json().get("id")
    if not isinstance(conv_id, str) or not conv_id.strip():
        raise SmokeCheckError("POST /v1/conversations did not return a conversation id")

    msg_headers = {
        **auth_headers,
        "Idempotency-Key": f"smoke-msg-{uuid4().hex}",
        "Accept": "text/event-stream",
    }
    with client.stream(
        "POST",
        f"{base_url}/v1/conversations/{conv_id}/messages",
        headers=msg_headers,
        json={"content": _SMOKE_MESSAGE},
    ) as stream_resp:
        if stream_resp.status_code != 200:
            raise SmokeCheckError(
                f"POST /v1/conversations/{conv_id}/messages returned "
                f"status {stream_resp.status_code}"
            )
        content_type = stream_resp.headers.get("Content-Type", "").lower()
        if "text/event-stream" not in content_type:
            raise SmokeCheckError(
                f"Expected text/event-stream Content-Type, got {content_type!r}"
            )
        events = parse_sse_event_names(stream_resp.iter_lines())

    missing = sorted(_REQUIRED_SSE_EVENTS - set(events))
    if missing:
        raise SmokeCheckError(
            f"SSE stream missing required event(s): {', '.join(missing)} "
            f"(received: {', '.join(events) or 'none'})"
        )
    return tuple(events)


def run_smoke_checks(
    base_url: str,
    *,
    timeout: float = 30.0,
    check_ready: bool = True,
    check_sse: bool = False,
    bearer_token: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> SmokeResult:
    """Execute live API smoke checks and return a non-secret result."""
    normalized_url = _validate_base_url(base_url)
    if timeout <= 0:
        raise SmokeCheckError("timeout must be positive")
    resolved_token = _resolve_bearer_token(bearer_token)

    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            trace_id = _check_health(client, normalized_url)
            if check_ready:
                _check_ready(client, normalized_url)
            sse_events: tuple[str, ...] = ()
            if check_sse:
                sse_events = _check_sse_turn(
                    client,
                    normalized_url,
                    bearer_token=resolved_token,
                )
    except SmokeCheckError as exc:
        raise SmokeCheckError(_scrub_token(str(exc), resolved_token)) from None
    except httpx.HTTPError as exc:
        raise SmokeCheckError(f"HTTP error during smoke check: {type(exc).__name__}") from None
    except ValueError as exc:
        sanitized = _scrub_token(str(exc), resolved_token)
        raise SmokeCheckError(f"Invalid JSON response during smoke check: {sanitized}") from None

    return SmokeResult(
        base_url=normalized_url,
        trace_id=trace_id,
        checked_ready=check_ready,
        checked_sse=check_sse,
        sse_events=sse_events,
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for smoke checks."""
    parser = argparse.ArgumentParser(
        description="Run non-secret HTTP and SSE smoke checks against a ResolveDesk API."
    )
    parser.add_argument("--base-url", required=True, help="API base URL (e.g. http://127.0.0.1:8080)")
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds")
    parser.add_argument(
        "--check-sse",
        action="store_true",
        help="Verify an SSE turn (uses RESOLVEDESK_SMOKE_TOKEN if set, else POST /v1/dev/token)",
    )
    parser.add_argument(
        "--bearer-token",
        default=None,
        help=(
            "Optional bearer token for --check-sse. Prefer setting the "
            "RESOLVEDESK_SMOKE_TOKEN environment variable so tokens stay out of "
            "shell history and process arguments."
        ),
    )
    ready_group = parser.add_mutually_exclusive_group()
    ready_group.add_argument(
        "--check-ready",
        dest="check_ready",
        action="store_true",
        default=True,
        help="Verify GET /ready (default: enabled)",
    )
    ready_group.add_argument(
        "--skip-ready",
        dest="check_ready",
        action="store_false",
        help="Skip GET /ready check",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    """CLI entrypoint returning 0 on success and 1 on failure."""
    args = build_parser().parse_args(argv)
    bearer_token = _resolve_bearer_token(args.bearer_token)
    if args.check_sse and bearer_token is None:
        bearer_token = _resolve_bearer_token(os.environ.get("RESOLVEDESK_SMOKE_TOKEN"))
    try:
        result = run_smoke_checks(
            args.base_url,
            timeout=args.timeout,
            check_ready=args.check_ready,
            check_sse=args.check_sse,
            bearer_token=bearer_token,
            transport=transport,
        )
    except SmokeCheckError as exc:
        print(f"SMOKE FAIL: {_scrub_token(str(exc), bearer_token)}", file=sys.stderr)
        return 1

    parts = [f"health=ok (trace_id={result.trace_id})"]
    if result.checked_ready:
        parts.append("ready=ok")
    if result.checked_sse:
        parts.append(f"sse_events={','.join(result.sse_events)}")
    print(f"SMOKE OK: {result.base_url} " + " ".join(parts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
