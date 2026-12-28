"""Unit tests for API errors, RS256 JWT auth, local auth, and rate/spend limits."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from pydantic import ValidationError
from resolvedesk_api.auth import (
    JwtAuthConfig,
    JwtVerifier,
    parse_bearer_token,
    require_roles,
)
from resolvedesk_api.errors import (
    ApiError,
    build_error_payload,
    get_trace_id,
    make_error_response,
)
from resolvedesk_api.limits import (
    DEFAULT_MAX_MESSAGE_LENGTH,
    DailySpendLimiter,
    InMemoryDailyUsageStore,
    SlidingWindowRateLimiter,
    validate_message_length,
)
from resolvedesk_api.local_auth import LocalJwtAuthority


def _generate_rsa_keypair_pem() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_pem, public_pem


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_unsigned_token(payload: dict[str, Any]) -> str:
    header = _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode("utf-8"))
    body = _b64url(json.dumps(payload).encode("utf-8"))
    return f"{header}.{body}."


def _make_hs256_token(payload: dict[str, Any], secret: bytes) -> str:
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    body = _b64url(json.dumps(payload).encode("utf-8"))
    signing_input = f"{header}.{body}".encode("ascii")
    signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return f"{header}.{body}.{_b64url(signature)}"


def _make_request(trace_id: str | None = None) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/test",
        "raw_path": b"/test",
        "query_string": b"",
        "headers": [],
        "server": ("testserver", 80),
    }
    request = Request(scope)
    if trace_id is not None:
        request.state.trace_id = trace_id
    return request


# --- errors.py ---


def test_error_payload_and_response_include_trace_id() -> None:
    payload = build_error_payload("bad_request", "Nope", "trace-123")
    assert payload == {
        "error": {
            "code": "bad_request",
            "message": "Nope",
            "trace_id": "trace-123",
        }
    }

    caller_headers = {"Retry-After": "12"}
    resp = make_error_response(429, "rate_limit_exceeded", "Slow down", "trace-456", caller_headers)
    assert resp.status_code == 429
    assert resp.headers["X-Trace-Id"] == "trace-456"
    assert resp.headers["Retry-After"] == "12"
    assert "X-Trace-Id" not in caller_headers
    assert json.loads(bytes(resp.body).decode("utf-8")) == {
        "error": {
            "code": "rate_limit_exceeded",
            "message": "Slow down",
            "trace_id": "trace-456",
        }
    }


def test_get_trace_id_reads_state_or_generates_uuid4() -> None:
    assert get_trace_id(_make_request("req-abc")) == "req-abc"
    generated = get_trace_id(_make_request())
    assert UUID(generated).version == 4
    generated_blank = get_trace_id(_make_request("   "))
    assert UUID(generated_blank).version == 4


# --- auth.py & local_auth.py ---


def test_valid_roles_with_audience_id_tokens() -> None:
    authority = LocalJwtAuthority()
    verifier = authority.build_verifier()

    cust_token = authority.mint_token(
        role="customer",
        customer_id="cust_1",
        extra_claims={"token_use": "id"},
    )
    cust_principal = verifier.verify_authorization(f"Bearer {cust_token}")
    assert cust_principal.role == "customer"
    assert cust_principal.sub == "cust_1"
    assert cust_principal.customer_id == "cust_1"
    assert cust_principal.actor_id == "cust_1"
    assert cust_principal.groups == ("customer",)
    assert cust_principal.token_use == "id"  # noqa: S105

    staff_token = authority.mint_token(
        role="staff",
        actor_id="staff_7",
        extra_claims={"custom:customer_id": "should_be_ignored"},
    )
    staff_principal = verifier.verify_authorization(f"bearer {staff_token}")
    assert staff_principal.role == "staff"
    assert staff_principal.sub == "staff_7"
    assert staff_principal.actor_id == "staff_7"
    assert staff_principal.customer_id is None
    assert staff_principal.groups == ("staff",)

    mgr_token = authority.mint_token(role="manager")
    mgr_principal = verifier.verify_token(mgr_token)
    assert mgr_principal.role == "manager"
    assert mgr_principal.sub == "manager_local"
    assert mgr_principal.actor_id == "manager_local"
    assert mgr_principal.customer_id is None


def test_valid_cognito_access_token_with_client_id_and_no_aud() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_demo"
    client_id = "app-client-123"
    verifier = JwtVerifier(
        JwtAuthConfig(
            issuer=issuer,
            audience="unused-id-aud",
            client_id=client_id,
            public_key_pem=public_pem,
        )
    )

    now = int(time.time())
    token = jwt.encode(
        {
            "iss": issuer,
            "client_id": client_id,
            "sub": "cust_access",
            "token_use": "access",
            "cognito:groups": ["everyone", "customer"],
            "iat": now,
            "exp": now + 300,
        },
        private_pem,
        algorithm="RS256",
    )
    principal = verifier.verify_token(token)
    assert principal.role == "customer"
    assert principal.customer_id == "cust_access"
    assert principal.actor_id == "cust_access"
    assert principal.groups == ("everyone", "customer")
    assert principal.token_use == "access"  # noqa: S105


def test_customer_id_extraction_prefers_custom_claim_over_sub() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://local.resolvedesk.test"
    audience = "resolvedesk-web"
    verifier = JwtVerifier(
        JwtAuthConfig(issuer=issuer, audience=audience, public_key_pem=public_pem)
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": [audience, "other-service"],
            "sub": "cognito-uuid-999",
            "custom:customer_id": "cust_from_claim",
            "role": "customer",
            "exp": now + 300,
        },
        private_pem,
        algorithm="RS256",
    )
    principal = verifier.verify_token(token)
    assert principal.sub == "cognito-uuid-999"
    assert principal.actor_id == "cognito-uuid-999"
    assert principal.customer_id == "cust_from_claim"
    assert principal.groups == ()


def test_customer_id_falls_back_to_sub_when_custom_claim_missing() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://local.resolvedesk.test"
    audience = "resolvedesk-web"
    verifier = JwtVerifier(
        JwtAuthConfig(issuer=issuer, audience=audience, public_key_pem=public_pem)
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": "sub_only_cust",
            "cognito:groups": ["customer"],
            "exp": now + 300,
        },
        private_pem,
        algorithm="RS256",
    )
    principal = verifier.verify_token(token)
    assert principal.customer_id == "sub_only_cust"


@pytest.mark.parametrize("bad_customer_id", [False, 0, "", "   ", [], {}])
def test_customer_id_fails_closed_on_falsy_or_blank_custom_claim(bad_customer_id: Any) -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://local.resolvedesk.test"
    audience = "resolvedesk-web"
    verifier = JwtVerifier(
        JwtAuthConfig(issuer=issuer, audience=audience, public_key_pem=public_pem)
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": "sub_should_not_be_used",
            "custom:customer_id": bad_customer_id,
            "cognito:groups": ["customer"],
            "exp": now + 300,
        },
        private_pem,
        algorithm="RS256",
    )
    with pytest.raises(ApiError) as exc_info:
        verifier.verify_token(token)
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "invalid_token"


def test_group_precedence_selects_highest_known_role() -> None:
    authority = LocalJwtAuthority()
    verifier = authority.build_verifier()
    token = authority.mint_token(
        role="customer",
        customer_id="cust_1",
        extra_claims={"cognito:groups": ["unknown_group", "customer", "staff", "manager"]},
    )
    principal = verifier.verify_token(token)
    assert principal.role == "manager"
    assert principal.customer_id is None


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "   ",
        "Basic dXNlcjpwYXNz",
        "Bearer",
        "Bearer   ",
        "Bearer token1 token2",
        "token-only",
    ],
)
def test_parse_bearer_token_rejects_malformed_headers(header: str | None) -> None:
    with pytest.raises(ApiError) as exc_info:
        parse_bearer_token(header)
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "invalid_token"


def test_rejects_bad_signature_alg_none_and_hs256_confusion() -> None:
    authority = LocalJwtAuthority()
    other_authority = LocalJwtAuthority()
    verifier = authority.build_verifier()
    now = int(time.time())

    # Signed with a different RSA key
    foreign_token = other_authority.mint_token(role="customer", customer_id="cust_1")
    with pytest.raises(ApiError) as exc_info:
        verifier.verify_token(foreign_token)
    assert exc_info.value.status_code == 401
    assert foreign_token not in exc_info.value.message

    # alg=none forgery
    none_token = _make_unsigned_token(
        {
            "iss": authority.issuer,
            "aud": authority.audience,
            "sub": "attacker",
            "cognito:groups": ["manager"],
            "exp": now + 300,
        }
    )
    with pytest.raises(ApiError) as exc_info:
        verifier.verify_token(none_token)
    assert exc_info.value.status_code == 401

    # HS256 symmetric confusion forged using public key PEM as HMAC secret
    hs256_token = _make_hs256_token(
        {
            "iss": authority.issuer,
            "aud": authority.audience,
            "sub": "attacker",
            "cognito:groups": ["manager"],
            "exp": now + 300,
        },
        authority.public_key_pem.encode("utf-8"),
    )
    with pytest.raises(ApiError) as exc_info:
        verifier.verify_token(hs256_token)
    assert exc_info.value.status_code == 401
    assert "BEGIN PUBLIC KEY" not in exc_info.value.message


def test_rejects_expired_wrong_iss_wrong_aud_wrong_client_and_missing_exp() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://local.resolvedesk.test"
    audience = "resolvedesk-web"
    client_id = "resolvedesk-client"
    verifier = JwtVerifier(
        JwtAuthConfig(
            issuer=issuer,
            audience=audience,
            client_id=client_id,
            public_key_pem=public_pem,
            leeway_seconds=0,
        )
    )
    now = int(time.time())

    cases: list[dict[str, Any]] = [
        # Expired
        {
            "iss": issuer,
            "aud": audience,
            "sub": "cust_1",
            "role": "customer",
            "exp": now - 60,
        },
        # Wrong issuer
        {
            "iss": "https://evil.example.com",
            "aud": audience,
            "sub": "cust_1",
            "role": "customer",
            "exp": now + 300,
        },
        # Wrong audience
        {
            "iss": issuer,
            "aud": "other-app",
            "sub": "cust_1",
            "role": "customer",
            "exp": now + 300,
        },
        # Wrong client_id (no aud)
        {
            "iss": issuer,
            "client_id": "wrong-client",
            "sub": "cust_1",
            "role": "customer",
            "exp": now + 300,
        },
        # Neither aud nor client_id
        {
            "iss": issuer,
            "sub": "cust_1",
            "role": "customer",
            "exp": now + 300,
        },
        # Explicit aud=None with valid client_id must fail closed
        {
            "iss": issuer,
            "aud": None,
            "client_id": client_id,
            "sub": "cust_1",
            "role": "customer",
            "exp": now + 300,
        },
        # Missing exp
        {
            "iss": issuer,
            "aud": audience,
            "sub": "cust_1",
            "role": "customer",
        },
        # Missing iss
        {
            "aud": audience,
            "sub": "cust_1",
            "role": "customer",
            "exp": now + 300,
        },
        # Blank sub
        {
            "iss": issuer,
            "aud": audience,
            "sub": "   ",
            "role": "customer",
            "exp": now + 300,
        },
        # Non-string custom:customer_id
        {
            "iss": issuer,
            "aud": audience,
            "sub": "cust_1",
            "custom:customer_id": 12345,
            "role": "customer",
            "exp": now + 300,
        },
    ]

    for payload in cases:
        token = jwt.encode(payload, private_pem, algorithm="RS256")
        with pytest.raises(ApiError) as exc_info:
            verifier.verify_token(token)
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == "invalid_token"


def test_aud_present_rejected_when_only_client_id_configured() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://local.resolvedesk.test"
    verifier = JwtVerifier(
        JwtAuthConfig(issuer=issuer, client_id="client-a", public_key_pem=public_pem)
    )
    for aud_value in ("some-aud", ""):
        token = jwt.encode(
            {
                "iss": issuer,
                "aud": aud_value,
                "client_id": "client-a",
                "sub": "cust_1",
                "role": "customer",
                "exp": int(time.time()) + 300,
            },
            private_pem,
            algorithm="RS256",
        )
        with pytest.raises(ApiError) as exc_info:
            verifier.verify_token(token)
        assert exc_info.value.status_code == 401


def test_empty_aud_claim_rejected() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://local.resolvedesk.test"
    verifier = JwtVerifier(
        JwtAuthConfig(
            issuer=issuer,
            audience="resolvedesk-web",
            client_id="client-a",
            public_key_pem=public_pem,
        )
    )
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": "",
            "client_id": "client-a",
            "sub": "cust_1",
            "role": "customer",
            "exp": int(time.time()) + 300,
        },
        private_pem,
        algorithm="RS256",
    )
    with pytest.raises(ApiError) as exc_info:
        verifier.verify_token(token)
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize(
    "extra",
    [
        {"cognito:groups": None, "role": None},
        {"cognito:groups": []},
        {"cognito:groups": ["guest", "auditor"]},
        {"cognito:groups": "manager"},
        {"cognito:groups": [123]},
        {"cognito:groups": None, "role": "admin"},
    ],
)
def test_missing_or_invalid_role_returns_403(extra: dict[str, Any]) -> None:
    authority = LocalJwtAuthority()
    verifier = authority.build_verifier()
    token = authority.mint_token(role="customer", customer_id="cust_1", extra_claims=extra)
    with pytest.raises(ApiError) as exc_info:
        verifier.verify_token(token)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "forbidden"


def test_require_roles_enforces_allowed_roles() -> None:
    authority = LocalJwtAuthority()
    verifier = authority.build_verifier()
    customer = verifier.verify_token(authority.mint_token(role="customer", customer_id="c1"))
    staff = verifier.verify_token(authority.mint_token(role="staff"))
    manager = verifier.verify_token(authority.mint_token(role="manager"))

    check_ops = require_roles("staff", "manager")
    assert check_ops(staff) == staff
    assert check_ops(manager) == manager
    with pytest.raises(ApiError) as exc_info:
        check_ops(customer)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "forbidden"


def test_jwt_auth_config_validation() -> None:
    _, public_pem = _generate_rsa_keypair_pem()
    with pytest.raises(ValidationError):
        JwtAuthConfig(issuer="   ", audience="aud", public_key_pem=public_pem)
    with pytest.raises(ValidationError):
        JwtAuthConfig(issuer="https://iss", audience="aud")
    with pytest.raises(ValidationError):
        JwtAuthConfig(issuer="https://iss", public_key_pem=public_pem)
    with pytest.raises(ValidationError):
        JwtAuthConfig(
            issuer="https://iss",
            audience="",
            client_id="client-a",
            public_key_pem=public_pem,
        )
    with pytest.raises(ValidationError):
        JwtAuthConfig(
            issuer="https://iss",
            audience="aud",
            client_id="",
            public_key_pem=public_pem,
        )
    with pytest.raises(ValidationError):
        JwtAuthConfig(
            issuer="https://iss",
            audience="aud",
            jwks_url="   ",
            public_key_pem=public_pem,
        )
    with pytest.raises(ValidationError):
        JwtAuthConfig(
            issuer="https://iss",
            audience="aud",
            jwks_url="https://cognito.example.com/.well-known/jwks.json",
            public_key_pem="",
        )
    with pytest.raises(ValidationError):
        JwtAuthConfig(
            issuer="https://iss",
            audience="aud",
            public_key_pem=public_pem,
            leeway_seconds=-1,
        )


def test_jwks_url_uses_pyjwkclient() -> None:
    private_pem, public_pem = _generate_rsa_keypair_pem()
    issuer = "https://cognito.example.com"
    audience = "resolvedesk-web"
    fake_client = SimpleNamespace(
        get_signing_key_from_jwt=lambda _token: SimpleNamespace(key=public_pem)
    )
    with patch("resolvedesk_api.auth.jwt.PyJWKClient", return_value=fake_client) as mock_cls:
        verifier = JwtVerifier(
            JwtAuthConfig(
                issuer=issuer,
                audience=audience,
                jwks_url="https://cognito.example.com/.well-known/jwks.json",
            )
        )
    mock_cls.assert_called_once_with("https://cognito.example.com/.well-known/jwks.json")

    token = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": "cust_jwks",
            "cognito:groups": ["customer"],
            "exp": int(time.time()) + 300,
        },
        private_pem,
        algorithm="RS256",
    )
    principal = verifier.verify_token(token)
    assert principal.customer_id == "cust_jwks"


def test_local_authority_validation_and_custom_key() -> None:
    private_pem, _ = _generate_rsa_keypair_pem()
    authority = LocalJwtAuthority(private_key_pem=private_pem)
    with pytest.raises(ValueError, match="customer_id"):
        authority.mint_token(role="customer", customer_id="   ")
    with pytest.raises(ValueError, match="Unsupported role"):
        authority.mint_token(role="admin")  # type: ignore[arg-type]


# --- limits.py ---


def test_validate_message_length_boundaries() -> None:
    assert validate_message_length("  hello bank  ") == "hello bank"
    exact = "a" * DEFAULT_MAX_MESSAGE_LENGTH
    assert validate_message_length(f"  {exact}\n") == exact

    for blank in ("", "   ", "\n\t "):
        with pytest.raises(ApiError) as exc_info:
            validate_message_length(blank)
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "empty_message"

    with pytest.raises(ApiError) as exc_info:
        validate_message_length("a" * (DEFAULT_MAX_MESSAGE_LENGTH + 1))
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "message_too_long"

    with pytest.raises(ValueError, match="max_length"):
        validate_message_length("hi", max_length=0)


def test_sliding_window_rate_limiter_enforces_and_resets() -> None:
    now = 100.0
    limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=10.0, clock=lambda: now)

    limiter.check("alice")
    now = 101.0
    limiter.check("alice")
    now = 102.0
    limiter.check("alice")

    # Separate actor is unaffected
    limiter.check("bob")

    # 4th request for alice within window fails with 429 and Retry-After
    now = 103.5
    with pytest.raises(ApiError) as exc_info:
        limiter.check("alice")
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "rate_limit_exceeded"
    assert exc_info.value.headers is not None
    assert int(exc_info.value.headers["Retry-After"]) == 7

    # After oldest event ages out at t=110.0, one slot opens
    now = 110.0
    limiter.check("alice")
    with pytest.raises(ApiError) as exc_info:
        limiter.check("alice")
    assert exc_info.value.status_code == 429


def test_sliding_window_rate_limiter_thread_safety() -> None:
    limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0, clock=lambda: 50.0)
    allowed = 0
    blocked = 0
    lock = threading.Lock()

    def worker() -> None:
        nonlocal allowed, blocked
        try:
            limiter.check("shared_actor")
            with lock:
                allowed += 1
        except ApiError:
            with lock:
                blocked += 1

    threads = [threading.Thread(target=worker) for _ in range(15)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert allowed == 5
    assert blocked == 10


def test_daily_spend_limiter_spend_and_request_caps_and_utc_reset() -> None:
    current = datetime(2026, 12, 27, 23, 50, tzinfo=timezone(timedelta(hours=-2)))
    # In UTC this is 2026-12-28 01:50 UTC
    store = InMemoryDailyUsageStore()
    limiter = DailySpendLimiter(
        max_daily_spend_microusd=1_000_000,
        max_daily_requests=3,
        store=store,
        clock=lambda: current,
    )

    limiter.check_allowed()
    assert limiter.record_usage(spend_microusd=400_000, request_count=1) == (400_000, 1)
    limiter.check_allowed()
    assert limiter.record_usage(spend_microusd=600_000, request_count=1) == (1_000_000, 2)

    # Spend cap hit even though request count < 3
    with pytest.raises(ApiError) as exc_info:
        limiter.check_allowed()
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "daily_spend_limit_reached"
    assert exc_info.value.message == "Daily demo limit reached. Please try again tomorrow."

    # Next UTC day resets limits
    current = datetime(2026, 12, 29, 0, 1, tzinfo=UTC)
    limiter.check_allowed()
    limiter.record_usage(spend_microusd=100, request_count=1)
    limiter.record_usage(spend_microusd=100, request_count=1)
    limiter.record_usage(spend_microusd=100, request_count=1)

    # Request cap hit even though spend << $1.00
    with pytest.raises(ApiError) as exc_info:
        limiter.check_allowed()
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "daily_spend_limit_reached"


def test_daily_usage_store_rejects_invalid_values() -> None:
    store = InMemoryDailyUsageStore()
    with pytest.raises(ValueError, match="spend_microusd"):
        store.add_daily_usage(usage_date="2026-12-27", spend_microusd=-1, request_count=1)
    with pytest.raises(ValueError, match="request_count"):
        store.add_daily_usage(usage_date="2026-12-27", spend_microusd=10, request_count=True)


@pytest.mark.parametrize("bad_window", [float("nan"), float("inf"), float("-inf"), 0.0, -5.0])
def test_sliding_window_rate_limiter_rejects_invalid_window(bad_window: float) -> None:
    with pytest.raises(ValueError, match="window_seconds"):
        SlidingWindowRateLimiter(max_requests=5, window_seconds=bad_window)


def test_daily_spend_limiter_validates_record_usage_and_timezone() -> None:
    class _UncheckedStore:
        def get_daily_usage(self, *, usage_date: str) -> tuple[int, int]:
            return (0, 0)

        def add_daily_usage(
            self,
            *,
            usage_date: str,
            spend_microusd: int,
            request_count: int,
        ) -> tuple[int, int]:
            return (spend_microusd, request_count)

    limiter = DailySpendLimiter(
        max_daily_spend_microusd=1_000_000,
        max_daily_requests=10,
        store=_UncheckedStore(),
        clock=lambda: datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="spend_microusd"):
        limiter.record_usage(spend_microusd=True, request_count=1)
    with pytest.raises(ValueError, match="spend_microusd"):
        limiter.record_usage(spend_microusd=-10, request_count=1)
    with pytest.raises(ValueError, match="request_count"):
        limiter.record_usage(spend_microusd=10, request_count=False)
    with pytest.raises(ValueError, match="request_count"):
        limiter.record_usage(spend_microusd=10, request_count=-1)

    naive_limiter = DailySpendLimiter(
        max_daily_spend_microusd=1_000_000,
        max_daily_requests=10,
        store=_UncheckedStore(),
        clock=lambda: datetime(2026, 12, 28, 12, 0),
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        naive_limiter.check_allowed()
    with pytest.raises(ValueError, match="timezone-aware"):
        naive_limiter.record_usage(spend_microusd=10, request_count=1)
