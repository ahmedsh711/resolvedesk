# ResolveDesk Product Brief

ResolveDesk is an AI customer service agent for a fictional bank. It handles customer requests from start to finish under bank policy rules. Release 1 is chat only.

## Problem

A typical bank chatbot explains the dispute policy, and the customer still waits for a staff member to file the dispute. Finishing the request requires three steps: find the right policies, check the account, and run the exact right actions.

On the public τ-Banking benchmark reported in May 2026, the best model solved [37.4% of tasks on one try and 20.6% on all four tries](https://sierra.ai/blog/tau-knowledge). The same article reports three common failure modes:

1. Searching once at the start and never searching again.
2. Searching with vague queries.
3. Taking extra actions that nobody asked for.

ResolveDesk uses the same agent code for evaluation and deployment. Code checks every proposed account change before it runs.

## Users

| User | Needs |
|---|---|
| Customer | A finished request, or a clear handover to a person |
| Support staff | Cases that include evidence and a reason |
| Support manager | Quality, cost, and risk metrics for each agent version |

## Release 1 Scope

| Feature | Release |
|---|---|
| Step-by-step policy search | 1 |
| Action gate: code approves or blocks every account change | 1 |
| Customer confirmation card before each change | 1 |
| Handover to staff with evidence and reason | 1 |
| Staff console and quality dashboard | 1 |

## Success Metrics

Release 1 tracks three outcomes:

- More requests finished without a person.
- A record of why each action was allowed or blocked.
- Known cost per finished request.

Do not claim real financial savings. Report measured numbers, then show the formula a bank can apply:

`saving = finished cases × minutes saved × staff cost − system cost − cost of wrong actions`

| Metric | Baseline | Target | Status |
|---|---|---|---|
| Tasks finished without a person (τ-Banking) | not measured | not measured | not measured |
| Wrong actions taken | not measured | not measured | not measured |
| False blocks by action gate | not measured | not measured | not measured |
| Cost per finished request | not measured | not measured | not measured |
| Action audit coverage | not measured | not measured | not measured |

Every evaluation run, including bad runs, is reported against a baseline with model, prompt version, commit, cost, confidence interval, false blocks, and wrong actions.

## Out of Scope

- Release 1 is chat only.
- Arabic text, Arabic voice, and English voice are Release 2 and wait for explicit approval.
- Receipt images and billing are optional and outside Release 1.
- Real customers are out of scope.
- Real money and live banking systems are out of scope.
- Card numbers are out of scope.
- Any claim that a real bank uses ResolveDesk is out of scope.
