"""Turns the desk's spoken rules (Rule Language 1.7) into compiled rules.

Pipeline per rule text:
  1. pull the OUTCOME out (decision / reason / freeze / stop) - fixed vocabulary
  2. what is left is the CONDITION: split it into atoms + structure words
     (both/and, either/or, all of these:, any of these:, N things:, it is not the case that)
  3. each atom -> one leaf {fact, op, value}: subject catalog + operator phrases + literals
If the parser cannot make sense of a rule and ANTHROPIC_API_KEY is set, an LLM fallback is tried.
No custom rules are added: an unknown subject becomes a *missing* fact ("unknown.*"), as the spec says.
"""
from __future__ import annotations

import os
import re

from engine import FEATURES, BUILTINS


class CompileError(Exception):
    pass


REASONS = {"account takeover": "ACCOUNT_TAKEOVER", "mule activity": "MULE_ACTIVITY",
           "social engineering scam": "SOCIAL_ENGINEERING_SCAM", "card testing": "CARD_TESTING",
           "dormant reactivation": "DORMANT_REACTIVATION"}
DECISIONS = {"approve": "APPROVE", "hold": "HOLD", "decline": "DECLINE"}
FILL = set("then once that matches match happens it this when if whenever and so also in case all of them "
           "they are met true come together is the rule applies a an to as with for do does".split())


# =========================================================================== public API
def compile_ruleset(rs: dict) -> dict:
    rules = []
    for r in rs["rules"]:
        if not r.get("enabled", True):
            continue
        rules.append(compile_rule(r))
    rules.sort(key=lambda r: (r["priority"], r["id"]))
    reads = []
    for r in rules:
        for f in _facts(r["when"]):
            if not f.startswith("event.") and f not in reads:
                reads.append(f)
    return {"default": rs["default"], "rules": rules, "reads": reads}


def compile_rule(r: dict) -> dict:
    try:
        parsed = compile_text(r["text"])
        if _has_unknown(parsed["when"]) and os.environ.get("ANTHROPIC_API_KEY"):
            raise CompileError("unknown subject, trying LLM")
    except CompileError as e:
        parsed = None
        if os.environ.get("ANTHROPIC_API_KEY"):
            try:
                from llm_fallback import llm_compile
                parsed = llm_compile(r["text"])
            except Exception as e2:  # noqa: BLE001
                raise CompileError(f"{r.get('id')}: {e}; llm: {e2}")
        if parsed is None:
            raise CompileError(f"{r.get('id')}: {e}")
    return {"id": r["id"], "priority": r["priority"], "when": parsed["when"],
            "then": parsed["then"], "stop": parsed["stop"]}


def _facts(c):
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any")):
            yield from _facts(x)
    elif "not" in c:
        yield from _facts(c["not"])
    else:
        yield c["fact"]


def _has_unknown(c):
    return any(f.startswith("unknown.") for f in _facts(c))


# =========================================================================== text -> rule
def norm(t: str) -> str:
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", t).strip()


def _cut(low, pat):
    m = re.search(pat, low)
    if not m:
        return low, None
    return low[:m.start()] + " " + low[m.end():], m


def compile_text(text: str) -> dict:
    t = norm(text)
    qv: list[str] = []

    def q(m):
        qv.append(m.group(1))
        return f" qzq{len(qv) - 1}qzq "
    t = re.sub(r'"((?:[^"\\]|\\.)*)"', q, t)
    low = t.lower()

    # ---- outcome
    low, m = _cut(low, r"(?:,?\s*and\s+)?don'?t check any further rules")
    if m:
        stop = True
    else:
        low, m = _cut(low, r"(?:,?\s*and\s+)?keep checking the rest")
        if not m:
            raise CompileError("no stop/continue phrase")
        stop = False
    low, m = _cut(low, r"(?:,?\s*and\s+)?freeze the account")
    freeze = bool(m)
    low, m = _cut(low, r"\bas (?:an? )?(account takeover|mule activity|social engineering scam|card testing|"
                       r"dormant reactivation)\b|\bwith no fraud reason\b")
    if not m:
        raise CompileError("no reason phrase")
    reason = REASONS[m.group(1)] if m.group(1) else "NONE"
    low, m = _cut(low, r"\b(approve|hold|decline)\s+it\b(?:\s+for the analysts)?")
    if not m:
        raise CompileError("no decision phrase")
    decision = DECISIONS[m.group(1)]
    then = {"decision": decision, "reason": reason}
    if decision == "DECLINE":
        then["freeze"] = freeze

    # ---- condition text
    low = re.sub(r",?\s*which is (?:always|never) true", "", low)
    low = re.sub(r"(?:all|every one) of an empty (?:list|group) of conditions(?: are| is)?(?: met)?", " allempty ", low)
    low = re.sub(r"any (?:one )?of an empty (?:list|group) of conditions(?: is| are)?(?: met)?", " anyempty ", low)
    sents = [s for s in re.split(r"(?<=[.;!])\s+", low) if s.strip()]
    kept = []
    for s in sents:
        words = re.findall(r"[a-z0-9']+", s)
        content = [w for w in words if w not in FILL]
        if len(content) >= 2 or re.search(r"allempty|anyempty", s):
            kept.append(s.strip(" .;!,"))
    cond = ", and ".join(kept)
    cond = re.sub(r"\b(?:then|in that case|otherwise)\b", " ", cond)
    cond = re.sub(r"^\W*(?:if|when|whenever|where|once|in case|given that|provided that)\b", "", cond.strip())
    cond = re.sub(r"\s+", " ", cond)
    cond = re.sub(r"(?:,\s*){2,}", ", ", cond).strip(" ,.;")
    cond = re.sub(r"^(?:and|or)\b[\s,]*", "", cond)
    cond = re.sub(r"[\s,]*\b(?:and|or)$", "", cond).strip(" ,")
    if not cond:
        raise CompileError("empty condition")
    return {"when": parse_condition(cond, qv), "then": then, "stop": stop}


# =========================================================================== structure
TOKEN_RE = re.compile(
    r"(it is not the case that|\bboth\b|\beither\b"
    r"|\b(?:any (?:one )?of|at least one of) (?:these|the following)[^:,]*:"
    r"|\b(?:all|every one) of (?:these|the following)[^:,]*:"
    r"|\b\w+ things\b[^:,]*:"
    r"|,|\band\b|\bor\b|:)")


def _prep(cond: str, qv):
    c = cond
    c = re.sub(
        r"[(\s,]*(?:(?:where\s+)?(?:the\s+current|this)\s+[\w-]+\s+does\s+not\s+count"
        r"|(?:not\s+(?:counting|including)|excluding)\s+(?:this|the\s+current|it)(?:\s+[\w-]+)?)[)\s,]*",
        " ", c)
    c = re.sub(
        r"[(\s,]*(?:(?:where\s+)?(?:the\s+current|this)\s+[\w-]+\s+(?:also\s+)?counts(?:\s+if\s+it\s+qualifies)?"
        r"|(?:with\s+)?(?:the\s+current|this)\s+[\w-]+\s+included"
        r"|\b(?:counting|including|plus)\s+(?:this|the\s+current|it)(?:\s+[\w-]+)?)[)\s,]*",
        " including_current ", c)
    c = re.sub(r"\([^)]*\)", " ", c)
    c = re.sub(r"on top of (?:both|all) of (?:those|these|them)|on top of (?:that|those|these|both|all)"
               r"|in addition to (?:both |all )?(?:of )?(?:those|these|that)", " ", c)
    c = re.sub(r",?\s*both ends(?: of the window)? included\s*,?", " ", c)
    c = re.sub(r",?\s*rounded down\s*,?", " ", c)
    c = re.sub(r",?\s*counted on a calendar in dhaka\s*,?", " ", c)
    c = re.sub(r"\b(?:is\s+)?missing\s+or\s+null\b|\bis\s+null\s+or\s+missing\b", " ismissing ", c)
    c = re.sub(r"(?:a\s+)?transfers?,? (?:mfs )?cash-?outs?,? card payments?,? or bill payments?", " outgoing_kinds ", c)
    c = re.sub(r"transfers? or (?:mfs )?cash-?outs?", " transfers_or_cashouts ", c)
    c = re.sub(r"(?:transfers? or logins?|logins? or transfers?)", " transfers_or_logins ", c)
    c = re.sub(r"\bor (?:more|higher|older)\b", "ormore", c)
    c = re.sub(r"\bor (?:less|fewer|lower)\b", "orless", c)
    c = re.sub(r"\b(is (?:one|none) of) (?:these|the following)\s*:", r"\1", c)
    c = re.sub(r"contains any of (?:these|the following),?\s*(?:ignoring case)?\s*:?", " containsany ", c)
    c = re.sub(r",?\s*ignoring case\b", " ", c)
    c = re.sub(r"an empty list of values", " emptylist ", c)
    lists: list[list[str]] = []

    def lst(m):
        items = [qv[int(i)] for i in re.findall(r"qzq(\d+)qzq", m.group(0))]
        lists.append(items)
        return f" lstl{len(lists) - 1}lstl "
    c = re.sub(r"qzq\d+qzq(?:\s*(?:,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+)qzq\d+qzq)+", lst, c)
    return c, lists


def parse_condition(cond: str, qv):
    c, lists = _prep(cond, qv)
    toks = []
    for part in TOKEN_RE.split(c):
        p = part.strip()
        if not p:
            continue
        if TOKEN_RE.fullmatch(p):
            if p == "it is not the case that":
                toks.append(("NOT", p))
            elif p == "both":
                toks.append(("BOTH", p))
            elif p == "either":
                toks.append(("EITHER", p))
            elif re.match(r"(?:any|at least one)", p):
                toks.append(("ANYL", p))
            elif re.match(r"(?:all|every)", p):
                toks.append(("ALLL", p))
            elif p.endswith(":") and "things" in p:
                toks.append(("ALLL", p))
            elif p == ",":
                toks.append(("COMMA", p))
            elif p == "and":
                toks.append(("AND", p))
            elif p == "or":
                toks.append(("OR", p))
            # lone ':' ignored
        else:
            toks.append(("ATOM", p))
    # merge ", and" / ", or"
    merged = []
    for tk in toks:
        if merged and merged[-1][0] == "COMMA" and tk[0] in ("AND", "OR"):
            merged[-1] = tk
        else:
            merged.append(tk)
    p = _Parser(merged, qv, lists)
    node = p.expr()
    if p.i != len(merged):
        raise CompileError(f"unparsed tokens near {merged[p.i:p.i + 3]}")
    return node


class _Parser:
    def __init__(s, toks, qv, lists):
        s.t, s.i, s.qv, s.lists = toks, 0, qv, lists

    def peek(s, k=0):
        return s.t[s.i + k][0] if s.i + k < len(s.t) else None

    def skip(s, *kinds):
        while s.peek() in kinds:
            s.i += 1

    def unit(s):
        k = s.peek()
        if k == "ATOM":
            a = s.t[s.i][1]
            s.i += 1
            return parse_atom(a, s.qv, s.lists)
        if k == "NOT":
            s.i += 1
            return {"not": s.unit()}
        if k == "BOTH":
            s.i += 1
            a = s.unit()
            s.skip("AND", "COMMA")
            return {"all": [a, s.unit()]}
        if k == "EITHER":
            s.i += 1
            items = [s.unit()]
            while s.peek() in ("OR", "COMMA") and s.peek(1) in ("ATOM", "NOT", "BOTH", "EITHER", "ALLL", "ANYL"):
                s.i += 1
                items.append(s.unit())
            return {"any": items}
        if k in ("ALLL", "ANYL"):
            s.i += 1
            items = [s.unit()]
            while s.peek() in ("COMMA", "AND", "OR") and s.peek(1) in ("ATOM", "NOT", "BOTH", "EITHER", "ALLL", "ANYL"):
                s.i += 1
                items.append(s.unit())
            return {"all" if k == "ALLL" else "any": items}
        raise CompileError(f"unexpected token {k}")

    def expr(s):
        groups, cur = [], [s.unit()]
        while s.peek() in ("AND", "OR", "COMMA"):
            k = s.peek()
            s.i += 1
            if s.peek() is None:
                break
            u = s.unit()
            if k == "OR":
                groups.append(cur)
                cur = [u]
            else:
                cur.append(u)
        groups.append(cur)
        ands = [g[0] if len(g) == 1 else {"all": g} for g in groups]
        return ands[0] if len(ands) == 1 else {"any": ands}


# =========================================================================== atoms
WIN1 = re.compile(r"(?:\b(?:whose\s+time\s+is\s+)?(?:in|during|over|within|across)\s+)?(?:the\s+)?"
                  r"(?:(?:last|past|previous|preceding)\s+)?(\d+)\s+minutes?\s+"
                  r"(?:before|prior to|leading up to|up to)\s+(?:this|the(?:\s+current)?|it\b)(?:\s+[\w-]+)?")
WIN2 = re.compile(r"\b(?:in|during|over|within|across)\s+(?:the\s+)?(?:last|past|previous|preceding)\s+(\d+)\s+minutes?")

ENUMS = {
    "event.customer.segment": {"students": "STUDENT", "student": "STUDENT", "salaried": "SALARIED",
                               "business": "BUSINESS", "elderly": "ELDERLY", "expat families": "EXPAT_FAMILY",
                               "expat family": "EXPAT_FAMILY", "expat": "EXPAT_FAMILY", "general": "GENERAL"},
    "event.rail": {"npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL"},
    "event.entry_mode": {"online": "ONLINE", "point of sale": "POS", "pos": "POS", "in person": "POS"},
    "event.verdict": {"fraud": "FRAUD", "legit": "LEGIT", "legitimate": "LEGIT"},
}
BANDS = [("18-25", "18-25"), ("26-35", "26-35"), ("36-45", "36-45"), ("46-59", "46-59"),
         ("60+", "60+"), ("60 ormore", "60+"), ("60ormore", "60+")]
TYPEWORDS = [("mfs cash-out", "MFS_CASHOUT"), ("mfs cashout", "MFS_CASHOUT"), ("cash-out", "MFS_CASHOUT"),
             ("card payment", "CARD_TXN"), ("bill payment", "BILL_PAY"), ("transfer", "TRANSFER"),
             ("device change", "DEVICE_CHANGE"), ("sim swap", "SIM_SWAP"), ("password reset", "PASSWORD_RESET"),
             ("beneficiary add", "BENEFICIARY_ADD"), ("salary credit", "SALARY_CREDIT"),
             ("incoming remittance", "REMITTANCE_IN"), ("remittance", "REMITTANCE_IN"),
             ("analyst verdict", "ANALYST_VERDICT"), ("login", "LOGIN")]

# (regex, keyword, kind, enum-key)   -- event fields; first match wins
EVENT_FIELDS = [
    (r"\bmemo\b", "event.memo", "str"),
    (r"(?:payee|counterparty)'?s? bank|bank of the payee", "event.counterparty.bank", "str"),
    (r"(?:payee|counterparty)'?s? name|name of the payee", "event.counterparty.name", "str"),
    (r"date .{0,30}first paid|first[ _]seen date", "event.counterparty.first_seen", "str"),
    (r"(?:payee|counterparty)'?s? account|payee account|account of the payee|\b(?:the )?(?:payee|counterparty)\b",
     "event.counterparty.account_id", "str"),
    (r"beneficiary.{0,25}bank", "event.beneficiary.bank", "str"),
    (r"beneficiary.{0,25}name", "event.beneficiary.name", "str"),
    (r"beneficiary.{0,25}account|saved (?:payee|beneficiary)", "event.beneficiary.account_id", "str"),
    (r"\bagent\b", "event.agent_id", "str"),
    (r"merchant'?s? country|merchant country|country of the merchant", "event.merchant.country", "str"),
    (r"merchant'?s? category|merchant category|category of the merchant|merchant sells", "event.merchant.category", "str"),
    (r"\bmerchant\b", "event.merchant.id", "str"),
    (r"biller|kind of bill|bill category|type of bill", "event.biller_category", "str"),
    (r"salary.{0,20}(?:paid by|source)|source of the salary|salary source|paid the salary|salary comes from", "event.source", "str"),
    (r"remittance.{0,30}(?:country|from)|source country|sent from abroad", "event.source_country", "str"),
    (r"entry mode|\bonline\b|point of sale|\bpos\b", "event.entry_mode", "enum"),
    (r"card (?:id|identifier|number)|\bcard is\b", "event.card_id", "str"),
    (r"old device|previous device|device before", "event.old_device_id", "str"),
    (r"new device|device after|changed to|moved to", "event.new_device_id", "str"),
    (r"reset method|method (?:of|used for) the (?:password )?reset|reset (?:was )?(?:done )?(?:by|via|using|through)|\bmethod\b",
     "event.method", "str"),
    (r"\bsegment\b|students?\b|salaried|elderly|expat|general customers?|business customers?|customers? (?:is|are) business",
     "event.customer.segment", "enum"),
    (r"age band|\baged?\b|\bage\b", "event.customer.age_band", "band"),
    (r"account (?:is|was) .{0,12}days old|account age|days since the account|account was (?:opened|created)|account opened|account is .{0,12}old",
     "event.customer.account_age_days", "num"),
    (r"last active|inactive|last activity|was last active|since the customer was last", "event.customer.last_active_days", "num"),
    (r"average monthly|monthly (?:average|outgoing)|avg monthly", "event.customer.avg_monthly_out", "num"),
    (r"home (?:city|district|geo|location)|usual (?:city|district|location)", "event.customer.home_geo", "str"),
    (r"\brail\b|sent (?:by|via|over|through)|\bnpsb\b|\bbeftn\b|\brtgs\b|\binternal\b", "event.rail", "enum"),
    (r"customer id|customer is qzq", "event.customer.id", "str"),
    (r"verdict|analysts?\b", "event.verdict", "enum"),
    (r"\bref(?:erence)?[ _]?seq|refers to|reference", "event.ref_seq", "num"),
    (r"\bdevice\b", "event.device_id", "str"),
    (r"\bgeo\b|\bcity\b|district|location|made (?:from|in)|\bplace\b|\bin qzq", "event.geo", "str"),
    (r"\bamount\b|\btaka\b", "event.amount", "num"),
]
BOOL_KW = {"counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home", "event.success"}
STR_KW = {"f.last_memo", "f.last_out_memo", "f.last_reset_method", "f.new_device"}


def _has(a, *pats):
    return any(re.search(p, a) for p in pats)


def _win(tbl, win):
    return tbl.get(win, "unknown.window") if win is not None else "unknown.window"


def resolve_subject(a, win, inc):
    """-> (keyword, kind, enum_key).  kind in num|str|bool|enum|band"""
    ago = _has(a, r"\bago\b", r"\bsince\b")
    last = _has(a, r"\b(?:last|latest|most recent|previous|earlier)\b")
    cnt = win is not None or _has(a, r"number of|how many|\btimes\b|\bcount\b|\d+ failed|at least|ormore|orless")
    # --- time since / latest-of features
    if _has(a, r"\bsim\b") and _has(a, r"swap|replac"):
        return "f.mins_since_sim_swap", "num", None
    if _has(a, r"password") and _has(a, r"reset"):
        if _has(a, r"method") and last and not ago:
            return "f.last_reset_method", "str", None
        if ago or last:
            return "f.mins_since_reset", "num", None
    if _has(a, r"device") and _has(a, r"chang|moved|switch"):
        if ago and not _has(a, r"qzq|lstl"):
            return "f.mins_since_device_change", "num", None
        if last and _has(a, r"qzq|lstl"):
            return "f.new_device", "str", None
    if _has(a, r"failed login|failed to log|logins? (?:attempts? )?(?:that )?(?:failed|was unsuccessful)|unsuccessful login|failed log-?in"):
        if ago and last and win is None:
            return "f.mins_since_fail", "num", None
        if cnt:
            if _has(a, r"same device|that device|this device|device"):
                return _win({30: "f.dev_fail_30m"}, win), "num", None
            return _win({20: "f.failed_logins_20m", 30: "f.failed_logins_30m", 45: "f.failed_logins_45m",
                         60: "f.failed_logins_60m", 25: "f.failed_25m"}, win), "num", None
    if _has(a, r"successful login|logged in successfully|successfully logged in|successful log-?in") and ago:
        return "f.mins_since_login", "num", None
    if _has(a, r"\blog(?:in|ged)") and ago and last and not _has(a, r"fail"):
        return "f.mins_since_login", "num", None
    if _has(a, r"outgoing") and ago and win is None:
        return "f.mins_since_out", "num", None
    if _has(a, r"\bmemo\b") and last:
        return ("f.last_out_memo" if _has(a, r"cash|transfers_or_cashouts|outgoing") else "f.last_memo"), "str", None
    # --- built-in facts
    if _has(a, r"beneficiar") and _has(a, r"minutes|ago|since") and _has(a, r"adde?d?\b"):
        return "counterparty.mins_since_beneficiary_add", "num", None
    if _has(a, r"percent|%") and _has(a, r"monthly|average"):
        return "txn.amount_pct_of_monthly_avg", "num", None
    if _has(a, r"\bbalance\b|could still spend|can still spend|left to spend"):
        return "account.balance", "num", None
    if _has(a, r"\bhour\b|o'clock"):
        return "txn.hour", "num", None
    if _has(a, r"away from (?:their |the customer's )?home|outside (?:their |the customer's )?home|"
               r"(?:from|at|in) (?:their|the customer's|his|her) (?:home|usual)|at home|from home|geo_is_home") \
            and not _has(a, r"qzq|lstl"):
        return "txn.geo_is_home", "bool", None
    if _has(a, r"first paid") and not _has(a, r"\bdate\b"):
        return "counterparty.first_seen_days", "num", None
    if _has(a, r"confirmed.{0,12}fraud|fraudster"):
        return "counterparty.confirmed_fraud", "bool", None
    if _has(a, r"never paid|not (?:yet )?paid|first[- ]time payee|new payee|(?:payee|counterparty) is new|"
               r"already paid|has paid|have paid|previously paid|paid (?:this|the) payee (?:before|already)"):
        return "counterparty.is_new", "bool", None
    # --- outgoing-payment features
    if _has(a, r"outgoing"):
        if _has(a, r"never paid|new payee|first_seen") and _has(a, r"total|sum"):
            return _win({90: "f.out_new_sum_90m"}, win), "num", None
        if _has(a, r"total|sum|worth|amount"):
            if inc:
                return _win({30: "f.out_sum_30m_inc"}, win), "num", None
            return _win({15: "f.out_sum_15m", 30: "f.out_sum_30m", 60: "f.out_sum_60m", 90: "f.out_sum_90m"}, win), "num", None
        return _win({10: "f.out_count_10m", 15: "f.out_count_15m", 20: "f.out_count_20m", 25: "f.out_count_25m",
                     30: "f.out_count_30m", 60: "f.out_cnt_60m"}, win), "num", None
    big = _has(a, r"largest|biggest|highest|maximum|max\b")
    # --- card
    if _has(a, r"\bcard\b") and not _has(a, r"card (?:id|number)"):
        if _has(a, r"(?:is|was|of|for|worth|at most|no more than)\s+100\s*(?:taka\s*)?(?:orless)?|\b100\s*(?:taka\s*)?orless\b") and not big:
            return _win({10: "f.small_card_10m"}, win), "num", None
        if big:
            return _win({30: "f.card_max_30m", 120: "f.card_max_120m"}, win), "num", None
        if cnt:
            return _win({5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}, win), "num", None
    # --- cash-outs
    if _has(a, r"cash-?outs?|cash outs?") and not _has(a, r"transfers_or_cashouts"):
        if _has(a, r"agents?") and _has(a, r"different|distinct|unique|number of"):
            return _win({90: "f.agents_90m"}, win), "num", None
        if big:
            return _win({45: "f.cash_max_45m"}, win), "num", None
        if cnt:
            if win == 60 and _has(a, r"same account|this account") and not _has(a, r"customer"):
                return "unknown.window", "num", None
            if win == 10 and _has(a, r"same customer|this customer") and not _has(a, r"account"):
                return "unknown.window", "num", None
            return _win({10: "f.cashouts_10m", 60: "f.cash_count_60m"}, win), "num", None
    if _has(a, r"agents?\b") and _has(a, r"different|distinct|unique"):
        return _win({90: "f.agents_90m"}, win), "num", None
    if _has(a, r"\bbills?\b") and cnt and _has(a, r"payments?|paid|bills"):
        return _win({20: "f.bills_20m"}, win), "num", None
    # --- transfers / devices / payees
    if _has(a, r"transfers_or_logins") and _has(a, r"total|sum|amount"):
        return _win({60: "f.cust_amt_60m"}, win), "num", None
    if _has(a, r"never paid|new payee|first_seen") and _has(a, r"total|sum") and _has(a, r"transfers?\b"):
        return _win({90: "f.out_new_sum_90m"}, win), "num", None
    if big and _has(a, r"\btransfers?\b") and not _has(a, r"transfers_or_cashouts|transfers_or_logins"):
        return _win({60: "f.tr_max_60m"}, win), "num", None
    if _has(a, r"(?:different|distinct|unique)\s+(?:values\s+of\s+)?(?:the\s+)?(?:event[.\s]+)?devices?\b"):
        return _win({60: "f.devices_60m"}, win), "num", None
    if _has(a, r"(?:different|distinct|unique)\s+(?:values\s+of\s+)?(?:the\s+)?(?:event[.\s]+)?(?:customers?|people|users?|persons?)\b") and _has(a, r"device"):
        return _win({60: "f.dev_people_60m"}, win), "num", None
    if _has(a, r"device") and _has(a, r"10000") and cnt:
        return _win({60: "f.dev_big_60m"}, win), "num", None
    if _has(a, r"different|distinct|unique") and _has(a, r"accounts?|senders?|payers?|customers?") and _has(a, r"payee|same account|counterparty"):
        if win == 15:
            return "f.senders_15m", "num", None
        if win == 30:
            return "f.cp_senders_30m", "num", None
        if win == 60:
            return ("f.senders_to_cp_60m" if inc else "f.payers_60m"), "num", None
        return "unknown.window", "num", None
    # --- event type: "it's a transfer"
    m = re.search(r"\b(?:it|this|the event|this event)(?:'s| is| was)\s+(?:an?\s+)?(?:event of type\s+)?([a-z\- ]+?)\s*$", a)
    if m:
        for w, ty in TYPEWORDS:
            if w in m.group(1):
                return "event.type", "str", ty
    # --- login success
    if _has(a, r"login|log-in|logged in") and _has(a, r"successful|succeeded|worked|unsuccessful|failed|did not work"):
        return "event.success", "bool", None
    # --- event fields
    for pat, kw, kind, *rest in [(p, k, kd) for p, k, kd in EVENT_FIELDS]:
        if re.search(pat, a):
            if kw == "event.customer.home_geo" or kw == "event.geo":
                pass
            return kw, kind, None
    return "unknown.fact", "any", None


def _enum_words(a, key):
    found, work = [], a
    for w in sorted(ENUMS.get(key, {}), key=len, reverse=True):
        for m in re.finditer(r"(?<![\w-])" + re.escape(w) + r"(?![\w-])", work):
            found.append((m.start(), ENUMS[key][w]))
            work = work[:m.start()] + " " * (m.end() - m.start()) + work[m.end():]
    found.sort()
    out = []
    for _, v in found:
        if v not in out:
            out.append(v)
    return out


def _literals(a, qv, lists):
    out = []
    for m in re.finditer(r"qzq(\d+)qzq|lstl(\d+)lstl|(?P<e>emptylist)|(?<![\w.])(-?\d+)(?![\w])|\b(true|false|null)\b", a):
        if m.group(1) is not None:
            out.append(qv[int(m.group(1))])
        elif m.group(2) is not None:
            out.append(list(lists[int(m.group(2))]))
        elif m.group("e"):
            out.append([])
        elif m.group(4) is not None:
            out.append(int(m.group(4)))
        else:
            out.append({"true": True, "false": False, "null": None}[m.group(5)])
    return out


def parse_atom(a, qv, lists):
    a = a.strip(" ,.;:")
    if a == "allempty":
        return {"all": []}
    if a == "anyempty":
        return {"any": []}
    if not a:
        raise CompileError("empty atom")
    win = None
    for rx in (WIN1, WIN2):
        m = rx.search(a)
        if m:
            win = int(m.group(1))
            a = a[:m.start()] + " " + a[m.end():]
            break
    inc = "including_current" in a
    kw, kind, extra = resolve_subject(a, win, inc)
    # descriptor numbers that belong to the subject, not the comparison
    if kw == "f.small_card_10m":
        a = re.sub(r"(?:whose\s+(?:event\s*)?amount\s+)?(?:is\s+|was\s+|of\s+|for\s+|worth\s+)?"
                   r"(?:at\s+most\s+|no\s+more\s+than\s+)?100\s*(?:taka\s*)?(?:orless)?", " ", a, count=1)
    if kw == "f.dev_big_60m":
        a = re.sub(r"(?:whose\s+(?:event\s*)?amount\s+)?(?:is\s+|was\s+|of\s+|for\s+|worth\s+)?"
                   r"(?:at\s+least\s+)?10000\s*(?:taka\s*)?(?:ormore)?", " ", a, count=1)

    # ---- event type atom
    if kw == "event.type":
        return {"fact": kw, "op": "eq", "value": extra}

    # ---- operator
    if re.search(r"\bismissing\b|\bmissing\b|\bis null\b|\bnot present\b", a):
        return {"fact": kw, "op": "is_missing", "value": None}
    lits = _literals(a, qv, lists)
    typed_num = re.search(r"\bthe (?:number|integer) (-?\d+)\b", a)
    typed_str = re.search(r"\bthe string qzq(\d+)qzq\b", a)
    typed_bool = re.search(r"\bthe boolean (true|false)\b", a)
    has_typed = bool(typed_num or typed_str or typed_bool)
    if "containsany" in a:
        op = "contains_any"
    elif re.search(r"\bis none of\b|\bis not one of\b|\bnone of\b", a):
        op = "not_in"
    elif re.search(r"\bis one of\b|\bis any of\b|\bone of\b", a):
        op = "in"
    elif re.search(r"is not equal to|is something other than|isn't equal to|differs from|other than", a):
        op = "neq"
    elif kind in ("num", "any", "str") and re.search(r"\bat least\b|\bormore\b", a):
        op = "gte"
    elif kind in ("num", "any", "str") and re.search(r"\bno more than\b|\bat most\b|\borless\b", a):
        op = "lte"
    elif kind in ("num", "any", "str") and re.search(r"\bmore than\b|\bgreater than\b", a):
        op = "gt"
    elif kind in ("num", "any", "str") and re.search(r"\bless than\b|\bfewer than\b", a):
        op = "lt"
    else:
        op = "eq"

    # ---- value
    if kind == "band":
        vals = []
        for pat, v in BANDS:
            if pat in a and v not in vals:
                vals.append(v)
        vals += [x for x in lits if isinstance(x, str)]
        kind_vals = vals
    elif kind == "enum" or (kind == "str" and extra is None and kw in ENUMS):
        kind_vals = _enum_words(a, kw) + [x for x in lits if isinstance(x, str)]
    else:
        kind_vals = None

    if op in ("in", "not_in", "contains_any"):
        if kind_vals is not None:
            value = kind_vals
        else:
            value = []
            for x in lits:
                value.extend(x) if isinstance(x, list) else value.append(x)
        if op == "contains_any":
            value = [v for v in value if isinstance(v, str)]
        if kind == "band" and len(value) == 0:
            raise CompileError("no band values")
        return {"fact": kw, "op": op, "value": value}

    if has_typed:
        if typed_num:
            tval = int(typed_num.group(1))
        elif typed_str:
            tval = qv[int(typed_str.group(1))]
        else:
            tval = typed_bool.group(1) == "true"
        return {"fact": kw, "op": op, "value": tval}

    if kind == "bool" and not any(isinstance(x, bool) for x in lits):
        neg = bool(re.search(r"\bnot\b|n't|\bnever\b|\balready\b|\bhas paid\b|\bhave paid\b|\bpreviously\b|\baway\b|"
                             r"\boutside\b|\bfailed\b|\bunsuccessful\b|did not", a))
        if kw == "counterparty.is_new":
            neg = bool(re.search(r"already paid|has paid|have paid|previously paid|paid (?:this|the) payee (?:before|already)", a)) \
                and not re.search(r"never paid|not (?:yet )?paid|(?:payee|counterparty) is new|new payee", a)
        elif kw == "event.success":
            neg = bool(re.search(r"failed|unsuccessful|did not|not work|didn't", a))
        elif kw == "txn.geo_is_home":
            neg = bool(re.search(r"away from|outside|\bnot\b|n't", a))
        elif kw == "counterparty.confirmed_fraud":
            neg = bool(re.search(r"\bnot\b|n't|never been", a))
        return {"fact": kw, "op": "eq" if op == "eq" else op, "value": not neg}

    if kind_vals is not None:
        if not kind_vals:
            raise CompileError(f"no value for {kw}")
        return {"fact": kw, "op": op, "value": kind_vals[0]}

    scal = [x for x in lits if not isinstance(x, list)]
    if kind == "num":
        ints = [x for x in scal if isinstance(x, int) and not isinstance(x, bool)]
        scal = ints or scal
    if not scal:
        if kw.startswith("unknown."):
            return {"fact": kw, "op": op, "value": None}
        raise CompileError(f"no value in atom: {a!r}")
    value = scal[0]
    return {"fact": kw, "op": op, "value": value}
