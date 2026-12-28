"""RS256 JWT verification, principal extraction, and role checks."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

import jwt
from pydantic import BaseModel, ConfigDict, model_validator

from resolvedesk_api.errors import ApiError

Role = Literal["customer", "staff", "manager"]
VALID_ROLES: frozenset[str] = frozenset({"customer", "staff", "manager"})
_ROLE_PRECEDENCE: tuple[Role, ...] = ("manager", "staff", "customer")
_ALLOWED_ALGORITHMS: tuple[str, ...] = ("RS256",)

_AUTH_ERROR_MESSAGE = "Invalid or expired authentication token"
_INVALID_ROLE_MESSAGE = "Missing or invalid role"


class Principal(BaseModel):
    """Authenticated caller derived strictly from a verified JWT."""

    model_config = ConfigDict(frozen=True)

    sub: str
    role: Role
    customer_id: str | None
    actor_id: str
    groups: tuple[str, ...] = ()
    token_use: str | None = None


class JwtAuthConfig(BaseModel):
    """Configuration for RS256 JWT verification."""

    model_config = ConfigDict(frozen=True)

    issuer: str
    audience: str | None = None
    client_id: str | None = None
    jwks_url: str | None = None
    public_key_pem: str | None = None
    leeway_seconds: int = 10

    @model_validator(mode="after")
    def _validate_config(self) -> JwtAuthConfig:
        if not self.issuer.strip():
            raise ValueError("issuer must be a non-empty string")
        for field_name, value in (
            ("audience", self.audience),
            ("client_id", self.client_id),
            ("jwks_url", self.jwks_url),
            ("public_key_pem", self.public_key_pem),
        ):
            if value is not None and not value.strip():
                raise ValueError(f"{field_name} must not be blank when provided")
        if self.jwks_url is None and self.public_key_pem is None:
            raise ValueError("at least one of jwks_url or public_key_pem must be configured")
        if self.audience is None and self.client_id is None:
            raise ValueError("at least one of audience or client_id must be configured")
        if self.leeway_seconds < 0:
            raise ValueError("leeway_seconds must be non-negative")
        return self


def parse_bearer_token(authorization: str | None) -> str:
    """Strictly parse a Bearer token from an Authorization header."""
    if authorization is None or not isinstance(authorization, str):
        raise ApiError(401, "invalid_token", "Missing or malformed Authorization header")
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise ApiError(401, "invalid_token", "Missing or malformed Authorization header")
    return parts[1]


def _extract_role_and_groups(claims: dict[str, Any]) -> tuple[Role, tuple[str, ...]]:
    raw_groups = claims.get("cognito:groups")
    if raw_groups is not None:
        if not isinstance(raw_groups, (list, tuple)) or not all(
            isinstance(item, str) for item in raw_groups
        ):
            raise ApiError(403, "forbidden", _INVALID_ROLE_MESSAGE)
        groups = tuple(raw_groups)
        group_set = set(groups)
        for candidate in _ROLE_PRECEDENCE:
            if candidate in group_set:
                return candidate, groups
        raise ApiError(403, "forbidden", _INVALID_ROLE_MESSAGE)

    raw_role = claims.get("role")
    if isinstance(raw_role, str):
        for candidate in _ROLE_PRECEDENCE:
            if raw_role == candidate:
                return candidate, ()
    raise ApiError(403, "forbidden", _INVALID_ROLE_MESSAGE)


def _audience_matches(aud_claim: Any, expected: str) -> bool:
    if not expected or not expected.strip():
        return False
    if isinstance(aud_claim, str):
        return aud_claim == expected
    if isinstance(aud_claim, list) and all(isinstance(item, str) for item in aud_claim):
        return expected in aud_claim
    return False


class JwtVerifier:
    """Verifies RS256 JWTs and maps claims to a frozen Principal."""

    def __init__(self, config: JwtAuthConfig) -> None:
        self._config = config
        self._jwk_client: jwt.PyJWKClient | None = (
            jwt.PyJWKClient(config.jwks_url)
            if config.jwks_url and config.jwks_url.strip()
            else None
        )
        self._public_key_pem: str | None = (
            config.public_key_pem
            if self._jwk_client is None and config.public_key_pem
            else None
        )

    def _resolve_signing_key(self, token: str) -> Any:
        if self._jwk_client is not None:
            return self._jwk_client.get_signing_key_from_jwt(token).key
        if self._public_key_pem is not None:
            return self._public_key_pem
        raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)

    def _validate_audience_or_client(self, claims: dict[str, Any]) -> None:
        if self._config.audience is not None and "aud" in claims:
            if not _audience_matches(claims["aud"], self._config.audience):
                raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)
            return
        if "aud" not in claims and self._config.client_id is not None:
            expected_client_id = self._config.client_id
            client_id = claims.get("client_id")
            if (
                expected_client_id.strip()
                and isinstance(client_id, str)
                and client_id == expected_client_id
            ):
                return
            raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)
        raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)

    def verify_token(self, token: str) -> Principal:
        """Verify an RS256 JWT string and return the authenticated Principal."""
        if not isinstance(token, str) or not token.strip():
            raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)

        try:
            signing_key = self._resolve_signing_key(token)
            claims: dict[str, Any] = jwt.decode(
                token,
                signing_key,
                algorithms=list(_ALLOWED_ALGORITHMS),
                issuer=self._config.issuer,
                leeway=self._config.leeway_seconds,
                options={"require": ["exp", "iss"], "verify_aud": False},
            )
        except ApiError:
            raise
        except (jwt.PyJWTError, TypeError, ValueError):
            raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE) from None

        if claims.get("iss") != self._config.issuer:
            raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)

        self._validate_audience_or_client(claims)

        raw_sub = claims.get("sub")
        if not isinstance(raw_sub, str) or not raw_sub.strip():
            raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)
        sub = raw_sub.strip()

        role, groups = _extract_role_and_groups(claims)

        customer_id: str | None
        if role == "customer":
            raw_custom = claims.get("custom:customer_id")
            raw_customer_id = claims.get("sub") if raw_custom is None else raw_custom
            if not isinstance(raw_customer_id, str) or not raw_customer_id.strip():
                raise ApiError(401, "invalid_token", _AUTH_ERROR_MESSAGE)
            customer_id = raw_customer_id.strip()
        else:
            customer_id = None

        raw_token_use = claims.get("token_use")
        token_use = raw_token_use if isinstance(raw_token_use, str) else None

        return Principal(
            sub=sub,
            role=role,
            customer_id=customer_id,
            actor_id=sub,
            groups=groups,
            token_use=token_use,
        )

    def verify_authorization(self, authorization: str | None) -> Principal:
        """Parse an Authorization header and verify the bearer JWT."""
        return self.verify_token(parse_bearer_token(authorization))


def require_roles(*allowed_roles: Role) -> Callable[[Principal], Principal]:
    """Return a validator that allows only the specified roles."""
    allowed = frozenset(allowed_roles)

    def check(principal: Principal) -> Principal:
        if principal.role not in allowed:
            raise ApiError(403, "forbidden", "Insufficient permissions")
        return principal

    return check
