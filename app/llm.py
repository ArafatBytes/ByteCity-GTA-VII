"""Optional LLM fallback for rule texts the parser is unsure about.

Off unless OPENROUTER_API_KEYS (comma-separated) is set. Free models are tried with rotating
keys, two at a time; the first answer that passes the guards wins. Hard time cap: LLM_TIMEOUT_S.
"""
import asyncio
import itertools
import json
import logging
import os
import re
from pathlib import Path

import httpx

log = logging.getLogger("llm")

KEYS = [k.strip() for k in os.environ.get("OPENROUTER_API_KEYS", "").split(",") if k.strip()]
MODELS = [m.strip() for m in os.environ.get(
    "OPENROUTER_MODELS",
    "nvidia/nemotron-3-ultra-550b-a55b:free,google/gemma-4-31b-it:free,meta/muse-ember-1.1:free",
).split(",") if m.strip()]
TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "3.5"))
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
_key_cycle = itertools.cycle(KEYS) if KEYS else None

SYSTEM = (
    "You translate one bank fraud rule, written in English, into an exact compiled rule.\n"
    "Reply with ONLY a JSON object: {\"when\": <condition>, \"then\": {\"decision\": \"APPROVE|HOLD|DECLINE\", "
    "\"reason\": \"ACCOUNT_TAKEOVER|MULE_ACTIVITY|SOCIAL_ENGINEERING_SCAM|CARD_TESTING|DORMANT_REACTIVATION|NONE\", "
    "\"freeze\": bool}, \"stop\": bool}.\n"
    "condition = {\"fact\": keyword, \"op\": operator, \"value\": value} | {\"all\": [..]} | {\"any\": [..]} | {\"not\": condition}.\n"
    "Use only keywords from the keyword table. If a phrase names something the table does not define "
    "(another window, another key, a score), use the fact \"UNDEFINED\". Never snap to a near keyword.\n"
    "Copy quoted values exactly. Keep the value's stated type (\"the number 1\" is 1, \"the string \\\"7\\\"\" is \"7\").\n"
    "Add nothing the text does not say. Example: \"it's a transfer to a payee they have never paid before\" is only "
    "{\"fact\":\"counterparty.is_new\",\"op\":\"eq\",\"value\":true}.\n\n"
    "Rule language reference:\n" + Path(__file__).with_name("rule_language.txt").read_text(encoding="utf-8")
)


def _valid(c, known, depth=0):
    if not isinstance(c, dict) or depth > 6:
        return False
    if "all" in c or "any" in c:
        kids = c.get("all", c.get("any"))
        return isinstance(kids, list) and all(_valid(k, known, depth + 1) for k in kids)
    if "not" in c:
        return _valid(c["not"], known, depth + 1)
    if c.get("op") not in OPS or not isinstance(c.get("fact"), str):
        return False
    if c["fact"] not in known:
        c["fact"] = "UNDEFINED"
    if c["op"] in ("in", "not_in", "contains_any") and not isinstance(c.get("value"), list):
        return False
    c.setdefault("value", None)
    return True


def _check(obj):
    from app import facts as F
    try:
        then = obj["then"]
        ok = (_valid(obj["when"], F.KNOWN) and then["decision"] in ("APPROVE", "HOLD", "DECLINE")
              and isinstance(obj["stop"], bool))
        return {"when": obj["when"], "then": {"decision": then["decision"], "reason": then.get("reason", "NONE"),
                                              "freeze": bool(then.get("freeze")) and then["decision"] == "DECLINE"},
                "stop": obj["stop"]} if ok else None
    except (KeyError, TypeError):
        return None


async def _ask(client, model, text):
    r = await client.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {next(_key_cycle)}"},
        json={"model": model, "temperature": 0, "max_tokens": 1500,
              "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]},
    )
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"] or ""
    m = re.search(r"\{.*\}", content, re.S)
    return _check(json.loads(m.group(0))) if m else None


async def compile_rule(text, parsed, problems):
    """Return a guarded LLM rule, or None. Outcome words the parser read cleanly are kept."""
    if not KEYS:
        return None
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        tasks = [asyncio.create_task(_ask(client, m, text)) for m in MODELS[:2]]
        try:
            for fut in asyncio.as_completed(tasks, timeout=TIMEOUT_S):
                try:
                    rule = await fut
                except Exception as e:
                    log.info("llm attempt failed: %s", e)
                    continue
                if rule:
                    if not any(p.startswith(("decision", "reason", "no stop")) for p in problems):
                        rule["then"], rule["stop"] = parsed["then"], parsed["stop"]
                    log.info("llm rule used for: %s -> %s", text, json.dumps(rule))
                    return rule
        except asyncio.TimeoutError:
            log.info("llm timed out")
        finally:
            for t in tasks:
                t.cancel()
    return None
