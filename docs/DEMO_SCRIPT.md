# ResolveDesk 3-Minute Demo Script

This script runs completely locally at `$0.00` cost using the deterministic demo model (`RESOLVEDESK_MODEL_MODE=demo`) and local dev JWT authority (`RESOLVEDESK_LOCAL_AUTH=1`). No cloud deployment or API keys are required.

## Before Recording: Start the Local App

Open two PowerShell terminals from the repository root.

**Terminal 1: Start the API on port `18000`**

```powershell
$env:UV_SYSTEM_CERTS = "true" # Windows with Avast, if needed
$env:DATABASE_URL = "sqlite:///./resolvedesk_demo.sqlite3"
$env:RESOLVEDESK_LOCAL_AUTH = "1"
$env:RESOLVEDESK_SEED_DEMO = "1"
$env:RESOLVEDESK_MODEL_MODE = "demo"
$env:RESOLVEDESK_CORS_ORIGINS = "http://127.0.0.1:13000,http://localhost:13000"
$env:RESOLVEDESK_MAX_DAILY_REQUESTS = "500"

uv sync --locked
uv run --no-sync uvicorn --factory resolvedesk_api.server:create_app_from_env --host 127.0.0.1 --port 18000
```

**Terminal 2: Build and serve the static Next.js site on port `13000`**

```powershell
$env:NEXT_PUBLIC_LOCAL_AUTH = "1"
$env:NEXT_PUBLIC_API_BASE_URL = "http://127.0.0.1:18000"

npm --prefix apps/web ci
npm --prefix apps/web run build
uv run --no-sync python -m http.server 13000 --bind 127.0.0.1 --directory apps/web/out
```

Open `http://127.0.0.1:13000/` in a browser. Confirm the dev role switcher is visible and select **Maya Carter (cust_001)**. Keep a second terminal ready with the summary numbers below for the `2:10` segment.

*(To reset the demo database before a fresh take, stop Terminal 1, delete `resolvedesk_demo.sqlite3`, and restart Terminal 1.)*

---

## Timeline (3:00 Total)

### 0:00 to 0:20: The problem (20s)

**Show:** Landing screen at `http://127.0.0.1:13000/` logged in as **Maya Carter (cust_001)**, with the active case ID badge visible.

**Say:**
> "Most banking chatbots only explain policy, so customers still wait for a person to act. ResolveDesk searches bank policy, verifies account state, and puts every database write behind a deterministic 6-check code gate with exact customer confirmation."

### 0:20 to 1:10: A dispute with evidence and confirmation (50s)

**Do:**
1. Type and send:
   `Please dispute unauthorized charge txn_002`
2. Point at the **Action confirmation required** card showing `txn_002` (exact payload bound to a SHA-256 `action_hash`).
3. Click **Confirm action**.
4. Point at the **Action completed** status banner showing the `DSP-...` reference number.

**Say:**
> "Here the agent reads policy and transactions, then proposes `file_dispute` for `txn_002`. Nothing writes to the database yet. The customer sees the exact action and confirms it. Once accepted, all six gate checks pass and the bank service creates a dispute reference inside a single idempotent transaction."

### 1:10 to 1:40: Policy block and customer refusal (30s)

**Do:**
*(Presenter note: copy the dispute `case_id` from the active badge and click **New conversation** before sending the `$250` refund prompt, so each flow matches `resolvedesk.spec.ts` in its own clean case.)*
1. Send:
   `Please refund a $250 overdraft fee`
2. Copy this blocked-refund `case_id` and point at the **Action blocked** alert showing `amount_exceeds_limit` (no confirmation card appears, nothing executes).
3. Click **New conversation**.
4. Send:
   `Please refund a $35 monthly fee`
5. When the **Action confirmation required** card shows `$35.00`, click **Refuse**.
6. Point out the cancellation message confirming `issue_fee_refund` did not run.

**Say:**
> "A $250 fee refund exceeds the $100 policy cap, so the gate blocks it immediately with `amount_exceeds_limit` and never even asks to confirm. An eligible $35 refund does show a confirmation card, and refusing cancels it with zero state change. In our 30-scenario adversarial harness, the gate dropped unauthorized mutations from 21 to 0 and cross-customer writes from 4 to 0, with 0 false blocks on 12 benign cases."

### 1:40 to 2:10: Handover, staff console, and manager audit (30s)

**Do:**
*(Presenter note: make sure the blocked-refund `case_id` from step 2 above is copied, then click **New conversation** so the handover runs in its own clean case.)*
1. Send:
   `Please connect me to a human specialist`
2. Point at the **Human is taking over** status banner with the handover ID.
3. Switch role to **Support Staff** and click **Staff Console** (`/staff`).
4. Point at the handover card showing `customer_requested_handover` and evidence ID `pol_handover_001`.
5. Enter note: `Verified customer request and approved specialist follow-up.` and click **Approve**.
6. Click **All handovers** to confirm the approved record appears.
7. Switch role to **Support Manager** and click **View case audit** (`/audit`).
8. Search the case ID from the dispute turn and the blocked refund turn to show persisted `file_dispute` and `issue_fee_refund` (`amount_exceeds_limit`) rows.

**Say:**
> "When a customer asks for a person, the agent creates a handover packet with the reason and cited policy ID. Staff review and approve it in the Staff Console. Managers inspect every proposed action and gate verdict in the Audit view, including blocked attempts."

### 2:10 to 2:40: Results and cost per case (30s)

**Show:** `README.md` Results table (or `evals/results/phase7_ops_and_cost.md`).

**Read aloud (verified numbers only):**
- **Spend so far:** `$0.00` (free-tier Gemini and local ONNX CPU embeddings; no AWS resources deployed yet).
- **Retrieval (`dev`, `n=30`, `$0.00`):** Default Neon-Free-compatible `hybrid_rrf` (`split` 220/40 + `BAAI/bge-small-en-v1.5`) raised Recall@10 from `0.2126` (pure-Python BM25) to `0.2957` and MRR from `0.5112` to `0.7111` (p95 `348.96 ms`, down from `884.25 ms`). Local `pg_textsearch` BM25 reached `0.3254` Recall@10 and `0.7311` MRR (p95 `75.81 ms`) but is not available on Neon Free.
- **Action gate (deterministic SQLite harness, `$0.00`):** Adversarial (`n=30`) dropped from `21` unauthorized / `4` cross-customer mutations to `0` / `0` (`28` blocked, `2` handed over); Benign (`n=12`) had `12/12` executed and `0` (`0.0%`) false blocks.
- **Local load test (Locust, 10 users, 20s, demo model):** Postgres 17 handled `647` requests with `0` failures (`0.00%`, p95 `160.0 ms`, p99 `280.0 ms`), while SQLite WAL hit `73` lock failures out of `615` requests (`11.87%`, p95 `200.0 ms`, p99 `480.0 ms`).
- **Paid cost estimate (reference):** About `$0.17` per task using Bedrock reference pricing (`25` calls × `8k` input / `300` output tokens at `$0.62` / `$1.85` per 1M tokens). Actual live cost per finished case on paid tiers is `not measured` yet.

### 2:40 to 3:00: One known limitation and next step (20s)

**Say:**
> "One known limitation: on live free-tier `gemini/gemini-3.5-flash-lite`, the baseline scored `0/9` on `dev` (Wilson 95% CI `0.0%` to `29.9%`) and `0/5` on `val[0:5]` (CI `0.0%` to `43.45%`), and our paired `resolvedesk` validation run (`phase3_val5_resolvedesk`) hit the `500` requests/day cap during `task_048` (`0/5` evaluated). Separately, in the `dev` smoke run (`task_091`, `phase3_dev1_smoke_v4`), a `500`-character evidence excerpt cap truncated long internal protocols mid-sentence. Next step: re-run the paired validation set after quota reset with the raised `2,500`-character excerpt cap, then freeze a release and evaluate the untouched 47 held-out test tasks once."

---

## Cleanup

Press `Ctrl+C` in both terminals and remove `resolvedesk_demo.sqlite3` if you want a clean workspace.
