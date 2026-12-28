"""Structured API error types and response builders."""

from __future__ import annotations

from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    """Domain or HTTP-level error mapped to a structured JSON response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = dict(headers) if headers is not None else None


def build_error_payload(code: str, message: str, trace_id: str) -> dict[str, dict[str, str]]:
    """Build the standard JSON error envelope."""
    return {
        "error": {
            "code": code,
            "message": message,
            "trace_id": trace_id,
        }
    }


def make_error_response(
    status_code: int,
    code: str,
    message: str,
    trace_id: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Create a JSONResponse with the standard error body and X-Trace-Id header."""
    response_headers = dict(headers) if headers is not None else {}
    response_headers["X-Trace-Id"] = trace_id
    return JSONResponse(
        status_code=status_code,
        content=build_error_payload(code=code, message=message, trace_id=trace_id),
        headers=response_headers,
    )


def get_trace_id(request: Request) -> str:
    """Read request.state.trace_id or generate a fresh UUID4 string."""
    trace_id = getattr(request.state, "trace_id", None)
    if isinstance(trace_id, str) and trace_id.strip():
        return trace_id
    return str(uuid4())
