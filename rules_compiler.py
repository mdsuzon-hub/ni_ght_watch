"""Turns the desk's spoken rules (Rule Language 1.7) into compiled rules.

Pipeline per rule text:
  1. pull the OUTCOME out (decision / reason / freeze / stop) - fixed vocabulary
  2. what is left is the CONDITION: split it into atoms + structure words
     (both/and, either/or, all of these:, any of these:, N things:, it is not the case that)
  3. each atom -> one leaf {fact, op, value}: subject catalog + operator phrases + literals
Deterministic only: no LLM anywhere. A rule that cannot be parsed raises CompileError (-> 422).
No custom rules are added: an unknown subject becomes a *missing* fact ("unknown.*"), as the spec says.
"""
from __future__ import annotations

import logging
import re

from engine import FEATURES, BUILTINS


log = logging.getLogger("nightwatch.compiler")


class CompileError(Exception):
    pass


REASONS = {
    "account takeover": "ACCOUNT_TAKEOVER",
    "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
}
FILL = set(
    "then once that matches match happens it this when if whenever and or so also in case all of them "
    "they are met true come together is was were be should the rule applies a an to as with for do does "
    "otherwise therefore holds hold condition conditions above everything".split()
)
WORD_NUMS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "both": 2, "either": 2,
}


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
    """Deterministic only (no LLM, never guesses). Any failure -> CompileError, always logged."""
    try:
        parsed = compile_text(r["text"])
    except CompileError as e:
        log.warning("rule parse failure id=%s reason=%s text=%r", r.get("id"), e, r.get("text"))
        raise CompileError(f"{r.get('id')}: {e}") from e
    except Exception as e:  # noqa: BLE001  parser bug must still end as a 422, never a 500
        log.exception("rule parser crashed id=%s text=%r", r.get("id"), r.get("text"))
        raise CompileError(f"{r.get('id')}: internal parser error {e!r}") from e
    return {
        "id": r["id"],
        "priority": r["priority"],
        "when": parsed["when"],
        "then": parsed["then"],
        "stop": parsed["stop"],
    }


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


def _cut(low: str, pat: str, repl: str = " "):
    m = re.search(pat, low)
    if not m:
        return low, None
    return low[:m.start()] + repl + low[m.end():], m


def _decision_key(word: str) -> str:
    if word.startswith("approv"):
        return "APPROVE"
    if word.startswith("declin"):
        return "DECLINE"
    return "HOLD"


def compile_text(text: str) -> dict:
    t = norm(text)
    qv: list[str] = []

    def q(m):
        raw = re.sub(r'\\(["\\])', r"\1", m.group(1))
        qv.append(raw)
        return f" qzq{len(qv) - 1}qzq "

    t = re.sub(r'"((?:[^"\\]|\\.)*)"', q, t)
    low = t.lower()

    # ---- outcome
    low, m = _cut(low, r"(?:,?\s*\band\s+)?\b(?:don'?t|do\s+not)\s+check\s+any\s+further\s+rules\b")
    if m:
        stop = True
    else:
        low, m = _cut(low, r"(?:,?\s*\band\s+)?\bkeeps?\s+checking\s+the\s+rest\b")
        if not m:
            raise CompileError("no stop/continue phrase")
        stop = False

    low, m = _cut(low, r"(?:,?\s*\band\s+)?\bfreez(?:e|es|ing)\s+(?:the|this)\s+account\b")
    freeze = bool(m)

    low, _ = _cut(low, r"(?:,?\s*)?\bfor\s+the\s+analysts\b")

    low, m = _cut(
        low,
        r"\b(?:as|for|with(?:\s+reason)?)\s+(?:an?\s+)?"
        r"(account takeover|mule activity|social engineering scam|card testing|dormant reactivation)\b"
        r"|\b(?:with\s+|without\s+(?:a|any)\s+)?no\s+fraud\s+reason\b"
        r"|\bwithout\s+(?:a|any)\s+fraud\s+reason\b",
    )
    if not m:
        raise CompileError("no reason phrase")
    reason = REASONS[m.group(1)] if m.group(1) else "NONE"

    low, m = _cut(
        low,
        r"\b(approv(?:e|es|ed|ing)|hold(?:s|ing)?|held|declin(?:e|es|ed|ing))\b"
        r"(?:\s+(?:it|this|that|the\s+[\w-]+))?(?:\s+for\s+the\s+analysts)?",
        repl=" , ",
    )
    if not m:
        raise CompileError("no decision phrase")
    decision = _decision_key(m.group(1))
    low, _ = _cut(low, r"(?:,?\s*)?\bfor\s+the\s+analysts\b")

    then = {"decision": decision, "reason": reason}
    if decision == "DECLINE":
        then["freeze"] = freeze

    # ---- condition text
    low = re.sub(r",?\s*which is (?:always|never) true\b", "", low)
    low = re.sub(
        r"(?:all|every one) of an empty (?:list|group) of conditions(?: are| is)?(?: met| true)?",
        " allempty ",
        low,
    )
    low = re.sub(
        r"(?:any(?: one)?|at least one) of an empty (?:list|group) of conditions(?: is| are)?(?: met| true)?",
        " anyempty ",
        low,
    )
    # Attach standalone feature-modifier sentences before splitting on periods
    low = re.sub(
        r"[.;,]?\s*\b(?:the current|this) (?:event|one|transaction|transfer|payment|cash-?out|login) "
        r"(?:also )?counts(?:\s+(?:as well|too))?(?:\s+if it qualifies)?\b\.?",
        " including_this ",
        low,
    )
    low = re.sub(
        r"[.;,]?\s*\b(?:the current|this) (?:event|one|transaction|transfer|payment|cash-?out|login) "
        r"does not count\b\.?",
        " excluding_this ",
        low,
    )
    low = re.sub(r"[.;,]?\s*\bboth ends(?: of the window)?(?: are)? included\b\.?", " ", low)
    low = re.sub(r"[.;,]?\s*\bevents without (?:an? )?(?:event\.)?amount are skipped\b\.?", " ", low)
    low = re.sub(r";", ",", low)

    sents = [s for s in re.split(r"(?<=[.!])\s+", low) if s.strip()]
    kept = []
    for s in sents:
        s_clean = re.sub(r"\.{2,}", " ", s)
        words = re.findall(r"[a-z0-9']+", s_clean)
        content = [w for w in words if w not in FILL]
        if len(content) >= 1 or re.search(r"allempty|anyempty", s_clean):
            kept.append(s_clean.strip(" .;!,"))
    cond = ", and ".join(kept)
    cond = re.sub(r"\b(?:then|in that case|otherwise)\b", " ", cond)
    cond = re.sub(r"^\W*(?:if|when|whenever|where|once|in case|given that|provided that)\b", "", cond.strip())
    # If outcome was cut from the middle, an inner "if"/"when" may introduce the condition clause
    cond = re.sub(r"(?:,\s*)\b(?:if|when|whenever|provided that|given that)\b", ", and ", cond)
    cond = re.sub(r"\s+", " ", cond)
    cond = re.sub(r"(?:,\s*){2,}", ", ", cond).strip(" ,.;")
    cond = re.sub(r"^(?:and|or)\b[\s,]*", "", cond)
    cond = re.sub(r"[\s,]*\b(?:and|or)$", "", cond).strip(" ,")
    if not cond:
        raise CompileError("empty condition")
    return {"when": parse_condition(cond, qv), "then": then, "stop": stop}


# =========================================================================== structure
TOKEN_RE = re.compile(
    r"(\bit(?:'s|\s+is)\s+not\s+the\s+case\s+that\b"
    r"|\b(?:any(?:\s+one)?|at\s+least\s+one|either(?:\s+one)?)\s+of\s+"
    r"(?:these|the\s+following|(?:two|three|four|five|six|seven|eight|\d+)\s+(?:things|conditions|checks|items))[^:,]*:"
    r"|\b(?:all|every\s+one|both)(?:\s+(?:two|three|four|five|six|seven|eight|\d+))?\s+of\s+"
    r"(?:these|the\s+following)[^:,]*:"
    r"|\b(?:two|three|four|five|six|seven|eight|\d+)\s+(?:things|conditions|checks|items)\b[^:,]*:"
    r"|\bboth\b|\beither\b"
    r"|,|\band\b|\bor\b|:)"
)

_OUT_ITEM = r"(?:an?\s+)?(?:transfers?|(?:mfs\s+)?cash-?\s*outs?|card\s+payments?|bill\s+payments?)"
_OUT_4_RE = re.compile(
    rf"(?<!one of )(?<!none of )(?<!any of )\b{_OUT_ITEM}\s*,\s*{_OUT_ITEM}\s*,\s*{_OUT_ITEM}\s*,?\s*(?:or|and)\s+{_OUT_ITEM}\b"
)
_TR_CASH_RE = re.compile(
    r"(?<!one of )(?<!none of )(?<!any of )\b(?:"
    r"(?:an?\s+)?transfers?\s+(?:or|and)\s+(?:an?\s+)?(?:earlier\s+)?(?:mfs\s+)?cash-?\s*outs?"
    r"|(?:an?\s+)?(?:mfs\s+)?cash-?\s*outs?\s+(?:or|and)\s+(?:an?\s+)?(?:earlier\s+)?transfers?"
    r")\b"
)
_TR_LOGIN_RE = re.compile(
    r"(?<!one of )(?<!none of )(?<!any of )\b(?:"
    r"(?:an?\s+)?transfers?\s+(?:or|and)\s+(?:an?\s+)?(?:earlier\s+)?log-?ins?"
    r"|(?:an?\s+)?log-?ins?\s+(?:or|and)\s+(?:an?\s+)?(?:earlier\s+)?transfers?"
    r"|logged\s+in\s+or\s+(?:made\s+|sent\s+)?(?:an?\s+)?transfers?"
    r"|(?:made\s+|sent\s+)?(?:an?\s+)?transfers?\s+or\s+logged\s+in"
    r")\b"
)

# Value-list item pattern for collapsing unquoted/quoted lists after `is one/none of` or `containsany`
_ENUM_OR_TYPE_WORDS = (
    r"expat\s+families|expat\s+family|point\s+of\s+sale|in\s+person|"
    r"mfs\s+cash-?\s*out|card\s+payment|bill\s+payment|device\s+change|sim\s+swap|"
    r"password\s+reset|beneficiary\s+add|salary\s+credit|incoming\s+remittance|analyst\s+verdict|"
    r"npsb|beftn|rtgs|internal|students?|salaried|business|elderly|expat|general|"
    r"online|pos|legitimate|legit|fraud|remittance|transfer|log-?in|cash-?\s*out"
)
_LIST_ELEM = (
    r"(?:qzq\d+qzq|typl\d+typl|emptylist|18-25|26-35|36-45|46-59|60\+"
    r"|\b(?:true|false|null)\b"
    rf"|\b(?:{_ENUM_OR_TYPE_WORDS})\b"
    r"|(?<![\w.-])-?\d+(?![\w.-])"
    r"(?!\s+(?:minutes?|days?|taka|ormore|orless|things?|conditions?|checks?|items?|times?|"
    r"earlier|outgoing|card|bill|transfers?|cash|failed|log-?ins?|different|distinct)\b))"
)
_AFTER_LIST_OP_RE = re.compile(
    rf"(\b(?:(?:is|are|was|were|equals?)\s+(?:one|none|any)\s+of|containsany)\s+)"
    rf"({_LIST_ELEM}(?:\s*(?:,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+){_LIST_ELEM})+)"
)


def _extract_group_count(tok_text: str) -> int | None:
    if tok_text.startswith("both"):
        return 2
    if tok_text.startswith("either") and "of" in tok_text:
        return 2
    m = re.search(r"\b(two|three|four|five|six|seven|eight|nine|ten|\d+)\b", tok_text)
    if m:
        w = m.group(1)
        return int(w) if w.isdigit() else WORD_NUMS.get(w)
    return None


def _replace_out_4(m: re.Match) -> str:
    s = m.group(0)
    if ("transfer" in s and "cash" in s and "card" in s and "bill" in s):
        return " outgoing_kinds "
    return s


def _prep(cond: str, qv: list[str]):
    c = cond

    # 1. Inclusion / exclusion & boilerplate modifiers BEFORE handling parentheses
    c = re.sub(
        r",?\s*\(?\s*(?:not (?:counting|including)|excluding) (?:this|the current|it)"
        r"(?: [\w-]+)?(?:\s+if it qualifies)?\s*\)?\s*,?",
        " excluding_this ",
        c,
    )
    c = re.sub(
        r",?\s*\(?\s*(?:the current|this) (?:event|one|transaction|transfer|payment|cash-?out|login) "
        r"does not count\s*\)?\s*,?",
        " excluding_this ",
        c,
    )
    c = re.sub(
        r",?\s*\(?\s*\b(?:counting|including|plus) (?:this|the current|it)"
        r"(?: (?:event|one|transaction|transfer|payment|cash-?out|login))?"
        r"(?:\s+(?:as well|too))?(?:\s+if it qualifies)?\s*\)?\s*,?",
        " including_this ",
        c,
    )
    c = re.sub(
        r",?\s*\(?\s*(?:with )?(?:the current|this) (?:event|one|transaction|transfer|payment|cash-?out|login) "
        r"(?:(?:also )?counts(?:\s+(?:as well|too))?|included)(?:\s+if it qualifies)?\s*\)?\s*,?",
        " including_this ",
        c,
    )
    c = re.sub(r",?\s*\(?\s*both ends(?: of the window)?(?: are)? included\s*\)?\s*,?", " ", c)
    c = re.sub(r",?\s*\(?\s*values of different types differ\s*\)?\s*,?", " ", c)
    c = re.sub(
        r",?\s*\(?\s*(?:events without (?:an? )?(?:event\.)?amount are skipped|"
        r"skipping events without (?:an? )?(?:event\.)?amount)\s*\)?\s*,?",
        " ",
        c,
    )
    c = re.sub(r",?\s*\(?\s*rounded down\s*\)?\s*,?", " ", c)
    c = re.sub(r",?\s*\(?\s*counted on a calendar in dhaka\s*\)?\s*,?", " ", c)

    # 2. Operators & list introducers (before multi-type replacement so `one of transfer or ...` is recognizable)
    c = re.sub(
        r"\b(?:is|are|was|were)\s+(?:missing\s+or\s+null|null\s+or\s+missing)\b"
        r"|\bmissing\s+or\s+null\b|\bnull\s+or\s+missing\b",
        " ismissing ",
        c,
    )
    c = re.sub(
        r"\b((?:is|are|was|were|equals?)\s+(?:one|none|any)\s+of)(?:\s+(?:these|the following))?\s*:?",
        r"\1 ",
        c,
    )
    c = re.sub(r"\b(?<!is )\b(one|none)\s+of\s+(?:these|the following)\s*:", r"is \1 of ", c)
    c = re.sub(r"\b(one|none)\s+of\s+an\s+empty\s+list\s+of\s+values\b", r"is \1 of emptylist ", c)
    c = re.sub(
        r"contains\s+any\s+of(?:\s+(?:these|the following))?,?\s*\(?\s*(?:ignoring\s+case)?\s*\)?\s*:?",
        " containsany ",
        c,
    )
    c = re.sub(r",?\s*\(?\s*ignoring\s+case\s*\)?\s*:?", " ", c)
    c = re.sub(r"an\s+empty\s+list\s+of\s+values", " emptylist ", c)

    # 3. Age band `60+` before `or more` -> `ormore`
    c = re.sub(
        r"\b(aged?)\s+(?:60\s+(?:years?\s+)?(?:old\s+)?or\s+(?:more|older|higher)"
        r"|at\s+least\s+60(?:\s+years?(?:\s+old)?)?)(?![\w+])",
        r"\1 60+",
        c,
    )

    # 4. Typed literals -> `typl{i}typl` (before list collapsing so typed items inside lists collapse too)
    typed_vals: list[tuple[str, object]] = []

    def _typ_sub(m: re.Match) -> str:
        if m.group(1) is not None:
            typed_vals.append(("int", int(m.group(1))))
        elif m.group(2) is not None:
            typed_vals.append(("str", qv[int(m.group(2))]))
        else:
            typed_vals.append(("bool", m.group(3) == "true"))
        return f" typl{len(typed_vals) - 1}typl "

    c = re.sub(
        r"\bthe\s+(?:number|integer)\s+(-?\d+)\b"
        r"|\bthe\s+string\s+qzq(\d+)qzq\b"
        r"|\bthe\s+boolean\s+(true|false)\b",
        _typ_sub,
        c,
    )

    # 5. Value lists -> `lstl{i}lstl` (BEFORE multi-type phrases so `is one of transfer, ...` stays a list!)
    c = re.sub(r"\s+", " ", c)
    lists: list[list] = []

    def _parse_single_list_elem(tok: str):
        tok = tok.strip()
        m_q = re.fullmatch(r"qzq(\d+)qzq", tok)
        if m_q:
            return ("lit", qv[int(m_q.group(1))])
        m_t = re.fullmatch(r"typl(\d+)typl", tok)
        if m_t:
            return ("lit", typed_vals[int(m_t.group(1))][1])
        if tok == "emptylist":
            return ("empty", None)
        if tok in ("18-25", "26-35", "36-45", "46-59", "60+"):
            return ("band", tok)
        if tok in ("true", "false", "null"):
            return ("lit", {"true": True, "false": False, "null": None}[tok])
        if re.fullmatch(r"-?\d+", tok):
            return ("lit", int(tok))
        return ("word", tok)

    def _lst_after_op(m: re.Match) -> str:
        prefix, body = m.group(1), m.group(2)
        elems = [_parse_single_list_elem(x.group(0)) for x in re.finditer(_LIST_ELEM, body)]
        items = [e for e in elems if e[0] != "empty"]
        lists.append(items)
        return f"{prefix} lstl{len(lists) - 1}lstl "

    c = _AFTER_LIST_OP_RE.sub(_lst_after_op, c)

    def _quoted_lst(m: re.Match) -> str:
        items = [("lit", qv[int(i)]) for i in re.findall(r"qzq(\d+)qzq", m.group(0))]
        lists.append(items)
        return f" lstl{len(lists) - 1}lstl "

    c = re.sub(r"qzq\d+qzq(?:\s*(?:,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+)qzq\d+qzq)+", _quoted_lst, c)

    # 6. Multi-type feature phrases & boundary words
    c = _OUT_4_RE.sub(_replace_out_4, c)
    c = _TR_CASH_RE.sub(" transfers_or_cashouts ", c)
    c = _TR_LOGIN_RE.sub(" transfers_or_logins ", c)
    c = re.sub(r"\(\s*outgoing_kinds\s*\)", " outgoing_kinds ", c)
    c = re.sub(r"[()]", " ", c)
    c = re.sub(
        r"on top of (?:both|all) of (?:those|these|them)|on top of (?:that|those|these|both|all)"
        r"|in addition to (?:both |all )?(?:of )?(?:those|these|that)",
        " ",
        c,
    )
    c = re.sub(r"\bor\s+(?:more|higher|older|greater|larger)\b", "ormore", c)
    c = re.sub(r"\bor\s+(?:less|fewer|lower|smaller|younger)\b", "orless", c)

    # 8. Remove intra-atom commas (before relative clauses, window modifiers, or subjectless verbs)
    c = re.sub(r",\s*(?=(?:whose|where|which)\b)", " ", c)
    c = re.sub(
        r",\s*(?=(?:in|during|over|within|across|from|for)\s+(?:the\s+)?"
        r"(?:(?:last|past|previous|preceding)\s+)?\d+(?:\s+|-)"
        r"minutes?\b[^,]*?\b(?:is|are|was|were|equals?|differs?|containsany|ismissing)\b)",
        " ",
        c,
    )
    c = re.sub(
        r",\s*(?=(?:is|are|was|were|equals?|differs?\s+from|containsany|ismissing)\b"
        r"(?!\s+(?:it|there|not\s+the\s+case)\b))",
        " ",
        c,
    )
    c = re.sub(r"\s+", " ", c).strip(" ,")
    return c, lists, typed_vals


def parse_condition(cond: str, qv: list[str]):
    c, lists, typed_vals = _prep(cond, qv)
    toks = []
    for part in TOKEN_RE.split(c):
        p = part.strip()
        if not p:
            continue
        if TOKEN_RE.fullmatch(p):
            if re.match(r"it(?:'s|\s+is)\s+not\s+the\s+case\s+that$", p):
                toks.append(("NOT", None))
            elif p == "both":
                toks.append(("BOTH", 2))
            elif p == "either":
                toks.append(("EITHER", None))
            elif re.match(r"(?:any|at\s+least\s+one|either)", p):
                toks.append(("ANYL", _extract_group_count(p)))
            elif re.match(r"(?:all|every|both)", p):
                toks.append(("ALLL", _extract_group_count(p)))
            elif p.endswith(":"):
                toks.append(("ALLL", _extract_group_count(p)))
            elif p == ",":
                toks.append(("COMMA", None))
            elif p == "and":
                toks.append(("AND", None))
            elif p == "or":
                toks.append(("OR", None))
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
    p = _Parser(merged, qv, lists, typed_vals)
    node = p.expr()
    if p.i != len(merged):
        raise CompileError(f"unparsed tokens near {merged[p.i:p.i + 3]}")
    return node


_UNIT_STARTS = ("ATOM", "NOT", "BOTH", "EITHER", "ALLL", "ANYL")


class _Parser:
    def __init__(s, toks, qv, lists, typed_vals):
        s.t, s.i, s.qv, s.lists, s.typed_vals = toks, 0, qv, lists, typed_vals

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
            return parse_atom(a, s.qv, s.lists, s.typed_vals)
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
            seen_or = False
            while s.peek(1) in _UNIT_STARTS:
                nxt = s.peek()
                if nxt == "OR":
                    seen_or = True
                    s.i += 1
                    items.append(s.unit())
                elif nxt == "COMMA" and not seen_or:
                    s.i += 1
                    items.append(s.unit())
                else:
                    break
            return {"any": items}
        if k in ("ALLL", "ANYL"):
            cnt = s.t[s.i][1]
            s.i += 1
            items = [s.unit()]
            close_tok = "AND" if k == "ALLL" else "OR"
            seen_close = False
            while s.peek(1) in _UNIT_STARTS:
                if cnt is not None and len(items) >= cnt:
                    break
                nxt = s.peek()
                if nxt == close_tok:
                    seen_close = True
                    s.i += 1
                    items.append(s.unit())
                elif nxt == "COMMA" and (cnt is not None or not seen_close):
                    s.i += 1
                    items.append(s.unit())
                else:
                    break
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
# Careful: only consume generic pronoun nouns (`one`, `event`, `transaction`) after `this`/`the current`
# so domain words (`transfer`, `card`, `login`, `cash-out`) or operators (`is`, `ismissing`) are NEVER eaten!
WIN1 = re.compile(
    r"(?:\b(?:whose\s+time\s+(?:is|lies)\s+)?\b(?:in|during|over|within|across|for|from)\s+)?"
    r"(?:the\s+)?(?:(?:last|past|previous|preceding)\s+)?"
    r"(\d+)(?:\s+|-)minutes?(?:\s+window)?\s+"
    r"(?:before|prior\s+to|leading\s+up\s+to|preceding)\s+"
    r"(?:(?:this|the\s+current)(?:\s+(?:one|event|transaction))?\b|it\b)"
)
WIN2 = re.compile(
    r"\b(?:in|during|over|within|across|for|from|of)\s+(?:the\s+)?"
    r"(?:last|past|previous|preceding)\s+(\d+)(?:\s+|-)minutes?(?:\s+window)?\b"
)
WIN3 = re.compile(
    r"\b(?:whose\s+time\s+(?:is|lies)\s+in|within|in)\s+the\s+(\d+)(?:\s+|-)minutes?\s+window\b"
)

TYPEWORDS = [
    ("mfs cash-out", "MFS_CASHOUT"),
    ("mfs cashout", "MFS_CASHOUT"),
    ("mfs cash out", "MFS_CASHOUT"),
    ("cash-out", "MFS_CASHOUT"),
    ("cashout", "MFS_CASHOUT"),
    ("cash out", "MFS_CASHOUT"),
    ("card payment", "CARD_TXN"),
    ("bill payment", "BILL_PAY"),
    ("device change", "DEVICE_CHANGE"),
    ("sim swap", "SIM_SWAP"),
    ("password reset", "PASSWORD_RESET"),
    ("beneficiary add", "BENEFICIARY_ADD"),
    ("salary credit", "SALARY_CREDIT"),
    ("incoming remittance", "REMITTANCE_IN"),
    ("remittance", "REMITTANCE_IN"),
    ("analyst verdict", "ANALYST_VERDICT"),
    ("transfer", "TRANSFER"),
    ("log-in", "LOGIN"),
    ("login", "LOGIN"),
]

ENUMS = {
    "event.customer.segment": {
        "students": "STUDENT", "student": "STUDENT",
        "salaried": "SALARIED",
        "business": "BUSINESS",
        "elderly": "ELDERLY",
        "expat families": "EXPAT_FAMILY", "expat family": "EXPAT_FAMILY",
        "expat_family": "EXPAT_FAMILY", "expat": "EXPAT_FAMILY",
        "general": "GENERAL",
    },
    "event.rail": {
        "npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL",
    },
    "event.entry_mode": {
        "online": "ONLINE", "point of sale": "POS", "pos": "POS", "in person": "POS",
    },
    "event.verdict": {
        "fraud": "FRAUD", "legit": "LEGIT", "legitimate": "LEGIT",
    },
    "event.type": {w: ty for w, ty in TYPEWORDS} | {
        "card_txn": "CARD_TXN", "mfs_cashout": "MFS_CASHOUT", "bill_pay": "BILL_PAY",
        "device_change": "DEVICE_CHANGE", "sim_swap": "SIM_SWAP",
        "password_reset": "PASSWORD_RESET", "beneficiary_add": "BENEFICIARY_ADD",
        "salary_credit": "SALARY_CREDIT", "remittance_in": "REMITTANCE_IN",
        "analyst_verdict": "ANALYST_VERDICT",
    },
}
BANDS = [
    ("18-25", "18-25"), ("18 to 25", "18-25"),
    ("26-35", "26-35"), ("26 to 35", "26-35"),
    ("36-45", "36-45"), ("36 to 45", "36-45"),
    ("46-59", "46-59"), ("46 to 59", "46-59"),
    ("60+", "60+"), ("60 ormore", "60+"), ("60ormore", "60+"),
]

# (regex, keyword, kind) -- event fields; first match wins (carefully ordered to avoid shadowing!)
EVENT_FIELDS = [
    (r"\bmemo\b|free text .{0,25}wrote", "event.memo", "str"),
    # Beneficiary MUST precede counterparty so "saved payee's bank/name" & "account saved as a payee" aren't shadowed
    (r"beneficiary.{0,25}bank|saved payee'?s? bank|bank of the saved payee", "event.beneficiary.bank", "str"),
    (r"beneficiary.{0,25}name|saved payee'?s? name|name of the saved payee", "event.beneficiary.name", "str"),
    (r"beneficiary.{0,25}account|account saved as (?:a )?(?:payee|beneficiary)|saved (?:payee|beneficiary)(?:'?s? account)?",
     "event.beneficiary.account_id", "str"),
    (r"(?:payee|counterparty)'?s? bank|bank of the (?:payee|counterparty)", "event.counterparty.bank", "str"),
    (r"(?:payee|counterparty)'?s? name|name of the (?:payee|counterparty)", "event.counterparty.name", "str"),
    (r"date .{0,35}first paid|first[ _-]seen date", "event.counterparty.first_seen", "str"),
    (r"(?:payee|counterparty)'?s? account|(?:payee|counterparty) account|account of the (?:payee|counterparty)"
     r"|\b(?:the )?(?:payee|counterparty)\b",
     "event.counterparty.account_id", "str"),
    (r"\bagent\b", "event.agent_id", "str"),
    (r"merchant'?s? country|merchant country|country of the merchant", "event.merchant.country", "str"),
    (r"merchant'?s? category|merchant category|category of the merchant|merchant sells", "event.merchant.category", "str"),
    (r"\bmerchant\b", "event.merchant.id", "str"),
    (r"biller|kind of bill|bill category|type of bill|category of (?:the )?bill", "event.biller_category", "str"),
    (r"salary.{0,20}(?:paid by|source)|source of (?:the )?salary|salary source|paid the salary|"
     r"salary (?:comes|came) from|who paid (?:the )?salary", "event.source", "str"),
    (r"remittance.{0,30}(?:country|from)|(?:country|origin) .{0,25}remittance|source country|sent from abroad",
     "event.source_country", "str"),
    (r"entry mode|how (?:the |this )?card was used|\bonline\b|point of sale|\bpos\b|\bin person\b",
     "event.entry_mode", "enum"),
    (r"card (?:id|identifier|number|used)|\b(?:the |customer'?s? )?card\b", "event.card_id", "str"),
    (r"old device|previous device|device before (?:the )?change|device before\b", "event.old_device_id", "str"),
    (r"new device|device after (?:the )?change|device after\b|changed to|moved to", "event.new_device_id", "str"),
    (r"reset method|method (?:of|used for) (?:the )?(?:password )?reset|"
     r"how (?:the |this )?password was reset|reset (?:was )?(?:done )?(?:by|via|using|through)|\bmethod\b",
     "event.method", "str"),
    (r"\bsegment\b|students?\b|salaried|elderly|expat|general customers?|business customers?|"
     r"customers? (?:is|are) (?:an? )?business", "event.customer.segment", "enum"),
    # account_age_days MUST precede age_band (`\bage\b`) so "account age" isn't shadowed!
    (r"account (?:is|was) .{0,15}days old|account'?s? age|age of (?:the |their |customer'?s? )?account|"
     r"days since .{0,20}account|account was (?:opened|created)|account opened|account is .{0,12}old",
     "event.customer.account_age_days", "num"),
    (r"age band|\baged?\b|\bage\b", "event.customer.age_band", "band"),
    (r"last active|inactive|inactivity|dormant for|last activity|was last active|since the customer was last",
     "event.customer.last_active_days", "num"),
    (r"average monthly|monthly (?:average|outgoing)|avg monthly", "event.customer.avg_monthly_out", "num"),
    (r"home (?:city|district|geo|location|place)|usual (?:city|district|geo|location|place)",
     "event.customer.home_geo", "str"),
    (r"\brail\b|sent (?:by|via|over|through)|\bnpsb\b|\bbeftn\b|\brtgs\b|\binternal\b", "event.rail", "enum"),
    # event.account_id: customer's own account at the bank
    (r"customer'?s? (?:own )?account(?:\s+at the bank)?|\bown account\b|source account|\baccount (?:id|identifier|number)\b"
     r"|\baccount (?:is|equals|differs)\b",
     "event.account_id", "str"),
    (r"customer (?:id|identifier)|\bcustomer (?:is|equals|differs)\b", "event.customer.id", "str"),
    # event.ref_seq MUST precede event.verdict so "the seq of the earlier event the verdict is about" isn't shadowed!
    (r"\bref(?:erence)?[ _]?seq|\bseq(?:uence)?(?: number)? of the earlier event|"
     r"earlier event (?:the |this )?verdict is about|verdict (?:is about|refers to)|refers to",
     "event.ref_seq", "num"),
    (r"\bverdict\b|analysts?'? verdict", "event.verdict", "enum"),
    (r"\bevent(?:'s)? type\b|\btype of (?:this |the )?event\b", "event.type", "enum"),
    (r"\bdevice\b", "event.device_id", "str"),
    (r"where (?:this|the|it) .{0,25}(?:made|happened|took place)|\bgeo\b|\bcity\b|district|location|"
     r"made (?:from|in)|\bplace\b|\bin qzq",
     "event.geo", "str"),
    (r"\bamount\b|\btaka\b", "event.amount", "num"),
]


def _has(a: str, *pats: str) -> bool:
    return any(re.search(p, a) for p in pats)


def _win(tbl: dict[int, str], win: int | None, *, inc: bool = False, exc: bool = False,
         inc_wins: set[int] | None = None) -> str:
    """Lookup feature by window in minutes, respecting explicit inclusion/exclusion of current event."""
    if win is None or win not in tbl:
        return "unknown.window"
    allows_inc = win in (inc_wins or set())
    if allows_inc:
        if exc:
            return "unknown.window"
    else:
        if inc:
            return "unknown.window"
    return tbl[win]


_TYPE_PHRASE_RE = re.compile(
    r"^\s*(?:it|this|the\s+event|this\s+event)(?:'s|\s+is|\s+was)\s+"
    r"(?:an?\s+)?(?:event\s+of\s+type\s+)?"
    r"(" + "|".join(re.escape(w) for w, _ in sorted(TYPEWORDS, key=lambda x: len(x[0]), reverse=True)) + r")"
    r"(?:\s+event)?\s*$"
)


def resolve_subject(a: str, win: int | None, inc: bool, exc: bool):
    """-> (keyword, kind, extra). kind in num|str|bool|enum|band|any."""
    ago = _has(a, r"\bago\b", r"\bsince\b", r"\bminutes?\b.{0,45}\bfrom\b", r"\bpassed\b")
    past_ev = _has(a, r"\b(?:last|latest|most recent|earlier)\b") or _has(
        a, r"\bprevious\s+(?:transfer|cash|outgoing|payment|password|reset|device\s+change|login|sim)"
    )
    cnt = win is not None or _has(
        a, r"\bnumber of\b|\bhow many\b|\btimes\b|\bcount\b|\d+\s+failed\b|\bat least\b|\bormore\b|\borless\b"
    )
    is_count_word = _has(a, r"\b(?:number|count|how many|times)\b")
    is_sum_word = _has(a, r"\b(?:sum|worth|combined)\b") or (
        _has(a, r"\b(?:total|amount)\b") and not is_count_word
    )
    big = _has(a, r"\b(?:largest|biggest|highest|maximum|max)\b")

    # --- SIM swap (only mins_since_sim_swap exists; a windowed count of SIM swaps is undefined)
    if _has(a, r"\bsim\b") and _has(a, r"swap|replac"):
        if win is not None or is_count_word:
            return "unknown.window", "num", None
        return "f.mins_since_sim_swap", "num", None

    # --- password reset: f.last_reset_method vs f.mins_since_reset (when past/ago; else event.method)
    if _has(a, r"password") and _has(a, r"reset"):
        if win is not None or is_count_word:
            return "unknown.window", "num", None
        if past_ev and not ago and not _has(a, r"\bminutes?\b"):
            return "f.last_reset_method", "str", None
        if ago or (past_ev and _has(a, r"\bminutes?\b")):
            return "f.mins_since_reset", "num", None

    # --- device change: f.mins_since_device_change vs f.new_device (when past/ago; else event.*_device_id)
    if _has(a, r"device") and _has(a, r"chang|moved|switch"):
        if win is not None or is_count_word:
            return "unknown.window", "num", None
        if (ago or _has(a, r"\bminutes?\b")) and not _has(a, r"new device|device after"):
            return "f.mins_since_device_change", "num", None
        if past_ev and not _has(a, r"old device|previous device|device before"):
            return "f.new_device", "str", None

    # --- failed logins: f.mins_since_fail vs f.dev_fail_30m vs f.failed_logins_{N}m / f.failed_25m
    failed_login = _has(
        a,
        r"failed log-?ins?|failed to log\s*in|unsuccessful log-?ins?|"
        r"log-?ins? (?:attempts? )?(?:that |whose |where )?(?:failed|was unsuccessful|were unsuccessful|"
        r"did not (?:work|succeed)|didn't (?:work|succeed))|"
        r"log-?ins? .{0,40}?\bsuccess\b .{0,12}?\bfalse\b",
    )
    if failed_login:
        if win is None and ago and not is_count_word:
            return "f.mins_since_fail", "num", None
        if cnt:
            same_dev = _has(a, r"same device|that device|this device|(?:of|on|from|using) the device")
            same_cust = _has(a, r"same customer")
            if same_dev or (_has(a, r"\bdevice\b") and not same_cust):
                return _win({30: "f.dev_fail_30m"}, win, inc=inc, exc=exc), "num", None
            return _win(
                {20: "f.failed_logins_20m", 25: "f.failed_25m", 30: "f.failed_logins_30m",
                 45: "f.failed_logins_45m", 60: "f.failed_logins_60m"},
                win, inc=inc, exc=exc,
            ), "num", None

    # --- successful logins: f.mins_since_login
    ok_login = _has(
        a,
        r"successful log-?ins?|logged in successfully|successfully logged in|"
        r"log-?ins? (?:that |whose |where )?(?:succeeded|worked|was successful|were successful)|"
        r"log-?ins? .{0,40}?\bsuccess\b .{0,12}?\btrue\b",
    )
    if ok_login and win is None and (ago or past_ev) and not is_count_word:
        return "f.mins_since_login", "num", None
    if _has(a, r"\blog(?:-?in|ged)\b") and win is None and ago and past_ev and not failed_login and not is_count_word:
        return "f.mins_since_login", "num", None

    # --- latest earlier memo: f.last_memo vs f.last_out_memo
    if _has(a, r"\bmemo\b") and past_ev and win is None:
        is_out_memo = _has(a, r"cash-?\s*outs?|transfers_or_cashouts|outgoing")
        return ("f.last_out_memo" if is_out_memo else "f.last_memo"), "str", None

    # --- f.out_new_sum_90m MUST be checked BEFORE counterparty.is_new!
    new_payee_phrase = _has(
        a,
        r"never paid|not (?:yet )?paid|first[- ]time payees?|new payees?|"
        r"(?:first[ _-]seen|date .{0,25}first paid) .{0,20}(?:ismissing|missing|null)",
    )
    if new_payee_phrase and (win is not None or is_sum_word or _has(a, r"earlier transfers?")):
        if _has(a, r"transfers?") and (is_sum_word or _has(a, r"\b(?:sum|total|amount|taka)\b")):
            return _win({90: "f.out_new_sum_90m"}, win, inc=inc, exc=exc), "num", None

    # --- monthly outgoing average / percentage MUST precede `outgoing` features ("average monthly outgoing")!
    if (_has(a, r"percent|%") or _has(a, r"(?:times|x|\*)\s*100\b")) and _has(a, r"monthly|average|avg"):
        return "txn.amount_pct_of_monthly_avg", "num", None
    if _has(a, r"average monthly|monthly (?:average|outgoing)|avg monthly") and win is None:
        return "event.customer.avg_monthly_out", "num", None

    # --- outgoing payments (transfers, MFS cash-outs, card payments, bill payments)
    if _has(a, r"outgoing|outgoing_kinds"):
        if win is None and (ago or (past_ev and _has(a, r"\bminutes?\b"))) and not is_count_word and not is_sum_word:
            return "f.mins_since_out", "num", None
        if is_sum_word:
            if inc:
                return ("f.out_sum_30m_inc" if win == 30 else "unknown.window"), "num", None
            return _win(
                {15: "f.out_sum_15m", 30: "f.out_sum_30m", 60: "f.out_sum_60m", 90: "f.out_sum_90m"},
                win, inc=inc, exc=exc,
            ), "num", None
        return _win(
            {10: "f.out_count_10m", 15: "f.out_count_15m", 20: "f.out_count_20m",
             25: "f.out_count_25m", 30: "f.out_count_30m", 60: "f.out_cnt_60m"},
            win, inc=inc, exc=exc,
        ), "num", None

    # --- built-in facts
    if _has(a, r"beneficiar|saved (?:this |the )?payee") and _has(a, r"minutes?|ago|since|passed") and _has(
        a, r"adde?d?\b|sav(?:e|ed)\b"
    ):
        if win is not None or is_count_word:
            return "unknown.window", "num", None
        return "counterparty.mins_since_beneficiary_add", "num", None
    if (_has(a, r"percent|%") or _has(a, r"(?:times|x|\*)\s*100\b")) and _has(a, r"monthly|average|avg"):
        return "txn.amount_pct_of_monthly_avg", "num", None
    if _has(a, r"\bbalance\b|could still spend|can still spend|left to spend|able to spend"):
        return "account.balance", "num", None
    if _has(a, r"\bhour\b|o'clock"):
        return "txn.hour", "num", None
    if _has(
        a,
        r"(?:away from|outside) (?:their |the customer'?s? |his |her )?(?:home|usual)|"
        r"(?:from|at|in) (?:their|the customer'?s?|his|her) (?:home|usual)|"
        r"(?:geo|city|district|location|place|made) .{0,25}(?:same as|matches|equal(?:s| to)?|is(?: not)?|isn't) "
        r"(?:their |the customer'?s? )?(?:home|usual)|"
        r"\bat home\b|\bfrom home\b|geo_is_home",
    ) and not _has(a, r"qzq|lstl"):
        return "txn.geo_is_home", "bool", None
    if (_has(a, r"first paid") and not _has(a, r"\bdate\b")) or _has(
        a, r"(?:how many days|days ago).{0,35}first[ _-]seen|first[ _-]seen.{0,20}days ago"
    ):
        return "counterparty.first_seen_days", "num", None
    if _has(a, r"confirmed.{0,30}fraud|fraudster"):
        return "counterparty.confirmed_fraud", "bool", None
    if _has(
        a,
        r"never paid|not (?:yet )?paid|first[- ]time payee|new payee|(?:payee|counterparty) is new|"
        r"already paid|has paid|have paid|previously paid|paid (?:this|the) payee (?:before|already)",
    ):
        return "counterparty.is_new", "bool", None

    # --- card features
    small_100_pat = (
        r"(?:(?:whose|with)\s+(?:an?\s+)?(?:event\.)?amount\s+(?:is\s+|was\s+|equals?\s+|of\s+)?|(?:of|for|worth)\s+)"
        r"(?:(?:at\s+most|no\s+more\s+than)\s+100\b|100(?:\s*taka)?(?:\s*orless)?\b)"
        r"|(?:at\s+most|no\s+more\s+than)\s+100\s*taka\b"
        r"|\b100\s*taka\s*orless\b"
    )
    if _has(a, r"\bcard\b") and (win is not None or big or _has(a, r"card payments?|earlier card")):
        if _has(a, small_100_pat) and not big:
            w_eff = 10 if win is None else win
            return _win({10: "f.small_card_10m"}, w_eff, inc=inc, exc=exc), "num", None
        if big:
            return _win(
                {30: "f.card_max_30m", 120: "f.card_max_120m"},
                win, inc=inc, exc=exc, inc_wins={120},
            ), "num", None
        if cnt:
            return _win(
                {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"},
                win, inc=inc, exc=exc,
            ), "num", None

    # --- cash-outs & MFS agents
    if _has(a, r"agents?\b") and _has(a, r"different|distinct"):
        w_eff = 90 if win is None else win
        return _win({90: "f.agents_90m"}, w_eff, inc=inc, exc=exc, inc_wins={90}), "num", None
    if _has(a, r"cash-?\s*outs?") and not _has(a, r"transfers_or_cashouts"):
        if big:
            w_eff = 45 if win is None else win
            return _win({45: "f.cash_max_45m"}, w_eff, inc=inc, exc=exc), "num", None
        if cnt:
            return _win({10: "f.cashouts_10m", 60: "f.cash_count_60m"}, win, inc=inc, exc=exc), "num", None

    # --- bill payments
    if _has(a, r"\bbills?\b") and cnt and _has(a, r"payments?|paid|bills"):
        w_eff = 20 if win is None else win
        return _win({20: "f.bills_20m"}, w_eff, inc=inc, exc=exc), "num", None

    # --- transfers / logins / devices / payees (60m & 15m/30m features)
    if _has(a, r"transfers_or_logins") and not _has(a, r"different|distinct"):
        if is_sum_word or _has(a, r"\b(?:sum|total|amount|taka)\b"):
            w_eff = 60 if win is None else win
            return _win({60: "f.cust_amt_60m"}, w_eff, inc=inc, exc=exc), "num", None

    if big and _has(a, r"transfers?") and not _has(a, r"transfers_or_cashouts|transfers_or_logins"):
        w_eff = 60 if win is None else win
        return _win({60: "f.tr_max_60m"}, w_eff, inc=inc, exc=exc), "num", None

    # Distinguish f.devices_60m (different devices of same customer) vs f.dev_people_60m (different customers of same device)
    if _has(a, r"different|distinct"):
        diff_cust = _has(
            a,
            r"(?:different|distinct)\s+(?:values?\s+of\s+(?:the\s+)?)?(?:(?:bank|account|earlier)\s+)?"
            r"(?:customer'?s?\s+id|customers?|people|users?|persons?)\b",
        )
        diff_dev = _has(
            a,
            r"(?:different|distinct)\s+(?:values?\s+of\s+(?:the\s+)?)?(?:(?:login|earlier|used)\s+)?"
            r"(?:device(?:\s+id|\s+identifier)?s?)\b",
        )
        if diff_cust and (_has(a, r"\bdevice\b") or _has(a, r"transfers_or_logins")):
            w_eff = 60 if win is None else win
            return _win({60: "f.dev_people_60m"}, w_eff, inc=inc, exc=exc), "num", None
        if diff_dev:
            w_eff = 60 if win is None else win
            return _win({60: "f.devices_60m"}, w_eff, inc=inc, exc=exc), "num", None

    big_10000_pat = (
        r"(?:(?:whose|with)\s+(?:an?\s+)?(?:event\.)?amount\s+(?:is\s+|was\s+|equals?\s+|of\s+)?|(?:of|for|worth)\s+)"
        r"(?:(?:at\s+least|no\s+less\s+than)\s+10000\b|10000(?:\s*taka)?(?:\s*ormore)?\b)"
        r"|(?:at\s+least|no\s+less\s+than)\s+10000\s*taka\b"
        r"|\b10000\s*taka\s*ormore\b"
    )
    if _has(a, r"\bdevice\b") and _has(a, big_10000_pat) and cnt:
        w_eff = 60 if win is None else win
        return _win({60: "f.dev_big_60m"}, w_eff, inc=inc, exc=exc), "num", None

    if _has(a, r"different|distinct") and _has(a, r"accounts?|senders?|payers?|customers?") and _has(
        a, r"payee|counterparty|same .{0,15}account"
    ):
        # Alias table, most specific first. No default-window fallback: ambiguity is a CompileError.
        if inc and exc:
            raise CompileError("same-payee senders: text both counts and excludes the current event")
        if win is None:
            raise CompileError("same-payee senders: no window (15, 30 or 60 minutes) in the text")
        if win == 60 and inc:
            return "f.senders_to_cp_60m", "num", None
        if win == 60:
            return "f.payers_60m", "num", None
        if win in (15, 30):  # table only defines these with the current event counting
            if exc:
                return "unknown.window", "num", None
            return ("f.senders_15m" if win == 15 else "f.cp_senders_30m"), "num", None
        return "unknown.window", "num", None  # window the table does not define -> missing fact

    # --- standalone event type phrase: "it's a transfer" (exact clause, no trailing conditions!)
    m_ty = _TYPE_PHRASE_RE.match(a)
    if m_ty:
        for w, ty in TYPEWORDS:
            if m_ty.group(1) == w:
                return "event.type", "enum", ty

    # --- login success on current event
    if _has(a, r"\blog(?:-?in|ged\s+in)\b") and _has(
        a, r"successful|succeeded|worked|unsuccessful|failed|did not (?:work|succeed)|didn't (?:work|succeed)|\bsuccess\b"
    ):
        return "event.success", "bool", None

    # --- event fields
    for pat, kw, kind in EVENT_FIELDS:
        if re.search(pat, a):
            return kw, kind, None
    return "unknown.fact", "any", None


def _enum_words(a: str, key: str) -> list[str]:
    found, work = [], a
    # Strip the subject noun phrase for event.type so "the event type is transfer" doesn't match nothing wrong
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


def _resolve_list_items(raw_items: list[tuple[str, object]], kw: str, kind: str) -> list:
    out = []
    enum_tbl = ENUMS.get(kw, {})
    for tag, val in raw_items:
        if tag == "lit":
            out.append(val)
        elif tag == "band":
            out.append(val)
        elif tag == "word":
            s = str(val)
            if kind == "band":
                for pat, bv in BANDS:
                    if pat == s:
                        out.append(bv)
                        break
            elif s in enum_tbl:
                out.append(enum_tbl[s])
            else:
                out.append(s)
    return out


def _literals(a: str, qv: list[str], lists: list[list], typed_vals: list[tuple[str, object]], kw: str, kind: str):
    out = []
    rx = re.compile(
        r"qzq(?P<q>\d+)qzq|lstl(?P<l>\d+)lstl|typl(?P<t>\d+)typl|(?P<e>emptylist)"
        r"|(?<![\w.])(?P<n>-?\d+)(?![\w])|\b(?P<b>true|false|null)\b"
    )
    for m in rx.finditer(a):
        if m.group("q") is not None:
            out.append(qv[int(m.group("q"))])
        elif m.group("l") is not None:
            out.append(_resolve_list_items(lists[int(m.group("l"))], kw, kind))
        elif m.group("t") is not None:
            out.append(typed_vals[int(m.group("t"))][1])
        elif m.group("e") is not None:
            out.append([])
        elif m.group("n") is not None:
            out.append(int(m.group("n")))
        else:
            out.append({"true": True, "false": False, "null": None}[m.group("b")])
    return out


def parse_atom(a: str, qv: list[str], lists: list[list], typed_vals: list[tuple[str, object]] | None = None):
    typed_vals = typed_vals or []
    a = a.strip(" ,.;:")
    if a == "allempty":
        return {"all": []}
    if a == "anyempty":
        return {"any": []}
    if not a:
        raise CompileError("empty atom")

    win = None
    for rx in (WIN1, WIN2, WIN3):
        m = rx.search(a)
        if m:
            win = int(m.group(1))
            a = a[:m.start()] + " " + a[m.end():]
            break

    inc = "including_this" in a
    exc = "excluding_this" in a
    a = a.replace("including_this", " ").replace("excluding_this", " ")

    kw, kind, extra = resolve_subject(a, win, inc, exc)

    # ---- strip descriptor numbers/filters that belong to the subject definition, not the comparison
    if kw == "f.small_card_10m":
        a = re.sub(
            r"(?:(?:whose|with)\s+(?:an?\s+)?amount\s+(?:is\s+|was\s+|equals?\s+|of\s+)?|(?:of|for|worth)\s+)"
            r"(?:(?:at\s+most|no\s+more\s+than)\s+100(?:\s*taka)?|100(?:\s*taka)?(?:\s*orless)?)"
            r"|(?:at\s+most|no\s+more\s+than)\s+100\s*taka"
            r"|100\s*taka\s*orless",
            " ",
            a,
            count=1,
        )
    elif kw == "f.dev_big_60m":
        a = re.sub(
            r"(?:(?:whose|with)\s+(?:an?\s+)?amount\s+(?:is\s+|was\s+|equals?\s+|of\s+)?|(?:of|for|worth)\s+)"
            r"(?:(?:at\s+least|no\s+less\s+than)\s+10000(?:\s*taka)?|10000(?:\s*taka)?(?:\s*ormore)?)"
            r"|(?:at\s+least|no\s+less\s+than)\s+10000\s*taka"
            r"|10000\s*taka\s*ormore",
            " ",
            a,
            count=1,
        )
    elif kw == "f.out_new_sum_90m":
        a = re.sub(
            r"whose\s+(?:payee'?s?\s+|counterparty'?s?\s+)?(?:first[ _-]seen(?:\s+date)?|date\s+.{0,25}?first\s+paid)"
            r"\s+(?:is\s+)?(?:ismissing|missing|null)",
            " ",
            a,
        )
    elif kw in ("f.mins_since_fail", "f.dev_fail_30m", "f.failed_25m") or kw.startswith("f.failed_logins_"):
        a = re.sub(r"whose\s+(?:event\.)?success\s+(?:is|was|equals?)\s+false", " ", a)
    elif kw == "f.mins_since_login":
        a = re.sub(r"whose\s+(?:event\.)?success\s+(?:is|was|equals?)\s+true", " ", a)
    elif kw == "txn.amount_pct_of_monthly_avg":
        a = re.sub(r"(?:times|multiplied\s+by|x|\*)\s*100\b", " ", a)
        a = re.sub(r"\bmax\s*\(?\s*1\b", " ", a)

    # ---- direct standalone event type ("it's a transfer")
    if kw == "event.type" and extra is not None:
        return {"fact": kw, "op": "eq", "value": extra}

    # ---- operator
    if re.search(r"\bismissing\b|\bis\s+missing\b|\bis\s+null\b|\bnot\s+present\b", a):
        return {"fact": kw, "op": "is_missing", "value": None}

    has_empty_list = bool(re.search(r"\bemptylist\b", a))
    m_typ = re.search(r"\btypl(\d+)typl\b", a)
    has_typed = bool(m_typ)
    lits = _literals(a, qv, lists, typed_vals, kw, kind)

    # Check if `60 ormore` is solely the age band `60+` so we don't mistake it for `gte`
    is_band_60 = kind == "band" and bool(re.search(r"\b60\s*ormore\b", a))

    if "containsany" in a:
        op = "contains_any"
    elif re.search(r"\b(?:is|are|was|were|equals?)\s+none\s+of\b|\bis\s+not\s+one\s+of\b|\bnone\s+of\b", a):
        op = "not_in"
    elif re.search(r"\b(?:is|are|was|were|equals?)\s+(?:one|any)\s+of\b|\bone\s+of\b", a):
        op = "in"
    elif re.search(
        r"is not equal to|not equal to|does not equal|doesn't equal|"
        r"is something other than|something other than|isn't equal to|differs from|different from|\bother than\b",
        a,
    ):
        op = "neq"
    elif not is_band_60 and re.search(r"\bat least\b|\bno (?:less|fewer) than\b|\bnot less than\b|\bormore\b", a):
        op = "gte"
    elif re.search(r"\bno more than\b|\bnot more than\b|\bat most\b|\borless\b", a):
        op = "lte"
    elif re.search(r"\bmore than\b|\bgreater than\b|\bhigher than\b|\blarger than\b|\bexceeds?\b", a):
        op = "gt"
    elif re.search(r"\bless than\b|\bfewer than\b|\blower than\b|\bsmaller than\b", a):
        op = "lt"
    else:
        op = "eq"

    # ---- flat literals helper (for enum/band fallback when lists were collapsed)
    flat_strs = []
    for x in lits:
        if isinstance(x, str):
            flat_strs.append(x)
        elif isinstance(x, list):
            flat_strs.extend(e for e in x if isinstance(e, str))

    if kind == "band":
        vals = []
        for pat, v in BANDS:
            if pat in a and v not in vals:
                vals.append(v)
        for s in flat_strs:
            if s not in vals:
                vals.append(s)
        kind_vals = vals
    elif kind == "enum" or (kind == "str" and extra is None and kw in ENUMS):
        # Strip subject prefix on `event.type` before scanning for enum words so "event type" doesn't interfere
        scan_a = re.sub(r"\bevent(?:'s)?\s+type\b|\btype\s+of\s+(?:this\s+|the\s+)?event\b", " ", a)
        ew = _enum_words(scan_a, kw)
        for s in flat_strs:
            mapped = ENUMS.get(kw, {}).get(s.lower(), s)
            if mapped not in ew:
                ew.append(mapped)
        kind_vals = ew
    else:
        kind_vals = None

    # ---- list operators (`in`, `not_in`, `contains_any`)
    if op in ("in", "not_in", "contains_any"):
        if has_empty_list and not any(isinstance(x, list) and len(x) > 0 for x in lits):
            return {"fact": kw, "op": op, "value": []}
        # Prefer explicit parsed list literals (preserves exact types & order, including mixed types!)
        list_lits = [x for x in lits if isinstance(x, list)]
        if list_lits:
            value = []
            for lst_x in list_lits:
                value.extend(lst_x)
        elif kind_vals is not None and kind_vals and not has_typed:
            value = kind_vals
        else:
            value = []
            for x in lits:
                if isinstance(x, list):
                    value.extend(x)
                else:
                    value.append(x)
        if op == "contains_any":
            value = [v for v in value if isinstance(v, str)]
        return {"fact": kw, "op": op, "value": value}

    # ---- explicit typed scalar (`the number 1`, `the string "7000"`, `the boolean true`)
    if has_typed and m_typ:
        tval = typed_vals[int(m_typ.group(1))][1]
        return {"fact": kw, "op": op, "value": tval}

    # ---- boolean facts
    if kind == "bool":
        if kw == "counterparty.is_new":
            neg = bool(
                re.search(
                    r"already paid|has paid|have paid|previously paid|paid (?:this|the) payee (?:before|already)",
                    a,
                )
            ) and not bool(
                re.search(r"never paid|not (?:yet )?paid|(?:payee|counterparty) is new|new payee|first[- ]time payee", a)
            )
        elif kw == "event.success":
            neg = bool(re.search(r"failed|unsuccessful|did not|not (?:work|succeed)|didn't", a))
        elif kw == "txn.geo_is_home":
            neg = bool(re.search(r"away from|outside|\bnot\b|n't", a))
        elif kw == "counterparty.confirmed_fraud":
            neg = bool(re.search(r"\bnot\b|n't|never been", a))
        else:
            neg = bool(re.search(r"\bnot\b|n't|\bnever\b", a))

        bool_lits = [x for x in lits if isinstance(x, bool)]
        if bool_lits:
            bval = bool_lits[0]
            # For `neq` ("is not equal to false"), `"not"` comes from the operator, not subject negation!
            if op == "neq" and kw in ("txn.geo_is_home", "counterparty.confirmed_fraud"):
                neg_subj = bool(re.search(r"away from|outside|never been", a))
            else:
                neg_subj = neg
            return {"fact": kw, "op": op, "value": (not bval) if neg_subj else bval}
        if op in ("gt", "gte", "lt", "lte") and any(isinstance(x, int) and not isinstance(x, bool) for x in lits):
            ints = [x for x in lits if isinstance(x, int) and not isinstance(x, bool)]
            return {"fact": kw, "op": op, "value": ints[0]}
        return {"fact": kw, "op": op, "value": not neg}

    # ---- enum / band scalar
    if kind_vals is not None:
        if not kind_vals:
            # Allow strict-type mismatch comparisons on enum/band (e.g. `rail equals 1` or `rail is null`)
            scal_other = [x for x in lits if not isinstance(x, list)]
            if scal_other:
                return {"fact": kw, "op": op, "value": scal_other[0]}
            raise CompileError(f"no value for {kw}")
        return {"fact": kw, "op": op, "value": kind_vals[0]}

    # ---- general scalar (num / str / any)
    scal = [x for x in lits if not isinstance(x, list)]
    if kind == "num":
        ints = [x for x in scal if isinstance(x, int) and not isinstance(x, bool)]
        scal = ints or scal
    if not scal:
        if kw.startswith("unknown."):
            return {"fact": kw, "op": op, "value": None}
        raise CompileError(f"no value in atom: {a!r}")
    return {"fact": kw, "op": op, "value": scal[0]}
