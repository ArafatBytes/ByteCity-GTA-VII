"""HTTP layer: /health, /decide, and request validation (PS §7, §8.4)."""
import json
import logging
import re
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app import session

logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

# ---- schema: key -> kind. kind = predicate | dict (nested block) | [dict] (array of blocks) ----
# PS §7.2: "Timestamps are always sent as YYYY-MM-DDTHH:MM:SS+06:00" -- any other offset is malformed.
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parses(fn, x, rx):
    if type(x) is not str or not rx.match(x):
        return False
    try:
        fn(x)
        return True
    except ValueError:
        return False


S = lambda x: type(x) is str
TS = lambda x: _parses(datetime.fromisoformat, x, _TS)
DATE = lambda x: _parses(date.fromisoformat, x, _DATE)
INT = lambda x: type(x) is int
BOOL = lambda x: type(x) is bool
OBJ = lambda x: type(x) is dict
I = lambda lo: (lambda x: type(x) is int and x >= lo)
E = lambda *vals: (lambda x: type(x) is str and x in vals)

CUSTOMER = {"id": S, "segment": E("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
            "age_band": E("18-25", "26-35", "36-45", "46-59", "60+"), "account_age_days": I(0),
            "last_active_days": I(0), "avg_monthly_out": I(0), "home_geo": S}
COUNTERPARTY = {"account_id": S, "bank": S, "name": S, "first_seen": DATE}
MERCHANT = {"id": S, "category": S, "country": S}
BENEFICIARY = {"account_id": S, "bank": S, "name": S}
CONFIG = {"night_start": TS, "night_end": TS, "hold_capacity_per_hour": I(0), "gap_timeout_ms": I(0),
          "accounts": [{"account_id": S, "customer_id": S, "balance": INT}], "rules": OBJ}
ENVELOPE = {"session_id": S, "seq": I(1), "type": S, "ts": TS, "received_at": TS}
_MONEY = {"customer": CUSTOMER, "account_id": S, "amount": I(1)}
TYPES = {
    "ANALYST_VERDICT": {"ref_seq": I(1), "verdict": E("FRAUD", "LEGIT")},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {**_MONEY, "biller_category": S},
    "CARD_TXN": {**_MONEY, "card_id": S, "merchant": MERCHANT, "entry_mode": E("ONLINE", "POS")},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": S, "new_device_id": S},
    "LOGIN": {"customer": CUSTOMER, "device_id": S, "geo": S, "success": BOOL},
    "MFS_CASHOUT": {**_MONEY, "agent_id": S, "geo": S, "memo": S},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": S, "method": S},
    "REMITTANCE_IN": {**_MONEY, "source_country": S},
    "RULES_UPDATE": {"rules": OBJ},
    "SALARY_CREDIT": {**_MONEY, "source": S},
    "SESSION_END": {},
    "SESSION_START": {"config": CONFIG},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {**_MONEY, "rail": E("NPSB", "BEFTN", "RTGS", "INTERNAL"), "device_id": S, "geo": S,
                 "counterparty": COUNTERPARTY, "memo": S},
}
OPTIONAL = {"memo"}        # absent or null is fine
NULLABLE = {"first_seen"}  # null is fine, key must exist


def _check(obj, schema, bad):
    for k, kind in schema.items():
        v = obj.get(k)
        if v is None:
            if not (k in OPTIONAL or (k in NULLABLE and k in obj)):
                bad.append("MISSING_FIELD")
        elif isinstance(kind, dict) or isinstance(kind, list):
            if isinstance(kind, dict):
                items = [v]
            else:
                items, kind = (v if type(v) is list else None), kind[0]
            if items is None or any(type(i) is not dict for i in items):
                bad.append("INVALID_FIELD")
            else:
                for i in items:
                    _check(i, kind, bad)
        elif not kind(v):
            bad.append("INVALID_FIELD")


def validate(ev):
    """Return None, or (status, error code). Checks in the order of plan §3."""
    if any(ev.get(k) is None for k in ENVELOPE):
        return 400, "MISSING_FIELD"
    t, sid = ev["type"], ev["session_id"]
    if type(sid) is not str:
        return 400, "INVALID_FIELD"
    if type(t) is not str or t not in TYPES:  # PS §9: "type is not one of the event types"
        return 400, "UNKNOWN_TYPE"
    if t != "SESSION_START" and sid not in session.sessions:
        return 400, "UNKNOWN_SESSION"
    bad = []
    _check(ev, ENVELOPE, bad)
    _check(ev, TYPES[t], bad)
    if bad:
        return 400, "MISSING_FIELD" if "MISSING_FIELD" in bad else "INVALID_FIELD"
    # PS §7.2: received_at is "never earlier than ts" -- an earlier one is an impossible value.
    if datetime.fromisoformat(ev["received_at"]) < datetime.fromisoformat(ev["ts"]):
        return 400, "INVALID_FIELD"
    if t == "SESSION_START":
        return (400, "INVALID_FIELD") if ev["seq"] != 1 else None
    if "account_id" in TYPES[t] and t != "ANALYST_VERDICT":
        known = session.sessions[sid].available
        if ev["account_id"] not in known or (
                t == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in known):
            return 400, "UNKNOWN_ACCOUNT"
    return None


def _no_constant(c):
    raise ValueError(c)


async def decide(request):
    try:
        try:
            ev = json.loads(await request.body(), parse_constant=_no_constant)
        except (ValueError, RecursionError):
            ev = None
        if type(ev) is not dict:
            return JSONResponse({"error": "MALFORMED_JSON"}, 400)
        err = validate(ev)
        if err:
            return JSONResponse({"error": err[1]}, err[0])
        status, body = await session.submit(ev)
        return JSONResponse(body, status)
    except Exception:
        log.exception("unhandled error in /decide")
        return JSONResponse({"error": "INTERNAL"}, 500)


async def health(request):
    return JSONResponse({"status": "ok"})


@asynccontextmanager
async def lifespan(app):
    try:
        session.restore()
    except Exception:
        log.exception("journal restore failed; starting empty")
    yield


app = Starlette(routes=[Route("/health", health), Route("/decide", decide, methods=["POST"])], lifespan=lifespan)
