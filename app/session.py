"""Per-night state, sequencer (one drain task per session) and the decision pipeline / ledger."""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from app import compiler, facts, journal

log = logging.getLogger("nightwatch")

DHAKA = timezone(timedelta(hours=6))
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
COMPILE_CAP_S = 5.5
DEFAULT = {"decision": "APPROVE", "reason": "NONE"}
MISMATCH = (409, {"error": "PAYLOAD_MISMATCH"})
STALE = (409, {"error": "STALE_SEQ"})

sessions: dict = {}


def canon(ev):
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True)


def ack():
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def combine(matched, default):
    """matched = rules that matched, in evaluation order -> (decision, reason_codes).
    Organizer clarification (10 Dec): the strictest decision wins (DECLINE > HOLD > APPROVE), and
    reason_codes come only from matched rules whose decision is that winning decision."""
    if not matched:
        return default["decision"], [default["reason"]]
    decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
    reasons = []
    for r in matched:
        c = r["then"]["reason"]
        if r["then"]["decision"] == decision and c != "NONE" and c not in reasons:
            reasons.append(c)
    return decision, reasons or ["NONE"]


def _hour_key(ts):
    d = datetime.fromisoformat(ts).astimezone(DHAKA)
    return (d.date().isoformat(), d.hour)


def _fallback_ruleset(rs):
    d = rs.get("default") if isinstance(rs, dict) else None
    ok = isinstance(d, dict) and d.get("decision") in SEVERITY and isinstance(d.get("reason"), str)
    return {"version": None, "default": d if ok else dict(DEFAULT), "rules": [], "facts": []}


def _resp(decision, reasons, matched, actions, balance, fv, explanation):
    return {"decision": decision, "reason_codes": reasons, "matched_rules": matched, "actions": actions,
            "balance_after": balance, "facts": fv, "explanation": explanation}


def _money(s, ev):
    """Pipeline steps 1-7. Computes first, mutates last, so an exception leaves no partial state."""
    t, acc, amt, seq = ev["type"], ev["account_id"], ev["amount"], ev["seq"]
    bal = s.available[acc]
    if t in MONEY_IN:
        s.available[acc] = bal + amt
        return _resp("APPROVE", ["NONE"], [], [], bal + amt, {}, f"Credited {amt} Taka to {acc}; money coming in is always approved.")
    if acc in s.frozen:
        return _resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], bal, {}, f"DECLINE: account {acc} is frozen.")
    if bal < amt:
        return _resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], bal, {}, f"DECLINE: available balance {bal} is lower than the amount {amt}.")

    rs = s.ruleset
    fv = {}
    for n in rs["facts"]:
        try:
            fv[n] = facts.compute_fact(n, ev, s.history, bal, s.confirmed_fraud)
        except Exception:
            log.exception("fact %s failed (seq %s)", n, seq)
            fv[n] = facts.MISSING

    def lookup(name):
        return facts.event_value(ev, name) if name.startswith("event.") else fv.get(name, facts.MISSING)

    matched = []
    for r in rs["rules"]:
        if facts.eval_condition(r["when"], lookup):
            matched.append(r)
            if r.get("stop"):
                break
    decision, reasons = combine(matched, rs["default"])
    ids = [r["id"] for r in matched]

    key = _hour_key(ev["ts"])
    capped = decision == "HOLD" and s.holds_used.get(key, 0) >= s.capacity
    if capped:
        decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
    freeze = decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)

    payee = ev["counterparty"]["account_id"] if t == "TRANSFER" and ev["rail"] == "INTERNAL" else None
    after = bal
    if decision == "APPROVE":
        after = bal - amt
        s.available[acc] = after
        if payee:
            s.available[payee] = s.available[payee] + amt
            after = s.available[acc]  # payee == acc case
    elif decision == "HOLD":
        after = bal - amt
        s.available[acc] = after
        s.open_holds[seq] = (acc, amt, payee)
        s.holds_used[key] = s.holds_used.get(key, 0) + 1
    if freeze:
        s.frozen.add(acc)

    shown = {n: (None if v is facts.MISSING else v) for n, v in fv.items()}
    who = f"by {', '.join(ids)} ({', '.join(reasons)})" if ids else f"by default ({reasons[0]})"
    why = f"{decision} {who}"
    if capped:
        why += "; rules said HOLD but this hour's hold capacity was used up"
    if freeze:
        why += f"; account {acc} frozen"
    why += "; facts: " + (", ".join(f"{n}={json.dumps(v)}" for n, v in shown.items()) or "none") + "."
    return _resp(decision, reasons, ids, [{"type": "FREEZE", "account_id": acc}] if freeze else [], after, shown, why)


def _verdict(s, ev):
    ref = ev["ref_seq"]
    hold = s.open_holds.pop(ref, None)
    if hold:
        acc, amt, payee = hold
        if ev["verdict"] == "FRAUD":
            s.available[acc] += amt
        elif payee:
            s.available[payee] += amt
    if ev["verdict"] == "FRAUD":
        orig = s.by_seq.get(ref)
        if orig and orig["type"] == "TRANSFER":
            s.confirmed_fraud.add(orig["counterparty"]["account_id"])


def apply_event(s, ev, compiled=None):
    """Synchronous, deterministic. `compiled` is the compiled ruleset for SESSION_START / RULES_UPDATE."""
    t = ev["type"]
    if t in MONEY_IN or t in MONEY_OUT:
        body = _money(s, ev)
    else:
        body = ack()
        if t == "SESSION_START":
            s.ruleset = compiled or _fallback_ruleset(ev["config"]["rules"])
        elif t == "RULES_UPDATE":
            if compiled:
                s.ruleset = compiled
        elif t == "ANALYST_VERDICT":
            _verdict(s, ev)
    s.history.append(ev)
    s.by_seq[ev["seq"]] = ev
    return 200, body


async def _compile(rs):
    try:
        return await asyncio.wait_for(compiler.compile_ruleset(rs), COMPILE_CAP_S)
    except Exception:
        log.exception("compile failed or timed out; ruleset skipped")
        return None


class Session:
    def __init__(self, start):
        cfg = start["config"]
        self.sid = start["session_id"]
        # Wait twice gap_timeout_ms before giving a missing seq up. A slow new HTTPS connection can deliver the
        # lower seq of an out-of-order wave well over 1.5 s after the higher one; late copies of dropped events
        # arrive at least 4 s after their slot was given up (PS 6.2), so they still get STALE_SEQ.
        self.gap_s = 2 * cfg["gap_timeout_ms"] / 1000
        self.capacity = cfg["hold_capacity_per_hour"]
        self.available = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.ruleset = _fallback_ruleset(cfg["rules"])
        self.frozen, self.confirmed_fraud = set(), set()
        self.open_holds, self.holds_used = {}, {}
        self.history, self.by_seq = [], {}
        self.next_seq = 1
        self.stored, self.canon, self.pending = {}, {}, {}
        self.deadlines = []  # [(upto_seq, deadline)]: missing seqs below upto expire at deadline
        self.revealed_to = 1
        self.wake = asyncio.Event()
        self.task = None

    def process(self, ev, compiled=None):
        """One event's turn: apply, store, journal, advance. Never raises."""
        try:
            res = apply_event(self, ev, compiled)
        except Exception:
            log.exception("apply_event failed: session %s seq %s", self.sid, ev["seq"])
            res = (500, {"error": "INTERNAL"})
        self.stored[ev["seq"]] = res
        self.canon[ev["seq"]] = canon(ev)
        self.next_seq = ev["seq"] + 1
        journal.append({"k": "event", "sid": self.sid, "event": ev, "compiled": compiled})
        return res

    def give_up(self):
        log.warning("session %s: giving up seq %s", self.sid, self.next_seq)
        journal.append({"k": "gap", "sid": self.sid, "seq": self.next_seq})
        self.next_seq += 1

    async def submit(self, ev):
        seq, c = ev["seq"], canon(ev)
        if seq in self.stored:
            return self.stored[seq] if self.canon[seq] == c else MISMATCH
        if seq in self.pending:
            p = self.pending[seq]
            return await asyncio.shield(p["fut"]) if p["canon"] == c else MISMATCH
        if seq < self.next_seq:
            return STALE
        loop = asyncio.get_running_loop()
        p = {"ev": ev, "canon": c, "fut": loop.create_future(), "compile": None}
        if ev["type"] in ("SESSION_START", "RULES_UPDATE"):
            rs = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"]
            p["compile"] = asyncio.create_task(_compile(rs))
        self.pending[seq] = p
        if seq > max(self.revealed_to, self.next_seq):  # newly revealed gap: one shared deadline
            self.deadlines.append((seq, loop.time() + self.gap_s))
        self.revealed_to = max(self.revealed_to, seq)
        self.wake.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._drain())
        return await asyncio.shield(p["fut"])

    async def _drain(self):
        loop = asyncio.get_running_loop()
        while True:
            try:
                p = self.pending.get(self.next_seq)
                if p:
                    compiled = await p["compile"] if p["compile"] else None
                    res = self.process(p["ev"], compiled)
                    del self.pending[p["ev"]["seq"]]
                    if not p["fut"].done():
                        p["fut"].set_result(res)
                elif self.pending:
                    self.deadlines = [d for d in self.deadlines if d[0] > self.next_seq]
                    delay = self.deadlines[0][1] - loop.time()
                    if delay <= 0:
                        self.give_up()
                    else:
                        self.wake.clear()
                        try:
                            await asyncio.wait_for(self.wake.wait(), delay)
                        except asyncio.TimeoutError:
                            pass
                else:
                    self.wake.clear()
                    await self.wake.wait()
            except Exception:
                log.exception("drain loop error: session %s", self.sid)
                await asyncio.sleep(0.05)


async def submit(ev):
    s = sessions.get(ev["session_id"])
    if s is None:  # validation guarantees this is a SESSION_START
        s = sessions[ev["session_id"]] = Session(ev)
        journal.append({"k": "session", "sid": s.sid, "event": ev})
    return await s.submit(ev)


def restore():
    """Rebuild every session from the journal (no recompiling, no re-journaling)."""
    journal.enabled = False
    n = 0
    try:
        for rec in journal.read():
            try:
                if rec["k"] == "session":
                    sessions.setdefault(rec["sid"], Session(rec["event"]))
                elif rec["k"] == "event":
                    sessions[rec["sid"]].process(rec["event"], rec.get("compiled"))
                elif rec["k"] == "gap":
                    sessions[rec["sid"]].give_up()
                n += 1
            except Exception:
                log.exception("bad journal record skipped")
    finally:
        journal.enabled = True
    log.info("journal replayed: %d records, %d sessions", n, len(sessions))
