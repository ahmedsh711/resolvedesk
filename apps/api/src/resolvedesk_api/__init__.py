"""ResolveDesk API and production adapters package."""

from resolvedesk_api.model_adapter import (
    OpenAIModelAdapter,
    OpenAIModelConfig,
    create_gemini_openai_config,
    create_openrouter_config,
    redact_model_secrets,
)

__version__ = "0.1.0"

__all__ = [
    "OpenAIModelAdapter",
    "OpenAIModelConfig",
    "create_gemini_openai_config",
    "create_openrouter_config",
    "redact_model_secrets",
]
