import json
import pathlib
from datetime import datetime, timedelta, timezone

from app.facts import (BUILTINS, EVENT_FIELDS, FEATURES, KNOWN, MISSING, compute_fact, eval_condition,
                       event_value, facts_read, parse_ts)

BASE = datetime(2026, 12, 10, 23, 0, 0, tzinfo=timezone(timedelta(hours=6)))
CUST = {"id": "C-1", "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


def iso(mins=0, secs=0):
    return (BASE + timedelta(minutes=mins, seconds=secs)).isoformat()


def ev(typ, mins=0, secs=0, **kw):
    e = {"type": typ, "ts": iso(mins, secs), "customer": dict(CUST)}
    if typ in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
        e["account_id"] = "A-1"
    e.update(kw)
    return e


def leaf(f, op, v=None):
    return eval_condition({"fact": "x", "op": op, "value": v}, lambda n: f)


# ---------------------------------------------------------------- operators
def test_eq_neq_types():
    assert leaf(5, "eq", 5) and not leaf(5, "neq", 5) and leaf(5, "neq", 6)
    assert not leaf(True, "eq", 1) and not leaf(1, "eq", True)
    assert not leaf(True, "neq", 1) and not leaf(0, "neq", False)  # wrong type: false even for neq
    assert not leaf(False, "eq", 0)
    assert leaf(True, "eq", True) and leaf(False, "neq", True)
    assert not leaf("7000", "eq", 7000) and not leaf("7000", "neq", 7000)
    assert leaf("Cash", "eq", "Cash") and not leaf("Cash", "eq", "cash") and not leaf("Cash ", "eq", "Cash")
    assert leaf("Cash", "neq", "cash")
    assert leaf(2 ** 40, "eq", 2 ** 40)


def test_ordering():
    assert leaf(5, "gt", 4) and not leaf(5, "gt", 5)
    assert leaf(5, "gte", 5) and leaf(5, "lt", 6) and not leaf(5, "lt", 5) and leaf(5, "lte", 5)
    assert leaf(2 ** 40, "gt", 2 ** 33)
    assert not leaf(True, "gte", 1) and not leaf(True, "lte", 1)
    assert not leaf(5, "gte", True) and not leaf("5", "gte", 4) and not leaf(5, "gte", "4")
    assert not leaf(5, "gt", None)


def test_in_not_in():
    assert leaf("a", "in", ["b", "a"]) and not leaf("a", "not_in", ["b", "a"])
    assert leaf(1, "in", [1]) and not leaf(True, "in", [1]) and not leaf(1, "in", [True])
    assert leaf(True, "not_in", [1]) and leaf(1, "not_in", [True, "1"])
    assert not leaf("a", "in", []) and leaf("a", "not_in", [])
    assert not leaf("a", "in", "a") and not leaf("a", "not_in", "a")
    assert leaf(0, "not_in", [False])


def test_contains_any():
    assert leaf("Urgent Payment", "contains_any", ["urgent"])
    assert leaf("abc", "contains_any", [""])
    assert leaf("", "contains_any", [""])
    assert not leaf("abc", "contains_any", [])
    assert not leaf(5, "contains_any", ["5"])
    assert not leaf("abc", "contains_any", "abc")
    assert leaf("abc", "contains_any", [1, None, "B"])  # non-strings ignored
    assert not leaf("abc", "contains_any", [1, "z"])
    composed, decomposed = "café", "café"
    assert leaf(composed, "contains_any", [decomposed]) and leaf(decomposed, "contains_any", [composed])
    assert leaf("CAFÉ", "contains_any", [decomposed])
    assert leaf("জরুরি টাকা পাঠান", "contains_any", ["টাকা"])
    assert not leaf("জরুরি", "contains_any", ["টাকা"])


def test_missing_semantics():
    for op, v in [("eq", 1), ("neq", 1), ("gt", 1), ("gte", 1), ("lt", 1), ("lte", 1), ("in", [1]),
                  ("not_in", [1]), ("contains_any", ["a"]), ("bogus", 1)]:
        assert not leaf(MISSING, op, v) and not leaf(None, op, v)
    assert leaf(MISSING, "is_missing") and leaf(None, "is_missing", 99)
    assert not leaf("", "is_missing") and not leaf(0, "is_missing") and not leaf(False, "is_missing")
    assert not leaf(5, "bogus", 5)
    assert eval_condition({"not": {"fact": "x", "op": "neq", "value": 1}}, lambda n: MISSING)


def test_groups_and_robustness():
    t, f = {"fact": "a", "op": "eq", "value": 1}, {"fact": "a", "op": "eq", "value": 2}
    look = lambda n: 1
    assert eval_condition({"all": []}, look) and not eval_condition({"any": []}, look)
    assert eval_condition({"all": [t, {"any": [f, t]}]}, look)
    assert not eval_condition({"all": [t, f]}, look)
    assert eval_condition({"not": f}, look) and not eval_condition({"not": t}, look)
    assert not eval_condition({}, look) and not eval_condition(None, look) and not eval_condition({"fact": "a"}, look)

    def boom(n):
        raise RuntimeError

    assert not eval_condition(t, boom)


# ---------------------------------------------------------------- event fields
def test_event_value():
    e = {"amount": 5, "memo": None, "customer": {"id": "C-1"}, "success": False, "x": 1}
    assert event_value(e, "event.amount") == 5
    assert event_value(e, "event.memo") is MISSING
    assert event_value(e, "event.rail") is MISSING
    assert event_value(e, "event.customer.id") == "C-1"
    assert event_value(e, "event.customer.segment") is MISSING
    assert event_value(e, "event.success") is False
    assert event_value({"memo": ""}, "event.memo") == ""
    assert event_value(e, "event.x") is MISSING and event_value(e, "amount") is MISSING
    assert event_value({"amount": 3}, "event.amount.foo") is MISSING
    assert len(EVENT_FIELDS) == 36 and "event.ref_seq" in EVENT_FIELDS


def test_registry():
    assert len(BUILTINS) == 8
    assert KNOWN == EVENT_FIELDS | BUILTINS | FEATURES.keys()
    for k in ("f.out_count_10m", "f.out_count_30m", "f.failed_logins_20m", "f.failed_logins_60m",
              "f.out_sum_15m", "f.out_sum_90m"):
        assert k in FEATURES
    for k in ("f.out_count_5m", "f.failed_logins_10m", "f.out_sum_45m"):
        assert k not in FEATURES
    assert FEATURES["f.payers_60m"]["cur"] is False and FEATURES["f.senders_to_cp_60m"]["cur"] is True
    assert FEATURES["f.out_sum_30m"]["cur"] is False and FEATURES["f.out_sum_30m_inc"]["cur"] is True


def test_facts_read():
    r1 = {"when": {"all": [{"fact": "event.amount", "op": "gt", "value": 1},
                           {"not": {"fact": "f.out_count_10m", "op": "gt", "value": 1}},
                           {"fact": "f.bogus", "op": "gt", "value": 1}]}}
    r2 = {"when": {"any": [{"fact": "counterparty.is_new", "op": "eq", "value": True},
                           {"fact": "f.out_count_10m", "op": "gt", "value": 1},
                           {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 1}]}}
    assert facts_read([r1, r2]) == ["f.out_count_10m", "counterparty.is_new", "f.mins_since_sim_swap"]
    assert facts_read([]) == []


# ---------------------------------------------------------------- features
def cf(name, event, history=(), **kw):
    return compute_fact(name, event, list(history), kw.get("balance"), kw.get("cf", set()))


def test_window_boundaries():
    cur = ev("TRANSFER", 100, counterparty={"account_id": "X-1", "first_seen": None})
    # exactly W minutes earlier counts, W minutes + 1 second does not, same instant counts
    for name, W in [("f.out_count_10m", 10), ("f.out_count_15m", 15), ("f.out_count_20m", 20),
                    ("f.out_count_25m", 25), ("f.out_count_30m", 30), ("f.out_cnt_60m", 60)]:
        assert cf(name, cur, [ev("BILL_PAY", 100 - W)]) == 1, name
        assert cf(name, cur, [ev("BILL_PAY", 100 - W, secs=-1)]) == 0, name
        assert cf(name, cur, [ev("CARD_TXN", 100)]) == 1, name
    assert cf("f.out_count_10m", cur, [ev("SIM_SWAP", 95), ev("LOGIN", 95)]) == 0
    other = ev("BILL_PAY", 95, account_id="A-2")
    assert cf("f.out_count_10m", cur, [other]) == 0


def test_out_counts_and_sums():
    cur = ev("TRANSFER", 100, amount=50, counterparty={"account_id": "X-1", "first_seen": None})
    h = [ev("TRANSFER", 99, amount=10), ev("MFS_CASHOUT", 98, amount=20), ev("CARD_TXN", 97, amount=30),
         ev("BILL_PAY", 96, amount=40), ev("TRANSFER", 5, amount=1000)]
    assert cf("f.out_count_10m", cur, h) == 4
    assert cf("f.out_sum_15m", cur, h) == 100
    assert cf("f.out_sum_30m", cur, h) == 100 and cf("f.out_sum_30m_inc", cur, h) == 150
    assert cf("f.out_sum_60m", cur, h) == 100 and cf("f.out_sum_90m", cur, h) == 100
    assert cf("f.out_sum_90m", cur, h + [ev("BILL_PAY", 50, amount=7)]) == 107
    assert cf("f.out_sum_15m", cur, []) == 0 and cf("f.out_sum_30m_inc", cur, []) == 50
    assert cf("f.out_sum_15m", cur, [ev("BILL_PAY", 99)]) == 0  # no amount: skipped
    # cur must be the right type for inc
    cur2 = ev("LOGIN", 100)
    assert cf("f.out_sum_30m_inc", cur2, h) is MISSING  # no account on a LOGIN


def test_new_payee_sum():
    cur = ev("TRANSFER", 100, amount=5, counterparty={"account_id": "X-1", "first_seen": None})
    h = [ev("TRANSFER", 90, amount=10, counterparty={"account_id": "X-2", "first_seen": None}),
         ev("TRANSFER", 91, amount=20, counterparty={"account_id": "X-2"}),
         ev("TRANSFER", 92, amount=40, counterparty={"account_id": "X-2", "first_seen": "2026-12-01"}),
         ev("TRANSFER", 10, secs=-1, amount=80, counterparty={"account_id": "X-2", "first_seen": None})]
    assert cf("f.out_new_sum_90m", cur, h) == 30
    h2 = [ev("TRANSFER", 10, amount=80, counterparty={"account_id": "X-2", "first_seen": None})]
    assert cf("f.out_new_sum_90m", cur, h2) == 80  # exactly 90 min before
    assert cf("f.out_new_sum_90m", cur, []) == 0


def test_cust_amt_60m():
    cur = ev("TRANSFER", 100, amount=999)
    h = [ev("TRANSFER", 90, amount=10), ev("LOGIN", 91, device_id="D", success=True),
         ev("LOGIN", 92, amount=5), ev("MFS_CASHOUT", 93, amount=700),
         ev("TRANSFER", 90, customer={"id": "C-2"}, amount=1000)]
    assert cf("f.cust_amt_60m", cur, h) == 15
    assert cf("f.cust_amt_60m", cur, []) == 0
    assert cf("f.cust_amt_60m", ev("TRANSFER", 40, amount=1), [ev("TRANSFER", -20, amount=3)]) == 3
    assert cf("f.cust_amt_60m", ev("TRANSFER", 40, amount=1), [ev("TRANSFER", -20, secs=-1, amount=3)]) == 0


def test_card_features():
    cur = ev("CARD_TXN", 200, amount=500, card_id="K-1")
    h = [ev("CARD_TXN", 199, amount=50, card_id="K-1"), ev("CARD_TXN", 198, amount=100, card_id="K-1"),
         ev("CARD_TXN", 197, amount=101, card_id="K-1"), ev("CARD_TXN", 196, amount=70, card_id="K-2"),
         ev("CARD_TXN", 80, amount=9000, card_id="K-1"), ev("CARD_TXN", 170, amount=300, card_id="K-1"),
         ev("TRANSFER", 199, amount=5000, device_id="D")]
    assert cf("f.card_cnt_5m", cur, h) == 3
    assert cf("f.card_count_10m", cur, h) == 3
    assert cf("f.card_txn_15m", cur, h) == 3
    assert cf("f.card_30m", cur, h) == 4
    assert cf("f.small_card_10m", cur, h) == 2
    assert cf("f.card_max_30m", cur, h) == 300
    assert cf("f.card_max_120m", cur, h) == 9000
    assert cf("f.card_max_120m", cur, h[:1]) == 500  # cur counts
    assert cf("f.card_max_30m", cur, []) is MISSING and cf("f.card_max_120m", cur, []) == 500
    assert cf("f.card_cnt_5m", ev("CARD_TXN", 200, card_id="K-1"), [ev("CARD_TXN", 195, card_id="K-1")]) == 1
    assert cf("f.card_cnt_5m", ev("CARD_TXN", 200, card_id="K-1"), [ev("CARD_TXN", 195, secs=-1, card_id="K-1")]) == 0
    # no card on the current event -> missing
    assert cf("f.card_30m", ev("TRANSFER", 200, device_id="D"), h) is MISSING
    assert cf("f.card_max_120m", ev("TRANSFER", 200), h) is MISSING
    assert cf("f.card_max_30m", cur, [ev("CARD_TXN", 199, card_id="K-1")]) is MISSING  # past event has no amount


def test_cash_and_agents():
    cur = ev("MFS_CASHOUT", 100, amount=10, agent_id="G-1", device_id="D")
    h = [ev("MFS_CASHOUT", 99, amount=300, agent_id="G-2"), ev("MFS_CASHOUT", 60, amount=500, agent_id="G-3"),
         ev("MFS_CASHOUT", 10, amount=900, agent_id="G-4"), ev("MFS_CASHOUT", 95, amount=7, agent_id="G-2"),
         ev("MFS_CASHOUT", 98, amount=8, agent_id=7), ev("MFS_CASHOUT", 97, amount=8, agent_id="7"),
         ev("MFS_CASHOUT", 96, amount=8, agent_id=True), ev("MFS_CASHOUT", 94, amount=8, agent_id=1),
         ev("MFS_CASHOUT", 93, amount=8)]
    assert cf("f.cashouts_10m", cur, h) == 7  # 99..93
    # exact distinct: G-1(cur), G-2, G-3, G-4, 7, "7", True, 1  -> 8
    assert cf("f.agents_90m", cur, h) == 8
    assert cf("f.agents_90m", cur, []) == 1
    assert cf("f.agents_90m", ev("MFS_CASHOUT", 100), []) == 0  # cur without agent
    h1 = [ev("MFS_CASHOUT", 10, agent_id="G-4"), ev("MFS_CASHOUT", 9, secs=-1, agent_id="G-5")]
    assert cf("f.agents_90m", cur, h1) == 2  # cur + the one exactly 90 minutes earlier
    assert cf("f.cash_max_45m", cur, h) == 500  # the 500 is 40 min before
    assert cf("f.cash_max_45m", cur, [ev("MFS_CASHOUT", 55, amount=1), ev("MFS_CASHOUT", 54, amount=2)]) == 1
    assert cf("f.cash_max_45m", cur, []) is MISSING
    # customer key: other account of same customer counts
    h2 = [ev("MFS_CASHOUT", 39, account_id="A-9"), ev("MFS_CASHOUT", 40, account_id="A-9"),
          ev("MFS_CASHOUT", 99, customer={"id": "C-2"})]
    assert cf("f.cash_count_60m", cur, h2) == 1
    assert cf("f.cashouts_10m", cur, [ev("MFS_CASHOUT", 99, account_id="A-9")]) == 0
    assert cf("f.cash_count_60m", cur, [ev("MFS_CASHOUT", 40)]) == 1 and cf("f.cash_count_60m", cur, []) == 0


def test_bills():
    cur = ev("BILL_PAY", 100)
    assert cf("f.bills_20m", cur, [ev("BILL_PAY", 80), ev("BILL_PAY", 80, secs=-1), ev("TRANSFER", 99)]) == 1
    assert cf("f.bills_20m", cur, []) == 0


def test_payee_features():
    cp = {"account_id": "X-9", "first_seen": None}
    cur = ev("TRANSFER", 100, account_id="A-1", amount=5, counterparty=cp)
    h = [ev("TRANSFER", 99, account_id="A-2", counterparty=cp), ev("TRANSFER", 98, account_id="A-2", counterparty=cp),
         ev("TRANSFER", 97, account_id="A-3", counterparty=cp), ev("TRANSFER", 96, account_id="A-1", counterparty=cp),
         ev("TRANSFER", 95, account_id="A-4", counterparty={"account_id": "X-8"}),
         ev("TRANSFER", 90, account_id="A-5", counterparty=cp),
         ev("TRANSFER", 70, account_id="A-6", counterparty=cp), ev("TRANSFER", 40, account_id="A-7", counterparty=cp),
         ev("TRANSFER", 39, account_id="A-8", counterparty=cp), ev("MFS_CASHOUT", 99, account_id="A-10")]
    assert cf("f.payers_60m", cur, h) == 6       # A-2 A-3 A-1 A-5 A-6 A-7 (cur excluded; A-1 is in past)
    assert cf("f.senders_to_cp_60m", cur, h) == 6  # cur's A-1 already present
    assert cf("f.senders_15m", cur, h) == 4        # A-1 (cur and past), A-2, A-3, A-5
    assert cf("f.cp_senders_30m", cur, h) == 5  # + A-6 at exactly 30 min
    cur2 = ev("TRANSFER", 100, account_id="A-99", counterparty=cp)
    assert cf("f.payers_60m", cur2, h) == 6 and cf("f.senders_to_cp_60m", cur2, h) == 7
    assert cf("f.senders_15m", cur2, h) == 5 and cf("f.cp_senders_30m", cur2, h) == 6
    assert cf("f.senders_to_cp_60m", cur2, []) == 1 and cf("f.payers_60m", cur2, []) == 0
    # window edges
    edge = [ev("TRANSFER", 85, account_id="A-2", counterparty=cp), ev("TRANSFER", 70, account_id="A-3", counterparty=cp),
            ev("TRANSFER", 40, account_id="A-4", counterparty=cp)]
    assert cf("f.senders_15m", cur2, edge) == 2 and cf("f.cp_senders_30m", cur2, edge) == 3
    assert cf("f.payers_60m", cur2, edge) == 3 and cf("f.payers_60m", cur2, [ev("TRANSFER", 40, secs=-1, account_id="A-4", counterparty=cp)]) == 0
    # current without payee: missing
    assert cf("f.payers_60m", ev("MFS_CASHOUT", 100), h) is MISSING
    assert cf("f.cp_senders_30m", ev("CARD_TXN", 100, card_id="K"), h) is MISSING
    # sender account ids of different types differ
    mixed = [ev("TRANSFER", 99, account_id=1, counterparty=cp), ev("TRANSFER", 99, account_id="1", counterparty=cp)]
    assert cf("f.payers_60m", cur2, mixed) == 2


def test_device_features():
    cur = ev("TRANSFER", 100, device_id="D-1", amount=5)
    h = [ev("TRANSFER", 99, device_id="D-1", amount=10000), ev("MFS_CASHOUT", 98, device_id="D-1", amount=9999),
         ev("TRANSFER", 97, device_id="D-1", amount=20000, customer={"id": "C-2"}),
         ev("TRANSFER", 96, device_id="D-2", amount=50000), ev("TRANSFER", 40, device_id="D-1", amount=10001),
         ev("TRANSFER", 39, device_id="D-1", amount=10001),
         ev("LOGIN", 95, device_id="D-1", success=False), ev("LOGIN", 94, device_id="D-1", success=True),
         ev("LOGIN", 70, device_id="D-1", success=False, customer={"id": "C-3"}),
         ev("LOGIN", 71, device_id="D-1", success=False), ev("LOGIN", 69, device_id="D-1", success="false")]
    assert cf("f.dev_big_60m", cur, h) == 3
    assert cf("f.dev_fail_30m", cur, h) == 3  # 95, 71, and 70 (exactly 30 min; key is the device, not the customer)
    assert cf("f.dev_people_60m", cur, h) == 3  # C-1, C-2, C-3
    assert cf("f.dev_big_60m", cur, []) == 0 and cf("f.dev_people_60m", cur, []) == 0
    assert cf("f.dev_fail_30m", ev("LOGIN", 100, device_id="D-1"), [ev("LOGIN", 70, device_id="D-1", success=False)]) == 1
    assert cf("f.dev_fail_30m", ev("LOGIN", 100, device_id="D-1"),
              [ev("LOGIN", 70, secs=-1, device_id="D-1", success=False)]) == 0
    # no device on current (CARD_TXN) -> missing
    nodev = ev("CARD_TXN", 100, card_id="K")
    for n in ("f.dev_big_60m", "f.dev_fail_30m", "f.dev_people_60m"):
        assert cf(n, nodev, h) is MISSING
    # devices_60m: distinct device_id of customer logins, cur excluded
    cu = ev("LOGIN", 100, device_id="D-9", success=True)
    hl = [ev("LOGIN", 90, device_id="D-1"), ev("LOGIN", 80, device_id="D-1"), ev("LOGIN", 70, device_id="D-2"),
          ev("LOGIN", 40, device_id="D-3"), ev("LOGIN", 39, device_id="D-4"), ev("TRANSFER", 90, device_id="D-5"),
          ev("LOGIN", 85, device_id="D-6", customer={"id": "C-2"})]
    assert cf("f.devices_60m", cu, hl) == 3
    assert cf("f.devices_60m", cu, []) == 0


def test_failed_logins():
    cur = ev("LOGIN", 100, device_id="D", success=False)
    h = [ev("LOGIN", 99, success=False), ev("LOGIN", 98, success=True), ev("LOGIN", 97, customer={"id": "C-2"}, success=False),
         ev("LOGIN", 80, success=False), ev("LOGIN", 75, success=False), ev("LOGIN", 70, success=False),
         ev("LOGIN", 55, success=False), ev("LOGIN", 40, success=False), ev("LOGIN", 39, success=False)]
    assert cf("f.failed_25m", cur, h) == 3
    assert cf("f.failed_logins_20m", cur, h) == 2
    assert cf("f.failed_logins_30m", cur, h) == 4
    assert cf("f.failed_logins_45m", cur, h) == 5
    assert cf("f.failed_logins_60m", cur, h) == 6
    assert cf("f.failed_logins_60m", cur, []) == 0
    one = lambda m, s=0: [ev("LOGIN", m, secs=s, success=False)]
    for name, W in [("f.failed_25m", 25), ("f.failed_logins_20m", 20), ("f.failed_logins_30m", 30),
                    ("f.failed_logins_45m", 45), ("f.failed_logins_60m", 60)]:
        assert cf(name, cur, one(100 - W)) == 1 and cf(name, cur, one(100 - W, -1)) == 0
    # customer key from the event itself even for non-login current events
    assert cf("f.failed_logins_20m", ev("TRANSFER", 100), h) == 2


def test_since_features():
    cur = ev("TRANSFER", 100, amount=1)
    h = [ev("SIM_SWAP", 10), ev("SIM_SWAP", 84, secs=30), ev("SIM_SWAP", 5, customer={"id": "C-2"}),
         ev("DEVICE_CHANGE", 50, new_device_id="D-new"), ev("DEVICE_CHANGE", 90, new_device_id="D-newer"),
         ev("PASSWORD_RESET", 70, method="SMS_OTP"), ev("PASSWORD_RESET", 99, secs=1),
         ev("LOGIN", 60, success=True), ev("LOGIN", 70, success=False), ev("LOGIN", 80, success=True, customer={"id": "C-2"}),
         ev("LOGIN", 95, success=False, secs=5), ev("LOGIN", 96, success="true"),
         ev("MFS_CASHOUT", 40, amount=1), ev("BILL_PAY", 97, amount=1, account_id="A-2"), ev("CARD_TXN", 92, amount=1)]
    assert cf("f.mins_since_sim_swap", cur, h) == 15      # 15m30s -> 15
    assert cf("f.mins_since_device_change", cur, h) == 10
    assert cf("f.mins_since_reset", cur, h) == 0          # 59s -> 0
    assert cf("f.mins_since_login", cur, h) == 40
    assert cf("f.mins_since_fail", cur, h) == 4           # 4m55s
    assert cf("f.mins_since_out", cur, h) == 8
    assert cf("f.mins_since_out", cur, [ev("TRANSFER", 100)]) == 0
    assert cf("f.mins_since_out", ev("LOGIN", 100), h) is MISSING  # no account on the current event
    for n in ("f.mins_since_sim_swap", "f.mins_since_device_change", "f.mins_since_reset", "f.mins_since_login",
              "f.mins_since_fail", "f.mins_since_out"):
        assert cf(n, cur, []) is MISSING
    assert cf("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", 0)]) == 100  # no window on "since"
    assert cf("f.mins_since_sim_swap", ev("SIM_SWAP", 100), [ev("SIM_SWAP", 99, secs=1)]) == 0


def test_last_features():
    cur = ev("TRANSFER", 100, amount=1)
    h = [ev("TRANSFER", 10, memo="old"), ev("TRANSFER", 20, memo="new"), ev("MFS_CASHOUT", 30, memo="cash"),
         ev("TRANSFER", 5, account_id="A-2", memo="other"), ev("TRANSFER", 6, account_id="A-2", memo="other")]
    assert cf("f.last_memo", cur, h) == "new"
    assert cf("f.last_out_memo", cur, h) == "cash"
    assert cf("f.last_memo", cur, []) is MISSING and cf("f.last_out_memo", cur, []) is MISSING
    # latest has null / no memo -> missing, no look-back
    assert cf("f.last_memo", cur, h + [ev("TRANSFER", 40, memo=None)]) is MISSING
    assert cf("f.last_memo", cur, h + [ev("TRANSFER", 40)]) is MISSING
    assert cf("f.last_out_memo", cur, h + [ev("MFS_CASHOUT", 41)]) is MISSING
    assert cf("f.last_memo", cur, h + [ev("TRANSFER", 40, memo="")]) == ""
    hr = [ev("PASSWORD_RESET", 1, method="CALL_CENTER"), ev("PASSWORD_RESET", 2, method="SMS_OTP")]
    assert cf("f.last_reset_method", cur, hr) == "SMS_OTP"
    assert cf("f.last_reset_method", cur, hr + [ev("PASSWORD_RESET", 3, method=None)]) is MISSING
    assert cf("f.last_reset_method", cur, hr + [ev("PASSWORD_RESET", 3)]) is MISSING
    assert cf("f.last_reset_method", cur, []) is MISSING
    hd = [ev("DEVICE_CHANGE", 1, new_device_id="D-1"), ev("DEVICE_CHANGE", 2, new_device_id="D-2"),
          ev("DEVICE_CHANGE", 3, new_device_id="D-3", customer={"id": "C-2"})]
    assert cf("f.new_device", cur, hd) == "D-2"
    assert cf("f.new_device", cur, hd + [ev("DEVICE_CHANGE", 4)]) is MISSING
    assert cf("f.new_device", cur, []) is MISSING
    # long ago still counts: no window
    assert cf("f.last_memo", ev("TRANSFER", 1000), [ev("TRANSFER", 0, memo="m")]) == "m"


def test_tr_max():
    cur = ev("TRANSFER", 100, amount=9)
    h = [ev("TRANSFER", 99, amount=10), ev("TRANSFER", 40, amount=30), ev("TRANSFER", 39, amount=500),
         ev("MFS_CASHOUT", 99, amount=900), ev("TRANSFER", 98, amount=7, account_id="A-2")]
    assert cf("f.tr_max_60m", cur, h) == 30
    assert cf("f.tr_max_60m", cur, []) is MISSING
    assert cf("f.tr_max_60m", cur, [ev("TRANSFER", 99)]) is MISSING


def test_every_feature_has_a_test_value():
    # every FEATURES row is computable without error on an arbitrary event
    cur = ev("TRANSFER", 100, amount=1, device_id="D", card_id="K", counterparty={"account_id": "X", "first_seen": None})
    for name, spec in FEATURES.items():
        assert spec["measure"] in ("count", "distinct", "sum", "max", "last", "since")
        assert spec["key"] in ("account", "customer", "card", "device", "payee")
        assert (spec["window"] is None) == (spec["measure"] in ("last", "since"))
        cf(name, cur, [])


# ---------------------------------------------------------------- built-ins
def test_builtins_money_out_only():
    for typ in ("LOGIN", "SALARY_CREDIT", "REMITTANCE_IN", "SIM_SWAP"):
        e = ev(typ, amount=5, account_id="A-1", geo="Rajshahi")
        for n in BUILTINS:
            assert cf(n, e, balance=10) is MISSING
    assert cf("account.balance", ev("TRANSFER", 0, amount=1), balance=77) == 77
    assert cf("account.balance", ev("TRANSFER", 0, amount=1), balance=0) == 0
    assert cf("account.balance", ev("TRANSFER", 0, amount=1), balance=None) is MISSING


def test_txn_hour_dhaka():
    assert cf("txn.hour", ev("CARD_TXN", 0)) == 23
    utc = {"type": "BILL_PAY", "ts": "2026-12-10T18:30:00+00:00", "customer": CUST}
    assert cf("txn.hour", utc) == 0  # 18:30 UTC = 00:30 Dhaka
    assert cf("txn.hour", ev("BILL_PAY", 60)) == 0


def test_geo_is_home_and_pct():
    assert cf("txn.geo_is_home", ev("TRANSFER", 0, geo="Rajshahi")) is True
    assert cf("txn.geo_is_home", ev("TRANSFER", 0, geo="rajshahi")) is False
    assert cf("txn.geo_is_home", ev("TRANSFER", 0, geo="Dhaka")) is False
    assert cf("txn.geo_is_home", ev("CARD_TXN", 0)) is MISSING
    assert cf("txn.amount_pct_of_monthly_avg", ev("TRANSFER", 0, amount=15000)) == 50
    assert cf("txn.amount_pct_of_monthly_avg", ev("TRANSFER", 0, amount=1)) == 0
    assert cf("txn.amount_pct_of_monthly_avg", ev("TRANSFER", 0, amount=7, customer={"id": "C", "avg_monthly_out": 0})) == 700
    assert cf("txn.amount_pct_of_monthly_avg", ev("CARD_TXN", 0, amount=2 ** 40)) == (2 ** 40) * 100 // 30000


def test_counterparty_builtins():
    cp = {"account_id": "X-1", "first_seen": None}
    e = ev("TRANSFER", 0, amount=1, counterparty=cp)
    assert cf("counterparty.is_new", e) is True
    assert cf("counterparty.first_seen_days", e) is MISSING
    old = ev("TRANSFER", 0, amount=1, counterparty={"account_id": "X-1", "first_seen": "2026-12-01"})
    assert cf("counterparty.is_new", old) is False
    assert cf("counterparty.first_seen_days", old) == 9
    # Dhaka calendar date, not UTC: 00:30 Dhaka on 12-10 is 18:30 UTC on 12-09
    late = {"type": "TRANSFER", "ts": "2026-12-09T18:30:00+00:00", "customer": CUST, "account_id": "A-1",
            "counterparty": {"account_id": "X-1", "first_seen": "2026-12-09"}}
    assert cf("counterparty.first_seen_days", late) == 1
    for n in ("counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
              "counterparty.mins_since_beneficiary_add"):
        assert cf(n, ev("CARD_TXN", 0, amount=1)) is MISSING
        assert cf(n, ev("MFS_CASHOUT", 0, amount=1)) is MISSING
    assert cf("counterparty.confirmed_fraud", e, cf={"X-1"}) is True
    assert cf("counterparty.confirmed_fraud", e, cf={"X-2"}) is False
    assert cf("counterparty.confirmed_fraud", e) is False
    ben = lambda m, acct="X-1", **kw: ev("BENEFICIARY_ADD", m, beneficiary={"account_id": acct}, **kw)
    h = [ben(-30), ben(50, secs=10), ben(60, "X-2"), ben(70, customer={"id": "C-2"}), ev("LOGIN", 80)]
    assert cf("counterparty.mins_since_beneficiary_add", ev("TRANSFER", 100, counterparty=cp), h) == 49
    assert cf("counterparty.mins_since_beneficiary_add", ev("TRANSFER", 100, counterparty=cp), [h[0]]) == 130
    assert cf("counterparty.mins_since_beneficiary_add", ev("TRANSFER", 100, counterparty=cp), h[2:]) is MISSING
    assert cf("counterparty.mins_since_beneficiary_add", ev("TRANSFER", 100, counterparty=cp), []) is MISSING


def test_unknown_names():
    e = ev("TRANSFER", 0, amount=1)
    for n in ("f.nope", "f.out_count_5m", "event.amount", "risk.score", "", "txn.hour2"):
        assert compute_fact(n, e, [], 1, set()) is MISSING


def test_parse_ts_cached():
    a = parse_ts("2026-12-10T23:20:00+06:00")
    assert a.tzinfo is not None and parse_ts("2026-12-10T23:20:00+06:00") is a
    assert a.utcoffset() == timedelta(hours=6)


# ---------------------------------------------------------------- Night 0
def test_night0_seq6():
    d = json.loads((pathlib.Path(__file__).parent / "fixtures" / "night0.json").read_text(encoding="utf-8"))
    evs = {x["event"]["seq"]: x["event"] for x in d["deliveries"]}
    hist = [evs[s] for s in (2, 3, 4, 5)]
    cur = evs[6]
    assert compute_fact("f.mins_since_sim_swap", cur, hist, 80000, set()) == 15
    assert compute_fact("counterparty.is_new", cur, hist, 80000, set()) is True
    assert compute_fact("f.out_count_10m", cur, hist, 80000, set()) == 0
    assert compute_fact("f.failed_logins_45m", cur, hist, 80000, set()) == 2
    assert compute_fact("account.balance", cur, hist, 80000, set()) == 80000
