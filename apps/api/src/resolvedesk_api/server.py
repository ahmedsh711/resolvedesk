"""Environment-driven FastAPI app entrypoint for local tryout and deployment."""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from typing import Any, Literal, Protocol, cast

from fastapi import FastAPI
from resolvedesk_bank import Base, create_bank_engine, create_session_factory
from resolvedesk_bank.seed import seed_synthetic_bank, seed_synthetic_policies
from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import StaticPool

from resolvedesk_api.app import ApiSettings, create_app
from resolvedesk_api.tracing import create_tracer_from_env

_DEFAULT_DATABASE_URL = "sqlite:///./resolvedesk_local.db"
_DEFAULT_CORS_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")


class SsmParameterClient(Protocol):
    """Minimal protocol for AWS SSM Parameter Store client lookups."""

    def get_parameter(self, *, Name: str, WithDecryption: bool = True) -> dict[str, Any]: ...


def resolve_database_url(
    *,
    environ: Mapping[str, str] | None = None,
    ssm_client: SsmParameterClient | None = None,
) -> str:
    """Resolve the database URL from env vars, optional SSM parameter, or local SQLite default."""
    env = os.environ if environ is None else environ

    direct_url = env.get("DATABASE_URL", "").strip()
    if direct_url:
        return direct_url

    param_name = env.get("DATABASE_URL_PARAM_NAME", "").strip()
    if not param_name:
        return _DEFAULT_DATABASE_URL

    region = (env.get("AWS_REGION") or "").strip() or (
        env.get("AWS_DEFAULT_REGION") or ""
    ).strip() or None

    try:
        if ssm_client is None:
            boto3_module = importlib.import_module("boto3")
            client_kwargs: dict[str, Any] = {}
            if region is not None:
                client_kwargs["region_name"] = region
            client = cast(SsmParameterClient, boto3_module.client("ssm", **client_kwargs))
        else:
            client = ssm_client
        response = client.get_parameter(Name=param_name, WithDecryption=True)
    except Exception as exc:
        raise RuntimeError(
            f"Failed to fetch database URL from SSM parameter {param_name!r} "
            f"({type(exc).__name__})"
        ) from None

    parameter = response.get("Parameter") if isinstance(response, Mapping) else None
    raw_value = parameter.get("Value") if isinstance(parameter, Mapping) else None
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise RuntimeError(
            f"SSM parameter {param_name!r} returned a missing or blank Value (ValueError)"
        )
    return raw_value.strip()


def _parse_bool_env(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int_env(name: str, *, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw.strip())
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _parse_cors_origins(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return _DEFAULT_CORS_ORIGINS
    origins = tuple(item.strip() for item in raw.split(",") if item.strip())
    return origins or _DEFAULT_CORS_ORIGINS


def _parse_model_mode(raw: str | None) -> Literal["demo", "gemini", "openrouter"]:
    mode = (raw or "demo").strip().lower()
    if mode == "demo":
        return "demo"
    if mode == "gemini":
        return "gemini"
    if mode == "openrouter":
        return "openrouter"
    raise ValueError(
        f"Unsupported RESOLVEDESK_MODEL_MODE {mode!r}; expected 'demo', 'gemini', or 'openrouter'"
    )


def _build_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite"):
        kwargs: dict[str, object] = {"connect_args": {"check_same_thread": False}}
        if ":memory:" in database_url or "mode=memory" in database_url:
            kwargs["poolclass"] = StaticPool
        return create_engine(database_url, **kwargs)
    return create_bank_engine(database_url)


def create_app_from_env() -> FastAPI:
    """Construct the ResolveDesk FastAPI app from environment variables."""
    database_url = resolve_database_url()

    enable_local_auth = _parse_bool_env("RESOLVEDESK_LOCAL_AUTH", default=False)
    seed_demo = _parse_bool_env("RESOLVEDESK_SEED_DEMO", default=False)
    model_mode = _parse_model_mode(os.environ.get("RESOLVEDESK_MODEL_MODE"))

    cognito_pool = os.environ.get("COGNITO_USER_POOL_ID")
    cognito_client = os.environ.get("COGNITO_CLIENT_ID")
    cognito_region = os.environ.get("COGNITO_REGION", "us-east-1").strip() or "us-east-1"

    settings = ApiSettings(
        database_url=database_url,
        enable_local_auth=enable_local_auth,
        cognito_user_pool_id=(
            cognito_pool.strip() if cognito_pool and cognito_pool.strip() else None
        ),
        cognito_client_id=(
            cognito_client.strip() if cognito_client and cognito_client.strip() else None
        ),
        cognito_region=cognito_region,
        cors_origins=_parse_cors_origins(os.environ.get("RESOLVEDESK_CORS_ORIGINS")),
        max_daily_requests=_parse_int_env("RESOLVEDESK_MAX_DAILY_REQUESTS", default=500),
        max_daily_spend_microusd=_parse_int_env(
            "RESOLVEDESK_MAX_DAILY_SPEND_MICROUSD", default=1_000_000
        ),
        model_mode=model_mode,
    )

    engine = _build_engine(settings.database_url)
    if settings.database_url.startswith("sqlite"):
        Base.metadata.create_all(engine)

    session_factory = create_session_factory(engine)
    if seed_demo:
        with session_factory() as session:
            seed_synthetic_bank(session)
            seed_synthetic_policies(session)

    return create_app(
        settings,
        session_factory=session_factory,
        tracer=create_tracer_from_env(),
    )
