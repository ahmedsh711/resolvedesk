"""Development-only ephemeral RS256 JWT authority."""

from __future__ import annotations

import time
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from resolvedesk_api.auth import VALID_ROLES, JwtAuthConfig, JwtVerifier, Role


class LocalJwtAuthority:
    """Issues short-lived RS256 JWTs for local development and tests."""

    def __init__(
        self,
        *,
        private_key_pem: str | None = None,
        issuer: str = "https://local.resolvedesk.test",
        audience: str = "resolvedesk-local-web",
        client_id: str | None = None,
    ) -> None:
        if private_key_pem is not None:
            loaded_key = serialization.load_pem_private_key(
                private_key_pem.encode("utf-8"),
                password=None,
            )
            if not isinstance(loaded_key, rsa.RSAPrivateKey):
                raise ValueError("private_key_pem must be an RSA private key")
            self._private_key: rsa.RSAPrivateKey = loaded_key
        else:
            self._private_key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=2048,
            )

        self._private_key_pem: str = self._private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        self._public_key_pem: str = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        self._issuer = issuer
        self._audience = audience
        self._client_id = client_id

    @property
    def public_key_pem(self) -> str:
        """Return the PEM-encoded RSA public key."""
        return self._public_key_pem

    @property
    def issuer(self) -> str:
        """Return the issuer claim stamped into minted tokens."""
        return self._issuer

    @property
    def audience(self) -> str:
        """Return the audience claim stamped into minted tokens."""
        return self._audience

    def mint_token(
        self,
        *,
        role: Role,
        customer_id: str | None = None,
        actor_id: str | None = None,
        ttl_seconds: int = 3600,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        """Mint a signed RS256 token for the given role."""
        if role not in VALID_ROLES:
            raise ValueError(f"Unsupported role: {role}")

        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": self._issuer,
            "aud": self._audience,
            "iat": now,
            "exp": now + ttl_seconds,
        }

        if role == "customer":
            if not isinstance(customer_id, str) or not customer_id.strip():
                raise ValueError("customer_id must be a non-empty string for customer role")
            normalized_customer_id = customer_id.strip()
            payload["sub"] = normalized_customer_id
            payload["custom:customer_id"] = normalized_customer_id
            payload["cognito:groups"] = ["customer"]
        else:
            resolved_actor_id = (
                actor_id.strip()
                if isinstance(actor_id, str) and actor_id.strip()
                else f"{role}_local"
            )
            payload["sub"] = resolved_actor_id
            payload["cognito:groups"] = [role]

        if extra_claims is not None:
            payload.update(extra_claims)

        return jwt.encode(payload, self._private_key_pem, algorithm="RS256")

    def build_verifier(self) -> JwtVerifier:
        """Build a JwtVerifier configured to accept tokens from this authority."""
        return JwtVerifier(
            JwtAuthConfig(
                issuer=self._issuer,
                audience=self._audience,
                client_id=self._client_id,
                public_key_pem=self._public_key_pem,
            )
        )
