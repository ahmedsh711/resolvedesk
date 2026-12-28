"""ResolveDesk API and production adapters package."""

from resolvedesk_api.app import ApiSettings, create_app
from resolvedesk_api.demo_model import DemoModelAdapter, DemoPolicyRetriever
from resolvedesk_api.model_adapter import (
    OpenAIModelAdapter,
    OpenAIModelConfig,
    create_gemini_openai_config,
    create_openrouter_config,
    redact_model_secrets,
)
from resolvedesk_api.orchestrator import (
    BANK_TOOL_SPECS,
    ProductionTurnOrchestrator,
    SqlAlchemyDailyUsageStore,
    TurnEvent,
    TurnResult,
)
from resolvedesk_api.pii_masking import mask_pii_payload, mask_pii_text
from resolvedesk_api.schemas import (
    AuditItemResponse,
    AuditPageResponse,
    ConfirmActionRequest,
    ConfirmActionResponse,
    ConversationCreateResponse,
    ConversationDetailResponse,
    DevTokenRequest,
    DevTokenResponse,
    ErrorBody,
    ErrorResponse,
    HandoverDecisionRequest,
    HandoverPageResponse,
    HandoverResponse,
    HealthResponse,
    MessageResponse,
    PendingConfirmationResponse,
    ReadyResponse,
    SendMessageRequest,
)
from resolvedesk_api.server import create_app_from_env
from resolvedesk_api.tracing import (
    CaseTracer,
    CaseTraceRecord,
    InMemoryCaseTracer,
    LangfuseCaseTracer,
    create_tracer_from_env,
)

__version__ = "0.1.0"

__all__ = [
    "BANK_TOOL_SPECS",
    "ApiSettings",
    "AuditItemResponse",
    "AuditPageResponse",
    "CaseTraceRecord",
    "CaseTracer",
    "ConfirmActionRequest",
    "ConfirmActionResponse",
    "ConversationCreateResponse",
    "ConversationDetailResponse",
    "DemoModelAdapter",
    "DemoPolicyRetriever",
    "DevTokenRequest",
    "DevTokenResponse",
    "ErrorBody",
    "ErrorResponse",
    "HandoverDecisionRequest",
    "HandoverPageResponse",
    "HandoverResponse",
    "HealthResponse",
    "InMemoryCaseTracer",
    "LangfuseCaseTracer",
    "MessageResponse",
    "OpenAIModelAdapter",
    "OpenAIModelConfig",
    "PendingConfirmationResponse",
    "ProductionTurnOrchestrator",
    "ReadyResponse",
    "SendMessageRequest",
    "SqlAlchemyDailyUsageStore",
    "TurnEvent",
    "TurnResult",
    "create_app",
    "create_app_from_env",
    "create_gemini_openai_config",
    "create_openrouter_config",
    "create_tracer_from_env",
    "mask_pii_payload",
    "mask_pii_text",
    "redact_model_secrets",
]
