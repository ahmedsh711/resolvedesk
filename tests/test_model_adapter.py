"""Offline unit tests for the OpenAI-compatible model adapter."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import pytest
from resolvedesk_api import (
    OpenAIModelAdapter,
    OpenAIModelConfig,
    create_gemini_openai_config,
    create_openrouter_config,
    redact_model_secrets,
)
from resolvedesk_core.ports import ModelMessage, ModelPort, ModelResponse


class _FakeClock:
    def __init__(self, values: list[float]) -> None:
        self._values = iter(values)

    def __call__(self) -> float:
        return next(self._values)


class _FakeCompletions:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.completions = _FakeCompletions(outcomes)
        self.chat = SimpleNamespace(completions=self.completions)


def _fake_response(
    content: str = '{"ok": true}',
    *,
    model: str = "gemini-test",
    prompt_tokens: int = 1000,
    completion_tokens: int = 250,
) -> Any:
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        ),
    )


class _FakeStatusError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class _FakeConnectionError(Exception):
    pass


_FakeConnectionError.__name__ = "APIConnectionError"


def _make_config(
    *,
    api_key: str | None = None,
    input_cost_per_million: float = 0.5,
    output_cost_per_million: float = 2.0,
    max_retries: int = 3,
    default_timeout_s: float = 30.0,
) -> OpenAIModelConfig:
    secret = api_key if api_key is not None else "sk-" + "dummy" + "X" * 24
    return OpenAIModelConfig(
        model="test-model",
        api_key=secret,
        base_url="https://example.invalid/v1",
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
        max_retries=max_retries,
        default_timeout_s=default_timeout_s,
    )


def test_adapter_conforms_to_model_port() -> None:
    adapter = OpenAIModelAdapter(_make_config(), client=_FakeClient([]))
    assert isinstance(adapter, ModelPort)


def test_config_repr_hides_api_key() -> None:
    secret = "sk-" + "hidden" + "Z" * 24
    config = _make_config(api_key=secret)
    rendered = repr(config)
    assert secret not in rendered
    assert "test-model" in rendered


def test_provider_factory_helpers_set_exact_base_urls() -> None:
    secret = "AIza" + "Fake" + "Q" * 28
    gemini = create_gemini_openai_config(
        "gemini-2.5-flash-lite",
        secret,
        max_retries=4,
        default_timeout_s=45.0,
    )
    assert gemini.model == "gemini-2.5-flash-lite"
    assert gemini.base_url == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert gemini.max_retries == 4
    assert gemini.default_timeout_s == 45.0
    assert gemini.input_cost_per_million == 0.0
    assert gemini.output_cost_per_million == 0.0
    assert secret not in repr(gemini)

    openrouter = create_openrouter_config(
        "google/gemini-2.5-flash",
        secret,
        input_cost_per_million=0.1,
        output_cost_per_million=0.4,
        max_retries=2,
        default_timeout_s=20.0,
    )
    assert openrouter.model == "google/gemini-2.5-flash"
    assert openrouter.base_url == "https://openrouter.ai/api/v1"
    assert openrouter.input_cost_per_million == pytest.approx(0.1)
    assert openrouter.output_cost_per_million == pytest.approx(0.4)
    assert openrouter.max_retries == 2
    assert openrouter.default_timeout_s == 20.0
    assert secret not in repr(openrouter)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model": ""},
        {"model": "   "},
        {"api_key": ""},
        {"api_key": "   "},
        {"input_cost_per_million": -0.01},
        {"input_cost_per_million": math.inf},
        {"input_cost_per_million": math.nan},
        {"input_cost_per_million": True},
        {"input_cost_per_million": False},
        {"output_cost_per_million": -1.0},
        {"output_cost_per_million": math.inf},
        {"output_cost_per_million": math.nan},
        {"output_cost_per_million": True},
        {"output_cost_per_million": False},
        {"max_retries": -1},
        {"max_retries": True},
        {"max_retries": False},
        {"max_retries": 1.5},
        {"max_retries": 2.0},
        {"default_timeout_s": 0.0},
        {"default_timeout_s": -5.0},
        {"default_timeout_s": math.nan},
        {"default_timeout_s": math.inf},
        {"default_timeout_s": True},
        {"default_timeout_s": False},
    ],
)
def test_config_validation_rejects_invalid_values(kwargs: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "model": "test-model",
        "api_key": "sk-" + "valid" + "A" * 20,
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        OpenAIModelConfig(**base)


def test_generate_normal_and_json_schema_forwarding_and_cost() -> None:
    client = _FakeClient(
        [
            _fake_response(
                "Hello customer",
                model="test-model-v1",
                prompt_tokens=2000,
                completion_tokens=500,
            ),
            _fake_response(
                '{"answer": "ok"}',
                model="test-model-v1",
                prompt_tokens=1000,
                completion_tokens=100,
            ),
        ]
    )
    adapter = OpenAIModelAdapter(
        _make_config(input_cost_per_million=0.5, output_cost_per_million=2.0),
        client=client,
        clock=_FakeClock([10.0, 10.25, 20.0, 20.125]),
    )
    messages = [
        ModelMessage(role="system", content="You are a banking assistant."),
        ModelMessage(role="user", content="What is my balance?"),
    ]

    plain = adapter.generate(messages, temperature=0.2, timeout_s=12.5)
    assert isinstance(plain, ModelResponse)
    assert plain.content == "Hello customer"
    assert plain.model == "test-model-v1"
    assert plain.usage.prompt_tokens == 2000
    assert plain.usage.completion_tokens == 500
    # (2000 * 0.5 + 500 * 2.0) / 1_000_000 = 0.002
    assert plain.usage.cost_usd == pytest.approx(0.002)
    assert plain.latency_ms == pytest.approx(250.0)

    first_call = client.completions.calls[0]
    assert first_call["model"] == "test-model"
    assert first_call["messages"] == [
        {"role": "system", "content": "You are a banking assistant."},
        {"role": "user", "content": "What is my balance?"},
    ]
    assert first_call["temperature"] == 0.2
    assert first_call["timeout"] == 12.5
    assert "response_format" not in first_call

    structured = adapter.generate(
        messages,
        response_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
    )
    assert structured.content == '{"answer": "ok"}'
    # (1000 * 0.5 + 100 * 2.0) / 1_000_000 = 0.0007
    assert structured.usage.cost_usd == pytest.approx(0.0007)
    assert structured.latency_ms == pytest.approx(125.0)
    second_call = client.completions.calls[1]
    assert second_call["response_format"] == {"type": "json_object"}
    assert second_call["timeout"] == 30.0


@pytest.mark.parametrize("bad_timeout", [0.0, -1.0, math.nan, math.inf, True, False])
def test_generate_rejects_invalid_timeout(bad_timeout: Any) -> None:
    adapter = OpenAIModelAdapter(_make_config(), client=_FakeClient([]))
    with pytest.raises(ValueError):
        adapter.generate([ModelMessage(role="user", content="hi")], timeout_s=bad_timeout)


def test_generate_uses_config_default_timeout_when_omitted() -> None:
    client = _FakeClient([_fake_response("ok")])
    adapter = OpenAIModelAdapter(_make_config(default_timeout_s=45.0), client=client)

    adapter.generate([ModelMessage(role="user", content="ping")])
    assert client.completions.calls[0]["timeout"] == 45.0


def test_transient_429_with_retry_delay_and_503_succeed_on_retry_2() -> None:
    sleeps: list[float] = []
    client = _FakeClient(
        [
            _FakeStatusError('429 RESOURCE_EXHAUSTED {"retryDelay": "4.5s"}', status_code=429),
            _FakeStatusError("503 Service Unavailable", status_code=503),
            _fake_response("recovered"),
        ]
    )
    adapter = OpenAIModelAdapter(
        _make_config(max_retries=3),
        client=client,
        sleeper=sleeps.append,
        clock=_FakeClock([1.0, 2.0]),
    )

    resp = adapter.generate([ModelMessage(role="user", content="ping")])
    assert resp.content == "recovered"
    assert len(client.completions.calls) == 3
    # Attempt 0: parsed retryDelay 4.5 + 2.0 = 6.5s
    # Attempt 1: exponential backoff 2.0 ** 1 = 2.0s
    assert sleeps == pytest.approx([6.5, 2.0])


def test_transient_connection_error_uses_capped_exponential_backoff() -> None:
    sleeps: list[float] = []
    client = _FakeClient(
        [
            _FakeConnectionError("connection reset") for _ in range(8)
        ]
    )
    adapter = OpenAIModelAdapter(
        _make_config(max_retries=7),
        client=client,
        sleeper=sleeps.append,
    )

    with pytest.raises(RuntimeError) as exc_info:
        adapter.generate([ModelMessage(role="user", content="ping")])

    assert exc_info.value.__cause__ is None
    assert len(client.completions.calls) == 8
    assert sleeps == pytest.approx([1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0])


def test_daily_quota_stops_immediately_after_one_attempt() -> None:
    sleeps: list[float] = []
    secret = "AIza" + "Daily" + "D" * 26
    client = _FakeClient(
        [
            _FakeStatusError(
                f"429 Quota exceeded: GenerateRequestsPerDayPerProject ?key={secret}",
                status_code=429,
            ),
            _fake_response("should never be reached"),
        ]
    )
    adapter = OpenAIModelAdapter(
        _make_config(max_retries=3),
        client=client,
        sleeper=sleeps.append,
    )

    with pytest.raises(RuntimeError) as exc_info:
        adapter.generate([ModelMessage(role="user", content="ping")])

    assert len(client.completions.calls) == 1
    assert sleeps == []
    assert exc_info.value.__cause__ is None
    msg = str(exc_info.value)
    assert secret not in msg
    assert "RequestsPerDay" in msg
    assert "?key=[REDACTED]" in msg


def test_non_retryable_4xx_stops_immediately_and_redacts() -> None:
    sleeps: list[float] = []
    bearer = "tok_" + "secret" + "B" * 20
    client = _FakeClient(
        [
            _FakeStatusError(
                f"401 Unauthorized Authorization: Bearer {bearer}",
                status_code=401,
            ),
        ]
    )
    adapter = OpenAIModelAdapter(
        _make_config(max_retries=3),
        client=client,
        sleeper=sleeps.append,
    )

    with pytest.raises(RuntimeError) as exc_info:
        adapter.generate([ModelMessage(role="user", content="ping")])

    assert len(client.completions.calls) == 1
    assert sleeps == []
    assert exc_info.value.__cause__ is None
    msg = str(exc_info.value)
    assert bearer not in msg
    assert "Bearer [REDACTED]" in msg
    assert "401 Unauthorized" in msg


def test_redact_model_secrets_scrubs_all_patterns_and_preserves_prose() -> None:
    bearer_tok = "eyJ" + "fake" + "T" * 18
    query_val = "qval_" + "12345" + "W" * 12
    api_val = "aval_" + "67890" + "K" * 12
    google_key = "AIza" + "SyTest" + "G" * 28
    openai_key = "sk-" + "proj-" + "S" * 24

    raw = (
        f"Request failed with Authorization: Bearer {bearer_tok} "
        f"at https://example.invalid/v1/chat?key={query_val}&model=fast "
        f"(api_key={api_val}); google={google_key} openai={openai_key}. "
        "Please check billing status."
    )
    scrubbed = redact_model_secrets(raw)

    for secret in (bearer_tok, query_val, api_val, google_key, openai_key):
        assert secret not in scrubbed

    assert "Authorization: Bearer [REDACTED]" in scrubbed
    assert "?key=[REDACTED]&model=fast" in scrubbed
    assert "(api_key=[REDACTED]);" in scrubbed
    assert "google=[REDACTED]" in scrubbed
    assert "openai=[REDACTED]." in scrubbed
    assert "Request failed with" in scrubbed
    assert "Please check billing status." in scrubbed


def test_lazy_client_initializes_openai_with_zero_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    fake_client = _FakeClient([_fake_response("lazy ok")])

    def _fake_openai_ctor(**kwargs: Any) -> _FakeClient:
        captured.update(kwargs)
        return fake_client

    monkeypatch.setattr("resolvedesk_api.model_adapter.openai.OpenAI", _fake_openai_ctor)

    secret = "sk-" + "lazy" + "L" * 24
    config = _make_config(api_key=secret)
    adapter = OpenAIModelAdapter(config)

    assert captured == {}
    resp = adapter.generate([ModelMessage(role="user", content="hello")])
    assert resp.content == "lazy ok"
    assert captured == {
        "api_key": secret,
        "base_url": "https://example.invalid/v1",
        "max_retries": 0,
    }
