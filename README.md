# Night Watch

A real-time fraud rule engine for a bank's night shift.

Byte City AI Hackathon, RUET CSE Fest 2K27, Mission 01.
Live at **https://bytecitygtavii.duckdns.org** (`GET /health` returns `{"status":"ok"}`).

All through the night a payment switch sends this service every event it sees: logins, SIM swaps, salary and
remittance credits, transfers, MFS cash-outs, card payments, bill payments and the analysts' verdicts. For each
one it answers straight away with APPROVE, HOLD, DECLINE or ACK.

The fraud desk writes its rules as plain English sentences and can replace them in the middle of the night.
Night Watch turns each sentence into an exact condition, runs it against every payment and keeps the books
right at the same time. Balances, holds, the hourly hold limit and frozen accounts all stay correct when events
arrive late, twice, out of order or all at once.

- [One transfer, start to finish](#one-transfer-start-to-finish)
- [Running it](#running-it)
- [The API](#the-api)
- [How a night is processed](#how-a-night-is-processed)
- [From English to a condition](#from-english-to-a-condition)
- [Testing](#testing)
- [Deployment](#deployment)
- [Tech stack](#tech-stack)
- [AI models and coding assistants](#ai-models-and-coding-assistants)

## One transfer, start to finish

This example is from Night 0, the practice night that came with the problem. At 23:10 the desk loads a new
ruleset, which includes this rule:

> **R-ATO-03.** If the customer has failed to log in 2 or more times in the 45 minutes before this event, and
> their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep
> checking the rest.

When the ruleset arrives, the engine compiles the sentence once, in about 3 ms and without a network call:

```json
{
  "when": { "all": [
    { "fact": "f.failed_logins_45m",   "op": "gte", "value": 2  },
    { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 }
  ]},
  "then": { "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false },
  "stop": false
}
```

At 23:20 customer C-113 sends 15,000 Taka over NPSB to Rakib Traders, a payee they have never paid before.
Their logins failed at 22:40 and 23:03, and their SIM was swapped at 23:05. The switch delivered those last
two events in the wrong order, and the engine put them back in sequence before counting anything. The answer
is:

```json
{
  "decision": "HOLD",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-03"],
  "actions": [],
  "balance_after": 65000,
  "facts": {
    "f.mins_since_sim_swap": 15,
    "counterparty.is_new": true,
    "f.out_count_10m": 0,
    "f.failed_logins_45m": 2
  },
  "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, counterparty.is_new=true, f.out_count_10m=0, f.failed_logins_45m=2."
}
```

The stricter rule R-ATO-02 (decline and freeze) also looked at this transfer and let it through: the amount
is under 50,000 Taka and the account had made no other payment in the previous 10 minutes. Its facts still
appear in `facts`, so an analyst can see everything the live rules checked, not only what matched.

## Running it

### With Docker (one command)

You need Docker with Compose v2.

```bash
cp .env.example .env          # set DOMAIN to the machine's public hostname
docker compose up -d --build
curl https://$DOMAIN/health   # {"status":"ok"}
```

This starts two containers:

| Service | What it does | Ports |
|---|---|---|
| `api` | the engine (Python, one process) | 8000 (plain HTTP) |
| `caddy` | HTTPS in front of `api`, with a Let's Encrypt certificate for `DOMAIN` | 80, 443 |

Without a `.env`, `DOMAIN` is `localhost` and Caddy uses its own local certificate
(`curl -k https://localhost/health`, or `curl http://localhost:8000/health` straight to the API). If the
machine has no domain name, `<server-ip>.sslip.io` works as `DOMAIN`.

### Without Docker

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
```

Always run exactly one worker. All of a night's state lives in that one process, and a second worker would see
a different night.

### Configuration

Everything is optional. With an empty `.env` the service is complete.

| Variable | Default | Meaning |
|---|---|---|
| `DOMAIN` | `localhost` | hostname Caddy serves and gets a certificate for |
| `OPENROUTER_API_KEYS` | empty | comma-separated keys; turns on the LLM fallback for rule texts the parser is unsure about |
| `OPENROUTER_MODELS` | three free models (see [below](#ai-models-and-coding-assistants)) | models the fallback asks |
| `LLM_TIMEOUT_S` | `3.5` | time limit for the fallback, per rule |

The journal is written to `JOURNAL_DIR`, which the Dockerfile sets to `/data`, a named volume.

## The API

| Method | Path | Body | Answer |
|---|---|---|---|
| GET | `/health` | none | `200 {"status":"ok"}` |
| POST | `/decide` | one event as JSON | `200` with a decision, or `400` / `409` with `{"error": code}` |

**Events.** `SESSION_START` (accounts, settings and the first ruleset), `RULES_UPDATE`, `SESSION_END`,
`LOGIN`, `SIM_SWAP`, `PASSWORD_RESET`, `DEVICE_CHANGE`, `BENEFICIARY_ADD`, the money coming in
(`SALARY_CREDIT`, `REMITTANCE_IN`), the money going out (`TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`)
and `ANALYST_VERDICT`.

**Decisions.** Money going out gets APPROVE, HOLD or DECLINE. Money coming in is always APPROVE. Every other
event gets `ACK`, with `reason_codes: ["NONE"]` and empty `matched_rules` and `actions`.

**Errors.**

| Status | Code | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | the body is not valid JSON, or not a JSON object |
| 400 | `MISSING_FIELD` | a required field is absent |
| 400 | `INVALID_FIELD` | wrong type, value out of range, bad timestamp (only `+06:00` is accepted), `received_at` before `ts` |
| 400 | `UNKNOWN_TYPE` | `type` is not one of the event types above |
| 400 | `UNKNOWN_SESSION` | an event for a session that was never started |
| 400 | `UNKNOWN_ACCOUNT` | `account_id`, or the receiver of an internal transfer, is not one of the session's accounts |
| 409 | `PAYLOAD_MISMATCH` | a `seq` already seen, with different content |
| 409 | `STALE_SEQ` | a `seq` that was already given up after its gap timeout |

The full contract is in the problem pack: the PDFs in
[`BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/`](BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/), with
text copies in [`spec/`](spec/).

## How a night is processed

```mermaid
flowchart LR
    A["POST /decide"] --> B{"valid?"}
    B -- no --> E1["400 + error code"]
    B -- yes --> C{"seq seen before?"}
    C -- "same payload" --> S["the stored answer, again"]
    C -- "different payload" --> E2["409 PAYLOAD_MISMATCH"]
    C -- new --> W["wait for its turn in seq order"]
    W --> P["decision pipeline"]
    P --> J["store the answer and write it to the journal"]
```

Every new money event then goes through the same steps, in the order the spec gives (§10.2):

1. **Money coming in.** Credit it and APPROVE. No rules run.
2. **Frozen account.** DECLINE with `ACCOUNT_FROZEN`.
3. **Funds.** If the available balance is short, DECLINE with `INSUFFICIENT_FUNDS`.
4. **Rules.** Run the enabled rules of the live ruleset in priority order. Collect what matched, and stop early
   where a matched rule says so.
5. **Hold capacity.** A HOLD in an hour whose capacity is used up becomes APPROVE with
   `HOLD_CAPACITY_EXCEEDED`.
6. **Freeze.** A DECLINE from a rule that freezes adds a `FREEZE` action, and the account stays frozen for the
   rest of the night.
7. **Apply.** Move the money (a HOLD reserves it until an analyst decides), set `balance_after` and store the
   answer under its `seq`.

The parts that took the most care:

- **Ordering.** Each session has a single task that handles events strictly in `seq` order. If a `seq` is
  missing, the engine waits for it until twice `gap_timeout_ms` after the first later event arrived, then gives it up
  (the margin absorbs slow connections; late copies come at least 4 s after a give-up and still get `STALE_SEQ`).
  A copy that turns up after that gets `409 STALE_SEQ`.
- **Duplicates.** A repeated `seq` with the same payload gets the stored answer back, even while the first copy
  is still being processed. Only `received_at` may differ between copies, as the organisers confirmed.
- **Several matching rules.** The strictest decision wins (DECLINE > HOLD > APPROVE). Reason codes come only from
  matched rules with that winning decision, in evaluation order and without repeats. `matched_rules` lists every
  rule that matched. This is `session.combine`, and the organisers confirmed it on 10 December.
- **Analyst verdicts.** FRAUD on an open hold returns the money. LEGIT makes the debit final (and on an internal
  transfer credits the receiver). FRAUD on a transfer also marks the payee as a confirmed fraudster for the rest
  of the night.
- **Facts.** Every answer that reached the rules carries every fact an enabled rule reads, each computed for this
  event, with `null` where a value is missing.
- **Isolation.** Sessions share nothing, so many nights can run at once.
- **Restarts.** Every event the engine handles, and every `seq` it gives up, is appended to a JSONL journal
  together with the compiled rules. On start the journal is replayed without recompiling anything, so a restart
  in the middle of a night loses nothing and duplicates still get identical answers.
- **Rulesets.** `SESSION_START` and `RULES_UPDATE` are always acknowledged. A rule that cannot be compiled is
  skipped and logged, and never takes the session down.

## From English to a condition

The desk writes in a controlled style (Rule Language §1.7). The outcome words, numbers, boundary words
("or more", "or less"), negation, lists, grouping and quoted values are fixed. The wording of the facts is
free: "their SIM was swapped 60 minutes ago or less" and "the customer's latest SIM swap was 60 minutes ago or
less" mean the same fact.

[`app/compiler.py`](app/compiler.py) reads that style with no model and no network:

1. **Quoted values** are masked first and restored exactly afterwards, keeping case, spaces and Bangla text.
2. **The outcome** comes from fixed phrases: approve, hold or decline, the six reason phrases, freeze, and stop
   or keep checking.
3. **The condition** is parsed by recursive descent: "both", "either", "all of these", "any one of these",
   numbered lists, "it is not the case that", and back-references such as "If both are true".
4. **Each comparison** gets its operator and a typed value: "the number 1" stays a number and "the string "7000""
   stays a string.
5. **The fact is matched by meaning.** History features are described by what they measure, which events they
   count, what they are grouped by, the time window and any filter, and that description is looked up in the
   feature table. A description that matches no feature becomes an undefined fact, which reads as missing, as the
   spec requires. The parser never snaps to the nearest feature.

When the parser is unsure about a sentence, it says so. Those sentences can go to an optional LLM fallback
([`app/llm.py`](app/llm.py)). Its answer is used only if it passes the same structural checks; otherwise the
parser's reading stands. The live service runs without it (see
[AI models](#ai-models-and-coding-assistants) for why).

## Testing

```bash
python -m pytest -q tests/test_facts.py tests/test_session.py   # 49 unit tests
python tests/score_parser.py                                     # dev rule-text corpora
python tests/score_parser.py "tests/heldout/*.json"              # held-out rule-text sets
python tests/replay.py http://localhost:8000 tests/fixtures/night0.json tests/nights/*.json --parallel
```

- [`tests/replay.py`](tests/replay.py) plays whole nights against any base URL, the live one included. It sends
  events in order, out of order, in simultaneous rushes, as duplicates and as late copies, and compares every
  graded field of every answer.
- [`tests/nights/`](tests/nights/) has 11 hand-written nights besides Night 0. They cover the ledger, hold
  capacity and freezes, gaps, rushes, validation, the history features, ambiguous phrasing and isolation.
- [`tests/corpus/`](tests/corpus/) and [`tests/heldout/`](tests/heldout/) hold 544 rule sentences with the
  condition each should compile to. The held-out sets were written blind, without looking at the parser.

Results at the final commit:

| Check | Result |
|---|---|
| Unit tests | 49 / 49 |
| Night 0 and the 11 test nights, replayed in parallel (local, in Docker, and against the live URL) | 0 mismatches |
| 60 nights at once from 5 client processes | 0 mismatches; p95 under 0.85 s even in the rush nights |
| Rule sentences, dev corpora | 217 / 217 |
| Held-out set a / b (written blind) | 67 / 68, 104 / 104 |
| Held-out set c / d (written blind from the spec) | 60 / 60, 30 / 30 |
| Held-out set e (outcome forms) / f (free wordings of facts) | 11 / 11, 54 / 54 |
| Compile time | about 3 ms per rule |

The one miss, a35, is a sentence where we think both readings can be defended. Of all 544 sentences, the parser
flags 19 as unsure, and its own reading of all 19 is correct.

## Deployment

The live service runs on a shared Contabo VPS. The host's Caddy handles HTTPS for
`bytecitygtavii.duckdns.org` and forwards to the API container on `127.0.0.1:8020`. The container has its own
memory and CPU limits so it cannot disturb the other projects on the machine.

Deploys are done by hand. A restricted SSH key can do one thing only: send the committed `app/` and run
[`deploy/deploy.sh`](deploy/deploy.sh). The script builds the image, waits for `/health`, and puts the previous
image back if the new one is unhealthy. The setup, the deploy command and rollback are in
[`deploy/README.md`](deploy/README.md). The top-level `docker-compose.yml` and `Caddyfile` are for a machine of
its own.

## Project layout

| Path | What is in it |
|---|---|
| [`app/main.py`](app/main.py) | HTTP routes, JSON parsing, field-by-field validation and the error codes |
| [`app/session.py`](app/session.py) | one `Session` per night: `seq` ordering, gap timeouts, duplicates, the decision pipeline, ledger, holds, freezes, verdicts, combining matched rules |
| [`app/facts.py`](app/facts.py) | every fact a rule can test: event fields, built-in facts, the 51 history features, and strictly typed evaluation |
| [`app/compiler.py`](app/compiler.py) | the English rule parser |
| [`app/llm.py`](app/llm.py) | the optional LLM fallback for sentences the parser flags |
| [`app/journal.py`](app/journal.py) | the append-only journal, replayed on start |
| [`deploy/`](deploy/) | production compose file, deploy script, hosting notes |
| [`tests/`](tests/) | unit tests, the night replayer, test nights and rule-sentence sets |
| [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md) | our reading of the problem pack and the design decisions |
| [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md) | progress and the verification log |

## Tech stack

- **Python 3.13** with **Starlette 0.52** and **uvicorn 0.56**, one worker; **httpx 0.28** for the optional
  fallback
- State in memory, with a JSONL journal on a Docker volume. No database: a database on the request path would add
  latency and another way to fail, and one process with one event loop needs no locks.
- **Docker Compose**, and **Caddy 2** for HTTPS with Let's Encrypt
- **pytest**, plus our own night replayer and parser scorer

## AI models and coding assistants

### Models used by the service

**None. The deployed service does not use any AI API.** No model is called at any point: the English rules are
compiled by our own deterministic parser, and every APPROVE, HOLD and DECLINE comes from those compiled rules and
plain arithmetic, so the same night always gets the same answers.

The repository still contains an optional fallback ([`app/llm.py`](app/llm.py)) for rule sentences the parser
flags as unsure. It is off: it only runs when `OPENROUTER_API_KEYS` is set, and no key is set on the live
deployment. If it were switched on, it would ask free models on OpenRouter:

- `nvidia/nemotron-3-ultra-550b-a55b:free`
- `google/gemma-4-31b-it:free`
- `meta/muse-ember-1.1:free`

**The live deployment runs with the fallback switched off.** On all 544 test sentences, the parser's own reading
of every flagged sentence is already correct, so a model could only replace right answers. A model also tends to
map a deliberately undefined fact onto the nearest real one, which the spec counts as wrong.

### Coding assistants used to build it

- **Claude Code** (Anthropic), with **Claude Opus 5.5**: analysis of the problem pack, planning, the rule parser,
  integration, deployment and the final reviews.
- **Claude Sonnet 5.5** sub-agents, run from Claude Code: the feature engine, the HTTP core, the test nights,
  the blind rule-sentence sets and an independent review against the spec.
