"""Black-box replayer for Night Watch nights (Night 0 format).

Usage:  python tests/replay.py BASE_URL night.json [more.json ...] [--parallel]

Delivery semantics (file order):
  "wave":"seq"                 send, wait for the response, then the next delivery.
  "wave":"ooo" + "block":b     consecutive deliveries with the same block are sent concurrently in the
                               order waves[b]["order"] (list of seqs), ~20 ms apart; all awaited.
Our extensions:
  "wave":"rush" + "block":b    consecutive deliveries of that block are fired at the same instant.
  "delay_ms":n                 sleep n ms before sending this delivery (late copy of a dropped event).
  "raw_body":"..."             send exactly this string as the body instead of JSON-encoding "event".
  "dup":n                      also send n extra identical copies concurrently; each must give the same answer.
A dropped event is simply absent from deliveries.
session_ids get a random per-run suffix (also inside raw_body) so reruns never collide.

Checks (as the grader): HTTP status; error code on errors; on 200: decision, reason_codes (ordered),
matched_rules, actions, balance_after (only if expected has it) and each expected facts key.
Extra facts keys we return are only warnings.  Exit code 1 on any mismatch.
"""
import asyncio, copy, json, random, string, sys, time
import httpx

STAGGER = 0.02


def same(a, b):  # strict JSON equality: True != 1
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return a == b


def compare(exp_status, exp, got_status, got):
    """returns (total_checks, [(field, expected, got)], [warnings])"""
    miss, warns, total = [], [], 0

    def chk(field, e, g):
        nonlocal total
        total += 1
        if not same(e, g):
            miss.append((field, e, g))

    chk("status", exp_status, got_status)
    if exp_status != 200:
        chk("error", exp.get("error"), got.get("error") if isinstance(got, dict) else None)
        return total, miss, warns
    if not isinstance(got, dict) or got_status != 200:
        # remaining checks all fail
        for f in ("decision", "reason_codes", "matched_rules", "actions"):
            chk(f, exp[f], None)
        if "balance_after" in exp:
            chk("balance_after", exp["balance_after"], None)
        for k, v in (exp.get("facts") or {}).items():
            chk("facts." + k, v, None)
        return total, miss, warns
    for f in ("decision", "reason_codes", "matched_rules", "actions"):
        chk(f, exp[f], got.get(f))
    if "balance_after" in exp:
        chk("balance_after", exp["balance_after"], got.get("balance_after"))
    if "facts" in exp:
        gf = got.get("facts") or {}
        for k, v in exp["facts"].items():
            chk("facts." + k, v, gf.get(k))  # absent == null
        for k in gf:
            if k not in exp["facts"]:
                warns.append(f"extra fact {k}={gf[k]!r}")
    return total, miss, warns


def suffixed(night, suffix):
    night = copy.deepcopy(night)
    sids = {d["event"]["session_id"] for d in night["deliveries"] if isinstance(d["event"], dict) and "session_id" in d["event"]}
    for d in night["deliveries"]:
        ev = d["event"]
        if isinstance(ev, dict) and "session_id" in ev:
            ev["session_id"] += suffix
        if "raw_body" in d:
            for s in sids:
                d["raw_body"] = d["raw_body"].replace(json.dumps(s), json.dumps(s + suffix))
    return night


class Runner:
    def __init__(self, client, base, name, night):
        self.c, self.base, self.name, self.night = client, base, name, night
        self.total = self.passed = 0
        self.out = []
        self.lat = []

    async def send(self, d, label):
        ev = d["event"]
        seq = ev.get("seq") if isinstance(ev, dict) else None
        if d.get("delay_ms"):
            await asyncio.sleep(d["delay_ms"] / 1000)
        t0 = time.perf_counter()
        try:
            if "raw_body" in d:
                r = await self.c.post(self.base + "/decide", content=d["raw_body"].encode(), headers={"content-type": "application/json"})
            else:
                r = await self.c.post(self.base + "/decide", json=ev)
            st = r.status_code
            try:
                body = r.json()
            except Exception:
                body = None
        except Exception as e:
            st, body = None, {"_exc": repr(e)}
        self.lat.append(time.perf_counter() - t0)
        t, miss, warns = compare(d["status"], d["body"], st, body)
        self.total += t
        self.passed += t - len(miss)
        for f, e, g in miss:
            self.out.append(f"  MISMATCH seq={seq}{label} {f}: expected {e!r} got {g!r}")
        for w in warns:
            self.out.append(f"  warn seq={seq}{label}: {w}")

    async def send_dup(self, d):
        await asyncio.gather(self.send(d, ""), *[self.send(d, f" (dup{i + 1})") for i in range(d.get("dup", 0))])

    async def run(self):
        ds = self.night["deliveries"]
        waves = self.night.get("waves", [])
        i = 0
        while i < len(ds):
            d = ds[i]
            w = d.get("wave", "seq")
            if w == "seq":
                await self.send_dup(d)
                i += 1
                continue
            j = i
            while j < len(ds) and ds[j].get("wave") == w and ds[j].get("block") == d.get("block"):
                j += 1
            blk = ds[i:j]
            i = j
            if w == "ooo":
                order = waves[d["block"]]["order"]
                blk = sorted(blk, key=lambda x: order.index(x["event"]["seq"]))
                tasks = []
                for k, x in enumerate(blk):
                    tasks.append(asyncio.create_task(self.send_dup(x)))
                    await asyncio.sleep(STAGGER)
                await asyncio.gather(*tasks)
            else:  # rush
                await asyncio.gather(*[self.send_dup(x) for x in blk])


async def run_night(base, path, client):
    night = suffixed(json.load(open(path, encoding="utf-8")), "-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=6)))
    r = Runner(client, base, path, night)
    t0 = time.perf_counter()
    await r.run()
    wall = time.perf_counter() - t0
    lat = sorted(r.lat)
    p95 = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else 0
    head = f"== {path}: {r.passed}/{r.total} checks passed, {len(r.lat)} requests, latency max {max(lat, default=0)*1000:.0f} ms p95 {p95*1000:.0f} ms, wall {wall:.2f} s"
    print("\n".join([head] + r.out), flush=True)
    return r.total - r.passed


async def main():
    args = [a for a in sys.argv[1:] if a != "--parallel"]
    par = "--parallel" in sys.argv
    if len(args) < 2:
        print(__doc__)
        return 2
    base, files = args[0].rstrip("/"), args[1:]
    async with httpx.AsyncClient(timeout=15, limits=httpx.Limits(max_connections=200)) as c:
        if par:
            bad = sum(await asyncio.gather(*[run_night(base, f, c) for f in files]))
        else:
            bad = sum([await run_night(base, f, c) for f in files])
    print(f"TOTAL mismatches: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
