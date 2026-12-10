# Night Watch — Implementation Status

Updated after every step. Plan: `IMPLEMENTATION_PLAN.md`. Read this file first when resuming.

**Deadline:** 10 Dec 2026, 22:00 BST. Code freeze 21:15. After 22:00: no commits, no pushes, no redeploys
until finalists are announced (14 Dec 22:00).

## Current state

- **Phase:** steps 0–4 and 6 done, README done; step 5 (deploy) waits for VPS details.
- **Last update:** 10 Dec 2026, 19:03 BST.
- **Next action:** deploy once VPS details arrive; then replay all nights against the public URL.

## Steps

| # | Step | Status | Notes |
|---|---|---|---|
| 0 | Analysis, plan, status file | done | approved 18:30 with "parser first, free keys, Sonnet-high agents" |
| 1a | HTTP, validation, sequencer, pipeline, ledger, journal | done | `main.py`, `session.py`, `journal.py`; 17 unit tests |
| 1b | Keyword table, features, built-ins, evaluator | done | `facts.py`, 51 features; 30 unit tests |
| 1c | Rule compiler | done | deterministic parser `compiler.py`; optional free-model fallback `llm.py` |
| 1d | Tests | done | `tests/replay.py`, 11 synthetic nights + Night 0, 4 rule-text corpora, `score_parser.py` |
| 2 | Integration, Night 0 parity | done | Night 0 40/40; all nights green |
| 3 | Parser accuracy (replaces model bake-off) | done | dev 217/217; blind held-out 67/68 and 104/104 |
| 4 | Docker + Caddy, one-command start | done | `docker compose up -d --build`; HTTP, HTTPS, replay and restart verified locally |
| 5 | Deploy to Contabo, remote verification | waiting | needs VPS IP, SSH user, key |
| 6 | Hardening and independent spec review | done | review: no confirmed deviation; load and restart checks pass |
| 7 | README, final push, submission | README done | setup, stack, AI models, coding assistants; submission form still to do |
| 8 | Repo public at 22:00–22:05 | not started | |

## Waiting on the team

| Item | Status |
|---|---|
| Git author | commits use the repo's existing identity (Farhan Ishraq); say if that should change |
| OpenRouter free keys (optional; fallback only) | waiting; service runs parser-only without them |
| Contabo VPS IP, SSH user, key | waiting |
| Domain or subdomain for HTTPS (else `<ip>.sslip.io`) | waiting |
| Organisers' answer on combining several matched rules (plan §7.1) | not yet asked |

## Decisions made

| Decision | Reason |
|---|---|
| Python, Starlette, uvicorn, one worker | matches the Python reference semantics; single loop is race-free |
| In-memory state + JSONL journal; no Supabase | a database on the request path costs latency and reliability and buys nothing here |
| Deterministic parser compiles the English rules; LLM only as fallback for flagged rules | instant, no rate limits, no paid key; measured accuracy on blind corpora |
| Unknown window/key/measure → fact `UNDEFINED` (missing) | spec: undefined facts read as missing; never snap to a near feature |
| Always answer ACK to rulesets, never 422 | 422 is never the expected answer |
| Gap deadline = arrival of the first later event + `gap_timeout_ms` | bounded waits, consistent with the 100 ms stagger and 4 s late-copy margins |
| Payload identity excludes `received_at` and unlisted fields | the spec says neither is used |
| Strictest decision wins among matched rules; reasons in evaluation order, deduplicated, `NONE` dropped | implied by PS §10.2 step 6; isolated in `session.combine` |

## Verification log

| Time | Check | Result |
|---|---|---|
| 18:40 | `pytest tests/test_facts.py tests/test_session.py` | 47 passed |
| 18:42 | Replay of all 12 night files, parallel, local uvicorn | 12/12 files, 0 mismatches (Night 0 40/40, features 710/710, ledger 124/124, capacity/freeze 104/104, rush 130/130, validation 71/71, out-of-order 95/95, isolation 74/74, ambiguous 51/51) |
| 18:48 | `score_parser.py` dev corpora | 217/217 |
| 18:48 | `score_parser.py` held-out A / B (written blind) | 67/68 / 104/104 (a35 is a debatable reading) |
| 18:49 | Unit tests after the last parser patches | 47 passed |
| 18:49 | Full replay after the last parser patches, local uvicorn | 12/12 files, 0 mismatches |
| 18:50 | `docker compose up -d --build`; `/health` on :8000 and via Caddy HTTPS | both `{"status":"ok"}` |
| 18:50 | Full replay against the container (:8000) | 12/12 files, 0 mismatches; p95 < 100 ms except the deliberate 1.5 s gap |
| 18:51 | Restart check: 4 events, `docker compose restart api`, resend + continue | duplicates identical after restart; rest of Night 0 correct |
| 18:51 | POST `/decide` through Caddy HTTPS | 200 ACK |
| 18:54 | Parser speed over 389 corpus rules | 2.6 ms per rule |
| 18:55 | Load: 60 nights at once from 5 client processes (local uvicorn) | 0 mismatches; rush nights p95 < 0.85 s |
| 18:55 | Same 60 nights from one client process | client-bound: its pool delays low seqs > 1.5 s, so the server correctly gives them up (409 STALE). Not a server fault; use several processes for load tests |
| 18:57 | Independent spec review (Sonnet agent: validation mutation sweep, ledger flows, sequencer fuzz, journal replay, facts edges) | no confirmed deviation; only change: non-string `type` now `UNKNOWN_TYPE` (PS §9 wording). Kept as is, spec silent: reason-code combining (§7.1), shared gap deadline, any `±HH:MM` offset accepted, events after `SESSION_END` processed |
| 18:59 | Unit tests + full replay in rebuilt container | 47 passed; 0 mismatches |
| 19:03 | Repo housekeeping | `Available_AI_API-2.md` removed from the repo (kept locally, git-ignored; it holds no keys and remains in the history of commit `80d8769`). Plan brought in line with the code: file layout, module contracts, validation codes, latency bound, journal contents, §7.1 note |

## Deployment

- Base URL: not deployed.
- Deployed commit: none.
- LLM fallback: free models `nvidia/nemotron-3-ultra-550b-a55b:free`, `google/gemma-4-31b-it:free`,
  `meta/muse-ember-1.1:free`; inactive until keys are set.
