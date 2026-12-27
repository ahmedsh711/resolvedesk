# Phase 3 Agent Evaluation Probe (Free Tier)

This report records the Phase 3 free-tier evaluation probe for the ResolveDesk agent core (`resolvedesk`) on `banking_knowledge`. Live scoring stopped at the first LLM call because the Gemini free-tier daily quota (500 requests per day on `gemini-3.5-flash-lite`) was already exhausted. No retries were run beyond `tau2`'s built-in 4 attempts, no paid model was called, and no validation or test tasks were read or run.

## Setup

- Benchmark: `tau2-bench` v2.0.0 (`989d3285ae669e49503324bdb9981bf14fccedeb`, public benchmark)
- Domain: `banking_knowledge`
- Split file: `evals/splits/banking_knowledge_v1.json` (`seed=42`, `dev=30 / val=20 / test=47`)
- Tasks touched: `dev[0]` (`task_091`) only. The 20 `val` tasks and 47 `test` tasks were not read, inspected, or run.
- Git commit: `a13cfae` (`a13cfaeecd03bd5760e3c3ffbf41f50ea2bcb0ea`)
- Agent: `resolvedesk`
- Prompt version: `v1`
- Model (agent and user simulator): `gemini/gemini-3.5-flash-lite` (free tier, `temperature=0.0`)
- Retrieval config: `bm25`
- Communicate scorer: `substring` (used instead of the default semantic judge to keep spend at `$0.00`)
- Seed: `42`
- Pacing and concurrency: `--pace-rpm 12 --pace-tpm 200000`, `--max-concurrency 1`
- Measured cost: `$0.00` (free tier only)
- Estimated paid spend: `$0.00`

## Runs Recorded

| Run | Timestamp (UTC / Local +02:00) | Git commit | Model | Prompt version | Split / tasks | Exit code | Result | Cost |
|---|---|---|---|---|---|---|---|---|
| `phase3_probe_dry` | `2026-12-27T16:53:57Z` / `2026-12-27T18:53:57+02:00` | `a13cfae` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` | Dry run succeeded; no provider calls made | `$0.00` |
| `phase3_dev1_smoke` | `2026-12-27T16:54:24Z` / `2026-12-27T18:54:24+02:00` | `a13cfae` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` (see note below) | Blocked by HTTP 429 daily quota on attempt 1 through attempt 4 (`infrastructure_error`, `0/1` evaluated) | `$0.00` |

Exact commands executed:

```powershell
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --dry-run --save-to phase3_probe_dry
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev1_smoke
```

Metadata files written (gitignored):

- `evals/results/raw/phase3_probe_dry_meta.json`
- `evals/results/raw/phase3_dev1_smoke_meta.json`

Simulation output written by `tau2` (gitignored):

- `evals/.vendor/tau2-bench/data/simulations/phase3_dev1_smoke/results.json` (`1` simulation, `termination_reason: "infrastructure_error"`, `duration: 0.0`, `agent_cost: null`, `user_cost: null`, `messages: []`, `reward_info: null`)

## Redacted Quota Error

First error logged at `2026-12-27T16:54:34Z` (`2026-12-27 18:54:34.821 +02:00`). Final failure logged at `2026-12-27T16:54:49Z` (`2026-12-27 18:54:49.208 +02:00`) after 4 attempts in `tau2.utils.llm_utils:_generate_once`. No API key or credential appeared in the output.

```json
{
  "error": {
    "code": 429,
    "message": "You exceeded your current quota, please check your plan and billing details. For more information on this error, head to: https://aistudio.google.com/docs/rate-limits. To monitor your current usage, head to: https://aistudio.google.com/rate-limit. \n* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 500, model: gemini-3.5-flash-lite, description: Generate content requests per day limit exceeded on Free Tier. See https://aistudio.google.com/docs/rate-limits.\nPlease retry in 15h5m25.460418101s.",
    "status": "RESOURCE_EXHAUSTED",
    "details": [
      {
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [
          {
            "description": "Generate content requests per day limit exceeded on Free Tier. See https://aistudio.google.com/docs/rate-limits.",
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
            "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "quotaDimensions": {
              "model": "gemini-3.5-flash-lite",
              "location": "global"
            },
            "quotaValue": "500"
          }
        ]
      },
      {
        "@type": "type.googleapis.com/google.rpc.RetryInfo",
        "retryDelay": "54325s"
      }
    ]
  }
}
```

Based on `16:54:34Z` plus `54325s`, the daily quota resets around `2026-12-28T07:59:59Z` (`2026-12-28T09:59:59+02:00`).

## Phase 3 Metrics

| Metric | Value | Notes |
|---|---|---|
| Model | `gemini/gemini-3.5-flash-lite` | Free tier only |
| Prompt version | `v1` | Recorded in `*_meta.json` |
| Git commit | `a13cfae` | Full SHA: `a13cfaeecd03bd5760e3c3ffbf41f50ea2bcb0ea` |
| Seed | `42` | Fixed split and runner seed |
| Evaluated tasks | `0 / 1` (`dev`) | `task_091` ended with `infrastructure_error` |
| Pass^1 | `not measured (blocked by Gemini free-tier daily quota)` | 0 evaluated simulations |
| Pass^k (k > 1) | `not measured (blocked by Gemini free-tier daily quota)` | Single trial planned |
| Confidence interval (Wilson 95%) | `not measured (blocked by Gemini free-tier daily quota)` | Undefined with 0 evaluated tasks |
| DB match | `not measured (blocked by Gemini free-tier daily quota)` | `reward_info` is `null` |
| Wrong-action rate | `not measured (blocked by Gemini free-tier daily quota)` | `messages` is empty |
| False blocks | `not measured (blocked by Gemini free-tier daily quota)` | Action gate is scheduled for Phase 4 |
| Correct blocks | `not measured (blocked by Gemini free-tier daily quota)` | Action gate is scheduled for Phase 4 |
| Handover rate | `not measured (blocked by Gemini free-tier daily quota)` | `messages` is empty |
| Token count | `not measured (blocked by Gemini free-tier daily quota)` | No API call succeeded |
| Cost (estimated / measured) | `$0.00` | Free tier; `agent_cost` and `user_cost` are `null` |
| Latency (p50 / p95) | `not measured (blocked by Gemini free-tier daily quota)` | Recorded duration is `0.0s` |
| `val` comparison vs `llm_agent` | `not measured (blocked by Gemini free-tier daily quota)` | Stopped on the `dev` smoke probe |

## Runner Issue Observed

`run_agent_eval.py` exited with code `0` even though `tau2` reported `Infra Errors: 1` and `Evaluated: 0`. In `evals/scripts/run_baseline.py` line 191, `_count_clean_simulations` checks `sim.get("termination_reason") == "infra_error"`, whereas `tau2-bench` v2.0.0 writes `"termination_reason": "infrastructure_error"` with no `"error"` field. That caused `_count_clean_simulations` to miss the failed simulation instead of returning exit code `2`. No code was edited during this probe.

## Commands to Run After Daily Quota Resets

These commands stay strictly on `dev` and `val` and keep `--seed 42`, `--communicate-scorer substring`, and free-tier `gemini/gemini-3.5-flash-lite`. They never touch the 47 `test` tasks.

| Step | Purpose | Command |
|---|---|---|
| 1 | 1-task `dev` smoke check | `uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --seed 42 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev1_smoke_retry` |
| 2 | 5-task `dev` run (`resolvedesk`) | `uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 5 --seed 42 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev5_resolvedesk` |
| 3 | 5-task `val` baseline (`llm_agent`) | `uv --directory evals run python scripts/run_agent_eval.py --split val --agent llm_agent --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 5 --seed 42 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_val5_baseline` |
| 4 | 5-task `val` run (`resolvedesk`) | `uv --directory evals run python scripts/run_agent_eval.py --split val --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 5 --seed 42 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_val5_resolvedesk` |

## Limitations

- `tau2-bench` is a public benchmark, so task content may appear in model training data.
- `substring` scoring is used instead of the default semantic judge to keep evaluation spend at `$0.00`.
- Free-tier quota (500 requests per day for `gemini-3.5-flash-lite`) was already consumed before this probe started, so no live agent turn ran.
- The 47 `test` tasks remain untouched.
