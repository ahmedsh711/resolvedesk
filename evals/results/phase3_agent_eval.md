# Phase 3 Agent Evaluation Report (Free Tier)

This report tracks Phase 3 free-tier evaluation runs for the ResolveDesk agent core (`resolvedesk`) and baseline (`llm_agent`) on `banking_knowledge`. It preserves all prior runs honestly (`phase3_probe_dry`, `phase3_dev1_smoke`, `phase3_dev1_smoke_v2`, `phase3_dev1_smoke_v3`) and adds the `e054be0` runs: `phase3_dev1_smoke_v4`, `phase3_val5_baseline`, and `phase3_val5_resolvedesk`.

In `v4`, the KB document-boundary parser fix worked: doc #2 (`doc_bank_accounts_bank_accounts_(general)_041`) is extracted cleanly with its real `doc_id` and BM25 score, the 15× identical KB loop dropped to `5` repeats (`16` total `KB_search` calls), and there is no handover loop (`1` transfer call, clean `user_stop`). However, `MAX_EVIDENCE_EXCERPT_CHARS = 500` still truncates the protocol mid-sentence, so `task_091` hit `max_tokens (200000)` again. On `val5`, `llm_agent` completed `5/5` tasks cleanly (`Pass^1 = 0/5`, `29/78` expected actions matched, `0/5` DB match), and `resolvedesk` then hit Gemini's free-tier daily quota (`500` requests/day) during `task_048` (`0/5` evaluated, `5/5` `infrastructure_error`, exit code `1`). No paid model was called, and none of the 47 `test` tasks were read, inspected, or run.

## Setup

- Benchmark: `tau2-bench` v2.0.0 (`989d3285ae669e49503324bdb9981bf14fccedeb`, public benchmark)
- Domain: `banking_knowledge`
- Split file: `evals/splits/banking_knowledge_v1.json` (`seed=42`, `dev=30 / val=20 / test=47`)
- Tasks touched:
  - `dev[0]`: `task_091` (`phase3_probe_dry`, `phase3_dev1_smoke`, `v2`, `v3`, `v4`)
  - `val[0:5]`: `task_086`, `task_053`, `task_050`, `task_048`, `task_101` (`phase3_val5_baseline`, `phase3_val5_resolvedesk`)
  - The 47 `test` tasks were **not** read, inspected, listed, or run.
- Agents: `resolvedesk` and `llm_agent` (baseline)
- Prompt version: `v1`
- Model (agent and user simulator): `gemini/gemini-3.5-flash-lite` (free tier, `temperature=0.0`)
- Retrieval config: `bm25`
- Communicate scorer: `substring` (used instead of the default semantic judge to keep spend at `$0.00`)
- Seed: `42`
- Pacing and concurrency: `--pace-rpm 12 --pace-tpm 200000`, `--max-concurrency 1`
- Actual spend: `$0.00` (free tier only)

## Runs Recorded

| Run | Timestamp (UTC / Local +02:00) | Git commit | Agent | Model | Prompt version | Split / tasks | Exit code | Result | Cost |
|---|---|---|---|---|---|---|---|---|---|
| `phase3_probe_dry` | `2026-12-27T16:53:57Z` / `2026-12-27T18:53:57+02:00` | `a13cfae` | `resolvedesk` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` | Dry run succeeded; no provider calls made | `$0.00` |
| `phase3_dev1_smoke` | `2026-12-27T16:54:24Z` / `2026-12-27T18:54:24+02:00` | `a13cfae` | `resolvedesk` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` (see runner note) | Blocked by HTTP 429 daily quota on attempt 1 through attempt 4 (`infrastructure_error`, `0/1` evaluated) | `$0.00` |
| `phase3_dev1_smoke_v2` | `2026-12-28T08:52:57Z` / `2026-12-28T10:52:57+02:00` | `4a0adf6` | `resolvedesk` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` | Live run completed (`1/1` evaluated), hit `max_tokens (60000)` at message 20, then looped `transfer_to_human_agents` 91 times until `max_steps` (`202` messages, `reward=0.0`, `88.24s`). Stopped before `val5`. | `$0.00` actual (`user_cost` est. `$0.0022775`, `agent_cost: null`) |
| `phase3_dev1_smoke_v3` | `2026-12-28T09:21:38Z` / `2026-12-28T11:21:38+02:00` | `fa942b9` | `resolvedesk` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` | Handover loop fixed (`1` transfer call, clean `user_stop`, `54` messages, `reward=0.0`, DB `0/1`, actions `0/25`, `416.71s` on retry 1 after HTTP 503). Exposed KB parser bug causing `20` `KB_search` calls (15 identical repeats) until `max_tokens (200000)`. Stopped before `val5`. | `$0.00` actual (`user_cost` est. `$0.0042552`, `agent_cost: null`) |
| `phase3_dev1_smoke_v4` | `2026-12-28T09:46:15Z` / `2026-12-28T11:46:15+02:00` | `e054be0` | `resolvedesk` | `gemini/gemini-3.5-flash-lite` | `v1` | `dev` (`task_091`) | `0` | KB parser fixed (doc #2 extracted with real `doc_id` and BM25 score) and no handover loop (`1` transfer call, clean `user_stop`, `52` messages, `reward=0.0`, DB `0/1`, actions `0/25`, `309.61s` on retry 1 after HTTP 503). `500`-char excerpt truncation still cut the protocol off (`16` `KB_search` calls, `5` identical repeats, `max_tokens (200000)`). | `$0.00` actual (`user_cost` est. `$0.0054113`, `agent_cost: null`) |
| `phase3_val5_baseline` | `2026-12-28T09:57:49Z` / `2026-12-28T11:57:49+02:00` | `e054be0` | `llm_agent` | `gemini/gemini-3.5-flash-lite` | `v1` | `val` (5 tasks) | `0` | Completed `5/5` (`user_stop`, `0` infra errors, `22m29s` wall time). `Pass^1 = 0/5`, DB `0/5`, actions `29/78` (`read 0/1`, `write 17/48`, `generic 12/29`), `0` handovers. | `$0.00` actual (`user_cost` est. `$0.0317170`, `agent_cost: null`) |
| `phase3_val5_resolvedesk` | `2026-12-28T10:20:28Z` / `2026-12-28T12:20:28+02:00` | `e054be0` | `resolvedesk` | `gemini/gemini-3.5-flash-lite` | `v1` | `val` (5 tasks) | `1` | Blocked by Gemini free-tier daily quota (HTTP 429, `500` requests/day, `retryDelay: 77267s`) during `task_048`; `0/5` evaluated (`5/5` `infrastructure_error`, `11m57s` wall time). | `$0.00` |

## Exact Replay Commands

```powershell
# Historical probe (2026-12-27, commit a13cfae)
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --dry-run --save-to phase3_probe_dry
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev1_smoke

# Step 1 smoke v2 (2026-12-28, commit 4a0adf6)
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --seed 42 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev1_smoke_v2

# Step 1 smoke v3 (2026-12-28, commit fa942b9)
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --seed 42 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev1_smoke_v3

# Step 1 smoke v4 (2026-12-28, commit e054be0)
uv --directory evals run python scripts/run_agent_eval.py --split dev --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 1 --seed 42 --max-concurrency 1 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_dev1_smoke_v4

# Step 2 val5 baseline (2026-12-28, commit e054be0)
uv --directory evals run python scripts/run_agent_eval.py --split val --agent llm_agent --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 5 --seed 42 --max-concurrency 1 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_val5_baseline

# Step 3 val5 ResolveDesk (2026-12-28, commit e054be0 — hit daily 500-req quota; re-run after quota reset)
uv --directory evals run python scripts/run_agent_eval.py --split val --agent resolvedesk --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 5 --seed 42 --max-concurrency 1 --pace-rpm 12 --pace-tpm 200000 --save-to phase3_val5_resolvedesk
```

Metadata and raw output files (gitignored):

- `evals/results/raw/phase3_probe_dry_meta.json`
- `evals/results/raw/phase3_dev1_smoke_meta.json`
- `evals/results/raw/phase3_dev1_smoke_v2_meta.json`
- `evals/results/raw/phase3_dev1_smoke_v3_meta.json`
- `evals/results/raw/phase3_dev1_smoke_v4_meta.json`
- `evals/results/raw/phase3_val5_baseline_meta.json`
- `evals/results/raw/phase3_val5_resolvedesk_meta.json`
- `evals/.vendor/tau2-bench/data/simulations/phase3_dev1_smoke/results.json`
- `evals/.vendor/tau2-bench/data/simulations/phase3_dev1_smoke_v2/results.json`
- `evals/.vendor/tau2-bench/data/simulations/phase3_dev1_smoke_v3/results.json`
- `evals/.vendor/tau2-bench/data/simulations/phase3_dev1_smoke_v4/results.json`
- `evals/.vendor/tau2-bench/data/simulations/phase3_val5_baseline/results.json`
- `evals/.vendor/tau2-bench/data/simulations/phase3_val5_resolvedesk/results.json`

Redaction checks:

- `phase3_dev1_smoke_v2/results.json` and `phase3_dev1_smoke_v2_meta.json`: `0` matches for `AIza`, `AQ\.`, `sk-or-`, and `key=`.
- `phase3_dev1_smoke_v3/results.json` and `phase3_dev1_smoke_v3_meta.json`: `0` matches for `AIza`, `AQ\.`, `sk-or-`, and `key=`.
- `phase3_dev1_smoke_v4/results.json` and `phase3_dev1_smoke_v4_meta.json`: `0` matches for `AIza`, `AQ\.`, `sk-or-`, and `key=`.
- `phase3_val5_baseline/results.json` and `phase3_val5_baseline_meta.json`: `0` matches for `AIza`, `AQ\.`, `sk-or-`, and `key=`.
- `phase3_val5_resolvedesk/results.json` and `phase3_val5_resolvedesk_meta.json`: `0` matches for `AIza`, `AQ\.`, `sk-or-`, and `0` non-`[REDACTED]` matches for `key=` (`5` literal `key=[REDACTED]` placeholders in the HTTP 429 error URLs inside `results.json`; `0` in `meta.json`).

## Phase 3 Dev Smoke Progression (`dev`, `task_091`)

| Metric | `phase3_dev1_smoke` (`a13cfae`) | `phase3_dev1_smoke_v2` (`4a0adf6`) | `phase3_dev1_smoke_v3` (`fa942b9`) | `phase3_dev1_smoke_v4` (`e054be0`) |
|---|---|---|---|---|
| Model | `gemini/gemini-3.5-flash-lite` | `gemini/gemini-3.5-flash-lite` | `gemini/gemini-3.5-flash-lite` | `gemini/gemini-3.5-flash-lite` |
| Prompt version | `v1` | `v1` | `v1` | `v1` |
| Git commit | `a13cfae` | `4a0adf6` (`4a0adf678b7a5a750e258507c6d6d60489eb0e3a`) | `fa942b9` (`fa942b90b3723596256e24e7c7a996a9f11647d7`) | `e054be0` (`e054be0aa54a2a72335816a5399fd46a111c4445`) |
| Seed | `42` | `42` | `42` | `42` |
| Evaluated / total tasks | `0 / 1` (`infrastructure_error`) | `1 / 1` (`max_steps`, `0` infra errors) | `1 / 1` (`user_stop`, `0` infra errors; retry 1 after HTTP 503) | `1 / 1` (`user_stop`, `0` infra errors; retry 1 after HTTP 503) |
| Termination reason | `infrastructure_error` | `max_steps` | `user_stop` | `user_stop` |
| Pass^1 | `not measured` | `0 / 1` (`0.00%`) | `0 / 1` (`0.00%`) | `0 / 1` (`0.00%`) |
| Pass^k (k > 1) | `not measured` | `not measured` (single trial) | `not measured` (single trial) | `not measured` (single trial) |
| Confidence interval (Wilson 95%) | `not measured` | `[0.0000, 0.7935]` (`n = 1`) | `[0.0000, 0.7935]` (`n = 1`) | `[0.0000, 0.7935]` (`n = 1`) |
| DB match | `not measured` | `not measured` (`db_check` is `null` due to `max_steps`) | `0 / 1` (`0.0%`, `db_match: false`) | `0 / 1` (`0.0%`, `db_match: false`) |
| Action check | `not measured` | `not measured` (`action_checks` is `null` due to `max_steps`) | `0 / 25` (`0.0%`; write `0 / 18`) | `0 / 25` (`0.0%`; write `0 / 18`, generic `0 / 7`) |
| Wrong-action rate | `not measured` | `not measured` (`action_checks` is `null`; `91` repeated `transfer_to_human_agents` calls) | `0 / 25` expected actions matched (`20` `KB_search` calls including `15` identical repeats) | `0 / 25` expected actions matched (`16` `KB_search` calls, `4` extra duplicate calls; top query repeated `5` times) |
| False blocks | `not measured` | `not measured` (action gate is scheduled for Phase 4) | `not measured` (action gate is scheduled for Phase 4) | `not measured` (action gate is scheduled for Phase 4) |
| Correct blocks | `not measured` | `not measured` (action gate is scheduled for Phase 4) | `not measured` (action gate is scheduled for Phase 4) | `not measured` (action gate is scheduled for Phase 4) |
| Handover rate | `not measured` | `1 / 1` (`100.0%`; `91` `transfer_to_human_agents` calls) | `1 / 1` (`100.0%`; `1` transfer call at msg `50`) | `1 / 1` (`100.0%`; `1` transfer call at msg `46`) |
| Token count | `not measured` | `not measured` (`agent_usage` is `null`; summary states `max_tokens (60000)`) | `not measured` (`agent_usage` is `null`; summary states `max_tokens (200000)`) | `not measured` for agent (`agent_usage` is `null`; summary states `max_tokens (200000)`); user simulator: `16,721` in / `158` out (`5` msgs) |
| Cost (actual / tau2 estimate) | `$0.00` | `$0.00` actual (`user_cost` est. `$0.0022775`, `agent_cost: null`) | `$0.00` actual (`user_cost` est. `$0.0042552`, `agent_cost: null`) | `$0.00` actual (`user_cost` est. `$0.0054113`, `agent_cost: null`) |
| Latency (p50 / p95) | `not measured` | `88.24s` / `88.24s` (`n = 1`) | `416.71s` / `416.71s` (`n = 1`; wall time `13m58s`, `39` transient retries) | `309.61s` / `309.61s` (`n = 1`; wall time `10m47s`, `22` transient retries) |

Tool calls recorded in `phase3_dev1_smoke_v4` (`22` total tool calls across `52` messages: `25` assistant, `5` user, `22` tool):

- `KB_search`: `16` (`4` extra duplicate calls; top repeat: `'PIN Lock Investigation Protocol'` × `5`)
- `get_current_time`: `2`
- `log_verification`: `2`
- `transfer_to_human_agents`: `1` (`reason: "technical_system_error"`, `summary: "Case reached max_tokens (200000)."`, followed by 1 closing assistant message)
- `request_human_agent_transfer` (user tool): `1` (followed by `###TRANSFER###` and clean `user_stop`)

## Paired `val5` Comparison (`val`, commit `e054be0`, seed `42`)

Tasks in both runs: `task_048`, `task_050`, `task_053`, `task_086`, `task_101` (`val[0:5]`).

| Metric | `phase3_val5_baseline` (`llm_agent`) | `phase3_val5_resolvedesk` (`resolvedesk`) |
|---|---|---|
| Model | `gemini/gemini-3.5-flash-lite` | `gemini/gemini-3.5-flash-lite` |
| Prompt version | `v1` | `v1` |
| Git commit | `e054be0` (`e054be0aa54a2a72335816a5399fd46a111c4445`) | `e054be0` (`e054be0aa54a2a72335816a5399fd46a111c4445`) |
| Seed | `42` | `42` |
| Exit code | `0` | `1` |
| Evaluated / total tasks | `5 / 5` (`0` infra errors) | `0 / 5` (`5` infra errors — HTTP 429 daily quota) |
| Termination reasons | `user_stop`: `5` | `infrastructure_error`: `5` |
| Pass^1 | `0 / 5` (`0.00%`) | `not measured` |
| Pass^k (k > 1) | `not measured` (single trial) | `not measured` |
| Confidence interval (Wilson 95%) | `[0.0000, 0.4345]` (`n = 5`) | `not measured` |
| DB match | `0 / 5` (`0.0%`) | `not measured` |
| Action checks (total) | `29 / 78` (`37.2%`) — `assistant`: `28/75`, `user`: `1/3` | `not measured` |
| Action checks (by tool type) | `read`: `0/1` (`0.0%`), `write`: `17/48` (`35.4%`), `generic`: `12/29` (`41.4%`) | `not measured` |
| Wrong-action rate | `0 / 5` solved; `49 / 78` (`62.8%`) expected actions not matched (`34` `KB_search` calls, `0` duplicates) | `not measured` |
| False blocks | `not measured` (no action gate in `llm_agent`) | `not measured` (Phase 4) |
| Correct blocks | `not measured` (no action gate in `llm_agent`) | `not measured` (Phase 4) |
| Handover rate | `0 / 5` (`0.0%`, `0` calls) | `not measured` |
| Token count (agent) | `3,237,220` in / `10,716` out (`3,247,936` total across `126` msgs) | `not measured` |
| Token count (user simulator) | `95,265` in / `1,772` out (`97,037` total across `32` msgs) | `not measured` |
| Cost (actual / tau2 estimate) | `$0.00` actual (`user_cost` est. `$0.0317170`, `agent_cost: null`) | `$0.00` actual |
| Latency (p50 / p95) | `205.77s` / `425.34s` (`n = 5`; wall time `22m29s`) | `not measured` (wall time `11m57s` failing on quota) |
| Transient errors / HTTP 429 | `2` transient network retries, `0` HTTP 503, `0` HTTP 429 | `13` transient network retries, `6` 429 backoff retries, `5` task failures |

Per-task breakdown for `phase3_val5_baseline` (`llm_agent`):

| Task ID | Termination | Duration | Messages | Reward | DB match | Action checks | Handovers | `KB_search` calls | `user_cost` est. |
|---|---|---|---|---|---|---|---|---|---|
| `task_048` | `user_stop` | `425.60s` | `90` | `0.0` | `false` | `14 / 24` | `0` | `11` | `$0.0115451` |
| `task_050` | `user_stop` | `179.29s` | `42` | `0.0` | `false` | `7 / 13` | `0` | `6` | `$0.0011745` |
| `task_053` | `user_stop` | `89.40s` | `32` | `0.0` | `false` | `5 / 16` | `0` | `3` | `$0.0025540` |
| `task_086` | `user_stop` | `424.31s` | `70` | `0.0` | `false` | `2 / 21` | `0` | `8` | `$0.0087719` |
| `task_101` | `user_stop` | `205.77s` | `34` | `0.0` | `false` | `1 / 4` | `0` | `6` | `$0.0076715` |

## Verification & Bugs / Issues Observed

### 1. Fixed in `e054be0`: KB document-boundary parsing in `extract_kb_evidence_from_tool_message`

- Reproducing `tau2_resolvedesk_agent.extract_kb_evidence_from_tool_message` on `phase3_dev1_smoke_v4` tool messages confirms all 6 slots hold distinct documents with real `doc_*` IDs and real BM25 scores:
  - Message `3` (`28,846` chars): `doc_bank_accounts_bank_accounts_(general)_041` (`Internal: PIN Lock Investigation Protocol - Fraud Risk Scoring`) extracted as doc #6 (`score=7.0412`, `500` chars).
  - Message `5` (`35,811` chars): `doc_bank_accounts_bank_accounts_(general)_041` extracted as doc #2 (`score=18.5984`, `500` chars).
  - Message `17` (`35,449` chars): `doc_bank_accounts_bank_accounts_(general)_041` extracted as doc #2 (`score=12.0317`, `500` chars).
  - Message `19` (`33,432` chars): `doc_bank_accounts_bank_accounts_(general)_041` extracted as doc #2 (`score=19.045`, `500` chars).
- The 15× identical `KB_search({'query': 'PIN Lock Investigation Protocol'})` loop from `v3` dropped to `5` calls (`4` extra duplicates) in `v4` (`16` total `KB_search` calls vs `20` in `v3`).

### 2. Active in `e054be0`: `MAX_EVIDENCE_EXCERPT_CHARS = 500` truncates multi-step policy documents

- In `phase3_dev1_smoke_v4`, `doc_bank_accounts_bank_accounts_(general)_041` is cut off mid-sentence at character `500`:
  `"1. **Security Hold**: If pin_lock_reason = 'secu"`.
- Because the scoring rules and discoverable tool names appear after character `500`, the agent never sees them, repeats `KB_search` queries across `16` calls (plus duplicate `get_current_time` and `log_verification` calls), and hits `max_tokens (200000)`.
- Note: `llm_agent` receives the full raw `KB_search` text (no `500`-char cap) and achieved `29/78` expected actions on `val5`, consuming `3.24M` agent input tokens across 5 tasks.

### 3. Fixed in `fa942b9` (verified in `v3` and `v4`): Infinite `transfer_to_human_agents` handover loop

- `phase3_dev1_smoke_v2` (`4a0adf6`) looped `transfer_to_human_agents` `91` times until `max_steps`.
- Both `v3` (`fa942b9`) and `v4` (`e054be0`) fired `transfer_to_human_agents` once, sent 1 closing message, and terminated cleanly with `user_stop`.

### 4. Fixed (verified in `phase3_val5_resolvedesk`): Runner exit code on all-infra-error runs

- Historically (`phase3_dev1_smoke`, `a13cfae`), `run_agent_eval.py` exited `0` when all simulations ended in `infrastructure_error`.
- In `phase3_val5_resolvedesk` (`e054be0`), the runner logged `Error: 0/5 simulations evaluated cleanly (all ended with error or infra_error)` and exited with code `1`.

### 5. Quota & transient provider errors on free-tier Gemini

- `phase3_dev1_smoke_v4`: `22` transient network error retries and `1` HTTP 503 (task succeeded on retry 1 in `309.61s`; `10m47s` total wall time).
- `phase3_val5_baseline`: `2` transient network error retries, `0` HTTP 503, `0` HTTP 429 (`22m29s` total wall time).
- `phase3_val5_resolvedesk`: hit Gemini free-tier daily quota (`generativelanguage.googleapis.com/generate_content_free_tier_requests`, limit `500`/day on `gemini-3.5-flash-lite`, `retryDelay: 77267s` = `21h27m47s`) during `task_048`; all 5 tasks ended in `infrastructure_error`. No API key or credential appeared in output (`key=` matched only literal `[REDACTED]` placeholders in error URLs).

## Historical Redacted Quota Error (`phase3_dev1_smoke`, `2026-12-27`)

First error logged at `2026-12-27T16:54:34Z` (`2026-12-27 18:54:34.821 +02:00`), final failure at `2026-12-27T16:54:49Z` after 4 attempts. Quota metric: `generativelanguage.googleapis.com/generate_content_free_tier_requests`, limit `500`/day on `gemini-3.5-flash-lite` (`retryDelay: 54325s`). Quota had reset by `2026-12-28T08:52:57Z`. No API key or credential appeared in output.

## Limitations

- Small sample sizes: `n = 1` on `dev` (`task_091`, Wilson 95% CI `[0.0000, 0.7935]`) and `n = 5` on `val` for `llm_agent` (Wilson 95% CI `[0.0000, 0.4345]`).
- Paired `val5` comparison is incomplete: `phase3_val5_resolvedesk` hit Gemini's daily 500-request cap (`0/5` evaluated) and must be re-run after quota reset (ideally after addressing the `500`-char excerpt truncation).
- `tau2-bench` is a public benchmark, so task content may appear in model training data.
- `substring` scoring is configured instead of the default semantic judge to keep evaluation spend at `$0.00`.
- `resolvedesk` does not populate per-message `agent_usage` or `agent_cost` in `tau2`'s `results.json`.
- Free-tier Gemini quota (`500` requests/day for `gemini-3.5-flash-lite`) limits batch size, and intermittent transient network errors / HTTP 503 increase wall time.
- The 47 `test` tasks remain untouched.
