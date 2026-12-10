# Night Watch — Implementation Plan

Byte City AI Hackathon, Mission 01 (online preliminary), 10 Dec 2026, 18:00–22:00 BST.
Source documents: `Night_Watch_Problem_Statement.pdf` (PS), `Night_Watch_Rule_Language.pdf` (RL),
`Night_Watch_Night_0.json`, `rules.md`, `Byte-City-Rulebook.pdf`. Searchable text copies are in `spec/`.

Progress is tracked in `IMPLEMENTATION_STATUS.md`. This file changes only when a decision changes.

---

## 1. What is being built

One HTTP service, two endpoints, graded only over HTTP by an automated grader after 22:00:

| Method | Path | Behaviour |
|---|---|---|
| GET | `/health` | `200 {"status":"ok"}` |
| POST | `/decide` | one event in, one response out, synchronously, within 8 s |

The grader streams many small simulated banking "nights" (one `session_id` each, several at once). For every
event the service must: put it in `seq` order, keep the bank's state, compile the live English ruleset into
exact rules, evaluate them, and return the single correct response.

### Scoring (100 marks) and what earns each

| Dimension | Marks | Earned by |
|---|---|---|
| Facts & features | 18 | every value in `facts` correct (§6) |
| Rule engine | 14 | English → exact rule, operators, priority, stop, default (§5, §7) |
| Concurrency | 12 | rush of ~30 same-moment requests processed strictly in `seq` order (§4) |
| Out-of-order | 12 | hold-and-reorder, 1500 ms gap timeout, `STALE_SEQ` (§4) |
| Consequences (Taka) | 12 | applying the official rules exactly scores 1.0; no fraud checks of our own |
| Ledger | 10 | balances, holds, freezes, verdicts, hold capacity (§8) |
| Idempotency | 9 | duplicate `seq` → byte-identical stored response (§4) |
| Validation | 7 | exact 400/409 codes (§3) |
| Isolation | 6 | all state keyed by `session_id` (§4) |

Each graded field of each response is one check. A wrong answer is not double-counted later ("graded against
your own night"), so the priority is: never time out, never crash, then be exact.

### Hard constraints

- Public HTTPS base URL; localhost and expiring tunnels are rejected.
- `/decide` answers within 8 s, including held events and rule compilation.
- After 22:00: **no commits, no redeploys**. Service stays up until finalists are announced (14 Dec 22:00).
- Repo private until 22:00, public by 22:05. README lists setup, tech stack, AI models and coding assistants.
- No hard-coded outputs. Night 0 is a test fixture only.

---

## 2. Architecture decisions

| Topic | Decision | Why |
|---|---|---|
| Language | Python 3.13, Starlette + uvicorn (uvloop, httptools) | The grader's fixture is Python-generated (`-22500.0`), so Python's `int` vs `bool` vs `float`, floor division, `unicodedata` NFC, `str.lower()` and code-point sort match the reference. Integers may exceed 32 bits; Python ints are unbounded. |
| Process model | **One process, one event loop, one worker** | All state is in memory. A single asyncio loop makes every session's processing race-free without locks. Running 2+ workers would split state and break everything. |
| State | In-memory dict per `session_id`, authoritative | Fastest possible; nights are tiny and isolated. |
| Durability | Append-only JSONL journal on a Docker volume, replayed on boot | Survives a crash or VPS reboot during the 48 h window. Stores session starts, processed events (with their compiled ruleset) and given-up seqs; responses are rebuilt by replaying them through `apply_event`. Verified with a container restart mid-night. |
| Database | **No Supabase, local or cloud** | See §2.1. |
| Rule compilation | Deterministic parser; free OpenRouter models only as a fallback for rules it flags | See §5. |
| HTTPS | Caddy in the same compose file, automatic certificates | One command, no manual cert work. |
| Deploy | `docker compose up -d --build` on the Contabo VPS, `restart: always` | Single command, as required. |

### 2.1 Why no Supabase

Asked to choose between local Supabase in Docker and Supabase Cloud. The answer for this problem is neither:

- Every check is a per-request answer under an 8 s limit, with response time graded. A database on the request
  path adds a network or IPC round trip to every one of thousands of events and adds a way to fail.
- Correctness here needs strict ordering inside a session, which a single in-process event loop gives for free.
  With a database it has to be rebuilt with transactions and row locks.
- Local Supabase is about ten containers and 2 GB+ of RAM for what one JSONL file does. Supabase Cloud puts a
  third-party service and a cross-region hop on the critical path for the whole evaluation window.
- Nothing carries over between nights and there is no query workload.

Durability, the one thing a database would give, comes from the journal file. If a database is still wanted for
presentation reasons, the only safe form is Supabase Cloud as a write-behind audit log that the request path
never waits on. It is not in scope unless asked for.

### 2.2 File layout

```
app/main.py       HTTP layer: /health, /decide, JSON parsing, validation (§3)
app/session.py    Session state, sequencer (§4), pipeline and ledger (§8)
app/facts.py      Keyword table, feature engine, built-in facts, condition evaluator (§6, §7)
app/compiler.py   English → compiled rule: deterministic parser, cache (§5)
app/llm.py        Optional fallback: free OpenRouter models, structural guards (§5.3)
app/rule_language.txt  RL §1.3–§2 text given to the fallback models
app/journal.py    Append-only journal and boot replay
tests/            replay.py, nights/ (11 synthetic nights), fixtures/night0.json, corpus/ and heldout/
                  (rule texts with expected trees), score_parser.py, test_facts.py, test_session.py
Dockerfile  docker-compose.yml  Caddyfile  .env.example  README.md
```

### 2.3 Module contracts (fixed, so parallel work does not collide)

```python
# compiler.py
def compile_text(text: str) -> (rule, problems)     # rule = {"when", "then", "stop"}; problems = [] when sure
async def compile_rule(text: str) -> rule            # cached; asks llm.py only if problems and keys are set
async def compile_ruleset(ruleset: dict) -> CompiledRuleset
#   CompiledRuleset = {"version", "default": {"decision","reason"},
#                      "rules": [ {"id","priority","when","then":{"decision","reason","freeze"},"stop"} ],
#                      "facts": [names read by the rules]}
#   enabled rules only, sorted by (priority, id). Capped by session.COMPILE_CAP_S (5.5 s).

# facts.py
FEATURES: dict[str, row]                  # structured keyword table (§6.3); KNOWN = all fact names
def compute_fact(name, event, history, balance, confirmed_fraud) -> value | MISSING
def eval_condition(cond: dict, lookup) -> bool
def facts_read(rules) -> list[str]        # non-event.* names read by the rules, first-seen order

# session.py
class Session: ...                         # all state for one night; submit() + one _drain() task
def apply_event(s, ev, compiled=None) -> (status, body)   # synchronous, deterministic, no I/O
def combine(matched, default) -> (decision, reason_codes)  # §7.1
```

`apply_event` is a pure function of (session state, event, compiled ruleset). That is what makes journal replay
and unit testing possible.

---

## 3. Validation (400 / 409)

Checked on arrival, before sequencing. An invalid event changes no state, is not stored, and does not take its
`seq`'s turn. Each invalid test event has exactly one problem; checks run in this order:

1. Body is not valid JSON or not an object → `400 MALFORMED_JSON`.
2. Envelope: `session_id`, `seq`, `type`, `ts`, `received_at` absent or `null` → `400 MISSING_FIELD`.
3. `type` not a known event type, including a non-string `type` → `400 UNKNOWN_TYPE` (PS §9 wording).
   Non-string `session_id` → `INVALID_FIELD`.
4. `session_id` has had no `SESSION_START` (and this is not one) → `400 UNKNOWN_SESSION`.
5. Required fields of the type absent or `null` → `400 MISSING_FIELD`.
   - `memo` is optional (absent or `null`).
   - `counterparty.first_seen` may be `null` but the key must exist.
   - Nested blocks are checked field by field: `customer.*`, `counterparty.*`, `merchant.*`, `beneficiary.*`, `config.*`, `config.accounts[*].*`.
6. Wrong type or impossible value → `400 INVALID_FIELD`:
   - `seq`, `ref_seq`: integer ≥ 1. `bool` is not an integer. `5.0` is not an integer.
   - `amount`: integer > 0.
   - `ts`, `received_at`: `YYYY-MM-DDTHH:MM:SS±HH:MM`, a real date and time.
   - `rail` ∈ {NPSB, BEFTN, RTGS, INTERNAL}; `entry_mode` ∈ {ONLINE, POS}; `verdict` ∈ {FRAUD, LEGIT}.
   - `customer.segment` ∈ {STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL}; `age_band` ∈ {18-25, 26-35, 36-45, 46-59, 60+}.
   - `account_age_days`, `last_active_days`, `avg_monthly_out`: integer ≥ 0. `success`: boolean.
   - `first_seen`: `YYYY-MM-DD` or `null`. All other listed fields: string (`memo`: string when present).
   - `config`: integers for `hold_capacity_per_hour`, `gap_timeout_ms`, `balance`; `accounts` an array; `rules` an object. Rulesets are never validated further (RL §1.1).
   - `SESSION_START` with `seq` ≠ 1 → `INVALID_FIELD` (spec gives no code; seq 1 is always the start).
7. Money event `account_id` not in `config.accounts`, or `INTERNAL` transfer whose `counterparty.account_id` is not → `400 UNKNOWN_ACCOUNT`.
8. `seq` already stored or pending with a different payload → `409 PAYLOAD_MISMATCH`.
9. `seq` already given up (night moved past it) → `409 STALE_SEQ`.

Unknown extra fields are ignored. Required fields per type are exactly PS §7.3.

**Payload identity.** Two deliveries are the same payload when they are equal on the fields the spec lists for
that type, excluding `received_at` (PS §7.2: no rule and no pipeline step uses it) and excluding unlisted
fields (PS §7.2: ignore them). Comparison is on a canonical JSON dump of that projection, type-strict.

---

## 4. Sequencing, concurrency, idempotency, isolation

One `Session` object per `session_id`; nothing is shared between sessions except the pure compile cache.

Per session:

- `next_seq` — the next seq to process (starts at 1).
- `stored[seq] = (status, body)` — the response given; never changes.
- `pending[seq] = (event, future, arrival_time)` — arrived, waiting for its turn.
- `deadlines` — `(upto_seq, time)`: missing seqs below `upto_seq` are given up at `time`.
- given-up seqs are those below `next_seq` with no stored response.
- `history` — processed events in seq order, plus indexes for features.

Arrival of a valid event with seq `k`:

| Case | Action |
|---|---|
| `k` in `stored` | same payload → return stored response; else `409 PAYLOAD_MISMATCH` |
| `k` in `pending` | same payload → await the same future (duplicate of an in-flight event); else `409 PAYLOAD_MISMATCH` |
| `k` in `given_up` | `409 STALE_SEQ` |
| `k ≥ next_seq` | add to `pending`; every missing seq in `[next_seq, k)` without a deadline gets `now + gap_timeout_ms`; wake the drain task; await the future |

One drain task per session, the only code that mutates session state:

```
loop:
  if next_seq in pending:
      if it carries a ruleset: await its compile task (started at arrival, hard-capped, §5.5)
      (status, body) = apply_event(...); store; journal; resolve future; next_seq += 1
  elif pending is non-empty:
      sleep until gap_deadline[next_seq] or a new arrival
      if deadline passed: given_up.add(next_seq); journal; next_seq += 1
  else: wait for an arrival
```

Properties this gives:

- **Concurrency.** A rush of 30 requests arriving in any order is processed strictly by `seq`; there is no
  interleaving inside a session, so one withdrawal too many cannot be approved.
- **Out-of-order.** An out-of-order wave (stagger ≤ 100 ms) is reordered. A dropped event is given up exactly
  `gap_timeout_ms` after the first later event showed the gap. Its late copy (≥ 4 s later) gets `STALE_SEQ`.
  Several missing seqs revealed by the same arrival share one deadline, so a held request never waits more
  than 1.5 s for gaps.
- **Idempotency.** Duplicates return the stored response even after a `RULES_UPDATE`, and duplicates of an
  in-flight event wait for the original.
- **Latency bound.** Worst case for any request: 1.5 s gap wait + 5.5 s compile cap = 7 s < 8 s. In practice
  the parser compiles a rule in about 3 ms, so the cap only matters when the LLM fallback is used.
- **Isolation.** No cross-session state.

Sessions are kept after `SESSION_END` so late duplicates and stale copies still get the right answer.

---

## 5. Compiling the English rules

This is the part that decides Facts (18), Rule engine (14) and Consequences (12).

### 5.1 Approach (decided 10 Dec 18:30: deterministic parser first, no paid key)

A hand-written parser in `app/compiler.py`, built on the desk's fixed conventions (RL §1.7). No network on
the normal path, so compiling is instant and cannot be rate-limited.

Per rule text:

1. **Quoted values are masked** (`«q0»` …) and restored verbatim, so case, spacing and Bangla are kept exactly.
2. **Outcome by fixed words**: `approve` / `hold` / `decline`, the six reason phrases, `freeze the account`,
   `don't check any further rules` / `keep checking the rest`. Exactly one of each is required, otherwise the rule is flagged.
3. **Condition span**: outcome phrases are stripped; the condition follows `if` / `when`, or precedes a
   back-reference ("If both are true, …", "If so, …"). Multi-sentence lists ("both of the following. One: … Two: …") are joined.
4. **Masking before splitting**: comparison words (`ORMORE`, `ATLEAST`, `NEQ`, `ISMISSING`, …), value lists
   after "is one of" / "is none of" / "contains any of these, ignoring case", parentheses, lists of event kinds
   ("transfers, MFS cash-outs, card payments or bill payments"), "counting this one" clauses, empty lists/groups.
5. **Structure** by recursive descent: `both`/`either`/`all of these:`/`any one of these:`/"N things:" /
   "it is not the case that"; spoken list counts are checked; a bare comma never joins clauses that lack an operator.
6. **Atoms**: operator and typed value first ("the number 1" stays an int, "the string "7000"" a string), then the
   fact phrase is resolved **by meaning**: features by a descriptor (measure, event kinds, key, window, filter,
   current-counts) matched against `facts.FEATURES`; built-ins and event fields by ordered patterns; plain-word
   enums (RTGS, elderly, aged 60 or more, online, …) pick their field. Anaphora ("the earlier ones", "that reset",
   "its bank") reuse the previous leaf's context.
7. **Undefined stays undefined**: a window, key or measure the table lacks → fact `UNDEFINED` (missing), never snapped.
8. **Fallback**: any rule the parser flags as unsure goes to `app/llm.py` (free OpenRouter models, rotating keys,
   3.5 s cap) if keys are configured; its answer is used only if it passes structural guards. Otherwise the
   parser's best reading is used. Cache by rule text.

Measured (tests/score_parser.py): 217/217 on the two development corpora; on two held-out corpora written
blind by separate agents, 56/68 and 97/104 before any fix for them, 67/68 and 104/104 after general fixes.

### 5.2 Conventions the parser implements (RL §1.7)

- Names are never code names; each phrase fits exactly one keyword. "Outgoing payments" always lists its four kinds.
- Numbers are digits exactly as in the rule.
- Types are named when they differ from the fact's type: "the number 1", "the string "7000"". The compiled
  value keeps that type, so the leaf never matches. This must not be "fixed".
- `gte` "X or more", "at least X"; `lte` "X or less", "no more than X"; `gt` "more than X"; `lt` "less than X".
- `neq` "is not equal to", "is something other than"; `not` "it is not the case that …" over the whole group;
  `is_missing` "is missing or null".
- Lists: "is one of" → `in`, "is none of" → `not_in` (also for one element); `contains_any` "contains any of
  these, ignoring case".
- Empty lists and groups are said with their effect ("one of an empty list of values, which is never true").
- Groups: "both … and …", "either … or …", "all of these", "any one of these", spoken lists.
- "It's a transfer to a payee never paid before" is the single leaf `counterparty.is_new eq true`; nothing
  extra is added (no `event.type` leaf unless the text says the event type).
- Published enum values may be said in words: "sent by RTGS" → `"RTGS"`, "elderly customers" → `"ELDERLY"`,
  "aged 60 or more" → `"60+"`.

### 5.3 Models (fallback only)

Free models only, via `OPENROUTER_API_KEYS` (comma-separated, rotated) and `OPENROUTER_MODELS`
(default `nvidia/nemotron-3-ultra-550b-a55b:free`, `google/gemma-4-31b-it:free`, `meta/muse-ember-1.1:free`).
Two are raced per unsure rule; first guarded answer wins. With no keys set the service runs parser-only.

### 5.4 Never answer 422

PS §8.4 and RL §1.8: the expected answer to `SESSION_START` and `RULES_UPDATE` is always the plain `ACK`, and a
`422` always fails that event's checks. So the service always answers `ACK`. If a rule cannot be compiled in
time, the rules that did compile are used and the failed one is skipped and logged.

### 5.5 Timing

- The parser compiles a ruleset in milliseconds; results are cached by rule text.
- Only rules the parser flags reach the LLM: all such rules in parallel, two models raced, 3.5 s cap.
- Whole-ruleset cap 5.5 s (`COMPILE_CAP_S`); past it the parser's reading is used.
- Events behind a `RULES_UPDATE` wait for it in the drain task (§4).

---

## 6. Facts and features

### 6.1 Event fields — `event.<path>`

Dotted path into the current event. Absent or `null` → missing. `""` is present. Only paths in the keyword
table are facts; anything else is missing.

### 6.2 Built-in facts (money-out events only; missing elsewhere)

| Fact | Value |
|---|---|
| `account.balance` | available balance of `account_id` just before this event |
| `txn.hour` | hour 0–23 on a Dhaka clock at `ts` |
| `txn.geo_is_home` | `geo == customer.home_geo`; missing when the event has no `geo` |
| `txn.amount_pct_of_monthly_avg` | `amount * 100 // max(1, avg_monthly_out)` |
| `counterparty.is_new` | `first_seen is null`; TRANSFER only |
| `counterparty.first_seen_days` | Dhaka calendar days from `first_seen` to `ts`; missing if `first_seen` is null; TRANSFER only |
| `counterparty.confirmed_fraud` | payee has a FRAUD verdict on an earlier transfer to it; TRANSFER only |
| `counterparty.mins_since_beneficiary_add` | whole minutes since this customer's latest `BENEFICIARY_ADD` with `beneficiary.account_id == counterparty.account_id`; missing if never; TRANSFER only |

### 6.3 Features — structured keyword table

History = every valid, non-duplicate processed event of the night in `seq` order, **whatever decision it got**
(declined and frozen-declined events count). Window: `ts ∈ [t − W min, t]`, both ends included. A past event
counts only if its key value equals the current event's; no key on the current event → missing. "Minutes since"
is floored. Distinct counts treat values of different types as different. Sums skip events without `amount`.

OUT = TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY. "cur" = the current event also counts if it qualifies.

| Keyword | Measure | Types | Key | Window | cur | Filter | Empty |
|---|---|---|---|---|---|---|---|
| `f.agents_90m` | distinct `agent_id` | MFS_CASHOUT | account | 90 | yes | | 0 |
| `f.bills_20m` | count | BILL_PAY | account | 20 | no | | 0 |
| `f.card_30m` | count | CARD_TXN | card | 30 | no | | 0 |
| `f.card_cnt_5m` | count | CARD_TXN | card | 5 | no | | 0 |
| `f.card_count_10m` | count | CARD_TXN | card | 10 | no | | 0 |
| `f.card_max_120m` | max `amount` | CARD_TXN | card | 120 | yes | | missing |
| `f.card_max_30m` | max `amount` | CARD_TXN | card | 30 | no | | missing |
| `f.card_txn_15m` | count | CARD_TXN | card | 15 | no | | 0 |
| `f.cash_count_60m` | count | MFS_CASHOUT | customer | 60 | no | | 0 |
| `f.cash_max_45m` | max `amount` | MFS_CASHOUT | account | 45 | no | | missing |
| `f.cashouts_10m` | count | MFS_CASHOUT | account | 10 | no | | 0 |
| `f.cp_senders_30m` | distinct `account_id` | TRANSFER | payee | 30 | yes | | 0 |
| `f.cust_amt_60m` | sum `amount` | TRANSFER, LOGIN | customer | 60 | no | | 0 |
| `f.dev_big_60m` | count | TRANSFER, MFS_CASHOUT | device | 60 | no | `amount ≥ 10000` | 0 |
| `f.dev_fail_30m` | count | LOGIN | device | 30 | no | `success == false` | 0 |
| `f.dev_people_60m` | distinct `customer.id` | LOGIN, TRANSFER | device | 60 | no | | 0 |
| `f.devices_60m` | distinct `device_id` | LOGIN | customer | 60 | no | | 0 |
| `f.failed_25m` | count | LOGIN | customer | 25 | no | `success == false` | 0 |
| `f.failed_logins_{20,30,45,60}m` | count | LOGIN | customer | N | no | `success == false` | 0 |
| `f.last_memo` | last `memo` | TRANSFER | account | — | no | | missing |
| `f.last_out_memo` | last `memo` | TRANSFER, MFS_CASHOUT | account | — | no | | missing |
| `f.last_reset_method` | last `method` | PASSWORD_RESET | customer | — | no | | missing |
| `f.mins_since_device_change` | minutes since | DEVICE_CHANGE | customer | — | no | | missing |
| `f.mins_since_fail` | minutes since | LOGIN | customer | — | no | `success == false` | missing |
| `f.mins_since_login` | minutes since | LOGIN | customer | — | no | `success == true` | missing |
| `f.mins_since_out` | minutes since | OUT | account | — | no | | missing |
| `f.mins_since_reset` | minutes since | PASSWORD_RESET | customer | — | no | | missing |
| `f.mins_since_sim_swap` | minutes since | SIM_SWAP | customer | — | no | | missing |
| `f.new_device` | last `new_device_id` | DEVICE_CHANGE | customer | — | no | | missing |
| `f.out_cnt_60m` | count | OUT | account | 60 | no | | 0 |
| `f.out_count_{10,15,20,25,30}m` | count | OUT | account | N | no | | 0 |
| `f.out_new_sum_90m` | sum `amount` | TRANSFER | account | 90 | no | `counterparty.first_seen` missing or null | 0 |
| `f.out_sum_30m_inc` | sum `amount` | OUT | account | 30 | yes | | 0 |
| `f.out_sum_{15,30,60,90}m` | sum `amount` | OUT | account | N | no | | 0 |
| `f.payers_60m` | distinct `account_id` | TRANSFER | payee | 60 | no | | 0 |
| `f.senders_15m` | distinct `account_id` | TRANSFER | payee | 15 | yes | | 0 |
| `f.senders_to_cp_60m` | distinct `account_id` | TRANSFER | payee | 60 | yes | | 0 |
| `f.small_card_10m` | count | CARD_TXN | card | 10 | no | `amount ≤ 100` | 0 |
| `f.tr_max_60m` | max `amount` | TRANSFER | account | 60 | no | | missing |

"Last" features take the latest earlier event of those types for the key; if that event lacks the field the
feature is missing (do not look further back). Keys: account = `account_id`, customer = `customer.id`,
card = `card_id`, device = `device_id`, payee = `counterparty.account_id`.

This table is data in `facts.py`: one generic function computes every feature from its row, and the compiler
resolves descriptors against the same rows. The implementer must re-verify each row against `spec/` text.

### 6.4 The `facts` object in a response

For every event that reaches the rule engine: every built-in fact and feature read by **any enabled rule of the
live ruleset** (whether or not that rule was evaluated or matched), value or `null` if missing. No `event.*`
fields, no disabled rules' facts, undefined names left out. Responses that did not reach the rule engine send `{}`.

---

## 7. Rule evaluation

- Enabled rules in ascending `priority`, ties by `id` in code-point order. Disabled rules are skipped completely.
- A matching rule is appended to `matched_rules`. If it has `stop`, evaluation ends.
- Conditions are two-valued; nothing raises.

Operators (type-strict; `bool` is never a number):

| Op | True when |
|---|---|
| `eq`, `neq` | fact present, value of the same JSON type, equal / not equal. Strings exact. |
| `gt`, `gte`, `lt`, `lte` | fact is an integer and value is an integer |
| `in`, `not_in` | fact present, value is an array; equals one / none of the elements; an element of another type never equals. Empty: `in` false, `not_in` true |
| `contains_any` | fact is a string, value an array of strings; after NFC + lower-case on both sides the fact contains an element as a substring. `""` matches any present string. Empty array false |
| `is_missing` | fact missing or null; value ignored |

For every operator except `is_missing`, a missing, null or wrongly typed fact makes the leaf **false**,
including `neq` and `not_in`. A surrounding `not` turns that into true. `all` of nothing is true, `any` of
nothing is false.

### 7.1 Combining several matched rules (not stated explicitly in the spec)

PS §10.2 step 6 says "the final decision is DECLINE and any matched DECLINE rule has freeze", which implies
several rules can match with different decisions and the strictest wins. Implemented as one small function so
it can be changed in a minute:

- no rule matched → `default.decision`, `[default.reason]`, `matched_rules: []`;
- otherwise decision = strictest among matched rules (`DECLINE` > `HOLD` > `APPROVE`);
- `reason_codes` = reasons of the matched rules **whose decision is the winning decision**, in evaluation order,
  first occurrence only, `NONE` dropped; if nothing is left → `["NONE"]`.

**Answered by the organisers (10 Dec):** the strictest decision wins (DECLINE > HOLD > APPROVE), and
`reason_codes` holds reasons only from matched rules whose decision is the winning decision. A duplicate has the
same session_id, seq and payload, except that `received_at` may differ.

Checked again after the independent review: neither document settles it, and Night 0 never has two rules
matching. Alternative if the organisers answer differently: keep only the reasons of rules whose decision equals
the final decision (a two-line change in `session.combine`).

**Open question for the organisers** (ask on the official channel): with several matched rules, is the decision
the strictest one, and does `reason_codes` list every matched rule's reason or only those of the winning decision?

---

## 8. Pipeline and ledger

State per session: `available[account]`, `frozen` set, `open_holds[seq] = (account, amount, internal_payee)`,
`holds_used[(date, hour)]`, `confirmed_fraud` set of payee accounts, live compiled ruleset, history.

Money events are `SALARY_CREDIT`, `REMITTANCE_IN` (in) and `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY` (out).

1. **Money in** → credit; `APPROVE`, `["NONE"]`, `[]`, `[]`. Credited even into a frozen account. No rules.
2. **Frozen** → `DECLINE`, `["ACCOUNT_FROZEN"]`.
3. **Funds** — available < amount → `DECLINE`, `["INSUFFICIENT_FUNDS"]`.
4. **Rule engine** (§7), facts computed (§6).
5. **Hold capacity** — decision `HOLD` and `holds_used[hour of ts] ≥ hold_capacity_per_hour` → decision
   `APPROVE`, `reason_codes ["HOLD_CAPACITY_EXCEEDED"]`, `matched_rules` unchanged. Only final HOLDs use
   capacity; capacity never returns within the hour.
6. **Freeze** — final `DECLINE` and any matched `DECLINE` rule has `freeze` → `actions [{"type":"FREEZE","account_id":…}]`, account frozen for the rest of the night.
7. **Apply and store** — `APPROVE` debits; `HOLD` reserves; `DECLINE` changes nothing. An approved `INTERNAL`
   transfer credits the receiving account at once; a held one only on a `LEGIT` verdict. `balance_after` =
   available balance of `account_id` after the event. Store under `seq`, append to history.

Steps 2 and 3 return `matched_rules: []`, `actions: []`, `facts: {}` and are stored and added to history.
Every money response carries `balance_after` and a plain `explanation` string (not scored), for example
`HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, …`.

**Non-money events** always answer `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`
and are added to history.

**`ANALYST_VERDICT`** (answer: plain ACK):

- stored decision of `ref_seq` was `HOLD` and the hold is open → `FRAUD` releases the reservation back to the
  sender; `LEGIT` captures it (and credits the receiver of an `INTERNAL` transfer). The hold is closed.
- anything else (not a HOLD, already resolved, never processed, given up, in the future, not a money event) →
  no money effect, and nothing is remembered for later.
- `FRAUD` on any processed `TRANSFER`, whatever was decided → its `counterparty.account_id` joins
  `confirmed_fraud` for the whole session. Repeats change nothing.

**`RULES_UPDATE`** replaces the whole ruleset for the events after it. Features still see the entire night.
**`SESSION_START`** creates the session from `config`. **`SESSION_END`** is a plain ACK.

---

## 9. Build sequence

Deadline 22:00. Code freeze 21:15. Each step ends with a status update and a push.

| # | Step | Output | Done when |
|---|---|---|---|
| 0 | Plan and status files, repo init | this file | approved |
| 1 | Parallel build (4 agents, contracts in §2.3) | | |
| 1a | HTTP + validation + sequencer + pipeline/ledger + journal | `main.py`, `session.py`, `journal.py` | unit checks pass |
| 1b | Keyword table, features, built-ins, evaluator | `facts.py` | unit checks pass for every table row |
| 1c | Compiler: deterministic parser; OpenRouter free-model fallback | `compiler.py`, `llm.py` | Night 0 rules compile to the RL §1.7 trees |
| 1d | Tests: Night 0 replayer; synthetic nights (rush, out-of-order, drop + late copy, duplicate, invalid, verdicts, capacity, freeze); rule-text corpus covering every keyword, operator, type trap and undefined-fact trap | `tests/` | runs against any base URL |
| 2 | Integration | | Night 0 replay is 100% identical; synthetic nights pass |
| 3 | Parser accuracy on dev corpora and blind held-out corpora | `tests/score_parser.py` | dev 100%, held-out ≥ 95% |
| 4 | Docker + Caddy; one-command start | `Dockerfile`, compose, `Caddyfile` | `docker compose up -d --build` serves HTTPS |
| 5 | Deploy to Contabo; replay Night 0 and synthetic nights against the public URL | live URL | all green remotely |
| 6 | Hardening: concurrent multi-night soak, kill-and-restart recovery check, latency check, independent review of `session.py` and `facts.py` against the spec text | | no failures |
| 7 | README (setup, stack, AI models, coding assistants), final push, submit form, video | | submitted before 21:45 |
| 8 | 22:00–22:05 make repo public. Touch nothing after. | | |

Target times: step 1 by 19:25, steps 2–3 by 20:00, steps 4–5 by 20:30, step 6 by 21:15.

If time runs short, cut in this order: LLM fallback, soak test, journal replay. Never cut: Night 0 parity,
deploy verification, README.

---

## 10. Risks

| Risk | Mitigation |
|---|---|
| Parser misreads an unseen phrasing | descriptor resolution, blind held-out corpora, unknown → `UNDEFINED`; LLM fallback when unsure |
| LLM slow or down | parser needs no network; LLM only for flagged rules, 3.5 s cap, never 422 |
| Free-model rate limits | several keys rotated; parser result used on any failure |
| Combination rule (§7.1) guessed wrong | isolated in one function; question sent to organisers |
| Process crash or VPS reboot | global exception guard, `restart: always`, journal replay |
| Someone starts a second worker | pinned to one worker in the Dockerfile, noted in README |
| TLS certificate not issued in time | deploy by 20:30; domain decided before the build starts |
| Accidental change after 22:00 | no pushes or deploys after submission; recorded in the status file |

---

## 11. Needed from the team

1. Confirm the git author: commits use the repo's existing identity (Farhan Ishraq).
2. Optional: free OpenRouter keys (`OPENROUTER_API_KEYS`, comma-separated).
3. Contabo VPS IP, SSH user and key.
4. A domain or subdomain pointed at the VPS (A record). Without one, `<ip>.sslip.io` is used.
5. The §7.1 question put to the organisers.
