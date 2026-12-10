import asyncio
import copy
import json
import pathlib
import random
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import compiler, journal, session
from app.main import app

APPROVE = {"decision": "APPROVE", "reason": "NONE"}
ALWAYS = {"all": []}
R_ATO02 = {"id": "R-ATO-02", "priority": 10, "stop": True,
           "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
           "when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                            {"fact": "counterparty.is_new", "op": "eq", "value": True},
                            {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                     {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}}
R_ATO03 = {"id": "R-ATO-03", "priority": 20, "stop": False,
           "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
           "when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]}}
F1 = ["f.mins_since_sim_swap", "counterparty.is_new", "f.out_count_10m"]


def _rule(rid, decision, reason="MULE_ACTIVITY", freeze=False, when=ALWAYS, stop=False):
    return {"id": rid, "priority": 1, "when": when, "stop": stop,
            "then": {"decision": decision, "reason": reason, "freeze": freeze}}


COMPILED = {
    "R-0": {"default": APPROVE, "rules": [], "facts": []},
    "R-1": {"default": APPROVE, "rules": [R_ATO02], "facts": F1},
    "R-2": {"default": APPROVE, "rules": [R_ATO02, R_ATO03], "facts": F1 + ["f.failed_logins_45m"]},
    "R-HOLD": {"default": APPROVE, "rules": [_rule("R-H", "HOLD")], "facts": []},
    "R-FREEZE": {"default": APPROVE, "rules": [_rule("R-F", "DECLINE", freeze=True, stop=True)], "facts": []},
    "R-CF": {"default": APPROVE, "facts": ["counterparty.confirmed_fraud"],
             "rules": [_rule("R-CF", "DECLINE", when={"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True})]},
}


async def fake_compile(rs):
    return {"version": rs["version"], **copy.deepcopy(COMPILED[rs["version"]])}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(compiler, "compile_ruleset", fake_compile)
    monkeypatch.setenv("JOURNAL_DIR", str(tmp_path))
    journal.close()
    session.sessions.clear()
    yield
    journal.close()
    session.sessions.clear()


def run(scenario):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await scenario(c)
    return asyncio.run(go())


async def post(c, e):
    r = await c.post("/decide", content=e if isinstance(e, (str, bytes)) else json.dumps(e))
    return r.status_code, r.json()


# ---------------- event builders ----------------
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


def ts(seq):
    return (datetime(2026, 12, 10, 22, 0, 0, tzinfo=timezone(timedelta(hours=6))) + timedelta(seconds=seq * 10)).isoformat()


def env_(sid, seq, typ, **kw):
    return {"session_id": sid, "seq": seq, "type": typ, "ts": ts(seq), "received_at": ts(seq), **copy.deepcopy(kw)}


def start(sid="S", ver="R-0", accounts=None, cap=5, gap=1500):
    accounts = accounts or [("A-1", 100000), ("A-2", 5000)]
    return env_(sid, 1, "SESSION_START", config={
        "night_start": ts(0), "night_end": ts(3000), "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
        "accounts": [{"account_id": a, "customer_id": "C-" + a[2:], "balance": b} for a, b in accounts],
        "rules": {"version": ver, "default": APPROVE, "rules": []}})


def transfer(sid, seq, amount=1000, acc="A-1", cp="X-9", rail="NPSB", **kw):
    return env_(sid, seq, "TRANSFER", customer=CUST, account_id=acc, amount=amount, rail=rail, device_id="D-1",
                geo="Dhaka", counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": None}, **kw)


def update(sid, seq, ver):
    return env_(sid, seq, "RULES_UPDATE", rules={"version": ver, "default": APPROVE, "rules": []})


def salary(sid, seq, amount=1, acc="A-1"):
    return env_(sid, seq, "SALARY_CREDIT", customer=CUST, account_id=acc, amount=amount, source="Co")


def verdict(sid, seq, ref, v):
    return env_(sid, seq, "ANALYST_VERDICT", ref_seq=ref, verdict=v)


# ---------------- Night 0 ----------------
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"]


def test_health():
    async def sc(c):
        r = await c.get("/health")
        assert (r.status_code, r.json()) == (200, {"status": "ok"})
    run(sc)


def test_night0():
    night = json.loads((pathlib.Path(__file__).parent / "fixtures" / "night0.json").read_text(encoding="utf-8"))
    ds = night["deliveries"]

    async def sc(c):
        i = 0
        while i < len(ds):
            wave = [ds[i]]
            if ds[i]["wave"] == "ooo":
                while i + len(wave) < len(ds) and ds[i + len(wave)]["wave"] == "ooo" and ds[i + len(wave)]["block"] == ds[i]["block"]:
                    wave.append(ds[i + len(wave)])

            async def one(d, k):
                await asyncio.sleep(0.03 * k)
                return await post(c, d["event"])
            got = await asyncio.gather(*[one(d, k) for k, d in enumerate(wave)])
            for d, (status, body) in zip(wave, got):
                assert status == d["status"], d["event"]["seq"]
                for f in GRADED:
                    assert body.get(f) == d["body"].get(f), (d["event"]["seq"], f)
            i += len(wave)
    run(sc)


# ---------------- idempotency, mismatch, stale ----------------
def test_duplicates_and_mismatch():
    async def sc(c):
        s1 = await post(c, start(ver="R-HOLD"))
        assert s1 == (200, session.ack())
        a = await post(c, transfer("S", 2, 1000))
        assert a[1]["decision"] == "HOLD" and a[1]["balance_after"] == 99000
        # rules change, duplicate still answers the original; received_at differs
        assert (await post(c, update("S", 3, "R-0")))[0] == 200
        dup = transfer("S", 2, 1000)
        dup["received_at"] = "2026-12-10T23:59:59+06:00"
        assert await post(c, dup) == a
        assert (await post(c, transfer("S", 4, 1000)))[1]["decision"] == "APPROVE"
        # duplicate SESSION_START: stored answer, nothing reset
        assert await post(c, start(ver="R-HOLD")) == s1
        assert (await post(c, transfer("S", 5, 1000)))[1]["balance_after"] == 97000
        # same seq, different payload
        assert await post(c, transfer("S", 2, 2000)) == (409, {"error": "PAYLOAD_MISMATCH"})
        assert await post(c, start(ver="R-0", cap=9)) == (409, {"error": "PAYLOAD_MISMATCH"})
        assert await post(c, update("S", 3, "R-HOLD")) == (409, {"error": "PAYLOAD_MISMATCH"})
    run(sc)


def test_duplicate_of_pending_awaits_original():
    async def sc(c):
        await post(c, start(gap=400))
        t3 = transfer("S", 3, 1000)
        r = await asyncio.gather(post(c, t3), post(c, t3), post(c, transfer("S", 3, 7)))
        assert r[0] == r[1] and r[0][0] == 200 and r[0][1]["balance_after"] == 99000
        assert r[2] == (409, {"error": "PAYLOAD_MISMATCH"})
    run(sc)


def test_gap_timeout_then_stale():
    async def sc(c):
        await post(c, start(gap=300))
        t0 = time.monotonic()
        r = await post(c, transfer("S", 3, 1000))  # seq 2 missing: given up after 2 x gap_timeout_ms
        waited = time.monotonic() - t0
        assert r[0] == 200 and 0.55 <= waited < 1.3
        assert await post(c, transfer("S", 2, 1000)) == (409, {"error": "STALE_SEQ"})
        assert (await post(c, transfer("S", 4, 1000)))[1]["balance_after"] == 98000  # night moved on, seq 2 never counted
        # several missing seqs revealed by one arrival share one deadline
        t0 = time.monotonic()
        r = await post(c, transfer("S", 8, 1000))
        assert r[0] == 200 and time.monotonic() - t0 < 1.0
        for s in (5, 6, 7):
            assert (await post(c, transfer("S", s, 1)))[0] == 409
    run(sc)


def test_invalid_event_does_not_take_its_turn():
    async def sc(c):
        await post(c, start())
        bad = transfer("S", 2, 0)
        assert await post(c, bad) == (400, {"error": "INVALID_FIELD"})
        t0 = time.monotonic()
        assert (await post(c, transfer("S", 2, 1000)))[0] == 200
        assert time.monotonic() - t0 < 0.3
    run(sc)


# ---------------- concurrency ----------------
def test_rush_never_overdraws_and_is_order_independent():
    def one_run(seed):
        async def sc(c):
            await post(c, start(accounts=[("A-1", 10000), ("A-2", 0)]))
            evs = [transfer("S", s, 1000) for s in range(2, 32)]
            random.Random(seed).shuffle(evs)

            async def go(e, k):
                await asyncio.sleep(0.003 * k)
                return e["seq"], await post(c, e)
            return dict(await asyncio.gather(*[go(e, k) for k, e in enumerate(evs)]))
        return run(sc)
    session.sessions.clear()
    a = one_run(1)
    session.sessions.clear()
    b = one_run(2)
    assert a == b
    assert [a[s][1]["decision"] for s in range(2, 12)] == ["APPROVE"] * 10
    assert all(a[s][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"] for s in range(12, 32))
    assert all(a[s][1]["balance_after"] >= 0 for s in a)


def test_isolation_interleaved_sessions():
    async def sc(c):
        await asyncio.gather(post(c, start("S1", "R-HOLD", [("A-1", 5000), ("A-2", 0)])),
                             post(c, start("S2", "R-0", [("A-1", 9000), ("A-2", 0)])))
        r = await asyncio.gather(post(c, transfer("S1", 2, 1000)), post(c, transfer("S2", 2, 1000)),
                                 post(c, transfer("S1", 3, 1000)), post(c, transfer("S2", 3, 1000)))
        assert [x[1]["decision"] for x in r] == ["HOLD", "APPROVE", "HOLD", "APPROVE"]
        assert [x[1]["balance_after"] for x in r] == [4000, 8000, 3000, 7000]
        assert (await post(c, transfer("S1", 3, 5)))[0] == 409
        assert (await post(c, transfer("S3", 2, 5))) == (400, {"error": "UNKNOWN_SESSION"})
    run(sc)


# ---------------- ledger ----------------
def test_hold_capacity_exhaustion():
    async def sc(c):
        await post(c, start(ver="R-HOLD", cap=2))
        r = [await post(c, transfer("S", s, 1000)) for s in (2, 3, 4)]
        assert [x[1]["decision"] for x in r] == ["HOLD", "HOLD", "APPROVE"]
        assert r[2][1]["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and r[2][1]["matched_rules"] == ["R-H"]
        assert [x[1]["balance_after"] for x in r] == [99000, 98000, 97000]
        # capacity never comes back, even when an analyst resolves a hold
        await post(c, verdict("S", 5, 2, "FRAUD"))
        assert (await post(c, transfer("S", 6, 1000)))[1]["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    run(sc)


def test_freeze_then_account_frozen_money_in_still_credited():
    async def sc(c):
        await post(c, start(ver="R-FREEZE"))
        a = await post(c, transfer("S", 2, 1000))
        assert a[1]["decision"] == "DECLINE" and a[1]["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert a[1]["balance_after"] == 100000 and a[1]["matched_rules"] == ["R-F"]
        b = await post(c, transfer("S", 3, 1000))
        assert b[1]["reason_codes"] == ["ACCOUNT_FROZEN"] and b[1]["matched_rules"] == [] and b[1]["actions"] == []
        assert (await post(c, salary("S", 4, 500)))[1]["balance_after"] == 100500
        other = await post(c, transfer("S", 5, 1000, acc="A-2"))
        assert other[1]["actions"] == [{"type": "FREEZE", "account_id": "A-2"}]
    run(sc)


def test_insufficient_funds_has_no_rules_or_facts():
    async def sc(c):
        await post(c, start(ver="R-1"))
        r = await post(c, transfer("S", 2, 999999))
        assert r[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"] and r[1]["facts"] == {} and r[1]["balance_after"] == 100000
    run(sc)


def test_verdict_fraud_releases_legit_captures_and_confirmed_fraud():
    async def sc(c):
        await post(c, start(ver="R-HOLD"))
        assert (await post(c, transfer("S", 2, 1000, cp="X-7")))[1]["balance_after"] == 99000   # held
        assert (await post(c, transfer("S", 3, 2000, rail="INTERNAL", cp="A-2")))[1]["balance_after"] == 97000  # held
        assert (await post(c, verdict("S", 4, 2, "FRAUD")))[1] == session.ack()
        assert (await post(c, salary("S", 5, 1)))[1]["balance_after"] == 98001  # 1000 released
        assert (await post(c, salary("S", 6, 1, acc="A-2")))[1]["balance_after"] == 5001  # nothing to A-2 yet
        assert (await post(c, verdict("S", 7, 3, "LEGIT")))[0] == 200
        assert (await post(c, salary("S", 8, 1, acc="A-2")))[1]["balance_after"] == 7002  # captured + credited
        assert (await post(c, salary("S", 9, 1)))[1]["balance_after"] == 98002           # A-1 unchanged by capture
        # resolved / repeated / not-a-hold / future / unknown refs: no money effect
        for seq, ref, v in [(10, 2, "LEGIT"), (11, 3, "FRAUD"), (12, 9, "FRAUD"), (13, 99, "LEGIT"), (14, 1, "FRAUD")]:
            assert (await post(c, verdict("S", seq, ref, v)))[1] == session.ack()
        assert (await post(c, salary("S", 15, 1)))[1]["balance_after"] == 98003
    run(sc)


def test_confirmed_fraud_payee_from_fraud_verdict():
    async def sc(c):
        await post(c, start())
        await post(c, transfer("S", 2, 1000, cp="X-BAD"))        # approved under R-0
        await post(c, update("S", 3, "R-CF"))
        pre = await post(c, transfer("S", 4, 1000, cp="X-BAD"))
        assert pre[1]["decision"] == "APPROVE" and pre[1]["facts"] == {"counterparty.confirmed_fraud": False}
        await post(c, verdict("S", 5, 2, "FRAUD"))               # verdict on an APPROVED transfer still counts
        r = await post(c, transfer("S", 6, 1000, cp="X-BAD"))
        assert r[1]["decision"] == "DECLINE" and r[1]["matched_rules"] == ["R-CF"]
        assert r[1]["facts"] == {"counterparty.confirmed_fraud": True}
        assert (await post(c, transfer("S", 7, 1000, cp="X-OK")))[1]["decision"] == "APPROVE"
    run(sc)


def test_internal_transfer_credits_receiver_immediately():
    async def sc(c):
        await post(c, start())
        assert (await post(c, transfer("S", 2, 3000, rail="INTERNAL", cp="A-2")))[1]["balance_after"] == 97000
        assert (await post(c, salary("S", 3, 1, acc="A-2")))[1]["balance_after"] == 8001
    run(sc)


def test_explanation_and_money_in_shape():
    async def sc(c):
        await post(c, start(ver="R-HOLD"))
        h = (await post(c, transfer("S", 2)))[1]
        assert h["explanation"].startswith("HOLD by R-H (MULE_ACTIVITY)") and h["facts"] == {}
        m = (await post(c, salary("S", 3, 50)))[1]
        assert m == {**m, "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                     "facts": {}, "balance_after": 99050} and isinstance(m["explanation"], str)
    run(sc)


# ---------------- validation ----------------
def _del(d, path):
    *ks, last = path.split(".")
    for k in ks:
        d = d[k]
    del d[last]


def _set(d, path, v):
    *ks, last = path.split(".")
    for k in ks:
        d = d[k]
    d[last] = v


MALFORMED = [b"not json", b"[1,2]", b'"x"', b"", b"null", b'{"a": NaN}']
MUTATIONS = [  # (builder, [(op, path, value)], expected error)
    (lambda: transfer("S", 2), [("del", "session_id", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("set", "seq", None)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "ts", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "received_at", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "amount", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("set", "amount", None)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "customer", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "customer.home_geo", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "counterparty.first_seen", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "counterparty.bank", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("del", "device_id", 0)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("set", "rail", None)], "MISSING_FIELD"),
    (lambda: transfer("S", 2), [("set", "type", "FOO")], "UNKNOWN_TYPE"),
    (lambda: transfer("S", 2), [("set", "type", 5)], "UNKNOWN_TYPE"),
    (lambda: transfer("NOPE", 2), [], "UNKNOWN_SESSION"),
    (lambda: transfer("S", 2), [("set", "amount", 0)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "amount", -5)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "amount", 10.5)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "amount", 10.0)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "amount", "100")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "amount", True)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "seq", 0)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "seq", True)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "seq", 2.0)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "seq", "2")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "rail", "SWIFT")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "rail", "npsb")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "ts", "2026-12-10 23:00:00+06:00")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "ts", "2026-13-10T23:00:00+06:00")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "ts", "2026-12-10T23:00:00Z")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "ts", 1765400000)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "received_at", "yesterday")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "customer.segment", "VIP")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "customer.age_band", "99")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "customer.avg_monthly_out", -1)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "customer.account_age_days", "5")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "customer", "C-1")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "counterparty.first_seen", "2026-02-30")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "counterparty.first_seen", "10/12/2026")], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "memo", 5)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "geo", 7)], "INVALID_FIELD"),
    (lambda: transfer("S", 2), [("set", "session_id", 7)], "INVALID_FIELD"),
    (lambda: transfer("S", 2, acc="A-404"), [], "UNKNOWN_ACCOUNT"),
    (lambda: transfer("S", 2, rail="INTERNAL", cp="A-404"), [], "UNKNOWN_ACCOUNT"),
    (lambda: transfer("S", 2, rail="INTERNAL", cp="X-1"), [], "UNKNOWN_ACCOUNT"),
    (lambda: salary("S", 2, acc="A-404"), [], "UNKNOWN_ACCOUNT"),
    (lambda: env_("S", 2, "LOGIN", customer=CUST, device_id="D", geo="G", success="yes"), [], "INVALID_FIELD"),
    (lambda: env_("S", 2, "LOGIN", customer=CUST, device_id="D", geo="G"), [], "MISSING_FIELD"),
    (lambda: env_("S", 2, "CARD_TXN", customer=CUST, account_id="A-1", amount=5, card_id="K", entry_mode="TAP",
                  merchant={"id": "M", "category": "G", "country": "BD"}), [], "INVALID_FIELD"),
    (lambda: env_("S", 2, "CARD_TXN", customer=CUST, account_id="A-1", amount=5, card_id="K", entry_mode="POS",
                  merchant={"id": "M", "category": "G"}), [], "MISSING_FIELD"),
    (lambda: verdict("S", 2, 1, "MAYBE"), [], "INVALID_FIELD"),
    (lambda: verdict("S", 2, 0, "FRAUD"), [], "INVALID_FIELD"),
    (lambda: verdict("S", 2, 1.5, "FRAUD"), [], "INVALID_FIELD"),
    (lambda: env_("S", 2, "ANALYST_VERDICT", verdict="FRAUD"), [], "MISSING_FIELD"),
    (lambda: env_("S", 2, "RULES_UPDATE"), [], "MISSING_FIELD"),
    (lambda: env_("S", 2, "RULES_UPDATE", rules=[1]), [], "INVALID_FIELD"),
    (lambda: env_("S", 2, "SIM_SWAP"), [], "MISSING_FIELD"),
    (lambda: start("S2"), [("del", "config.accounts", 0)], "MISSING_FIELD"),
    (lambda: start("S2"), [("del", "config.rules", 0)], "MISSING_FIELD"),
    (lambda: start("S2"), [("set", "config.gap_timeout_ms", "1500")], "INVALID_FIELD"),
    (lambda: start("S2"), [("set", "config.hold_capacity_per_hour", 2.5)], "INVALID_FIELD"),
    (lambda: start("S2"), [("set", "config.night_start", "tonight")], "INVALID_FIELD"),
    (lambda: start("S2"), [("set", "config.accounts", {"a": 1})], "INVALID_FIELD"),
    (lambda: start("S2"), [("del", "config.accounts.0.balance", 0)], "MISSING_FIELD"),
    (lambda: start("S2"), [("set", "config.accounts.0.balance", "5")], "INVALID_FIELD"),
    (lambda: start("S2"), [("set", "config.rules", "x")], "INVALID_FIELD"),
    (lambda: start("S2"), [("set", "seq", 2)], "INVALID_FIELD"),
]


def _apply(e, ops):
    for op, path, v in ops:
        if ".0." in path:  # first account of the config
            a, b = path.split(".0.")
            e = e
            tgt = e
            for k in a.split("."):
                tgt = tgt[k]
            (tgt[0].pop(b) if op == "del" else tgt[0].__setitem__(b, v))
        elif op == "del":
            _del(e, path)
        else:
            _set(e, path, v)
    return e


def test_validation_codes():
    async def sc(c):
        await post(c, start())
        for body in MALFORMED:
            assert await post(c, body) == (400, {"error": "MALFORMED_JSON"}), body
        for build, ops, code in MUTATIONS:
            e = _apply(build(), ops)
            assert await post(c, e) == (400, {"error": code}), (ops, code)
        assert "S2" not in session.sessions and set(session.sessions["S"].stored) == {1}
        # allowed variations
        t = transfer("S", 2)
        t["counterparty"]["first_seen"] = "2026-12-01"
        t["memo"] = None
        t["unknown_extra"] = {"x": 1}
        assert (await post(c, t))[0] == 200
        t = transfer("S", 3)
        t["memo"] = "টাকা"
        assert (await post(c, t))[0] == 200
    run(sc)


# ---------------- journal replay ----------------
def test_journal_replay_gives_identical_answers(monkeypatch):
    sent = []

    async def phase1(c):
        evs = [start(ver="R-HOLD", cap=1, gap=200), transfer("S", 2, 1000), update("S", 3, "R-HOLD"),
               transfer("S", 4, 1000, rail="INTERNAL", cp="A-2"), transfer("S", 6, 1000),  # seq 5 given up
               verdict("S", 7, 2, "LEGIT"), update("S", 8, "R-FREEZE"), transfer("S", 9, 1000),
               transfer("S", 10, 1000)]
        for e in evs:
            sent.append((e, await post(c, e)))
        late = transfer("S", 5, 1000)
        sent.append((late, await post(c, late)))
        assert sent[-1][1] == (409, {"error": "STALE_SEQ"})

    run(phase1)
    assert [r[1]["decision"] for _, r in sent[1:2]] == ["HOLD"]
    session.sessions.clear()  # simulated restart: the process forgets everything
    journal.close()

    async def boom(rs):
        raise AssertionError("replay must not recompile")
    monkeypatch.setattr(compiler, "compile_ruleset", boom)
    session.restore()
    assert set(session.sessions) == {"S"}

    async def phase2(c):
        for e, r in sent:
            assert await post(c, e) == r, e["seq"]
        assert (await post(c, transfer("S", 2, 5)))[0] == 409
        nxt = await post(c, salary("S", 11, 1))
        assert nxt[0] == 200 and nxt[1]["balance_after"] == sent[-2][1][1]["balance_after"] + 1
        assert (await post(c, transfer("S", 12, 1000)))[1]["reason_codes"] == ["ACCOUNT_FROZEN"]
    run(phase2)


def test_combine_strictest_wins_reasons_only_from_winning_decision():
    # Organizer clarification (10 Dec): DECLINE > HOLD > APPROVE; reason_codes only from rules with the winning decision.
    def r(dec, reason):
        return {"then": {"decision": dec, "reason": reason, "freeze": False}}
    hold_mule, decl_ato, appr = r("HOLD", "MULE_ACTIVITY"), r("DECLINE", "ACCOUNT_TAKEOVER"), r("APPROVE", "NONE")
    assert session.combine([hold_mule, decl_ato, hold_mule, appr], APPROVE) == ("DECLINE", ["ACCOUNT_TAKEOVER"])
    assert session.combine([appr, hold_mule], APPROVE) == ("HOLD", ["MULE_ACTIVITY"])
    assert session.combine([hold_mule, r("DECLINE", "NONE")], APPROVE) == ("DECLINE", ["NONE"])
    assert session.combine([r("APPROVE", "SCAM"), r("APPROVE", "NONE")], APPROVE) == ("APPROVE", ["SCAM"])
    assert session.combine([r("HOLD", "SCAM"), r("HOLD", "MULE_ACTIVITY"), r("HOLD", "SCAM")], APPROVE) == \
        ("HOLD", ["SCAM", "MULE_ACTIVITY"])


def test_pending_duplicate_with_other_received_at_is_not_a_mismatch():
    async def sc(c):
        await post(c, start(gap=400))
        t3 = transfer("S", 3, 1000)
        late = dict(t3, received_at="2026-12-10T23:59:59+06:00")
        r = await asyncio.gather(post(c, t3), post(c, late))
        assert r[0] == r[1] and r[0][0] == 200
    run(sc)
