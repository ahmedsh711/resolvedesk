# ADR-0001: Ports-and-Adapters Agent Core, Separate Eval Project, and Custom Model Port

- **Status:** Accepted
- **Date:** 2026-12-27
- **References:** `docs/PLAN.md` Sections 3.3, 3.4, and 4

## Context

ResolveDesk must finish bank customer requests from start to end without breaking bank policy. The same agent logic needs to run in two environments:

1. **Production:** Our API calls the action gate and executes approved writes against the Postgres bank service.
2. **Evaluation:** The τ-Banking benchmark runner owns the simulated bank database and executes tool calls returned by the agent.

If the agent calls FastAPI, boto3, SQLAlchemy, or Langfuse directly, the benchmark has to run a copy of the agent or mock infrastructure internals. That makes evaluation scores unreliable because the tested code differs from the deployed code.

Package isolation also matters. The τ-Banking benchmark requires Python 3.12 or 3.13 and pins LiteLLM below version `1.82.7`. Putting benchmark dependencies into the main product workspace would pull older transitive packages into production.

Finally, model access in Release 1 only needs two providers: Amazon Bedrock and OpenRouter. Both can sit behind an OpenAI-compatible HTTP interface, along with vLLM and Ollama for local testing. In March 2026, LiteLLM versions `1.82.7` and `1.82.8` were published with credential-stealing code before being removed the same day (`docs/PLAN.md` Section 4).

## Decision

We adopt three architectural boundaries defined in `docs/PLAN.md` Sections 3.4 and 4.

### 1. Ports-and-adapters `AgentCore`

The agent core lives in `packages/core` (`resolvedesk_core`) and exposes a single step interface:

```python
class AgentCore(Protocol):
    def step(self, state: CaseState, event: Event) -> tuple[Decision, CaseState]: ...
```

`Decision` is one of three types: `Reply`, `ToolRequest`, or `Handover`. The core never executes database writes or talks to external services directly. Adapters handle side effects:

- **Production adapter (`apps/api`):** Runs the action gate, then calls the bank service for approved writes.
- **Benchmark adapter (`evals/`):** Runs the action gate, then returns approved tool requests to the τ-Banking test program.

`packages/core` must never import web, cloud, or database packages, including `fastapi`, `boto3`, `sqlalchemy`, and `langfuse`. We will enforce this rule automatically in CI with `import-linter`.

### 2. Separate `evals/` `uv` project

The benchmark lives in `evals/` as its own `uv` project with its own `pyproject.toml`, `.python-version` (`3.12`), and lockfile. It depends on the benchmark package and its older LiteLLM requirement (`<1.82.7`) without sharing dependency resolution with the product workspace. Production packages (`apps/api`, `packages/core`, `packages/bank`) cannot depend on `evals/`.

### 3. Thin custom model port using the OpenAI SDK

Model calls go through a thin custom port implemented on top of the OpenAI SDK (planned version `3.76.1` in `docs/PLAN.md` Section 4) instead of LiteLLM. The port handles provider routing, timeouts, retries, and cost recording, and holds no business rules (`docs/PLAN.md` Section 3.3).

We avoid LiteLLM in the product because March 2026 versions `1.82.7` and `1.82.8` contained credential-stealing code, as noted in the [LiteLLM security update](https://docs.litellm.ai/blog/security-update-march-2026). Later LiteLLM versions are usable, but two providers do not justify the larger dependency surface.

## Alternatives

- **Direct infrastructure calls inside the agent core:** Fast to write at first, but forces separate agent code or heavy mocking for the τ-Banking benchmark. Rejected because the tested agent and the deployed agent must be the same code.
- **Single `uv` workspace including `evals/`:** One lockfile is simpler to manage, but benchmark constraints such as LiteLLM `<1.82.7` would block or downgrade product dependencies. Rejected to keep production dependencies isolated.
- **LiteLLM (`1.115.1`) as the product model gateway:** Supports many providers and central budgets out of the box. Rejected for now because Release 1 only uses two providers, and a custom port keeps our attack surface smaller after the March 2026 `1.82.7`/`1.82.8` incident. Revisit if we need many providers or centralized multi-team budget tracking.
- **`boto3` Converse directly:** Avoids third-party OpenAI compatibility layers on AWS Bedrock, but ties the adapter to AWS APIs and makes switching to OpenRouter, vLLM, or Ollama require extra translation code. Rejected because the OpenAI SDK format works across our target backends.

## Consequences

- **Positive:**
  - The benchmark and production run the exact same `AgentCore` code.
  - Unit tests can drive `AgentCore` with a fake model port and no database, network, or cloud credentials.
  - `packages/core` stays small and free of `fastapi`, `boto3`, `sqlalchemy`, and `langfuse` imports, checked in CI.
  - τ-Banking dependencies, including LiteLLM `<1.82.7`, are isolated from the product lockfile and container image.
  - The product model layer has fewer dependencies and less supply-chain exposure than LiteLLM.
- **Negative:**
  - We write and maintain two adapters (production and benchmark) and a small custom model port for timeouts, retries, and cost logging.
  - Developers must sync two environments: `uv sync` for the product workspace and `uv --directory evals sync --extra knowledge` for the benchmark.
  - Adding a provider that does not speak the OpenAI API format will require an extra adapter behind the model port.
  - Central cost budgets across multiple providers are not provided for free; we must track usage and enforce limits in our own code.
