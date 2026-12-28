FROM public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 AS lambda-adapter

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.8 /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

COPY pyproject.toml uv.lock ./
COPY packages/core packages/core
COPY packages/bank packages/bank
COPY apps/api apps/api
COPY prompts prompts

RUN uv sync --locked --no-dev --package resolvedesk-api

FROM python:3.12-slim AS runtime

WORKDIR /app

COPY --from=lambda-adapter /lambda-adapter /opt/extensions/lambda-adapter
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/packages /app/packages
COPY --from=builder /app/apps/api /app/apps/api
COPY --from=builder /app/prompts /app/prompts

RUN groupadd --system --gid 10001 resolvedesk \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin resolvedesk \
    && chown -R resolvedesk:resolvedesk /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AWS_LWA_INVOKE_MODE=response_stream \
    AWS_LWA_READINESS_CHECK_PATH=/health \
    PORT=8080

USER 10001

EXPOSE 8080

CMD ["uvicorn", "--factory", "resolvedesk_api.server:create_app_from_env", "--host", "0.0.0.0", "--port", "8080"]
