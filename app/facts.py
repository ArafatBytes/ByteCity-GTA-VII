"""Facts, features and condition evaluation for Night Watch (Rule Language sections 1.3-1.6 and 2)."""
import unicodedata
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache


class _Missing:
    def __repr__(self):
        return "MISSING"

    def __bool__(self):
        return False


MISSING = _Missing()
DHAKA = timezone(timedelta(hours=6))
MONEY_OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

EVENT_FIELDS = frozenset("event." + p for p in """
type amount account_id customer.id customer.segment customer.age_band customer.account_age_days
customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo
counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id
merchant.id merchant.category merchant.country entry_mode biller_category source source_country success
old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name ref_seq verdict
""".split())

BUILTINS = frozenset("""account.balance txn.hour txn.geo_is_home txn.amount_pct_of_monthly_avg
counterparty.is_new counterparty.first_seen_days counterparty.confirmed_fraud
counterparty.mins_since_beneficiary_add""".split())

KEY_PATH = {"account": "account_id", "customer": "customer.id", "card": "card_id",
            "device": "device_id", "payee": "counterparty.account_id"}

# ---- feature table (one row per keyword; {N} windows expanded) -------------------------------------
FEATURES = {}


def _f(name, measure, types, key, window=None, cur=False, filter=None, field=None):
    FEATURES[name] = {"measure": measure, "types": list(types), "key": key, "window": window,
                      "cur": cur, "filter": filter, "field": field}


_f("f.agents_90m", "distinct", ["MFS_CASHOUT"], "account", 90, True, field="agent_id")
_f("f.bills_20m", "count", ["BILL_PAY"], "account", 20)
_f("f.card_30m", "count", ["CARD_TXN"], "card", 30)
_f("f.card_cnt_5m", "count", ["CARD_TXN"], "card", 5)
_f("f.card_count_10m", "count", ["CARD_TXN"], "card", 10)
_f("f.card_max_120m", "max", ["CARD_TXN"], "card", 120, True, field="amount")
_f("f.card_max_30m", "max", ["CARD_TXN"], "card", 30, field="amount")
_f("f.card_txn_15m", "count", ["CARD_TXN"], "card", 15)
_f("f.cash_count_60m", "count", ["MFS_CASHOUT"], "customer", 60)
_f("f.cash_max_45m", "max", ["MFS_CASHOUT"], "account", 45, field="amount")
_f("f.cashouts_10m", "count", ["MFS_CASHOUT"], "account", 10)
_f("f.cp_senders_30m", "distinct", ["TRANSFER"], "payee", 30, True, field="account_id")
_f("f.cust_amt_60m", "sum", ["TRANSFER", "LOGIN"], "customer", 60, field="amount")
_f("f.dev_big_60m", "count", ["TRANSFER", "MFS_CASHOUT"], "device", 60, filter="amount_gte_10000")
_f("f.dev_fail_30m", "count", ["LOGIN"], "device", 30, filter="failed")
_f("f.dev_people_60m", "distinct", ["LOGIN", "TRANSFER"], "device", 60, field="customer.id")
_f("f.devices_60m", "distinct", ["LOGIN"], "customer", 60, field="device_id")
_f("f.failed_25m", "count", ["LOGIN"], "customer", 25, filter="failed")
for _n in (20, 30, 45, 60):
    _f(f"f.failed_logins_{_n}m", "count", ["LOGIN"], "customer", _n, filter="failed")
_f("f.last_memo", "last", ["TRANSFER"], "account", field="memo")
_f("f.last_out_memo", "last", ["TRANSFER", "MFS_CASHOUT"], "account", field="memo")
_f("f.last_reset_method", "last", ["PASSWORD_RESET"], "customer", field="method")
_f("f.mins_since_device_change", "since", ["DEVICE_CHANGE"], "customer")
_f("f.mins_since_fail", "since", ["LOGIN"], "customer", filter="failed")
_f("f.mins_since_login", "since", ["LOGIN"], "customer", filter="succeeded")
_f("f.mins_since_out", "since", MONEY_OUT, "account")
_f("f.mins_since_reset", "since", ["PASSWORD_RESET"], "customer")
_f("f.mins_since_sim_swap", "since", ["SIM_SWAP"], "customer")
_f("f.new_device", "last", ["DEVICE_CHANGE"], "customer", field="new_device_id")
_f("f.out_cnt_60m", "count", MONEY_OUT, "account", 60)
for _n in (10, 15, 20, 25, 30):
    _f(f"f.out_count_{_n}m", "count", MONEY_OUT, "account", _n)
_f("f.out_new_sum_90m", "sum", ["TRANSFER"], "account", 90, filter="new_payee", field="amount")
_f("f.out_sum_30m_inc", "sum", MONEY_OUT, "account", 30, True, field="amount")
for _n in (15, 30, 60, 90):
    _f(f"f.out_sum_{_n}m", "sum", MONEY_OUT, "account", _n, field="amount")
_f("f.payers_60m", "distinct", ["TRANSFER"], "payee", 60, field="account_id")
_f("f.senders_15m", "distinct", ["TRANSFER"], "payee", 15, True, field="account_id")
_f("f.senders_to_cp_60m", "distinct", ["TRANSFER"], "payee", 60, True, field="account_id")
_f("f.small_card_10m", "count", ["CARD_TXN"], "card", 10, filter="amount_lte_100")
_f("f.tr_max_60m", "max", ["TRANSFER"], "account", 60, field="amount")

KNOWN = frozenset(EVENT_FIELDS | BUILTINS | FEATURES.keys())


# ---- helpers ------------------------------------------------------------------------------------
@lru_cache(maxsize=None)
def parse_ts(s):
    return datetime.fromisoformat(s)


def _get(obj, path):
    """Value at dotted path through dicts only; absent or None -> MISSING."""
    for p in path.split("."):
        if not isinstance(obj, dict) or p not in obj:
            return MISSING
        obj = obj[p]
    return MISSING if obj is None else obj


def _jt(x):
    if isinstance(x, bool):
        return "bool"
    if isinstance(x, (int, float)):
        return "num"
    return type(x).__name__


def same(a, b):
    """JSON equality: same JSON type first (bool is never a number), then value."""
    t = _jt(a)
    if t != _jt(b):
        return False
    if t == "list":
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if t == "dict":
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    return a == b


def _int(x):
    return type(x) is int


def event_value(event, name):
    if name not in EVENT_FIELDS:
        return MISSING
    return _get(event, name[6:])


# ---- features -----------------------------------------------------------------------------------
_FILTERS = {
    "failed": lambda e: e.get("success") is False,
    "succeeded": lambda e: e.get("success") is True,
    "amount_gte_10000": lambda e: _int(e.get("amount")) and e["amount"] >= 10000,
    "amount_lte_100": lambda e: _int(e.get("amount")) and e["amount"] <= 100,
    "new_payee": lambda e: _get(e, "counterparty.first_seen") is MISSING,
}


def _feature(spec, event, history):
    kv = _get(event, KEY_PATH[spec["key"]])
    if kv is MISSING:
        return MISSING
    t = parse_ts(event["ts"])
    kp, types, filt = KEY_PATH[spec["key"]], spec["types"], _FILTERS.get(spec["filter"])
    m, W, field = spec["measure"], spec["window"], spec["field"]

    def ok(e):
        return (e.get("type") in types and (filt is None or filt(e))
                and same(_get(e, kp), kv))

    if m in ("last", "since"):
        for e in reversed(history):
            if ok(e):
                if m == "since":
                    return int((t - parse_ts(e["ts"])).total_seconds() // 60)
                return _get(e, field)  # latest only: no looking further back
        return MISSING
    lo = t - timedelta(minutes=W)
    evs = [e for e in history if ok(e) and lo <= parse_ts(e["ts"]) <= t]
    if spec["cur"] and ok(event):
        evs.append(event)
    if m == "count":
        return len(evs)
    vals = [v for v in (_get(e, field) for e in evs) if v is not MISSING]
    if m == "distinct":
        return len({(_jt(v), repr(v)) for v in vals})
    nums = [v for v in vals if _int(v)]
    if m == "sum":
        return sum(nums)
    return max(nums) if nums else MISSING  # max


# ---- built-ins ----------------------------------------------------------------------------------
def _builtin(name, event, history, balance, confirmed_fraud):
    typ = event.get("type")
    if typ not in MONEY_OUT:
        return MISSING
    if name == "account.balance":
        return MISSING if balance is None else balance
    if name == "txn.hour":
        return parse_ts(event["ts"]).astimezone(DHAKA).hour
    if name == "txn.geo_is_home":
        geo, home = _get(event, "geo"), _get(event, "customer.home_geo")
        return MISSING if geo is MISSING or home is MISSING else same(geo, home)
    if name == "txn.amount_pct_of_monthly_avg":
        amt, avg = _get(event, "amount"), _get(event, "customer.avg_monthly_out")
        return amt * 100 // max(1, avg) if _int(amt) and _int(avg) else MISSING
    if typ != "TRANSFER":
        return MISSING
    fs = _get(event, "counterparty.first_seen")
    cp = _get(event, "counterparty.account_id")
    if name == "counterparty.is_new":
        return fs is MISSING
    if name == "counterparty.first_seen_days":
        if not isinstance(fs, str):
            return MISSING
        try:
            return (parse_ts(event["ts"]).astimezone(DHAKA).date() - date.fromisoformat(fs)).days
        except ValueError:
            return MISSING
    if name == "counterparty.confirmed_fraud":
        return MISSING if cp is MISSING else cp in confirmed_fraud
    # counterparty.mins_since_beneficiary_add
    cid = _get(event, "customer.id")
    if cp is MISSING or cid is MISSING:
        return MISSING
    for e in reversed(history):
        if (e.get("type") == "BENEFICIARY_ADD" and same(_get(e, "customer.id"), cid)
                and same(_get(e, "beneficiary.account_id"), cp)):
            return int((parse_ts(event["ts"]) - parse_ts(e["ts"])).total_seconds() // 60)
    return MISSING


def compute_fact(name, event, history, balance, confirmed_fraud):
    try:
        if name in BUILTINS:
            return _builtin(name, event, history, balance, confirmed_fraud)
        if name in FEATURES:
            return _feature(FEATURES[name], event, history)
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return MISSING


# ---- conditions ---------------------------------------------------------------------------------
def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def _leaf(f, op, v):
    if op == "is_missing":
        return f is MISSING or f is None
    if f is MISSING or f is None:
        return False
    if op == "eq":
        return same(f, v)
    if op == "neq":
        return _jt(f) == _jt(v) and not same(f, v)
    if op in ("gt", "gte", "lt", "lte"):
        if not (_int(f) and _int(v)):
            return False
        return {"gt": f > v, "gte": f >= v, "lt": f < v, "lte": f <= v}[op]
    if op in ("in", "not_in"):
        if not isinstance(v, list):
            return False
        hit = any(same(f, x) for x in v)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(f, str) or not isinstance(v, list):
            return False
        nf = _norm(f)
        return any(_norm(x) in nf for x in v if isinstance(x, str))
    return False


def eval_condition(cond, lookup):
    try:
        if not isinstance(cond, dict):
            return False
        if "all" in cond:
            return all(eval_condition(c, lookup) for c in cond["all"])
        if "any" in cond:
            return any(eval_condition(c, lookup) for c in cond["any"])
        if "not" in cond:
            return not eval_condition(cond["not"], lookup)
        if "fact" in cond:
            return bool(_leaf(lookup(cond["fact"]), cond.get("op"), cond.get("value")))
    except Exception:
        pass
    return False


def facts_read(rules):
    out = {}

    def walk(c):
        if not isinstance(c, dict):
            return
        for k in ("all", "any"):
            for x in c.get(k) or ():
                walk(x)
        if "not" in c:
            walk(c["not"])
        n = c.get("fact")
        if isinstance(n, str) and n in KNOWN and n not in EVENT_FIELDS:
            out.setdefault(n, None)

    for r in rules:
        walk(r.get("when"))
    return list(out)
