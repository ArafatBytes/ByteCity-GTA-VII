"""English rule text -> compiled rule.

Deterministic parser first. It follows the desk's published conventions (Rule Language §1.7):
fixed outcome words, fixed boundary words, quoted open values, plain-word enums, and fact
phrases that paraphrase the keyword table. Fact phrases are resolved by meaning: for features,
the phrase's measure / event types / key / window / filter / "current counts" are matched against
the structured keyword table in facts.FEATURES; nothing that fails to fit is ever snapped to a
neighbour (it reads as an undefined, i.e. missing, fact).

If the parser is unsure (problems list non-empty) and OpenRouter keys are configured, an LLM
fallback (app.llm) is asked; its answer is used only if it passes the same guards.
"""
import asyncio
import logging
import re

log = logging.getLogger("compiler")

UNDEFINED = "UNDEFINED"
OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
NUMWORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

# ---------------------------------------------------------------- vocabulary
TYPE_RE = [  # plain names of event types (history types inside fact phrases)
    ("MFS_CASHOUT", r"mfs[\s-]*cash[\s-]*outs?|cash[\s-]*outs?|cashouts?|cashed out|cashing out|cash (?:was |were |got |been )?(?:taken|paid|drawn|withdrawn) out|\bmfs agents?\b"),
    ("CARD_TXN", r"card payments?|card transactions?|card txns?|card charges?|card purchases?"),
    ("BILL_PAY", r"bill payments?|bills? paid|paid (?:a |any )?bills?|\bbills?\b(?! ?category)"),
    ("TRANSFER", r"\btransfers?\b|\btransferred\b"),
    ("LOGIN", r"log[\s-]?ins?\b|logged in|\blog in|logging in|sign[\s-]?ins?\b|signed in"),
    ("SIM_SWAP", r"\bswaps?\b|\bswapped\b|sim swaps?|sim(?: card)? (?:was |were |has been |had been |been |got )?(?:last |most recently |recently )?(?:swapped|replaced)|swapped (?:their |the |his |her )?sim"),
    ("DEVICE_CHANGE", r"device changes?|changed (?:their |the |its |his |her )?devices?|(?:moved|switched) .{0,40}?(?:to )?(?:a )?(?:new|another|different) device|changes? of device|\bdevice\b.{0,60}?\b(?:switched|moved|changed) (?:over )?to\b"),
    ("PASSWORD_RESET", r"\bresets?\b(?!\s+method)|password resets?|reset (?:of )?(?:their |the |his |her )?password|password (?:was |got |has been |had been |been )?(?:last |most recently |recently )?reset"),
    ("BENEFICIARY_ADD", r"beneficiary adds?|added .{0,40}?(?:as )?(?:a )?beneficiar|beneficiar\w* (?:was |were )?added"),
]
TYPE_ANY = "|".join(f"(?:{r})" for _, r in TYPE_RE) + r"|outgoing payments?|outgoing"

ENUM_WORDS = [  # plain word -> published enum value (longest first)
    (r"point of sale|in person|in-person|\bpos\b|in-store|in a shop|at a shop", "POS"),
    (r"\bonline\b", "ONLINE"),
    (r"\bnpsb\b", "NPSB"), (r"\bbeftn\b", "BEFTN"), (r"\brtgs\b", "RTGS"), (r"\binternal\b", "INTERNAL"),
    (r"expat[ _-]famil(?:y|ies)|expat", "EXPAT_FAMILY"), (r"students?\b", "STUDENT"), (r"salaried", "SALARIED"),
    (r"business(?:es)?\b", "BUSINESS"), (r"elderly", "ELDERLY"), (r"\bgeneral\b", "GENERAL"),
    (r"\bfraud\b|fraudulent", "FRAUD"), (r"\blegit(?:imate)?\b", "LEGIT"),
    (r"mfs[\s-]*cash[\s-]*out|cash[\s-]*out", "MFS_CASHOUT"), (r"card payment|card transaction", "CARD_TXN"),
    (r"bill payment", "BILL_PAY"), (r"transfer", "TRANSFER"), (r"log[\s-]?in", "LOGIN"),
    (r"sim swap", "SIM_SWAP"), (r"device change", "DEVICE_CHANGE"), (r"password reset", "PASSWORD_RESET"),
    (r"beneficiary add", "BENEFICIARY_ADD"), (r"salary credit", "SALARY_CREDIT"),
    (r"(?:incoming )?remittance", "REMITTANCE_IN"), (r"analyst verdict", "ANALYST_VERDICT"),
]
AGE_BANDS = {("18", "25"): "18-25", ("26", "35"): "26-35", ("36", "45"): "36-45", ("46", "59"): "46-59"}


def _enum(word: str):
    w = word.strip().strip(".").strip()
    w = re.sub(r"^(?:an?|the)\s+", "", w)
    for pat, val in ENUM_WORDS:
        if re.fullmatch(rf"(?:{pat})(?:\s+(?:rail|customers?|segment|family|families|event|payments?|mode))?", w):
            return val
    return None


# ---------------------------------------------------------------- outcome
REASONS = [("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
           ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"), ("card testing", "CARD_TESTING"),
           ("dormant reactivation", "DORMANT_REACTIVATION"), ("no fraud reason", "NONE")]
DEC_RE = re.compile(r"\b(approv\w*|hold|holds|held|holding|declin\w*)\b")
NOT_DEC_HOLD = re.compile(r"(?:things|conditions|checks|all|both|these|those|following|which)\s+(?:all\s+)?hold\b|\bhold\s*(?::|true|together|at once)|\bholds\b")
STOP_RE = re.compile(r"(?:don't|do not|dont|never|not)\s+(?:check|evaluate|look at|consider)\s+any\s+(?:further|more|other|later)\s+rules|no\s+(?:further|more|other|later)\s+rules"
                     r"|(?:don't|do not|dont|never)\s+(?:check|evaluate|look at|consider)\s+the\s+(?:rest\b|remaining\s+rules|other\s+rules|later\s+rules|following\s+rules)"
                     r"|\bskip\s+(?:any|all|the)\s+(?:further|more|other|later|remaining)\s+rules|\bskip\s+the\s+rest\b")
CONT_RE = re.compile(r"keep\s+(?:on\s+)?checking|continue\s+(?:checking|with)|check\s+the\s+rest|go\s+on\s+(?:checking|to|with)"
                     r"|check\s+the\s+(?:remaining|other|later|following)\s+rules")
# what the outcome may name as its object: "decline it", "decline the cash-out", "hold this card payment"
_OBJ_NOUN = (r"(?:payment|transaction|transfer|event|request|purchase|charge|withdrawal|mfs\s+cash[\s-]*out|cash[\s-]*out|cashout"
             r"|card\s+payment|card\s+transaction|bill\s+payment)")
_OBJ = rf"(?:it|this(?:\s+one|\s+(?:(?:outgoing|current|present)\s+)?{_OBJ_NOUN})?|th(?:e|at)\s+(?:(?:outgoing|current|present)\s+)?{_OBJ_NOUN})"

# "... rules after this one" / "after that" / "once it matches" -- never "when it is ..." (that starts a condition)
_AFTER = (r"(?:\s+after\s+(?:this|that)(?:\s+(?:one|rule))?(?!\s+(?:is|was|are|has|had|matches|happens)\b)"
          r"|\s+(?:once|when|after)\s+(?:this|that|it)(?:\s+(?:one|rule))?\s+(?:matches|has\s+matched|matched|fires|applies)\b)?")
_THEN = r"(?:then\s+|after\s+(?:that|this)(?:\s+one)?\s*,?\s*)?"
# "for the analysts", "for analyst review", "for the analysts to review", "for review by the analysts"
_FOR_ANALYSTS = (r"(?:\s+(?:for|to|by)\s+(?:the\s+)?analysts?(?:'s?)?(?:\s+(?:to\s+)?(?:review|look\s+at|check|examine|investigate|decide(?:\s+on)?)(?:\s+it)?)?"
                 r"|\s+for\s+(?:an?\s+)?(?:analysts?(?:'s?)?\s+)?review(?:\s+by\s+(?:the\s+)?analysts?)?)?")
# "the account gets frozen", "with the customer's account frozen"
FROZEN_RE = (r"(?:the|their|this|its|his|her)\s+(?:[a-z]+(?:'s)?\s+){0,2}?account\s+"
             r"(?:(?:gets|get|is|will\s+be|should\s+be|must\s+be|has\s+to\s+be|being|be)\s+)?frozen\b")
_RESTRULES = r"(?:rest(?:\s+of\s+the\s+rules)?|remaining\s+rules|other\s+rules|later\s+rules|following\s+rules|next\s+rules?|rules\s+that\s+follow)"
OUTCOME_STRIP = [
    r"\b(?:once|when|if|after|as soon as)\s+(?:that|this|it|this rule|the rule|that rule)\s+(?:matches|has matched|matched|fires|applies)\b\s*,?",
    rf",?\s*(?:\band\s+)?{_THEN}(?:don't|do not|dont|never)\s+(?:check|evaluate|look at|consider)\s+(?:any\s+(?:further|more|other|later)\s+rules|the\s+{_RESTRULES})\b{_AFTER}",
    # passive form: "and no further rules should be checked", "no more rules are evaluated", "check no further rules"
    rf",?\s*(?:\band\s+)?{_THEN}(?:(?:check|evaluate|look\s+at|consider|run|apply)\s+)?no\s+(?:further|more|other|later)\s+rules\b(?:\s+(?:should|must|will|are|is|need\s+to|get|gets)(?:\s+be)?(?:\s+(?:checked|evaluated|looked\s+at|considered))?)?{_AFTER}",
    rf",?\s*(?:\band\s+)?{_THEN}skip\s+(?:(?:any|all|the)\s+(?:further|more|other|later|remaining)\s+rules|the\s+rest(?:\s+of\s+the\s+rules)?)\b{_AFTER}",
    rf",?\s*(?:\band\s+)?{_THEN}(?:keep\s+(?:on\s+)?checking|continue\s+(?:checking|with|on\s+(?:to|with))|go\s+on\s+(?:checking|to|with)|move\s+on\s+to|check)\s+(?:the\s+)?{_RESTRULES}\b",
    r",?\s*(?:\band\s+)?(?:also\s+)?freez\w*\s+(?:the|their|this|its|that|his|her)\s+(?:[a-z]+(?:'s)?\s+){0,2}?account\b",
    rf",?\s*(?:\band\s+)?(?:with\s+)?{FROZEN_RE}",
    r",?\s*(?:\bas\s+(?:an?\s+)?(?:(?:case|instance)\s+of\s+(?:an?\s+)?|suspected\s+|likely\s+|possible\s+|probable\s+)?|\bfor\s+(?:an?\s+)?(?:suspected\s+)?)?\b(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)\b",
    r",?\s*(?:\bwith\s+)?\bno\s+fraud\s+reason\b",
    r"\b(?:the\s+|our\s+)?(?:decision|outcome)\s+(?:is|should\s+be|will\s+be|must\s+be)\s+(?:to\s+)?(?=(?:approve|hold|decline|put)\b)",
    rf"\b{_OBJ}\s+(?:is|should\s+be|must\s+be|will\s+be|gets|get|has\s+to\s+be|needs\s+to\s+be)\s+(?:approved|held|declined|put\s+on\s+hold)\b{_FOR_ANALYSTS}",
    rf"\bput\s+{_OBJ}\s+on\s+hold\b{_FOR_ANALYSTS}",
    rf"\b(?:(?:then|we|you|should|must|will|to)\s+)*(?:approve|hold|decline)\b(?:\s+{_OBJ})?{_FOR_ANALYSTS}",
]


def _outcome(t: str, problems: list):
    hits = []  # (position, decision)
    for m in DEC_RE.finditer(t):
        w = m.group(1)
        if w.startswith("hold") or w == "held":
            ctx = t[max(0, m.start() - 30): m.end() + 12]
            if NOT_DEC_HOLD.search(ctx) and not re.search(r"\bhold (?:it|this)\b", ctx):
                continue
            hits.append((m.start(), "HOLD"))
        else:
            hits.append((m.start(), "APPROVE" if w.startswith("approv") else "DECLINE"))
    decs = {d for _, d in hits}
    reasons = [code for phrase, code in REASONS if phrase in t]
    if len(reasons) != 1:
        problems.append(f"reason phrases found: {reasons}")
    reason = reasons[0] if reasons else "NONE"
    if len(decs) == 1:
        decision = next(iter(decs))
    elif len(decs) > 1 and len(reasons) == 1:
        # A decision word can also sit inside the condition ("declined payments", an undefined fact).
        # The outcome is said once, with its reason, so take the decision word nearest the reason phrase.
        rpos = t.find(next(p for p, c in REASONS if c == reason))
        decision = min(hits, key=lambda h: abs(h[0] - rpos))[1]
    else:
        problems.append(f"decision words found: {sorted(decs)}")
        decision = sorted(decs)[0] if decs else "APPROVE"
    freeze = bool(re.search(r"\bfreez", t) or re.search(FROZEN_RE, t))
    stop = bool(STOP_RE.search(t))
    if not stop and not CONT_RE.search(t):
        problems.append("no stop / keep-checking phrase")
    return {"decision": decision, "reason": reason, "freeze": freeze and decision == "DECLINE"}, stop


# ---------------------------------------------------------------- masking
class Masks:
    def __init__(self):
        self.q, self.p, self.l, self.t = [], [], [], []
        self.last_types, self.last_keys, self.last_entity = None, None, None

    def add(self, kind, val):
        lst = getattr(self, kind)
        lst.append(val)
        return f" «{kind}{len(lst) - 1}» "


QUOTE_RE = re.compile(r'"([^"]*)"|“([^”]*)”|”([^”]*)”')
LIT = r"(?:«q\d+»|-?\d+|true|false|null|[a-z][a-z +-]*?)"


def _mask_lists(t: str, m: Masks) -> str:
    """Operator + its value list -> single token, e.g. OPIN«l0»."""
    def take(match, op):
        rest = t[match.end():]
        items, pos = [], 0
        item_re = re.compile(r"\s*(?:(?:,\s*)?(?:or|and)\s+|,\s*)?((?:18-25|26-35|36-45|46-59)(?!\d)|60\s*\+|(?:the\s+(?:number|string)\s+)?(?:«q\d+»|-?\d+\b)|aged?\s+(?:of\s+)?\d+\s*(?:ORMORE|\+|(?:-|to)\s*\d+)|true\b|false\b|null\b|(?:an?\s+)?[a-z][a-z-]*(?:\s+[a-z][a-z-]*){0,2})")
        while True:
            mm = item_re.match(rest, pos)
            if not mm:
                break
            raw = mm.group(1)
            val = _literal(raw, m)
            if val is _NOLIT:
                break
            if items and not re.match(r"\s*(?:,|or\b|and\b)", rest[pos:]):
                break
            items.append(val)
            pos = mm.end()
        return items, pos

    out = ""
    pat = re.compile(r"\b(?:is|are|was|were|(?:came|comes|come|is|was)\s+from|from)\s+(?:not\s+)?(?:one|any|none)\s+of(?:\s+(?:these|the following))?(?:\s+(?:values|countries|categories|places|cities|districts|banks|names|ones|kinds|types|segments|rails|agents|merchants|methods|bands|modes|words|strings|numbers))?\s*:?|\bcontains?\s+any\s+of(?:\s+(?:these|the following))?(?:\s*,?\s*(?:ignoring|regardless of|without regard to)\s+case)?\s*:?")
    while True:
        mt = pat.search(t)
        if not mt:
            return out + t
        s = mt.group(0)
        op = "OPCONTAINS" if s.startswith("contain") else ("OPNOTIN" if re.search(r"\bnot\b|\bnone\b", s) else "OPIN")
        items, used = take(mt, op)
        tail = t[mt.end() + used:]
        tail = re.sub(r"^\s*,?\s*(?:ignoring|regardless of)\s+case", "", tail)
        keep = "from" if re.match(r"(?:came|comes|come|is|was)?\s*from", s) else ""
        out += t[:mt.start()] + f" {keep} {op}" + m.add("l", items).strip() + " "
        t = tail


_NOLIT = object()


def _literal(raw: str, m: Masks):
    s = raw.strip()
    s = re.sub(r"^(?:the\s+)?(?:number|string|value|text|word)\s+", "", s)
    mq = re.fullmatch(r"«q(\d+)»", s)
    if mq:
        return m.q[int(mq.group(1))]
    mn = re.fullmatch(r"(-?\d+)(?:\s+(?:taka|tk|bdt|minutes?|times?|days?|hours?|percent|payments?|transfers?))?", s)
    if mn:
        return int(mn.group(1))
    if re.fullmatch(r"(?:aged?\s+(?:of\s+)?)?60\s*(?:ORMORE|\+)|(?:aged?\s+(?:of\s+)?)?60\s+or\s+older", s):
        return "60+"
    ma = re.fullmatch(r"(?:aged?\s+(?:of\s+)?)?(\d+)\s*(?:-|to)\s*(\d+)", s)
    if ma and (ma.group(1), ma.group(2)) in AGE_BANDS:
        return AGE_BANDS[(ma.group(1), ma.group(2))]
    if s in ("true", "false"):
        return s == "true"
    if s == "null":
        return None
    e = _enum(s)
    return e if e is not None else _NOLIT


def _premask(cond: str, m: Masks) -> str:
    t = " " + cond + " "
    subs = [
        (r"\ball\s+of\s+an\s+empty\s+(?:list|group|set)\s+of\s+conditions(?:\s+(?:are|is)\s+(?:met|true)|\s+holds?)?(?:\s*,?\s*which\s+is\s+always\s+true)?", " EMPTYALL "),
        (r"\b(?:any|one)\s+(?:one\s+)?of\s+an\s+empty\s+(?:list|group|set)\s+of\s+conditions(?:\s+(?:is|are)\s+(?:met|true)|\s+holds?)?(?:\s*,?\s*which\s+is\s+never\s+true)?", " EMPTYANY "),
        (r"\b(?:is|are|was)\s+none\s+of\s+an\s+empty\s+(?:list|set)(?:\s+of\s+values)?(?:\s*,?\s*which\s+is\s+always\s+true)?", " OPNOTIN«lE» "),
        (r"\b(?:is|are|was)\s+not\s+(?:one|any)\s+of\s+an\s+empty\s+(?:list|set)(?:\s+of\s+values)?(?:\s*,?\s*which\s+is\s+always\s+true)?", " OPNOTIN«lE» "),
        (r"\b(?:is|are|was)\s+(?:one|any)\s+of\s+an\s+empty\s+(?:list|set)(?:\s+of\s+values)?(?:\s*,?\s*which\s+is\s+never\s+true)?", " OPIN«lE» "),
        (r"\bcontains?\s+any\s+of\s+an\s+empty\s+(?:list|set)(?:\s+of\s+(?:values|strings|words))?(?:\s*,?\s*(?:ignoring|regardless of)\s+case)?(?:\s*,?\s*which\s+is\s+never\s+true)?", " OPCONTAINS«lE» "),
        (r"\bcontains?\s+any\s+of\s+these\s*,?\s*(?:ignoring\s+case\s*)?:?\s*an\s+empty\s+(?:list|set)(?:\s+of\s+\w+)?(?:\s*,?\s*which\s+is\s+never\s+true)?", " OPCONTAINS«lE» "),
        (r"\b(?:is|are|was)\s+none\s+of\s+these\s*:?\s*an\s+empty\s+(?:list|set)(?:\s+of\s+\w+)?(?:\s*,?\s*which\s+is\s+always\s+true)?", " OPNOTIN«lE» "),
        (r"\b(?:is|are|was)\s+(?:one|any)\s+of\s+these\s*:?\s*an\s+empty\s+(?:list|set)(?:\s+of\s+\w+)?(?:\s*,?\s*which\s+is\s+never\s+true)?", " OPIN«lE» "),
        (r",?\s*\b(?:not\s+counting|excluding|without(?:\s+counting)?|leaving\s+out)\s+(?:this|the\s+current|the\s+present)\s+(?:one|event|transfer|payment|cash[\s-]*out|transaction)(?:\s+itself)?\s*,?", " CURNO "),
        (r",?\s*\b(?:this|the\s+current|the\s+present)\s+(?:one|event|transfer|payment|cash[\s-]*out|transaction)\s+(?:is\s+)?(?:not\s+(?:counted|included))\s*,?", " CURNO "),
        (r",?\s*\b(?:counting|including|with|plus|together\s+with|along\s+with|inclusive\s+of)\s+(?:this|the\s+current|the\s+present)\s+(?:one|event|transfer|payment|cash[\s-]*out|transaction)(?:\s+(?:too|as\s+well|itself))?(?:\s+if\s+it\s+(?:qualifies|is\s+[^,]{1,40}?)(?=\s*,|\s*$))?\s*,?", " CURYES "),
        (r",?\s*\b(?:this|the\s+current|the\s+present)\s+(?:one|event|transfer|payment|cash[\s-]*out|transaction)\s+(?:is\s+)?(?:also\s+)?(?:included|counted|counts|too|as\s+well)(?:\s+if\s+it\s+qualifies)?\s*,?", " CURYES "),
        (r",?\s*\b(?:counted|measured|reckoned)\s+(?:on|by)\s+(?:a|the)\s+(?:calendar|clock)\s+in\s+dhaka\s*,?|,?\s*\bby\s+the\s+dhaka\s+(?:clock|calendar)\s*,?|,?\s*\b(?:rounded|counted)\s+down\s*,?|,?\s*\bbefore\s+tonight\b\s*,?|,?\s*\bin\s+whole\s+minutes\s*,?", " "),
        (r"\b(?:is|are|was)\s+(?:missing\s+or\s+null|null\s+or\s+missing|missing|absent)\b", " ISMISSING "),
        # RL §1.7: is_missing is always "is missing or null"; a bare "is null" compares with the value null (eq)
        (r"\b(?:is|are|was)\s+null\b", " EQ null "),
        (r"\bno\s+more\s+than\b|\bnot\s+more\s+than\b|\bat\s+most\b", " NOMORETHAN "),
        (r"\bno\s+(?:fewer|less)\s+than\b|\bnot\s+less\s+than\b|\bat\s+least\b", " ATLEAST "),
        (r"\b(?:more|greater|higher|larger|bigger)\s+than\b", " MORETHAN "),
        (r"\b(?:less|fewer|lower|smaller)\s+than\b", " LESSTHAN "),
        (r"\bor\s+(?:more|greater|higher|above|over|larger|bigger)\b", " ORMORE "),
        (r"\bor\s+(?:less|fewer|lower|below|under|smaller)\b", " ORLESS "),
        (r"\b(?:is|was|are)\s+not\s+equal\s+to\b|\b(?:isn't|wasn't)\s+equal\s+to\b|\bdoes(?:\s+not|n't)\s+equal\b|\b(?:is|was)\s+(?:something|anything)\s+other\s+than\b|\b(?:is|was)\s+other\s+than\b|\b(?:someone|something|anyone|anything|anywhere|somewhere|one)\s+other\s+than\b|\b(?:is|was)\s+different\s+from\b|\bdiffers\s+from\b", " NEQ "),
        (r"\b(?:is|was|are)\s+equal\s+to\b|\bequals\b|\bequal\s+to\b|\b(?:is|was)\s+exactly\b", " EQ "),
        (r"\bon\s+top\s+of\s+(?:both\s+of\s+|all\s+of\s+|each\s+of\s+)?(?:those|that|these|this|them|it|all\s+that)\b\s*,?", " "),
        (r"\bin\s+addition(?:\s+to\s+(?:that|those|this|these))?\b\s*,?", " "),
        (r"\b(?:with\s+)?both\s+ends(?:\s+of\s+the\s+window)?\s+(?:are\s+)?(?:included|counted|inclusive)\b", " "),
        (r"\bcity\s+or\s+district\b", " city_or_district "),
        (r"\bdistrict\s+or\s+city\b", " city_or_district "),
        (r"\bat\s+this\s+bank\s+or\s+another\b", " "),
    ]
    for pat, rep in subs:
        t = re.sub(pat, rep, t)
    t = _mask_lists(t, m)
    # parentheses
    while True:
        mp = re.search(r"\(([^()]*)\)", t)
        if not mp:
            break
        t = t[:mp.start()] + m.add("p", mp.group(1)) + t[mp.end():]
    # lists of event-type nouns joined by , / or / and  ->  one token
    noun = rf"(?:(?:an?|any|the|made|making|sent|did|used|paid)\s+)?(?:{TYPE_ANY})"
    tl = re.compile(rf"{noun}(?:\s*(?:,\s*(?:or\s+|and\s+)?|\bor\s+|\band\s+){noun})+")
    t = tl.sub(lambda mt: m.add("t", mt.group(0)), t)
    t = re.sub(r"\s+", " ", t)
    return t


# ---------------------------------------------------------------- structure
SEP_WORDS = {",", ";", "and", "or", "nor", "but"}


class _Parser:
    def __init__(self, toks, m: Masks, problems):
        self.t, self.i, self.m, self.problems = toks, 0, m, problems

    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def match_seq(self, words):
        if self.t[self.i:self.i + len(words)] == words:
            self.i += len(words)
            return True
        return False

    def read_sep(self):
        kinds = []
        while self.peek() in SEP_WORDS:
            kinds.append(self.t[self.i])
            self.i += 1
        if not kinds:
            return None
        if "or" in kinds or "nor" in kinds:
            return "or"
        if "and" in kinds or "but" in kinds:
            return "and"
        return "comma"

    def next_conn(self):
        for w in self.t[self.i:]:
            if w in ("and", "or", "but"):
                return "and" if w == "but" else w
        return None

    def parse_list(self, mode, expected=None, commas=True):
        items = [self.parse_item()]
        kind = mode
        while self.i < len(self.t):
            save = self.i
            sep = self.read_sep()
            if sep is None:
                # junk between items: swallow one token into nothing
                self.problems.append(f"unexpected token {self.peek()!r}")
                self.i += 1
                continue
            if self.i >= len(self.t):
                break
            if sep == "comma":
                if mode is not None:
                    nc = self.next_conn()
                    if (nc is not None and nc != mode) or (nc is None and not commas):
                        self.i = save
                        break
            elif mode is not None and sep != mode:
                self.i = save
                break
            elif mode is None:
                if kind is None:
                    kind = sep
                elif sep != kind:
                    self.problems.append("mixed and/or at one level")
            items.append(self.parse_item())
        if any(_is_drop(x) for x in items):
            items = [x for x in items if not _is_drop(x)] or [{"all": []}]
        if expected and len(items) != expected:
            self.problems.append(f"spoken list said {expected} items, parsed {len(items)}")
        if len(items) == 1 and mode is None:
            return items[0]
        return {("any" if (kind or mode) == "or" else "all"): items}

    def group_marker(self):
        """Returns ('all'|'any', expected_count) if a list marker starts here, consuming it."""
        t, i = self.t, self.i

        def colon_within(n):
            for k in range(self.i, min(len(t), self.i + n)):
                if t[k] == ":":
                    self.i = k + 1
                    return True
            return False

        w = t[i:i + 6]
        # "N things (come together / hold / ...):"
        for k in range(0, 3):
            if len(w) > k + 1 and (w[k] in NUMWORDS or w[k].isdigit()) and w[k + 1] in ("things", "conditions", "checks", "parts"):
                pre = w[:k]
                n = NUMWORDS.get(w[k]) or int(w[k])
                kind = "any" if any(x in ("any", "one", "either") for x in pre) or "ATLEAST" in pre else "all"
                if pre and not all(x in ("all", "of", "these", "the", "following", "any", "one", "either", "ATLEAST", "each", "every") for x in pre):
                    break
                self.i = i + k + 2
                colon_within(6)
                return kind, n
        for words, kind in ((["both", "of", "the", "following"], "all"), (["both", "of", "these"], "all"), (["both", "of", "them"], "all"),
                            (["either", "of", "the", "following"], "any"), (["any", "one", "of", "them"], "any"),
                            (["all", "of", "these"], "all"), (["all", "of", "the", "following"], "all"), (["each", "of", "these"], "all"),
                            (["every", "one", "of", "these"], "all"), (["all", "these"], "all"), (["all", "of", "them"], "all"),
                            (["any", "one", "of", "these"], "any"), (["any", "of", "these"], "any"), (["ATLEAST", "one", "of", "these"], "any"),
                            (["one", "of", "these"], "any"), (["any", "one", "of", "the", "following"], "any"), (["any", "of", "the", "following"], "any"),
                            (["either", "of", "these"], "any"), (["ATLEAST", "one", "of", "the", "following"], "any")):
            if t[i:i + len(words)] == words:
                self.i = i + len(words)
                # optional "N things"
                if self.peek() in NUMWORDS and self.peek(1) in ("things", "conditions"):
                    n = NUMWORDS[self.peek()]
                    self.i += 2
                    colon_within(6)
                    return kind, n
                if not colon_within(5):
                    pass
                return kind, None
        return None

    def parse_item(self):
        for words in (["it", "is", "not", "the", "case", "that"], ["it's", "not", "the", "case", "that"],
                      ["it", "isn't", "the", "case", "that"], ["not", "the", "case", "that"], ["it", "is", "not", "true", "that"]):
            if self.match_seq(words):
                return {"not": self.parse_item()}
        if self.peek() == "both" and self.peek(1) != "of":
            self.i += 1
            return self.parse_list("and", commas=False)
        if self.peek() == "either" and self.peek(1) != "of":
            self.i += 1
            return self.parse_list("or", commas=False)
        if self.peek() == "neither":
            self.i += 1
            return {"not": self.parse_list("or")}
        gm = self.group_marker()
        if gm:
            kind, n = gm
            return self.parse_list("and" if kind == "all" else "or", n)
        if self.peek() == "EMPTYALL":
            self.i += 1
            return {"all": []}
        if self.peek() == "EMPTYANY":
            self.i += 1
            return {"any": []}
        words = []
        while True:
            while self.i < len(self.t) and self.t[self.i] not in SEP_WORDS:
                words.append(self.t[self.i])
                self.i += 1
            if self.peek() == "," and self.peek(1) not in SEP_WORDS and self.peek(1) is not None:
                j = self.i + 1
                nxt = []
                while j < len(self.t) and self.t[j] not in SEP_WORDS:
                    nxt.append(self.t[j])
                    j += 1
                tail = " ".join(nxt)
                if (not OPSIG.search(" ".join(words))
                        or re.match(r"(?:in|over|during|for|from)\s+the\s+(?:last\s+|past\s+)?\d+\s+minutes?\b(?!.*\b(?:is|was|are)\b)|(?:is|was|are|were|ORMORE|ORLESS|ATLEAST|NOMORETHAN|MORETHAN|LESSTHAN|EQ|NEQ|ISMISSING)\b", tail)):
                    self.i += 1
                    continue
            break
        if not words:
            self.problems.append("empty condition item")
            return {"all": []}
        return _atom(" ".join(words), self.m, self.problems)


# ---------------------------------------------------------------- atoms
OPSIG = re.compile(r"ORMORE|ORLESS|ATLEAST|NOMORETHAN|MORETHAN|LESSTHAN|ISMISSING|\bN?EQ\b|OP(?:NOT)?IN|OPCONTAINS|EMPTY|\b(?:is|was|are|were|it's|equals|been)\b|«q\d+»")
CMP_PRE = re.compile(r"\b(ATLEAST|NOMORETHAN|MORETHAN|LESSTHAN)\s+(?:the\s+number\s+)?(-?\d+)\b")
CMP_POST = re.compile(r"(?<![\w-])(-?\d+)((?:\s+(?!ORMORE|ORLESS)[^\s]+){0,3}?)\s+(ORMORE|ORLESS)\b")
OPMAP = {"ATLEAST": "gte", "ORMORE": "gte", "NOMORETHAN": "lte", "ORLESS": "lte", "MORETHAN": "gt", "LESSTHAN": "lt"}


def _unmask_p(s: str, m: Masks) -> str:
    s = re.sub(r"«p(\d+)»", lambda mm: " " + m.p[int(mm.group(1))] + " ", s)
    s = re.sub(r"«t(\d+)»", lambda mm: " " + m.t[int(mm.group(1))] + " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _atom(a: str, m: Masks, problems: list):
    a = re.sub(r"^(?:that|whether|if)\s+", "", a.strip())
    # age band said in words
    listed_or_neq = re.search(r"OP(?:NOT)?IN|\bNEQ\b", a)  # those carry their own operator: leave to the generic paths
    mb = re.search(r"\baged?\s+(?:of\s+|between\s+)?(\d+)\s*(?:-|to|–|and)\s*(\d+)\b", a)
    if mb and (mb.group(1), mb.group(2)) in AGE_BANDS and not listed_or_neq:
        return _finish("event.customer.age_band", "eq", AGE_BANDS[(mb.group(1), mb.group(2))], a, problems, neg=_neg(a))
    mb2 = re.search(r"(?<![\d-])(18-25|26-35|36-45|46-59)(?![\d-])", a)
    if mb2 and "«" not in a and not re.search(r"OP(?:NOT)?IN|NEQ", a):
        return _finish("event.customer.age_band", "eq", mb2.group(1), a, problems, neg=_neg(a))
    if re.search(r"\baged?\s+(?:of\s+)?60\s*(?:ORMORE|\+|and\s+(?:over|above|older)|or\s+older)|\b60\+", a) and not listed_or_neq:
        return _finish("event.customer.age_band", "eq", "60+", a, problems, neg=_neg(a))

    ms = re.search(r"\b(ATLEAST|NOMORETHAN|MORETHAN|LESSTHAN)\s+(?:the\s+string\s+)?«q(\d+)»|(?:the\s+string\s+)?«q(\d+)»\s+(ORMORE|ORLESS)", a)
    if ms:
        tok = ms.group(1) or ms.group(4)
        q = ms.group(2) or ms.group(3)
        return _leaf(a[:ms.start()] + " " + a[ms.end():], OPMAP[tok], m.q[int(q)], m, problems)
    # the event's place compared with the customer's home place
    if (re.search(r"(?:home|usual)\s+(?:city|district|geo|town|area|place|location|city_or_district)", a)
            and re.search(r"\bplace\b|\bwhere\b|\bmade\b|\blocation\b|\bgeo\b|\bhappened\b", a) and "«q" not in a):
        mv = re.search(r"\b(?:is|was|EQ)\s+(true|false)\s*$", a)
        mn = re.search(r"\bNEQ\s+(true|false)\s*$", a)
        if mv:
            return {"fact": "txn.geo_is_home", "op": "eq", "value": mv.group(1) == "true"}
        if mn:
            return {"fact": "txn.geo_is_home", "op": "neq", "value": mn.group(1) == "true"}
        neg = bool(re.search(r"\boutside\b|\baway\s+from\b|\bother\s+than\b|\belsewhere\b|\bnot\b|n't\b|NEQ", a))
        return {"fact": "txn.geo_is_home", "op": "eq", "value": not neg}
    if "ISMISSING" in a and (CMP_PRE.search(a) or CMP_POST.search(a)) and re.search(r"first", a):
        a = a.replace("ISMISSING", " never paid ")
    if "ISMISSING" in a:
        return _leaf(a.replace("ISMISSING", " "), "is_missing", None, m, problems)
    ml = re.search(r"(OPIN|OPNOTIN|OPCONTAINS)«l(\d+|E)»", a)
    if ml:
        vals = [] if ml.group(2) == "E" else m.l[int(ml.group(2))]
        op = {"OPIN": "in", "OPNOTIN": "not_in", "OPCONTAINS": "contains_any"}[ml.group(1)]
        return _leaf(a[:ml.start()] + " " + a[ml.end():], op, vals, m, problems)

    # numeric comparisons (one of them may be a feature's own threshold)
    cands = []
    for mm in CMP_PRE.finditer(a):
        cands.append((mm.start(), mm.end(), OPMAP[mm.group(1)], int(mm.group(2)), [(mm.start(), mm.end())]))
    for mm in CMP_POST.finditer(a):
        cands.append((mm.start(), mm.end(), OPMAP[mm.group(3)], int(mm.group(1)),
                      [(mm.start(1), mm.end(1)), (mm.start(3), mm.end(3))]))
    cands.sort()
    filt = None
    if len(cands) >= 2:
        def is_filter(c):
            return (c[2], c[3]) in (("gte", 10000), ("lte", 100))
        fc = [c for c in cands if is_filter(c)]
        if fc:
            pick = fc[0] if len(fc) == 1 else fc[0]
            filt = "amount_gte_10000" if pick[2] == "gte" else "amount_lte_100"
            cands.remove(pick)
            a = _cut(a, pick[4])
            cands = [c for c in cands]
            # recompute positions after cut
            return _atom_cmp(a, m, problems, filt)
        problems.append("several comparisons in one condition")
    if cands:
        return _atom_cmp(a, m, problems, filt)

    # NEQ / EQ with a value
    mo = re.search(r"\b(NEQ|EQ)\b\s+(.+)$", a)
    if mo:
        val = _literal(mo.group(2), m)
        if val is _NOLIT:
            problems.append(f"cannot read value {mo.group(2)!r}")
            val = mo.group(2)
        return _leaf(a[:mo.start()], "neq" if mo.group(1) == "NEQ" else "eq", val, m, problems)

    # "<fact> is <literal>"
    for mm in reversed(list(re.finditer(r"\b(?:is|was|are|were|be)\s+(?:set\s+to\s+|recorded\s+as\s+)?", a))):
        val = _literal(a[mm.end():], m)
        if val is not _NOLIT:
            return _leaf(a[:mm.start()], "eq", val, m, problems, value_text=a[mm.end():])
    # "<fact phrase> <quoted value>" e.g. "made in "Dhaka"", "with the memo "x""
    mq = re.search(r"«q(\d+)»\s*$", a)
    if mq:
        return _leaf(a[:mq.start()], "eq", m.q[int(mq.group(1))], m, problems)
    # predicate forms
    return _predicate(a, m, problems)


def _cut(a, spans):
    for s, e in sorted(spans, reverse=True):
        a = a[:s] + " " + a[e:]
    return re.sub(r"\s+", " ", a)


def _atom_cmp(a, m, problems, filt):
    c = None
    mm = CMP_PRE.search(a)
    if mm:
        c = (OPMAP[mm.group(1)], int(mm.group(2)), [(mm.start(), mm.end())])
    mm2 = CMP_POST.search(a)
    if mm2 and (c is None or mm2.start() < mm.start()):
        c = (OPMAP[mm2.group(3)], int(mm2.group(1)), [(mm2.start(1), mm2.end(1)), (mm2.start(3), mm2.end(3))])
    if c is None:
        problems.append("lost comparison")
        return {"fact": UNDEFINED, "op": "eq", "value": None}
    rest = _cut(a, c[2])
    return _leaf(rest, c[0], c[1], m, problems, filt=filt)


def _neg(a):
    return bool(re.search(r"\b(?:not|never|isn't|wasn't|aren't|doesn't|didn't|hasn't|haven't)\b|n't\b", a))


def _finish(fact, op, val, a, problems, neg=False):
    if neg:
        problems.append("negated enum predicate")
    return {"fact": fact, "op": op, "value": val}


def _leaf(phrase, op, value, m, problems, filt=None, value_text=None):
    fact = resolve(phrase, m, problems, filt=filt, value=value, op=op)
    return {"fact": fact, "op": op, "value": value}


def _predicate(a, m, problems):
    """Conditions said without a comparison word: booleans and plain-word enums."""
    s = _unmask_p(a, m)
    # event type: "it's a card payment", "the event is an MFS cash-out"
    mt = re.fullmatch(r"(?:it'?s|it\s+is|this\s+is|the\s+event\s+is|this\s+event\s+is|the\s+event\s+type\s+is|the\s+type\s+of\s+(?:the\s+)?event\s+is)\s+(?:an?\s+)?(.+?)(?:\s+event)?", s)
    if mt and _enum(mt.group(1)) and _enum(mt.group(1)) in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT"):
        return {"fact": "event.type", "op": "eq", "value": _enum(mt.group(1))}
    neg = _neg(s)
    # rails said in words: "sent by RTGS", "over the internal rail"
    mr = re.search(r"\b(?:by|over|via|on|through|using|across)\s+(?:the\s+)?(npsb|beftn|rtgs|internal)\b|\b(npsb|beftn|rtgs|internal)\s+(?:rail\s+)?transfer", s)
    if mr:
        return {"fact": "event.rail", "op": "neq" if neg else "eq", "value": (mr.group(1) or mr.group(2)).upper()}
    if re.search(r"\bsame\s+bank\b|\b(?:within|inside)\s+(?:the|this|our)\s+bank\b|\bat\s+this\s+bank\b", s):
        return {"fact": "event.rail", "op": "neq" if neg else "eq", "value": "INTERNAL"}
    # booleans
    fact = resolve(a, m, problems, op="eq", value=True, predicate=True)
    if fact == "counterparty.is_new":
        val = not bool(re.search(r"\bnot\s+(?:a\s+)?new\b|isn't\s+new|(?<!never\s)(?<!not\s)\bpaid\b.*\bbefore\b(?!.*never)", s)) or bool(re.search(r"never|not\s+(?:yet\s+)?paid|n't\s+(?:yet\s+)?paid|\bnew\b(?!.*\bnot\b)|first\s+time", s) and not re.search(r"\bnot\s+(?:a\s+)?new\b|isn't\s+new", s))
        return {"fact": fact, "op": "eq", "value": val}
    if fact in ("txn.geo_is_home", "counterparty.confirmed_fraud"):
        neg2 = neg or bool(re.search(r"\boutside\b|\baway\s+from\b|\bother\s+than\b|\belsewhere\b|\bdiffer", s))
        return {"fact": fact, "op": "eq", "value": not neg2}
    if fact == "event.success":
        ok = bool(re.search(r"succe|\bwork|(?:went|go|goes|gone)\s+through", s)) and not re.search(r"fail|unsuccess", s)
        return {"fact": fact, "op": "eq", "value": ok != neg if ok or not re.search(r"fail", s) else neg}
    # segment / entry mode said in words
    for pat, val in ENUM_WORDS:
        if re.search(pat, s):
            if val in ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL") and re.search(r"customer|segment|student|elderly|salaried|expat", s):
                return {"fact": "event.customer.segment", "op": "neq" if neg else "eq", "value": val}
            if val in ("ONLINE", "POS"):
                return {"fact": "event.entry_mode", "op": "neq" if neg else "eq", "value": val}
    if fact in (None, UNDEFINED) and _outcome_leftover(s):
        # outcome wording the strip list does not know yet (e.g. a leftover "the outgoing payment" or
        # "keep checking the others"):
        # it is not a condition, so drop it rather than AND an always-false leaf into the rule
        problems.append(f"dropped outcome leftover {s!r}")
        return {DROP: True}
    problems.append(f"cannot read condition {s!r}")
    return {"fact": fact or UNDEFINED, "op": "eq", "value": True}


DROP = "_drop"
_LEFT_WORDS = frozenset("""the a an it this that its their his her one and then also to for as with by of be been being should must will
gets get put on keep keeping continue continuing go going move check checking checked evaluate evaluating look looking at consider
considering run apply skip rest remaining other others further more later next following rules rule no any don't do not never
decline declined declining approve approved approving hold held holding freeze freezing frozen account account's customer customer's
sender sender's payer payer's owner owner's analyst analysts analyst's analysts' review reviewing decision outcome case suspected likely
possible payment transaction transfer event cash-out cashout cash out mfs card bill purchase charge withdrawal request outgoing current
present money , ; :""".split())
_LEFT_SIGNAL = re.compile(r"\b(?:declin\w*|approv\w*|hold|held|holding|freez\w*|frozen|analysts?|rules?|checking)\b"
                          rf"|^(?:the|this|that)\s+(?:[a-z-]+\s+)?{_OBJ_NOUN}$")


def _outcome_leftover(s: str) -> bool:
    s = s.lower().strip()
    words = re.findall(r"[a-z][a-z'-]*|[^\sa-z]", s)
    return bool(words) and all(w in _LEFT_WORDS for w in words) and bool(_LEFT_SIGNAL.search(s))


def _is_drop(c) -> bool:
    return isinstance(c, dict) and c.get(DROP) is True


# ---------------------------------------------------------------- fact resolution
def _has(s, pat):
    return re.search(pat, s) is not None


WINDOW_RE = re.compile(r"\b(\d+)\s+minutes?\s+(?:before|prior|preceding|leading\s+up)|\b(?:last|past|previous|preceding)\s+(\d+)\s+minutes?\b|\bwithin\s+(?:the\s+)?(?:last\s+)?(\d+)\s+minutes?\b|\b(?:in|over|during|for)\s+(?:the|those|these|that|same)\s+(\d+)\s+minutes?\b(?!\s+ago)")
CUR_RE = re.compile(r"CURYES|including\s+(?:this|the\s+current|the\s+present)|(?:this|the\s+current|the\s+present)\s+(?:one|event|payment|transfer|cash[\s-]*out|card\s+payment|transaction)\s+(?:is\s+)?(?:also\s+)?(?:included|counts?|counted|too|itself|as\s+well)|counting\s+(?:this|the\s+current)|plus\s+this\s+one|this\s+one\s+(?:included|too|as\s+well)|(?:together|along)\s+with\s+this|as\s+well\s+as\s+this|and\s+this\s+one|(?:inclusive\s+of|with)\s+this\s+one")
FEATURE_SIGNAL = re.compile(r"\bthat\s+(?:password\s+reset|device\s+change|transfer|mfs|cash|login|sim\s+swap|reset|change)|\bearlier\b|\bprevious(?:ly)?\b|\blatest\b|\bmost\s+recent(?:ly)?\b|\blast\b(?!\s+active)|\bnumber\s+of\b|\bhow\s+many\b|\btimes\b|\bdifferent\b|\bdistinct\b|\bunique\b|\bsum\b|\btotal\b|\btotalled\b|\badded\s+up\b|\bcombined\b|\blargest\b|\bbiggest\b|\bhighest\b|\bmaximum\b|\bsince\b|\bago\b|\balready\b|\bbefore\s+this\b|\bprior\b")


def _descriptor(s: str, filt):
    d = {}
    mw = WINDOW_RE.search(s)
    d["window"] = int(next(g for g in mw.groups() if g)) if mw else None
    d["cur"] = bool(CUR_RE.search(s))
    # strip mentions of the current event before reading history types
    h = re.sub(r"\b(?:this|the\s+current|the\s+present)\s+(?:one|event|payment|transaction|transfer|cash[\s-]*out|mfs\s+cash[\s-]*out|card\s+payment|bill\s+payment|login)\b", " ", s)
    h = re.sub(r"^\s*(?:it'?s|it\s+is)\s+an?\s+\w+", " ", h)
    if re.search(r"\boutgoing\b", h):
        types = set(OUT)
    else:
        types = set()
    for name, pat in TYPE_RE:
        if re.search(pat, h):
            types.add(name)
    d["types"] = frozenset(types)
    # measure
    if _has(s, r"\bminutes?\b") and _has(s, r"\b(?:since|ago|passed|elapsed|gone\s+by)\b|\bhow\s+long\b"):
        d["measure"] = "since"
    elif (_has(s, r"\b(?:memo|note|message|method|way|how)\b|\bnew\s+device\b|\bmoved\b.*\bto\b|\bswitched\b.*\bto\b")
          or (_has(s, r"\bdevice\s+after\b|\bchanged\b.*\bto\b|\breset\b(?:\s+\w+){0,3}?\s+(?:by|via|through|using|with)\b")
              and not _has(s, r"\bnumber\s+of\b|\bhow\s+many\b|\btimes\b|\bminutes?\b"))) and _has(s, r"\blatest\b|\blast\b|\bmost\s+recent|\bprevious\b|\bprior\b|\bearlier\b|\bthat\b"):
        d["measure"] = "last"
    elif _has(s, r"\blargest\b|\bbiggest\b|\bhighest\b|\bmaximum\b|\bmax\b|\bsingle\s+largest\b|\blargest\s+single\b"):
        d["measure"] = "max"
    elif (_has(s, r"\bsum\b|\btotal\b|\btotalled\b|\badded\s+up\b|\bcombined\b|\baltogether\b|\bin\s+all\b|\bamounts?\b.*\btogether\b"
                  r"|\b(?:add|adds|adding)\s+up\b|\b(?:amount|amounts|amounted|amounting|come|comes|came|coming)\s+to\b")
          # "the account sent out 5000 Taka or more in outgoing payments ...": a Taka threshold on what was sent is a sum
          or (filt is None and _has(s, r"\btaka\b") and _has(s, r"\b(?:sent|paid|spent|moved|transferred|cashed)\b")
              and not _has(s, r"\bnumber\s+of\b|\bhow\s+many\b|\btimes\b"))):
        d["measure"] = "sum"
    elif _has(s, r"\bdifferent\b|\bdistinct\b|\bunique\b|\bseparate\b"):
        d["measure"] = "distinct"
    else:
        d["measure"] = "count"
    # distinct field
    if d["measure"] == "distinct":
        if _has(s, r"\bagents?\b"):
            d["field"] = "agent_id"
        elif _has(s, r"\bdevices?\b(?!\s+changes?)") and not _has(s, r"\b(?:same|this|that|one)\s+device\b"):
            d["field"] = "device_id"
        elif _has(s, r"\b(?:customers|people|persons|users|individuals)\b"):
            d["field"] = "customer.id"
        elif _has(s, r"\baccounts\b|\bsenders\b|\bpayers\b|\bsending\s+accounts\b|\bsource\s+accounts\b"):
            d["field"] = "account_id"
        else:
            d["field"] = None
    # key
    keys = set()
    if _has(s, r"\b(?:same|this|that|one|single)\s+device\b(?!\s+changes?)|\bthe\s+device\b(?!\s+(?:changes?|used\b))|\bdevice's\b|\bon\s+it\b"):
        keys.add("device")
    if _has(s, r"\b(?:same|this|that|one|single)\s+card\b(?!\s+(?:payments?|transactions?))|\bthe\s+card\b(?!\s+(?:payments?|transactions?))|\bcard's\b"):
        keys.add("card")
    if _has(s, r"\bpayee\b|\bpayee's\b|\brecipient\b|\bcounterparty\b|\bbeneficiary\s+account\b"):
        keys.add("payee")
    if _has(s, r"\baccount\b(?!s)|\baccount's\b"):
        keys.add("account")
    if _has(s, r"\bcustomer\b(?!s)|\bcustomer's\b|\bthey\b|\btheir\b|\bthem\b|\bhe\b|\bshe\b|\bhis\b|\bher\b"):
        keys.add("customer")
    if _has(s, r"\b(?:same|this|that)\s+merchant\b|\bat\s+the\s+same\s+(?:shop|store)\b"):
        keys.add("merchant")
    d["hard_keys"] = set(re.findall(r"\bsame\s+(account|customer|card|device|payee|merchant)\b", s))
    d["keys"] = keys
    # filter
    f = filt
    if f is None:
        if _has(s, r"\bfail|\bunsuccessful|wrong\s+password|did\s*n[o']t\s+work|\bnot\s+succe"):
            f = "failed"
        elif _has(s, r"\bsuccess|\bsucceed|\bworked\b") or (_has(s, r"went\s+through") and _has(s, r"\blog")):
            f = "succeeded"
        elif _has(s, r"never\s+(?:been\s+)?paid|new\s+payees?|first[\s-]time|not\s+(?:yet\s+)?paid|n't\s+(?:yet\s+)?paid|never\s+paid|never\s+sent"):
            f = "new_payee"
        elif _has(s, r"\b10000\s+ORMORE|\bATLEAST\s+10000\b|ORMORE.*10000"):
            f = "amount_gte_10000"
        elif _has(s, r"\b100\s+ORLESS|\bNOMORETHAN\s+100\b|\bsmall\b"):
            f = "amount_lte_100"
    d["filter"] = f
    return d


def _resolve_feature(s: str, filt, m=None):
    from app import facts as F
    d = _descriptor(s, filt)
    if not d["types"] and m is not None and m.last_types and re.search(r"\b(?:ones|them|those|these|same\s+(?:sum|total|count|number|kind)|such\s+payments?|that\s+(?:one|event|payment|reset|change|swap|login))\b", s):
        d["types"] = m.last_types
        if not d["keys"] and m.last_keys:
            d["keys"] = m.last_keys
    if not d["types"]:
        return None, d
    if m is not None:
        m.last_types, m.last_keys = d["types"], d["keys"]
    cands = []
    for name, row in F.FEATURES.items():
        if row["measure"] != d["measure"] or frozenset(row["types"]) != d["types"]:
            continue
        if (row.get("window") or None) != d["window"]:
            continue
        if d["filter"] is not None and row.get("filter") != d["filter"]:
            continue
        if d["cur"] and not row.get("cur"):
            continue
        k = row["key"]
        if d["hard_keys"] and k not in d["hard_keys"]:
            continue
        if "merchant" in d["keys"]:
            continue
        if d["keys"] and k not in d["keys"] and not (k in ("account", "customer") and d["keys"] & {"account", "customer"}):
            continue
        if d["measure"] == "distinct" and d.get("field") and row.get("field") != d["field"]:
            continue
        cands.append(name)
    if len(cands) > 1:  # preferences: no unstated filter, cur as said, exact key
        def score(n):
            r = F.FEATURES[n]
            return ((r.get("filter") is None) == (d["filter"] is None),
                    bool(r.get("cur")) == d["cur"],
                    r["key"] in d["keys"])
        best = max(score(n) for n in cands)
        cands = [n for n in cands if score(n) == best]
    if len(cands) == 1:
        return cands[0], d
    if not cands:
        return UNDEFINED, d
    return cands[0], dict(d, ambiguous=cands)


FIELD_RULES = [  # (keyword, required pattern, forbidden pattern) checked in order on the fact phrase
    ("event.account_id", r"\bown\s+account\b|customer's\s+account\s+(?:id|number)", r"payee|beneficiar|recipient"),
    ("event.counterparty.first_seen", r"\bdate\b.*\bfirst|\bfirst\b.*\bdate\b|first[\s_]seen", r"\bdays\b"),
    ("event.customer.avg_monthly_out", r"average\s+monthly|monthly\s+average|avg\s+monthly|usually\s+(?:sends?|spends?|pays?)\s+out", r"percent|%"),
    ("counterparty.confirmed_fraud", r"fraudster|confirmed.*\bfraud|\bfraud\b.*confirmed|known\s+fraud", None),
    ("counterparty.is_new", r"never\s+(?:been\s+)?paid|not\s+(?:yet\s+)?paid|n't\s+(?:yet\s+)?paid|new\s+payee|payee.*\bnew\b|first\s+time|paid\s+.*before|never\s+sent", None),
    ("event.customer.home_geo", r"(?:home|usual)\s+(?:city|district|geo|town|area|place|location|city_or_district)", None),
    ("txn.hour", r"\bhour\b|o'clock|\bclock\b", None),
    ("account.balance", r"\bbalance\b|could\s+still\s+spend|can\s+still\s+spend|available\s+to\s+spend|left\s+to\s+spend|still\s+spend", None),
    ("event.beneficiary.bank", r"(?:beneficiar|saved\s+payee|saved\s+as).*\bbank\b|\bbank\b.*(?:beneficiar|saved)", None),
    ("event.beneficiary.name", r"(?:beneficiar|saved\s+payee|saved\s+as).*\bname\b|\bname\b.*(?:beneficiar|saved)", None),
    ("event.beneficiary.account_id", r"beneficiar|saved\s+as\s+a\s+payee|saved\s+payee", None),
    ("event.counterparty.bank", r"(?:payee|recipient|counterparty).*\bbank\b|\bbank\b.*(?:payee|recipient|counterparty)|\bbank\b", None),
    ("event.counterparty.name", r"(?:payee|recipient|counterparty).*\bname\b|\bname\b.*(?:payee|recipient|counterparty)", None),
    ("event.counterparty.account_id", r"\bpayee\b|\brecipient\b|\bcounterparty\b|\bpaid\s+to\b|\bsent\s+to\b", None),
    ("event.merchant.country", r"merchant.*\bcountry\b|\bcountry\b.*merchant", None),
    ("event.merchant.category", r"merchant.*(?:category|sells|kind|type|business)|(?:category|sells|kind|type).*merchant|\bmerchant\s+category", None),
    ("event.merchant.id", r"\bmerchant\b", None),
    ("event.biller_category", r"\bbiller\b|kind\s+of\s+bill|bill\s+(?:category|type|kind)|type\s+of\s+bill|category\s+of\s+(?:the\s+)?bill|\bbill\b", None),
    ("event.source_country", r"remittance|source\s+country|country.*(?:came|sent|from)|came\s+from|from\s+abroad|\bcountry\b", None),
    ("event.agent_id", r"\bagent\b", None),
    ("event.source", r"salary|\bsource\b|who\s+paid|employer|\bpayer\b", None),
    ("event.card_id", r"\bcard\b", None),
    ("event.entry_mode", r"entry\s+mode|\bonline\b|point\s+of\s+sale|\bpos\b|in\s+person|how\s+the\s+card\s+was\s+used", None),
    ("event.old_device_id", r"\bold\s+device|previous\s+device|device\s+before|former\s+device|device\s+.*\bfrom\b", None),
    ("event.new_device_id", r"\bnew\s+device|device\s+after|moved\s+to|device\s+.*\bto\b", None),
    ("event.method", r"\bmethod\b|how\s+.*\breset|reset(?:\s+\w+){0,3}?\s+(?:by|via|through|using|with)\b|way\s+.*reset", None),
    ("event.device_id", r"\bdevice\b", None),
    ("event.memo", r"\bmemo\b|\bnote\b|\bmessage\b|\bdescription\b|\breference\b|\bwrote\b", None),
    ("event.rail", r"\brail\b|\bnpsb\b|\bbeftn\b|\brtgs\b", None),
    ("event.customer.segment", r"\bsegment\b|\bstudent|\bsalaried\b|\bbusiness\b|\belderly\b|\bexpat|\bgeneral\b", None),
    ("event.customer.age_band", r"\bage\s+band\b|\bage\s+group\b|\baged?\b|\byears?\s+old\b|\bage\b", None),
    ("event.customer.account_age_days", r"account\s+(?:was\s+)?(?:opened|created)|opened|account\s+age|age\s+of\s+(?:the\s+|their\s+)?account|days?\s+old|has\s+existed|been\s+open", None),
    ("event.customer.last_active_days", r"last\s+active|last\s+activity|was\s+(?:last\s+)?active|inactive|been\s+active|activity", None),
    ("txn.amount_pct_of_monthly_avg", r"percent|percentage|%", None),
    ("event.success", r"\bsucce|\bworked\b|\bfailed\b|login", None),
    ("event.ref_seq", r"\bseq\b|\bref\b|refers?\s+to|sequence\s+number", None),
    ("event.verdict", r"\bverdict\b", None),
    ("event.account_id", r"own\s+account|account\s+(?:id|number)|\baccount\s+used\b", None),
    ("event.customer.id", r"customer\s+(?:id|identifier|number)|\bthe\s+customer\b", None),
    ("event.account_id", r"\baccount\b", None),
    ("event.geo", r"\bgeo\b|where\b|location|\bplace\b|city_or_district|\bcity\b|\bdistrict\b|\bmade\s+in\b|\bfrom\b|\btown\b", None),
    ("event.type", r"\btype\b|\bkind\s+of\s+event\b", None),
    ("event.amount", r"\bamount\b|\btaka\b|\bsum\b|\bvalue\b|\bsize\b|\bworth\b|\bfor\b", None),
]
EARLY_BUILTINS = [  # history-like wording that belongs to built-ins / customer fields, checked before features
    ("counterparty.mins_since_beneficiary_add", r"beneficiar|saved\s+(?:this\s+|the\s+)?payee|added\s+(?:this|the)\s+payee", r"\bminute"),
    ("counterparty.first_seen_days", r"\bfirst\b.*\b(?:paid|pay|paying|payment|sent|transfer)|\b(?:paid|paying)\b.*\bfirst\b", r"\bdays?\b"),
    ("event.customer.last_active_days", r"last\s+active|last\s+activity|was\s+(?:last\s+)?active|inactive|been\s+active|since\s+(?:the\s+customer|they)\s+(?:was|were)\s+active|last\s+(?:did\s+anything|used)", r"\bdays?\b"),
    ("event.customer.account_age_days", r"account\s+(?:was\s+)?(?:opened|created)|opened\s+(?:the|their|this)\s+account|account\s+age|age\s+of\s+(?:the\s+|their\s+)?account|days?\s+old|has\s+existed|been\s+open", r"\bdays?\b"),
    ("txn.amount_pct_of_monthly_avg", r"percent|percentage|%", None),
]
_PAYEE_REF = re.compile(r"\bpayee\b|\brecipient\b|\bcounterparty\b|\b(?:this|the|that)\s+beneficiary\b(?!\s+adds?\b)"
                        r"|\baccount\s+(?:being\s+)?paid\b|\bperson\s+(?:being\s+)?paid\b")
UNDEF_HINT = re.compile(r"\bcurrency\b|\bscore\b|\brating\b|\brisk\b|\bincome\b|\bcredit\s+limit\b|\bloyalty\b|\bvelocity\b|\bip\b|\bemail\b|\bphone\b|\bbrowser\b")


def resolve(phrase: str, m: Masks, problems: list, filt=None, value=None, op=None, predicate=False):
    s = _unmask_p(phrase, m)
    s = re.sub(r"«q\d+»", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    for kw, pat, need in EARLY_BUILTINS:
        if _has(s, pat) and (need is None or _has(s, need)):
            if kw == "counterparty.mins_since_beneficiary_add" and not _PAYEE_REF.search(s):
                # the table only defines "since this customer last added THIS PAYEE as a beneficiary";
                # a customer-level "latest beneficiary add" is not a keyword, so it reads as missing (RL 1.6 item 5)
                problems.append(f"beneficiary add without this payee: no keyword fits {s!r}")
                return UNDEFINED
            return kw
    if UNDEF_HINT.search(s):
        return UNDEFINED
    if WINDOW_RE.search(s) or FEATURE_SIGNAL.search(s) or filt:
        kw, d = _resolve_feature(s, filt, m)
        if kw is not None and not (kw == UNDEFINED and not (d["window"] or d["measure"] != "count" or WINDOW_RE.search(s) or _has(s, r"\bnumber\s+of\b|\bhow\s+many\b|\btimes\b"))):
            if d.get("ambiguous"):
                problems.append(f"ambiguous feature {d['ambiguous']} for {s!r}")
            if kw == UNDEFINED:
                problems.append(f"no feature fits {s!r} ({d['measure']}, {sorted(d['types'])}, {d['window']}, cur={d['cur']}, filter={d['filter']}, keys={sorted(d['keys'])})")
            return kw
    if predicate:
        for kw in ("counterparty.confirmed_fraud", "counterparty.is_new"):
            rule = next(r for r in FIELD_RULES if r[0] == kw)
            if _has(s, rule[1]):
                return kw
        if _has(s, r"(?:home|usual)\s+(?:city|district|geo|town|area|place|location|city_or_district)"):
            return "txn.geo_is_home"
        if _has(s, r"\bsucce|\bunsucce|\bwork(?:ed|s)?\b|\bfail(?:ed|s)?\b|(?:went|go|goes|gone)\s+through") and _has(s, r"log"):
            return "event.success"
        return None
    # geo vs home geo: comparing to a literal place is the event's own field
    home = r"(?:home|usual)\s+(?:city|district|geo|town|area|place|location|city_or_district)"
    if _has(s, home) and (isinstance(value, bool)
                          or _has(re.sub(home, " ", s), r"\bmade\b|\bhappened\b|\bwhere\b|\bplace\b|\blocation\b|\bgeo\b")):
        return "txn.geo_is_home"  # the event's place compared with home, whatever the value's type
    if re.match(r"(?:its|their|the\s+same\s+one's)\b", s) and m.last_entity and not re.search(r"payee|beneficiar|merchant|recipient", s):
        s = m.last_entity + " " + s
    ef = _enum_field(value)
    for kw, pat, forbid in FIELD_RULES:
        if _has(s, pat) and not (forbid and _has(s, forbid)):
            if kw == "event.counterparty.account_id" and isinstance(value, bool):
                continue
            if ef and kw in GENERIC and kw != ef:
                return ef
            for pre, ent in (("event.beneficiary.", "beneficiary"), ("event.counterparty.", "payee"), ("event.merchant.", "merchant")):
                if kw.startswith(pre):
                    m.last_entity = ent
            return kw
    if ef:
        return ef
    problems.append(f"no keyword fits {s!r}")
    return UNDEFINED


GENERIC = {"event.customer.id", "event.type", "event.account_id", "event.geo", "event.source", "event.amount"}
ENUM_FIELD = {**{v: "event.rail" for v in ("NPSB", "BEFTN", "RTGS", "INTERNAL")},
              **{v: "event.customer.segment" for v in ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL")},
              **{v: "event.customer.age_band" for v in ("18-25", "26-35", "36-45", "46-59", "60+")},
              "ONLINE": "event.entry_mode", "POS": "event.entry_mode", "FRAUD": "event.verdict", "LEGIT": "event.verdict",
              **{v: "event.type" for v in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN", "SIM_SWAP", "DEVICE_CHANGE",
                                           "PASSWORD_RESET", "BENEFICIARY_ADD", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT")}}


def _enum_field(value):
    vals = value if isinstance(value, list) else [value]
    fields = {ENUM_FIELD.get(v) if isinstance(v, str) else None for v in vals}
    return fields.pop() if len(fields) == 1 and None not in fields else None


# ---------------------------------------------------------------- top level
def compile_text(text: str):
    """English rule text -> ({"when","then","stop"}, problems)."""
    problems = []
    m = Masks()
    t = QUOTE_RE.sub(lambda mm: m.add("q", next(g for g in mm.groups() if g is not None)), text)
    t = t.replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", " - ")
    t = re.sub(r"\s+", " ", t).lower()
    then, stop = _outcome(t, problems)
    c = t
    for pat in OUTCOME_STRIP:
        c = re.sub(pat, " ", c)
    back = re.search(r"\b(?:if|when|whenever|once)\s+(both|all(?:\s+(?:of\s+)?(?:these|those|them|three|four|five|the\s+above|that|this|it))?|all\s+(?:three|four|five)\s+of\s+(?:these|those|them)|either(?:\s+of\s+(?:these|those|them))?|any(?:\s+(?:one\s+)?of\s+(?:these|those|them))?|(?:at\s+least\s+)?one\s+of\s+(?:these|those|them)|they|so|(?:that|this|these|those)(?:\s+(?:is|are)\s+the\s+case)?)\s*(?:(?:are|is|holds?|apply|applies|happen|happens)(?:\s+(?:all\s+)?(?:true|met|together))?)?\s*,", c)
    if back and re.search(r"[a-z0-9«]", c[:back.start()]):
        kind = "any one of these" if re.match(r"(?:either|any|at\s+least|one\b)", back.group(1)) else "all of these"
        sents = [x for x in re.split(r"\s*\.\s*", c[:back.start()]) if re.search(r"[a-z0-9«]", x)]
        c = kind + " : " + " , ".join(sents) if len(sents) > 1 else (sents[0] if sents else "")
    else:
        mi = re.search(r"\b(?:if|when|whenever|in\s+case|provided\s+(?:that\s+)?|as\s+long\s+as|should)\b", c)
        if mi:
            c = c[mi.end():]
    c = re.sub(r"(?:(?<=\.)|^)\s*(?:one|two|three|four|five|first(?:ly)?|second(?:ly)?|third(?:ly)?|fourth(?:ly)?|finally|lastly)\s*[:,]", " ", c)
    c = re.sub(r"\s*\.\s*", " . ", c)
    # condition ends at the first sentence break that is followed only by leftovers
    parts = [p for p in c.split(" . ")]
    keep = [p for p in parts if re.search(r"[a-z0-9«]", re.sub(r"\b(?:then|and|or|so|it|this|rule|that)\b|[,;:]", " ", p))]
    if len(keep) > 1 and re.search(r"(?:following|these|things|conditions|both|all|them)(?:\s+(?:two|three|four|five|six|\d+))?(?:\s+(?:things|conditions))?(?:\s+(?:are|is|hold|holds|apply|applies)(?:\s+all)?(?:\s+(?:true|met))?)?\s*:?\s*$", keep[0]):
        c = keep[0].rstrip(" :") + " : " + " , ".join(keep[1:])
    else:
        c = " , and ".join(keep) if len(keep) > 1 else (keep[0] if keep else "")
    c = re.sub(r"^[\s,;:]*(?:then\b)?", "", c)
    for _ in range(3):
        c = re.sub(r"(?:[\s,;:.]|\bthen\b|\band\b|\bor\b)+$", "", c)
    c = re.sub(r"(?:\s*,\s*){2,}", " , ", c)
    c = _premask(c, m)
    toks = re.sub(r"([,;:])", r" \1 ", c).split()
    # drop a leading separator
    while toks and toks[0] in SEP_WORDS:
        toks.pop(0)
    if not toks:
        problems.append("empty condition")
        when = {"all": []}
    else:
        p = _Parser(toks, m, problems)
        when = p.parse_list(None)
    return {"when": when, "then": then, "stop": stop}, problems


def _depth(c):
    if "all" in c or "any" in c:
        return 1 + max([_depth(x) for x in c.get("all", c.get("any", []))] or [0])
    if "not" in c:
        return 1 + _depth(c["not"])
    return 1


_cache: dict = {}


async def compile_rule(text: str) -> dict:
    if text in _cache:
        return _cache[text]
    try:
        rule, problems = compile_text(text)
    except Exception as e:  # never let a text kill the night
        log.exception("parser crashed")
        rule, problems = {"when": {"any": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": False}, [f"crash: {e}"]
    if problems:
        log.warning("parser unsure (%s) on: %s", "; ".join(problems), text)
        try:
            from app import llm
            alt = await llm.compile_rule(text, rule, problems)
            if alt:
                rule = alt
        except Exception:
            log.exception("llm fallback failed")
    _cache[text] = rule
    return rule


async def compile_ruleset(ruleset: dict) -> dict:
    from app import facts as F
    rules = [r for r in (ruleset.get("rules") or []) if isinstance(r, dict) and r.get("enabled") is True]
    rules.sort(key=lambda r: (r.get("priority", 0), str(r.get("id", ""))))
    compiled = await asyncio.gather(*(compile_rule(str(r.get("text", ""))) for r in rules))
    out = [dict(c, id=r.get("id"), priority=r.get("priority")) for r, c in zip(rules, compiled)]
    default = ruleset.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    return {"version": ruleset.get("version"), "default": default, "rules": out, "facts": F.facts_read(out)}
