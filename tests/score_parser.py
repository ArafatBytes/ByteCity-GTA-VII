"""Score the rule parser on tests/corpus/*.json. python tests/score_parser.py [-v]"""
import json, sys, glob
sys.path.insert(0, ".")
from app.compiler import compile_text
from app import facts as F


def canon(c):
    if "not" in c:
        return {"not": canon(c["not"])}
    for k in ("all", "any"):
        if k in c:
            kids = []
            for x in c[k]:
                x = canon(x)
                if k in x:
                    kids += x[k]
                else:
                    kids.append(x)
            if len(kids) == 1:
                return kids[0]
            return {k: sorted(kids, key=lambda x: json.dumps(x, sort_keys=True))}
    f = c["fact"] if c["fact"] in F.KNOWN else "UNDEFINED"
    return {"fact": f, "op": c["op"], "value": None if c["op"] == "is_missing" else c.get("value")}


def main():
    verbose = "-v" in sys.argv
    items = []
    pats = [a for a in sys.argv[1:] if not a.startswith("-")] or ["tests/corpus/*.json"]
    for path in sorted(p for g in pats for p in glob.glob(g)):
        items += [(path, it) for it in json.load(open(path, encoding="utf-8"))]
    ok = 0
    unsure_right = unsure_wrong = 0
    for path, it in items:
        got, problems = compile_text(it["text"])
        e = it["expected"]
        good = canon(got["when"]) == canon(e["when"]) and got["then"] == e["then"] and got["stop"] == e["stop"]
        ok += good
        if problems:
            unsure_right += good
            unsure_wrong += not good
        if not good and verbose:
            print(f"--- {it['id']} ({path.split('/')[-1]}) problems={problems}\n  TEXT {it['text']}")
            if canon(got["when"]) != canon(e["when"]):
                print("  WANT", json.dumps(canon(e["when"]), ensure_ascii=False))
                print("  GOT ", json.dumps(canon(got["when"]), ensure_ascii=False))
            for k in ("then", "stop"):
                if got[k] != e[k]:
                    print(f"  {k}: want {e[k]} got {got[k]}")
    print(f"{ok}/{len(items)} exact; flagged unsure: {unsure_right} right, {unsure_wrong} wrong; silent wrong: {len(items) - ok - unsure_wrong}")


if __name__ == "__main__":
    main()
