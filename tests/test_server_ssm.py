"""Unit tests for database URL resolution via env vars and optional SSM lookup."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from resolvedesk_api.server import _DEFAULT_DATABASE_URL, resolve_database_url


class _FakeSsmClient:
    def __init__(
        self,
        *,
        response: dict[str, Any] | None = None,
        exc: Exception | None = None,
    ) -> None:
        self._response = response
        self._exc = exc
        self.calls: list[tuple[str, bool]] = []

    def get_parameter(self, *, Name: str, WithDecryption: bool = True) -> dict[str, Any]:
        self.calls.append((Name, WithDecryption))
        if self._exc is not None:
            raise self._exc
        if self._response is None:
            return {}
        return self._response


def test_direct_database_url_takes_precedence_and_skips_ssm_and_boto3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ssm = _FakeSsmClient(response={"Parameter": {"Value": "postgresql://from-ssm/db"}})
    monkeypatch.delitem(sys.modules, "boto3", raising=False)

    resolved = resolve_database_url(
        environ={
            "DATABASE_URL": "  postgresql://direct/db  ",
            "DATABASE_URL_PARAM_NAME": "/resolvedesk/prod/database_url",
        },
        ssm_client=fake_ssm,
    )

    assert resolved == "postgresql://direct/db"
    assert fake_ssm.calls == []
    assert "boto3" not in sys.modules


def test_direct_database_url_without_client_never_imports_boto3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "boto3", raising=False)

    resolved = resolve_database_url(
        environ={
            "DATABASE_URL": "sqlite:///./direct.db",
            "DATABASE_URL_PARAM_NAME": "/resolvedesk/dev/database_url",
        }
    )

    assert resolved == "sqlite:///./direct.db"
    assert "boto3" not in sys.modules


def test_ssm_parameter_lookup_returns_decrypted_trimmed_value() -> None:
    fake_ssm = _FakeSsmClient(
        response={"Parameter": {"Value": "  postgresql+psycopg://user:pass@host/db  "}}
    )

    resolved = resolve_database_url(
        environ={
            "DATABASE_URL": "   ",
            "DATABASE_URL_PARAM_NAME": "  /resolvedesk/prod/database_url  ",
        },
        ssm_client=fake_ssm,
    )

    assert resolved == "postgresql+psycopg://user:pass@host/db"
    assert fake_ssm.calls == [("/resolvedesk/prod/database_url", True)]


@pytest.mark.parametrize(
    "bad_response",
    [
        {},
        {"Parameter": {}},
        {"Parameter": {"Value": ""}},
        {"Parameter": {"Value": "   "}},
        {"Parameter": {"Value": 12345}},
    ],
)
def test_ssm_blank_or_invalid_value_raises_sanitized_runtime_error(
    bad_response: dict[str, Any],
) -> None:
    param_name = "/resolvedesk/prod/database_url"
    fake_ssm = _FakeSsmClient(response=bad_response)

    with pytest.raises(RuntimeError) as exc_info:
        resolve_database_url(
            environ={"DATABASE_URL_PARAM_NAME": param_name},
            ssm_client=fake_ssm,
        )

    message = str(exc_info.value)
    assert param_name in message
    assert "ValueError" in message
    assert "12345" not in message


def test_ssm_client_exception_is_sanitized_and_unchained() -> None:
    param_name = "/resolvedesk/prod/database_url"
    secret_marker = "".join(["unit", "-", "test", "-", "db", "-", "val", "-", "98765"])

    class _FakeClientError(RuntimeError):
        pass

    fake_ssm = _FakeSsmClient(
        exc=_FakeClientError(f"AccessDenied reading postgres://admin:{secret_marker}@host/db")
    )

    with pytest.raises(RuntimeError) as exc_info:
        resolve_database_url(
            environ={"DATABASE_URL_PARAM_NAME": param_name},
            ssm_client=fake_ssm,
        )

    message = str(exc_info.value)
    assert param_name in message
    assert "_FakeClientError" in message
    assert secret_marker not in message
    assert "AccessDenied" not in message
    assert exc_info.value.__cause__ is None


def test_ssm_lazy_imports_boto3_with_region_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    created: list[tuple[str, dict[str, Any]]] = []
    fake_ssm = _FakeSsmClient(response={"Parameter": {"Value": "postgresql://lazy/db"}})

    def fake_client(service_name: str, **kwargs: Any) -> _FakeSsmClient:
        created.append((service_name, kwargs))
        return fake_ssm

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=fake_client))
    resolved = resolve_database_url(
        environ={
            "DATABASE_URL_PARAM_NAME": "/resolvedesk/dev/database_url",
            "AWS_REGION": "   ",
            "AWS_DEFAULT_REGION": "us-east-1",
        }
    )

    assert resolved == "postgresql://lazy/db"
    assert created == [("ssm", {"region_name": "us-east-1"})]
    assert fake_ssm.calls == [("/resolvedesk/dev/database_url", True)]


def test_fallback_to_default_sqlite_when_neither_env_var_is_set() -> None:
    fake_ssm = _FakeSsmClient(response={"Parameter": {"Value": "postgresql://unused/db"}})

    assert resolve_database_url(environ={}, ssm_client=fake_ssm) == _DEFAULT_DATABASE_URL
    assert (
        resolve_database_url(
            environ={"DATABASE_URL": "   ", "DATABASE_URL_PARAM_NAME": "  "},
            ssm_client=fake_ssm,
        )
        == _DEFAULT_DATABASE_URL
    )
    assert fake_ssm.calls == []
