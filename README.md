# Night Watch: real-time fraud rule engine

Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01. An HTTP service that a bank's payment switch calls for
every event of the night. It runs the fraud desk's rules, written in plain English, against each payment and
answers APPROVE, HOLD, DECLINE or ACK. It also keeps the ledger, the holds and the frozen accounts correct
while events arrive late, twice, out of order or all at once.

## Quick start

Needs Docker with Compose v2.

```bash
cp .env.example .env        # set DOMAIN to the server's public hostname
docker compose up -d --build
curl https://$DOMAIN/health # {"status":"ok"}
```

That one command starts two containers:

| Service | What it does | Ports |
|---|---|---|
| `api` | the engine (Python, one process) | 8000 (plain HTTP) |
| `caddy` | HTTPS in front of `api`, gets a Let's Encrypt certificate for `DOMAIN` | 80, 443 |

With no `.env`, `DOMAIN` is `localhost` and Caddy uses its own local certificate (`curl -k https://localhost/health`).
Without a domain name, `<server-ip>.sslip.io` works as `DOMAIN`.

### Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `DOMAIN` | `localhost` | hostname Caddy serves and gets a certificate for |
| `OPENROUTER_API_KEYS` | empty | optional, comma-separated; enables the LLM fallback for rule texts the parser is unsure about |
| `OPENROUTER_MODELS` | three free models, see below | models tried by the fallback |
| `LLM_TIMEOUT_S` | `3.5` | fallback time limit per rule |

The service is fully functional without any key.

### Hosting

Live at https://bytecitygtavii.duckdns.org on a shared Contabo VPS. Deploys are run by hand with one command;
setup, the deploy command and rollback are in [`deploy/README.md`](deploy/README.md).

### Running without Docker

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
```

Always use one worker: all state lives in that one process.

## API

| Method | Path | Body | Answer |
|---|---|---|---|
| GET | `/health` | | `200 {"status":"ok"}` |
| POST | `/decide` | one event (JSON) | `200` decision, `400` invalid event, `409` replay conflict |

Event types: `SESSION_START`, `RULES_UPDATE`, `MONEY_IN`, `TRANSFER`, `MFS_CASHOUT`, `CARD_PAYMENT`,
`BILL_PAYMENT`, `ANALYST_VERDICT`. The full contract is in the problem pack
(`BYTECITY_AIHackathon_RUET_CSEFEST_2K27/`, text copies in `spec/`).

## How it works

```
POST /decide ─► main.py: parse + validate (400) ─► session.py: Session.submit
                                                     │  duplicate? return stored answer (409 if payload differs)
                                                     │  wait for its turn in seq order (gap timeout)
                                                     ▼
                                    apply_event: money in → frozen? → funds? → rules → hold capacity
                                                 → freeze → update ledger → store → journal.jsonl
```

| File | Job |
|---|---|
| `app/main.py` | HTTP routes, JSON parsing, field-by-field validation (400 codes), error guard |
| `app/session.py` | one `Session` per `session_id`: seq ordering, gap timeout, duplicates and conflicts (409), decision pipeline, ledger, holds, freezes, analyst verdicts, combining matched rules |
| `app/facts.py` | every fact a rule can test: event fields, built-ins, the 51 history features, condition evaluation with strict types |
| `app/compiler.py` | turns each English rule into a condition tree, without any network call |
| `app/llm.py` | optional fallback: asks free OpenRouter models about rules the parser flagged |
| `app/journal.py` | append-only journal; replayed on start so a restart loses nothing |

### Key behaviours

- **Ordering.** Each session has one drain task that handles events strictly by `seq`. A missing `seq` is
  waited for until `gap_timeout_ms` after the first later event arrived, then skipped; a copy arriving after
  that gets `409 STALE_SEQ`.
- **Idempotency.** The same `seq` with the same payload returns the stored answer, even while the first copy is
  still in flight. A different payload gets `409 PAYLOAD_MISMATCH`. `received_at` is not part of the payload.
- **Isolation.** Sessions share nothing.
- **Rulesets are always acknowledged.** `SESSION_START` and `RULES_UPDATE` answer `ACK`. A rule that cannot be
  compiled is skipped and logged.
- **Several matched rules.** The strictest decision wins (DECLINE > HOLD > APPROVE). Reason codes come only
  from the matched rules whose decision is the winning one, in evaluation order, without duplicates and without
  `NONE`. Both points were confirmed by the organisers on 10 December; the logic is in `session.combine`.

### Compiling the English rules

The desk writes rules in a controlled style (Rule Language §1.7). `compiler.py` reads that style
deterministically:

1. Quoted values are masked and restored exactly (case, spaces, Bangla).
2. The outcome comes from fixed phrases: approve/hold/decline, the six reason phrases, freeze, stop or continue.
3. The condition is parsed by recursive descent: both/either, all of these, any one of these, numbered lists,
   "it is not the case that", back-references such as "If both are true".
4. Each leaf gets its operator and a typed value: "the number 1" stays a number, "the string "7000"" a string.
5. The fact is found by meaning. History features are described by measure, event kinds, grouping key, time
   window and filter, then looked up in the feature table. A description matching no feature becomes an
   undefined fact, which reads as missing, as the spec requires.

Rules the parser is unsure about can be sent to the fallback in `llm.py`. Its answer is used only if it passes
the same structural checks; otherwise the parser's reading stands.

## Tests

```bash
python -m pytest -q tests/test_facts.py tests/test_session.py     # 47 unit tests
python tests/score_parser.py                                       # rule-text corpora
python tests/replay.py http://localhost:8000 tests/fixtures/night0.json tests/nights/*.json --parallel
```

- `tests/replay.py` plays a night against any base URL: in order, out of order, in rushes, with duplicates and
  late copies. It compares every field.
- `tests/nights/` holds 11 hand-written nights: ledger, capacity and freeze, gaps, rushes, validation,
  features, ambiguous phrasing, isolation.
- `tests/corpus/` and `tests/heldout/` hold rule texts with their expected trees. The held-out sets were written
  blind by separate agents.

Latest results: all nights 0 mismatches (local and in Docker); parser 217/217 on the dev corpora, 67/68 and
104/104 on the held-out sets a and b, 60/60 and 30/30 on held-out sets c and d (written blind from the spec),
11/11 on set e (outcome forms) and 54/54 on set f (free wordings of facts that the parser used to misread).

## Tech stack

- Python 3.13, Starlette 0.52, uvicorn 0.56 (one worker), httpx 0.28
- In-memory state with a JSONL journal on a Docker volume; no database
- Docker Compose, Caddy 2 for HTTPS
- pytest

## AI models used by the service

Only in the optional compile fallback, and only when keys are set. Free models on OpenRouter:

- `nvidia/nemotron-3-ultra-550b-a55b:free`
- `google/gemma-4-31b-it:free`
- `meta/muse-ember-1.1:free`

Decisions themselves never call a model.

## AI coding assistants used

- **Claude Code** (Anthropic) with Claude Opus 5.5 for analysis, planning, the rule parser and integration.
- **Claude Sonnet 5.5** sub-agents, run by Claude Code, for the feature engine, the HTTP core, test nights,
  rule-text corpora and an independent review against the spec.

## Docs

- `IMPLEMENTATION_PLAN.md`: analysis of the problem pack and design decisions
- `IMPLEMENTATION_STATUS.md`: progress and verification log
