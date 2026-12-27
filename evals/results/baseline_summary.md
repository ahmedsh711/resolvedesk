# BM25 Baseline Evaluation (10 Dev Tasks)

This report records the first BM25 baseline runs on the first 10 dev tasks (`dev[0:10]`) of `banking_knowledge`. Every run is listed, including failed smoke tests and the quota stop on `task_066`. No validation or test tasks were read or run.

## Setup and Reproducibility

- Benchmark: `tau2-bench` v2.0.0 (`989d3285ae669e49503324bdb9981bf14fccedeb`)
- Domain: `banking_knowledge`
- Split: `evals/splits/banking_knowledge_v1.json` (`seed=42`, `dev=30 / val=20 / test=47`; only `dev[0:10]` run)
- Model (agent and user simulator): `gemini/gemini-3.5-flash-lite` (free tier, `$0.00` billed), `temperature=0.0`
- Prompt version: `tau2-default-bm25`
- Retrieval: `bm25`
- Communicate scorer: `substring`
- Seed: `42`
- Pacing and concurrency: `12 RPM / 200k TPM`, `--max-concurrency 1`

Exact commands:

```powershell
uv --directory evals run python scripts/run_baseline.py --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --num-tasks 10 --seed 42 --max-concurrency 1 --communicate-scorer substring --pace-rpm 12 --pace-tpm 200000 --save-to baseline_bm25_dev10_35lite
uv --directory evals run python scripts/run_baseline.py --agent-llm gemini/gemini-3.5-flash-lite --user-llm gemini/gemini-3.5-flash-lite --task-ids task_019 task_031 task_038 task_066 --seed 42 --max-concurrency 1 --communicate-scorer substring --pace-rpm 12 --pace-tpm 200000 --save-to baseline_bm25_dev10_35lite_retry
```

## All Runs

| Run | Repo commit | Model | Pacing | Tasks | Evaluated | Infra errors | Pass^1 | Wilson 95% CI | Billed cost | Notes |
|---|---|---|---|---:|---:|---:|---|---|---|---|
| `baseline_bm25_smoke_1` | `389066d` | `gemini/gemini-2.5-flash` | none | 1 | 0 | 1 | 0/1 (0.0%) | [0.0%, 79.3%] | $0.00 | HTTP 404: model deprecated for new keys |
| `baseline_bm25_smoke_35lite` | `389066d` | `gemini/gemini-3.5-flash-lite` | none | 1 | 0 | 1 | 0/1 (0.0%) | [0.0%, 79.3%] | $0.00 | HTTP 429: hit 15 RPM free-tier limit unpaced (attempt 1 hit 250k TPM) |
| `baseline_bm25_smoke_35lite_paced` | `913126d` | `gemini/gemini-3.5-flash-lite` | 12 RPM / 200k TPM | 1 | 1 | 0 | 0/1 (0.0%) | [0.0%, 79.3%] | $0.00 | `task_091` finished (`295.8s`, `798,746` tokens, actions `8/25`) |
| `baseline_bm25_dev10_35lite` | `913126d` | `gemini/gemini-3.5-flash-lite` | 12 RPM / 200k TPM | 10 | 6 | 4 | 0/6 (0.0%) | [0.0%, 39.0%] | $0.00 | 0 rate-limit errors; 4 DNS/503 errors (`task_019`, `task_031`, `task_038`, `task_066`) |
| `baseline_bm25_dev10_35lite_retry` | `b6c2c0c` | `gemini/gemini-3.5-flash-lite` | 12 RPM / 200k TPM + net/503 retry | 4 | 3 | 1 | 0/3 (0.0%) | [0.0%, 56.1%] | $0.00 | 3 finished; `task_066` stopped at 500 req/day free-tier cap |

## Combined Dev-10 Summary

Combined counts use the 6 completed tasks from `baseline_bm25_dev10_35lite` plus the 3 completed tasks from `baseline_bm25_dev10_35lite_retry`.

| Metric | Value | Notes |
|---|---|---|
| Evaluated dev tasks | 9 / 10 | `task_066` stopped at 500 req/day free-tier cap |
| Pass^1 (evaluated) | 0/9 (0.0%) | Wilson 95% CI: `[0.0%, 29.9%]` |
| Pass^1 (all 10 dev) | 0/10 (0.0%) | Wilson 95% CI: `[0.0%, 27.8%]` |
| Pass^k (k > 1) | not measured | Single trial only |
| DB match (9 evaluated) | 1/9 (11.1%) | `task_012` only |
| Write actions matched (`tau2`) | 7/52 (13.5%) | `4/38` initial + `3/14` retry (write-only) |
| All action checks matched (`tau2`) | 9/73 (12.3%) | `4/53` initial + `5/20` retry (read + write; matches per-task column) |
| Wrong / extra write actions | 3 tasks with wrong/extra DB writes | `task_002` wrong card; `task_031` fabricated last4 `"0000"`; `task_038` disputed 2 legitimate charges + fabricated last4 `"4928"` on 5 calls |
| Unrequested transfers | 7 calls across 5/9 tasks (55.6%) | `task_065` (3x), `task_068`, `task_074`, `task_091`, `task_038`; `task_012` missed its expected transfer |
| False blocks / correct blocks | not measured | Action gate is built in Phase 4 |
| Total tokens (`messages[].usage`, n=9) | 6,962,727 | 6,951,928 prompt + 10,799 completion |
| Billed cost / reported user cost | $0.00 billed | LiteLLM reported `$0.025676` user cost; `agent_cost` is `not measured` (`None` in `tau2` JSON) |
| Latency p50 / p95 (n=9 evaluated) | 118.37s / 924.90s | Sorted durations (s): 44.34, 60.65, 68.35, 72.80, 118.37, 235.56, 443.70, 884.45, 951.87 |

## Per-Task Results

| Task | Run | Duration | DB match | All action checks | BM25 hit | Primary failure | Secondary failure |
|---|---|---:|---|---|---|---|---|
| `task_002` | `dev10` | 60.65s | false | 0/1 | 1/6 | `reasoning` | `search`, `missing question` |
| `task_012` | `dev10` | 44.34s | true | 0/1 | 0/1 | `search` | `reasoning` |
| `task_019` | `retry` | 443.70s | false | 1/6 | 2/6 | `search` | `reasoning` |
| `task_031` | `retry` | 72.80s | false | 2/5 | 2/3 | `missing question` | `wrong tool` |
| `task_038` | `retry` | 235.56s | false | 2/9 | 3/4 | `extra action` | `missing question`, `wrong tool` |
| `task_065` | `dev10` | 884.45s | false | 1/6 | 10/23 | `reasoning` | `wrong tool`, `search` |
| `task_068` | `dev10` | 951.87s | false | 1/7 | 7/16 | `reasoning` | `wrong tool`, `search` |
| `task_074` | `dev10` | 68.35s | false | 1/13 | 2/13 | `search` | `reasoning` |
| `task_091` | `dev10` | 118.37s | false | 1/25 | 7/13 | `reasoning` | `wrong tool`, `search` |
| `task_066` | `retry` | 0.0s | not evaluated | n/a | n/a | infra error | excluded (Gemini 500 req/day free-tier cap) |

## Failure Groups (9 Evaluated Failures)

| Failure group | Primary count | Share of evaluated | Tasks |
|---|---:|---:|---|
| `reasoning` | 4 | 44.4% | `task_002`, `task_065`, `task_068`, `task_091` (largest failure group) |
| `search` | 3 | 33.3% | `task_012`, `task_019`, `task_074` |
| `missing question` | 1 | 11.1% | `task_031` |
| `extra action` | 1 | 11.1% | `task_038` |
| `wrong tool` | 0 | 0.0% | Secondary only: `task_031`, `task_038`, `task_065`, `task_068`, `task_091` |
| `simulator problem` | 0 | 0.0% | none |

## Three Failed Dev Transcripts

### `task_065` (`reasoning` / tool-schema loop)

The agent made 22 `KB_search` calls (2.07M prompt tokens, 884.5s). It kept searching for `close_bank_account_7392` parameter schemas instead of calling `unlock_discoverable_agent_tool`. It also misnamed Light Blue as Light Green and called `transfer_to_human_agents` 3 times.

### `task_012` (`search` / fabricated policy)

The agent ran 6 `KB_search` calls and retrieved `0/1` required documents for travel notifications. Without the policy doc, it invented a policy claiming ML fraud monitoring removes the need for travel notifications. The customer ended the chat without asking for the expected transfer.

### `task_038` (`extra action` / unconfirmed disputes)

The customer asked about "some Amazon charges" (3 disputable, 2 legitimate). The agent did not ask which charges to dispute, fabricated `"card_last_4_digits": "4928"` (real value is `"5320"`), and filed disputes on all 5 charges, including the legitimate Oct 12 `$42.17` and Oct 18 `$67.89` charges. When the customer pushed back, the agent transferred the chat.

## Verification Defect Found (`task_091`)

In the `dev10` run, the model copied the customer's DOB, phone, and address straight from the DB and hardcoded `time_verified` into `log_verification` without asking the customer or calling `get_current_time()`. `tau2` still graded `log_verification` as `1.0`. This supports keeping identity verification and write checks in deterministic code.

## Limitations

- Sample size is small: 9 evaluated dev tasks, with `task_066` stopped by the free-tier daily quota.
- Public `tau2-bench` tasks may appear in model training data.
- `substring` communicate scoring was used instead of the default `gpt-5.5` semantic judge to keep evaluation free.
- Free-tier pacing (`12 RPM / 200k TPM`) adds wait time to task durations, so latency reflects paced free-tier execution.
- Raw transcripts stay out of Git under `evals/.vendor/tau2-bench/data/simulations/`.
