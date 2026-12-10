# Night Watch — Implementation Status

Updated after every step. Plan: `IMPLEMENTATION_PLAN.md`. Read this file first when resuming.

**Deadline:** 10 Dec 2026, 22:00 BST. Code freeze 21:15. After 22:00: no commits, no pushes, no redeploys
until finalists are announced (14 Dec 22:00).

## Current state

- **Phase:** step 0, waiting for plan approval.
- **Last update:** 10 Dec 2026, 18:25 BST.
- **Next action:** on approval, init the repo, push, and start step 1 (four parallel build agents).

## Steps

| # | Step | Status | Notes |
|---|---|---|---|
| 0 | Analysis, plan, status file | done, awaiting approval | all three documents and Night 0 read in full |
| 1a | HTTP, validation, sequencer, pipeline, ledger, journal | not started | |
| 1b | Keyword table, features, built-ins, evaluator | not started | |
| 1c | Rule compiler (OpenRouter, guards, cache) | not started | |
| 1d | Tests: Night 0 replayer, synthetic nights, rule-text corpus | not started | |
| 2 | Integration, Night 0 parity | not started | |
| 3 | Model bake-off, model selection | not started | |
| 4 | Docker + Caddy, one-command start | not started | |
| 5 | Deploy to Contabo, remote verification | not started | |
| 6 | Hardening and independent spec review | not started | |
| 7 | README, final push, submission | not started | |
| 8 | Repo public at 22:00–22:05 | not started | |

## Waiting on the team

| Item | Status |
|---|---|
| Plan approval | waiting |
| Git author name and email | waiting |
| OpenRouter API key (about USD 20 credit) | waiting |
| Contabo VPS IP, SSH user, key | waiting |
| Domain or subdomain for HTTPS (else `<ip>.sslip.io`) | waiting |
| Organisers' answer on combining several matched rules (plan §7.1) | not yet asked |

## Decisions made

| Decision | Reason |
|---|---|
| Python, Starlette, uvicorn, one worker | matches the Python reference semantics; single loop is race-free |
| In-memory state + JSONL journal; no Supabase | a database on the request path costs latency and reliability and buys nothing here |
| LLM compile with placeholders, descriptor resolution, guards, two-vendor agreement | exactness of rules drives 44 marks |
| Always answer ACK to rulesets, never 422 | 422 is never the expected answer |
| Gap deadline = arrival of the first later event + `gap_timeout_ms` | bounded waits, consistent with the 100 ms stagger and 4 s late-copy margins |
| Payload identity excludes `received_at` and unlisted fields | the spec says neither is used |
| Strictest decision wins among matched rules; reasons in evaluation order, deduplicated, `NONE` dropped | implied by PS §10.2 step 6; isolated in one function |

## Verification log

Nothing run yet.

## Deployment

- Base URL: not deployed.
- Deployed commit: none.
- Models in use: not selected.
