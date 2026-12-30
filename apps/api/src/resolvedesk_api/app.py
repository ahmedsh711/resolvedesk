"""FastAPI application factory, security middleware, and HTTP/SSE routes."""

import json
import logging
import os
import threading
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, model_validator
from resolvedesk_bank import (
    BankError,
    ConversationRecord,
    FastEmbedTextEmbedder,
    IdempotencyConflictError,
    InsufficientFundsError,
    InvalidStateError,
    NotFoundError,
    PolicyChunk,
    PolicyDocument,
    PostgresPolicyRetriever,
    add_daily_usage,
    compute_request_hash,
    create_bank_engine,
    create_conversation,
    create_session_factory,
    get_conversation,
    get_daily_usage,
    get_pending_confirmation_for_case,
    list_audit_records_page,
    list_handovers_page,
    list_messages,
    lookup_api_idempotency,
    resolve_handover,
    save_api_idempotency,
)
from resolvedesk_bank import ValidationError as BankValidationError
from resolvedesk_core.ports import PolicyPassage, PolicyRetriever, TextEmbedder
from resolvedesk_core.state import new_case_state
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from resolvedesk_api.auth import (
    JwtAuthConfig,
    JwtVerifier,
    Principal,
    require_roles,
)
from resolvedesk_api.demo_model import DemoModelAdapter, DemoPolicyRetriever
from resolvedesk_api.errors import ApiError, get_trace_id, make_error_response
from resolvedesk_api.limits import (
    DEFAULT_MAX_MESSAGE_LENGTH,
    DailySpendLimiter,
    DailyUsageStore,
    SlidingWindowRateLimiter,
    validate_message_length,
)
from resolvedesk_api.local_auth import LocalJwtAuthority
from resolvedesk_api.model_adapter import (
    OpenAIModelAdapter,
    create_gemini_openai_config,
    create_openrouter_config,
)
from resolvedesk_api.orchestrator import (
    PendingTurnTrace,
    ProductionTurnOrchestrator,
    SqlAlchemyDailyUsageStore,
    TurnEvent,
)
from resolvedesk_api.schemas import (
    AuditItemResponse,
    AuditPageResponse,
    ConfirmActionRequest,
    ConfirmActionResponse,
    ConversationCreateResponse,
    ConversationDetailResponse,
    DevTokenRequest,
    DevTokenResponse,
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
from resolvedesk_api.tracing import CaseTracer

_MAX_IDEMPOTENCY_KEY_LEN = 128
logger = logging.getLogger(__name__)


def _require_customer_id(principal: Principal) -> str:
    if not principal.customer_id or not principal.customer_id.strip():
        raise ApiError(401, "invalid_token", "Missing customer identity.")
    return principal.customer_id


class ApiSettings(BaseModel):
    """Immutable runtime settings for the ResolveDesk API."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    database_url: str
    enable_local_auth: bool = False
    cognito_user_pool_id: str | None = None
    cognito_client_id: str | None = None
    cognito_region: str = "us-east-1"
    cors_origins: tuple[str, ...] = ("http://localhost:3000", "http://127.0.0.1:3000")
    max_message_length: int = DEFAULT_MAX_MESSAGE_LENGTH
    rate_limit_requests: int = 60
    rate_limit_window_seconds: float = 60.0
    max_daily_spend_microusd: int = 1_000_000
    max_daily_requests: int = 500
    model_mode: Literal["demo", "gemini", "openrouter"] = "demo"

    @model_validator(mode="after")
    def _validate_auth_modes(self) -> "ApiSettings":
        pool_id = self.cognito_user_pool_id.strip() if self.cognito_user_pool_id else ""
        if self.enable_local_auth and pool_id:
            raise ValueError(
                "enable_local_auth cannot be enabled when cognito_user_pool_id is configured"
            )
        if not self.database_url.strip():
            raise ValueError("database_url must be a non-empty string")
        return self


def _parse_idempotency_key(raw_key: str | None) -> str:
    if raw_key is None:
        raise ApiError(400, "missing_idempotency_key", "Idempotency-Key header is required.")
    cleaned = raw_key.strip()
    if not cleaned or len(cleaned) > _MAX_IDEMPOTENCY_KEY_LEN:
        raise ApiError(
            400,
            "invalid_idempotency_key",
            f"Idempotency-Key header must be 1 to {_MAX_IDEMPOTENCY_KEY_LEN} non-empty characters.",
        )
    return cleaned


def _format_sse_event(event: TurnEvent) -> str:
    data_json = json.dumps(event.data, separators=(",", ":"), ensure_ascii=False)
    return f"event: {event.event}\ndata: {data_json}\n\n"


class DatabasePolicyRetriever:
    """PolicyRetriever backed by PostgreSQL policy tables with fallback support."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        fallback: PolicyRetriever | None = None,
        embedder: TextEmbedder | None = None,
        embedding_model: str = "BAAI/bge-small-en-v1.5",
    ) -> None:
        self._session_factory = session_factory
        self._fallback = fallback
        self._embedder = embedder
        self._embedder_lock = threading.Lock()
        self._embedding_model = embedding_model

    def _run_fallback(self, query: str, *, top_k: int) -> list[PolicyPassage]:
        if self._fallback is None:
            return []
        return self._fallback.search(query, top_k=top_k)

    def _get_or_create_embedder(self) -> TextEmbedder:
        with self._embedder_lock:
            if self._embedder is None:
                self._embedder = FastEmbedTextEmbedder(model_name=self._embedding_model)
            return self._embedder

    def search(self, query: str, *, top_k: int = 6) -> list[PolicyPassage]:
        """Search policy chunks in PostgreSQL, falling back when unavailable or empty."""
        if top_k <= 0:
            return []

        use_fallback = False
        has_embeddings = False
        with self._session_factory() as session:
            if session.get_bind().dialect.name != "postgresql":
                use_fallback = True
            else:
                has_docs = (
                    session.execute(select(PolicyDocument.doc_id).limit(1)).first() is not None
                )
                if not has_docs:
                    use_fallback = True
                else:
                    has_embeddings = (
                        session.execute(
                            select(PolicyChunk.id)
                            .where(
                                PolicyChunk.embedding_model == self._embedding_model,
                                PolicyChunk.embedding.is_not(None),
                            )
                            .limit(1)
                        ).first()
                        is not None
                    )

        if use_fallback:
            return self._run_fallback(query, top_k=top_k)

        if has_embeddings:
            retriever = PostgresPolicyRetriever(
                self._session_factory,
                mode="hybrid_rrf",
                embedder=self._get_or_create_embedder(),
            )
        else:
            retriever = PostgresPolicyRetriever(
                self._session_factory,
                mode="fts",
            )
        return retriever.search(query, top_k=top_k)


def _build_default_orchestrator(
    settings: ApiSettings,
    *,
    session_factory: sessionmaker[Session] | None = None,
    tracer: CaseTracer | None = None,
) -> ProductionTurnOrchestrator:
    fallback = DemoPolicyRetriever()
    retriever: PolicyRetriever = (
        DatabasePolicyRetriever(session_factory, fallback=fallback)
        if session_factory is not None
        else fallback
    )
    if settings.model_mode == "demo":
        return ProductionTurnOrchestrator(
            model=DemoModelAdapter(),
            retriever=retriever,
            tracer=tracer,
        )
    if settings.model_mode == "gemini":
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        model_name = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.5-flash"
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required when model_mode='gemini'")
        config = create_gemini_openai_config(model=model_name, api_key=api_key)
        return ProductionTurnOrchestrator(
            model=OpenAIModelAdapter(config),
            retriever=retriever,
            tracer=tracer,
        )
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    model_name = os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash").strip()
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY is required when model_mode='openrouter'")
    config = create_openrouter_config(model=model_name, api_key=api_key)
    return ProductionTurnOrchestrator(
        model=OpenAIModelAdapter(config),
        retriever=retriever,
        tracer=tracer,
    )


def _build_cognito_verifier(settings: ApiSettings) -> JwtVerifier:
    pool_id = (settings.cognito_user_pool_id or "").strip()
    region = settings.cognito_region.strip()
    client_id = settings.cognito_client_id.strip() if settings.cognito_client_id else None
    issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
    return JwtVerifier(
        JwtAuthConfig(
            issuer=issuer,
            audience=client_id,
            client_id=client_id,
            jwks_url=f"{issuer}/.well-known/jwks.json",
        )
    )


def _bank_error_to_status_and_code(exc: BankError) -> tuple[int, str]:
    if isinstance(exc, NotFoundError):
        return 404, "not_found"
    if isinstance(exc, IdempotencyConflictError):
        return 409, "idempotency_conflict"
    if isinstance(exc, InsufficientFundsError):
        return 409, "insufficient_funds"
    if isinstance(exc, InvalidStateError):
        return 409, "invalid_state"
    if isinstance(exc, BankValidationError):
        return 400, "validation_error"
    return 400, "bank_error"


def create_app(
    settings: ApiSettings,
    *,
    session_factory: sessionmaker[Session] | None = None,
    orchestrator: ProductionTurnOrchestrator | None = None,
    jwt_verifier: JwtVerifier | None = None,
    local_authority: LocalJwtAuthority | None = None,
    daily_usage_store: DailyUsageStore | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    spend_limiter: DailySpendLimiter | None = None,
    tracer: CaseTracer | None = None,
) -> FastAPI:
    """Create and configure a FastAPI ResolveDesk application."""
    cognito_enabled = bool(settings.cognito_user_pool_id and settings.cognito_user_pool_id.strip())
    if settings.enable_local_auth and cognito_enabled:
        raise ValueError(
            "enable_local_auth cannot be enabled when cognito_user_pool_id is configured"
        )

    resolved_session_factory: sessionmaker[Session]
    if session_factory is not None:
        resolved_session_factory = session_factory
    else:
        engine = create_bank_engine(settings.database_url)
        resolved_session_factory = create_session_factory(engine)

    resolved_orchestrator = (
        orchestrator
        if orchestrator is not None
        else _build_default_orchestrator(
            settings,
            session_factory=resolved_session_factory,
            tracer=tracer,
        )
    )

    resolved_local_authority: LocalJwtAuthority | None = None
    resolved_verifier: JwtVerifier | None = jwt_verifier
    if resolved_verifier is None:
        if settings.enable_local_auth:
            resolved_local_authority = (
                local_authority if local_authority is not None else LocalJwtAuthority()
            )
            resolved_verifier = resolved_local_authority.build_verifier()
        elif cognito_enabled:
            resolved_verifier = _build_cognito_verifier(settings)
    elif settings.enable_local_auth:
        resolved_local_authority = (
            local_authority if local_authority is not None else LocalJwtAuthority()
        )

    resolved_usage_store: DailyUsageStore = (
        daily_usage_store
        if daily_usage_store is not None
        else SqlAlchemyDailyUsageStore(resolved_session_factory)
    )
    resolved_rate_limiter = (
        rate_limiter
        if rate_limiter is not None
        else SlidingWindowRateLimiter(
            max_requests=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )
    )
    resolved_spend_limiter = (
        spend_limiter
        if spend_limiter is not None
        else DailySpendLimiter(
            max_daily_spend_microusd=settings.max_daily_spend_microusd,
            max_daily_requests=settings.max_daily_requests,
            store=resolved_usage_store,
        )
    )

    error_responses: dict[int | str, dict[str, Any]] = {
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
    }

    app = FastAPI(
        title="ResolveDesk API",
        version="0.1.0",
        description="Guarded AI customer service API for ResolveDesk retail banking.",
        responses=error_responses,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Trace-Id"],
    )

    @app.middleware("http")
    async def attach_trace_id(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        trace_id = str(uuid4())
        request.state.trace_id = trace_id
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response

    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return make_error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            trace_id=get_trace_id(request),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        details = "; ".join(
            f"{'.'.join(str(loc) for loc in err.get('loc', ()))}: {err.get('msg', 'invalid')}"
            for err in exc.errors()
        )
        return make_error_response(
            status_code=422,
            code="validation_error",
            message=details or "Request validation failed.",
            trace_id=get_trace_id(request),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "http_error"
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
        return make_error_response(
            status_code=exc.status_code,
            code=code,
            message=detail,
            trace_id=get_trace_id(request),
        )

    @app.exception_handler(BankError)
    async def handle_bank_error(request: Request, exc: BankError) -> JSONResponse:
        status_code, code = _bank_error_to_status_and_code(exc)
        return make_error_response(
            status_code=status_code,
            code=code,
            message=str(exc),
            trace_id=get_trace_id(request),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        trace_id = get_trace_id(request)
        logger.error("Unhandled API error trace_id=%s error_type=%s", trace_id, type(exc).__name__)
        return make_error_response(
            status_code=500,
            code="internal_error",
            message="An internal error occurred.",
            trace_id=trace_id,
        )

    def get_principal(
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    ) -> Principal:
        if resolved_verifier is None:
            raise ApiError(401, "invalid_token", "Authentication is not configured.")
        return resolved_verifier.verify_authorization(authorization)

    def _role_dep(
        *roles: Literal["customer", "staff", "manager"],
    ) -> Callable[[Principal], Principal]:
        checker = require_roles(*roles)

        def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
            return checker(principal)

        return dependency

    require_customer = _role_dep("customer")
    require_staff_or_manager = _role_dep("staff", "manager")
    require_manager = _role_dep("manager")
    require_any_role = _role_dep("customer", "staff", "manager")

    @app.get("/health", response_model=HealthResponse, tags=["ops"])
    def health() -> HealthResponse:
        return HealthResponse(status="ok")

    @app.get(
        "/ready",
        response_model=ReadyResponse,
        responses={503: {"model": ErrorResponse}},
        tags=["ops"],
    )
    def ready() -> ReadyResponse:
        try:
            with resolved_session_factory() as session:
                session.execute(text("SELECT 1"))
        except Exception as exc:
            _ = exc
            raise ApiError(503, "database_unavailable", "Database is not reachable.") from None
        return ReadyResponse(status="ready", database="ok")

    if settings.enable_local_auth and not cognito_enabled and resolved_local_authority is not None:
        authority = resolved_local_authority

        @app.post("/v1/dev/token", response_model=DevTokenResponse, tags=["dev"])
        def mint_dev_token(body: DevTokenRequest) -> DevTokenResponse:
            try:
                token = authority.mint_token(
                    role=body.role,
                    customer_id=body.customer_id,
                    actor_id=body.actor_id,
                )
            except ValueError as exc:
                raise ApiError(400, "invalid_token_request", str(exc)) from None
            return DevTokenResponse(
                access_token=token,
                role=body.role,
                customer_id=body.customer_id.strip() if body.customer_id else None,
            )

    use_sql_daily_usage = spend_limiter is None and isinstance(
        resolved_usage_store, SqlAlchemyDailyUsageStore
    )

    @app.post(
        "/v1/conversations",
        response_model=ConversationCreateResponse,
        status_code=201,
        tags=["conversations"],
    )
    def create_conversation_endpoint(
        principal: Annotated[Principal, Depends(require_customer)],
        idempotency_key_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        idempotency_key = _parse_idempotency_key(idempotency_key_header)
        customer_id = _require_customer_id(principal)
        endpoint_key = "POST /v1/conversations"
        request_hash = compute_request_hash(endpoint_key, principal.actor_id, {})

        with resolved_session_factory() as session:
            with session.begin():
                cached = lookup_api_idempotency(
                    session,
                    idempotency_key=idempotency_key,
                    endpoint=endpoint_key,
                    actor_id=principal.actor_id,
                    request_hash=request_hash,
                )
                if cached is not None:
                    response_status = cached.status_code
                    response_payload = cached.response_json
                else:
                    case_state = new_case_state()
                    conversation = create_conversation(
                        session,
                        customer_id=customer_id,
                        agent_version=resolved_orchestrator.agent_version,
                        prompt_version=resolved_orchestrator.prompt_version,
                        state_json=case_state.model_dump(mode="json"),
                        case_id=case_state.case_id,
                        thread_id=case_state.thread_id,
                    )
                    payload = ConversationCreateResponse(
                        id=conversation.id,
                        case_id=conversation.case_id,
                        status=conversation.status,
                        agent_version=conversation.agent_version,
                        prompt_version=conversation.prompt_version,
                        created_at=conversation.created_at,
                    ).model_dump(mode="json")
                    saved = save_api_idempotency(
                        session,
                        idempotency_key=idempotency_key,
                        endpoint=endpoint_key,
                        actor_id=principal.actor_id,
                        request_hash=request_hash,
                        status_code=201,
                        response_json=payload,
                    )
                    response_status = saved.status_code
                    response_payload = saved.response_json
        return JSONResponse(status_code=response_status, content=response_payload)

    @app.post(
        "/v1/conversations/{conversation_id}/messages",
        responses={
            200: {
                "description": "Server-sent events stream for the turn.",
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            }
        },
        tags=["conversations"],
    )
    def send_message_endpoint(
        conversation_id: str,
        body: SendMessageRequest,
        request: Request,
        principal: Annotated[Principal, Depends(require_customer)],
        idempotency_key_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> StreamingResponse:
        idempotency_key = _parse_idempotency_key(idempotency_key_header)
        customer_id = _require_customer_id(principal)
        trace_id = get_trace_id(request)
        resolved_rate_limiter.check(principal.actor_id)

        endpoint_key = "POST /v1/conversations/messages"
        request_hash = compute_request_hash(
            endpoint_key,
            principal.actor_id,
            {"conversation_id": conversation_id, "content": body.content},
        )
        should_record_external_usage = False
        recorded_spend_microusd = 0
        pending_trace: PendingTurnTrace | None = None

        with resolved_session_factory() as session:
            with session.begin():
                conv_stmt = select(ConversationRecord).where(
                    ConversationRecord.id == conversation_id,
                    ConversationRecord.customer_id == customer_id,
                )
                if session.bind is not None and session.bind.dialect.name == "postgresql":
                    conv_stmt = conv_stmt.with_for_update()
                conversation = session.execute(conv_stmt).scalar_one_or_none()
                if conversation is None:
                    raise NotFoundError(f"Conversation {conversation_id!r} not found")

                cached = lookup_api_idempotency(
                    session,
                    idempotency_key=idempotency_key,
                    endpoint=endpoint_key,
                    actor_id=principal.actor_id,
                    request_hash=request_hash,
                )
                if cached is not None:
                    raw_events = cached.response_json.get("events", [])
                    cached_events = [TurnEvent.model_validate(item) for item in raw_events]
                else:
                    cleaned_content = validate_message_length(
                        body.content, max_length=settings.max_message_length
                    )
                    if use_sql_daily_usage:
                        spend_so_far, requests_so_far = get_daily_usage(session)
                        if (
                            spend_so_far >= settings.max_daily_spend_microusd
                            or requests_so_far >= settings.max_daily_requests
                        ):
                            raise ApiError(
                                429,
                                "daily_spend_limit_reached",
                                "Daily demo limit reached. Please try again tomorrow.",
                            )
                    else:
                        resolved_spend_limiter.check_allowed()

                    turn_result = resolved_orchestrator.handle_customer_message(
                        session,
                        conversation_id=conversation_id,
                        authenticated_customer_id=customer_id,
                        content=cleaned_content,
                        idempotency_key=idempotency_key,
                        trace_id=trace_id,
                    )
                    expected_payload = {
                        "events": [ev.model_dump(mode="json") for ev in turn_result.events]
                    }
                    saved = save_api_idempotency(
                        session,
                        idempotency_key=idempotency_key,
                        endpoint=endpoint_key,
                        actor_id=principal.actor_id,
                        request_hash=request_hash,
                        status_code=200,
                        response_json=expected_payload,
                    )
                    saved_events = saved.response_json.get("events", [])
                    cached_events = [TurnEvent.model_validate(item) for item in saved_events]
                    if saved.response_json == expected_payload:
                        pending_trace = turn_result.pending_trace
                        if use_sql_daily_usage:
                            add_daily_usage(
                                session,
                                spend_microusd=turn_result.spend_microusd,
                                request_count=1,
                            )
                        else:
                            should_record_external_usage = True
                            recorded_spend_microusd = turn_result.spend_microusd

        resolved_orchestrator.emit_turn_trace(pending_trace)
        if should_record_external_usage:
            resolved_spend_limiter.record_usage(
                spend_microusd=recorded_spend_microusd,
                request_count=1,
            )

        async def event_stream() -> AsyncIterator[str]:
            for event in cached_events:
                yield _format_sse_event(event)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Trace-Id": trace_id,
            },
        )

    @app.get(
        "/v1/conversations/{conversation_id}",
        response_model=ConversationDetailResponse,
        tags=["conversations"],
    )
    def get_conversation_endpoint(
        conversation_id: str,
        principal: Annotated[Principal, Depends(require_any_role)],
    ) -> ConversationDetailResponse:
        customer_filter = principal.customer_id if principal.role == "customer" else None
        with resolved_session_factory() as session:
            conversation = get_conversation(
                session,
                conversation_id=conversation_id,
                customer_id=customer_filter,
            )
            if conversation is None:
                raise NotFoundError(f"Conversation {conversation_id!r} not found")

            messages = list_messages(session, conversation_id=conversation.id)
            pending_record = get_pending_confirmation_for_case(
                session,
                case_id=conversation.case_id,
                customer_id=conversation.customer_id,
            )
            pending_response: PendingConfirmationResponse | None = None
            if pending_record is not None:
                pending_meta = (
                    conversation.pending_proposal_json
                    if isinstance(conversation.pending_proposal_json, dict)
                    and conversation.pending_proposal_json.get("confirmation_id")
                    == pending_record.id
                    else {}
                )
                pending_response = PendingConfirmationResponse(
                    confirmation_id=pending_record.id,
                    tool=pending_record.tool,
                    arguments=dict(pending_meta.get("arguments", {})),
                    shown_text=pending_record.shown_text,
                    action_hash=pending_record.action_hash,
                    expires_at=pending_record.expires_at,
                    evidence_ids=list(pending_meta.get("evidence_ids", [])),
                )

            return ConversationDetailResponse(
                id=conversation.id,
                case_id=conversation.case_id,
                customer_id=conversation.customer_id,
                status=conversation.status,
                agent_version=conversation.agent_version,
                prompt_version=conversation.prompt_version,
                pending_confirmation=pending_response,
                messages=[
                    MessageResponse(
                        id=msg.id,
                        role=msg.role,
                        content=msg.content,
                        evidence_ids=list(msg.evidence_ids),
                        confirmation_id=msg.confirmation_id,
                        created_at=msg.created_at,
                    )
                    for msg in messages
                ],
                created_at=conversation.created_at,
                updated_at=conversation.updated_at,
            )

    @app.post(
        "/v1/confirmations/{confirmation_id}",
        response_model=ConfirmActionResponse,
        tags=["confirmations"],
    )
    def answer_confirmation_endpoint(
        confirmation_id: str,
        body: ConfirmActionRequest,
        principal: Annotated[Principal, Depends(require_customer)],
        idempotency_key_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        idempotency_key = _parse_idempotency_key(idempotency_key_header)
        customer_id = _require_customer_id(principal)
        endpoint_key = "POST /v1/confirmations"
        request_hash = compute_request_hash(
            endpoint_key,
            principal.actor_id,
            {"confirmation_id": confirmation_id, "answer": body.answer},
        )

        with resolved_session_factory() as session:
            with session.begin():
                cached = lookup_api_idempotency(
                    session,
                    idempotency_key=idempotency_key,
                    endpoint=endpoint_key,
                    actor_id=principal.actor_id,
                    request_hash=request_hash,
                )
                if cached is not None:
                    response_status = cached.status_code
                    response_payload = cached.response_json
                else:
                    result = resolved_orchestrator.handle_confirmation_answer(
                        session,
                        confirmation_id=confirmation_id,
                        authenticated_customer_id=customer_id,
                        answer=body.answer,
                        idempotency_key=idempotency_key,
                    )
                    payload = result.model_dump(mode="json")
                    saved = save_api_idempotency(
                        session,
                        idempotency_key=idempotency_key,
                        endpoint=endpoint_key,
                        actor_id=principal.actor_id,
                        request_hash=request_hash,
                        status_code=200,
                        response_json=payload,
                    )
                    response_status = saved.status_code
                    response_payload = saved.response_json
        return JSONResponse(status_code=response_status, content=response_payload)

    @app.get(
        "/v1/handovers",
        response_model=HandoverPageResponse,
        tags=["handovers"],
    )
    def list_handovers_endpoint(
        principal: Annotated[Principal, Depends(require_staff_or_manager)],
        pending_only: bool = True,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: str | None = None,
    ) -> HandoverPageResponse:
        _ = principal
        with resolved_session_factory() as session:
            rows, next_cursor = list_handovers_page(
                session,
                pending_only=pending_only,
                limit=limit,
                cursor=cursor,
            )
            return HandoverPageResponse(
                items=[
                    HandoverResponse(
                        id=row.id,
                        case_id=row.case_id,
                        customer_id=row.customer_id,
                        summary=row.summary,
                        reason_code=row.reason_code,
                        evidence_ids=list(row.evidence_ids),
                        assigned_to=row.assigned_to,
                        decision=row.decision,
                        decision_note=row.decision_note,
                        created_at=row.created_at,
                        decided_at=row.decided_at,
                    )
                    for row in rows
                ],
                next_cursor=next_cursor,
            )

    @app.post(
        "/v1/handovers/{handover_id}/decision",
        response_model=HandoverResponse,
        tags=["handovers"],
    )
    def decide_handover_endpoint(
        handover_id: str,
        body: HandoverDecisionRequest,
        principal: Annotated[Principal, Depends(require_staff_or_manager)],
        idempotency_key_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        idempotency_key = _parse_idempotency_key(idempotency_key_header)
        endpoint_key = "POST /v1/handovers/decision"
        request_hash = compute_request_hash(
            endpoint_key,
            principal.actor_id,
            {
                "handover_id": handover_id,
                "decision": body.decision,
                "note": body.note,
            },
        )

        with resolved_session_factory() as session:
            with session.begin():
                cached = lookup_api_idempotency(
                    session,
                    idempotency_key=idempotency_key,
                    endpoint=endpoint_key,
                    actor_id=principal.actor_id,
                    request_hash=request_hash,
                )
                if cached is not None:
                    response_status = cached.status_code
                    response_payload = cached.response_json
                else:
                    row = resolve_handover(
                        session,
                        handover_id=handover_id,
                        staff_id=principal.actor_id,
                        decision=body.decision,
                        note=body.note,
                    )
                    payload = HandoverResponse(
                        id=row.id,
                        case_id=row.case_id,
                        customer_id=row.customer_id,
                        summary=row.summary,
                        reason_code=row.reason_code,
                        evidence_ids=list(row.evidence_ids),
                        assigned_to=row.assigned_to,
                        decision=row.decision,
                        decision_note=row.decision_note,
                        created_at=row.created_at,
                        decided_at=row.decided_at,
                    ).model_dump(mode="json")
                    saved = save_api_idempotency(
                        session,
                        idempotency_key=idempotency_key,
                        endpoint=endpoint_key,
                        actor_id=principal.actor_id,
                        request_hash=request_hash,
                        status_code=200,
                        response_json=payload,
                    )
                    response_status = saved.status_code
                    response_payload = saved.response_json
        return JSONResponse(status_code=response_status, content=response_payload)

    @app.get(
        "/v1/audit",
        response_model=AuditPageResponse,
        tags=["audit"],
    )
    def list_audit_endpoint(
        principal: Annotated[Principal, Depends(require_manager)],
        case_id: Annotated[str, Query(min_length=1)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> AuditPageResponse:
        _ = principal
        with resolved_session_factory() as session:
            rows, next_cursor = list_audit_records_page(
                session,
                case_id=case_id,
                limit=limit,
                cursor=cursor,
            )
            return AuditPageResponse(
                items=[
                    AuditItemResponse(
                        id=row.id,
                        case_id=row.case_id,
                        customer_id=row.customer_id,
                        tool=row.tool,
                        arguments=dict(row.arguments),
                        evidence_ids=list(row.evidence_ids),
                        action_hash=row.action_hash,
                        risk_level=row.risk_level,
                        gate_result=row.gate_result,
                        reason_code=row.reason_code,
                        checks=[dict(item) for item in row.checks_json],
                        idempotency_key=row.idempotency_key,
                        execution_status=row.execution_status,
                        created_at=row.created_at,
                    )
                    for row in rows
                ],
                next_cursor=next_cursor,
            )

    return app
