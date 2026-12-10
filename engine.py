"""Night Watch engine: session state, facts/features, rule evaluation, decision pipeline.

Everything here is synchronous and runs in seq order (ordering is done in core.py),
so no locking is needed: one event is fully processed before the next starts.
"""
from __future__ import annotations

import asyncio
import unicodedata
from datetime import datetime, timedelta, timezone

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN_TYPES = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_TYPES = set(OUT_TYPES) | set(IN_TYPES)
TZ = timezone(timedelta(hours=6))
SEV = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def epoch(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp())


def dhaka(t: int) -> datetime:
    return datetime.fromtimestamp(t, TZ)


def getp(d, path: str):
    cur = d
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def sk(v):
    """Strict-type key: bool is not int, "1" is not 1."""
    return (type(v).__name__, v)


# --------------------------------------------------------------------------- features
FEATURES: dict[str, dict] = {}


def _add(name, types, key, agg, window=None, incl=False, field=None, flt=None):
    FEATURES[name] = dict(types=tuple(types), key=key, agg=agg, window=window,
                          incl=incl, field=field, flt=flt)


def _failed(e):
    return e.get("success") is False


def _ok(e):
    return e.get("success") is True


def _new_payee(e):
    return getp(e, "counterparty.first_seen") is None


_amt = lambda e: e.get("amount") if isinstance(e.get("amount"), int) else None  # noqa: E731

for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", OUT_TYPES, "account_id", "count", _n)
_add("f.out_cnt_60m", OUT_TYPES, "account_id", "count", 60)
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", OUT_TYPES, "account_id", "sum", _n, field="amount")
_add("f.out_sum_30m_inc", OUT_TYPES, "account_id", "sum", 30, incl=True, field="amount")
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", ("LOGIN",), "customer.id", "count", _n, flt=_failed)
_add("f.failed_25m", ("LOGIN",), "customer.id", "count", 25, flt=_failed)
_add("f.agents_90m", ("MFS_CASHOUT",), "account_id", "distinct", 90, incl=True, field="agent_id")
_add("f.bills_20m", ("BILL_PAY",), "account_id", "count", 20)
_add("f.card_30m", ("CARD_TXN",), "card_id", "count", 30)
_add("f.card_cnt_5m", ("CARD_TXN",), "card_id", "count", 5)
_add("f.card_count_10m", ("CARD_TXN",), "card_id", "count", 10)
_add("f.card_txn_15m", ("CARD_TXN",), "card_id", "count", 15)
_add("f.card_max_120m", ("CARD_TXN",), "card_id", "max", 120, incl=True, field="amount")
_add("f.card_max_30m", ("CARD_TXN",), "card_id", "max", 30, field="amount")
_add("f.cash_count_60m", ("MFS_CASHOUT",), "customer.id", "count", 60)
_add("f.cash_max_45m", ("MFS_CASHOUT",), "account_id", "max", 45, field="amount")
_add("f.cashouts_10m", ("MFS_CASHOUT",), "account_id", "count", 10)
_add("f.cp_senders_30m", ("TRANSFER",), "counterparty.account_id", "distinct", 30, incl=True, field="account_id")
_add("f.cust_amt_60m", ("TRANSFER", "LOGIN"), "customer.id", "sum", 60, field="amount")
_add("f.dev_big_60m", ("TRANSFER", "MFS_CASHOUT"), "device_id", "count", 60,
     flt=lambda e: isinstance(e.get("amount"), int) and e["amount"] >= 10000)
_add("f.dev_fail_30m", ("LOGIN",), "device_id", "count", 30, flt=_failed)
_add("f.dev_people_60m", ("LOGIN", "TRANSFER"), "device_id", "distinct", 60, field="customer.id")
_add("f.devices_60m", ("LOGIN",), "customer.id", "distinct", 60, field="device_id")
_add("f.last_memo", ("TRANSFER",), "account_id", "latest", field="memo")
_add("f.last_out_memo", ("TRANSFER", "MFS_CASHOUT"), "account_id", "latest", field="memo")
_add("f.last_reset_method", ("PASSWORD_RESET",), "customer.id", "latest", field="method")
_add("f.mins_since_device_change", ("DEVICE_CHANGE",), "customer.id", "mins")
_add("f.mins_since_fail", ("LOGIN",), "customer.id", "mins", flt=_failed)
_add("f.mins_since_login", ("LOGIN",), "customer.id", "mins", flt=_ok)
_add("f.mins_since_out", OUT_TYPES, "account_id", "mins")
_add("f.mins_since_reset", ("PASSWORD_RESET",), "customer.id", "mins")
_add("f.mins_since_sim_swap", ("SIM_SWAP",), "customer.id", "mins")
_add("f.new_device", ("DEVICE_CHANGE",), "customer.id", "latest", field="new_device_id")
_add("f.out_new_sum_90m", ("TRANSFER",), "account_id", "sum", 90, field="amount", flt=_new_payee)
_add("f.payers_60m", ("TRANSFER",), "counterparty.account_id", "distinct", 60, field="account_id")
_add("f.senders_15m", ("TRANSFER",), "counterparty.account_id", "distinct", 15, incl=True, field="account_id")
_add("f.senders_to_cp_60m", ("TRANSFER",), "counterparty.account_id", "distinct", 60, incl=True, field="account_id")
_add("f.small_card_10m", ("CARD_TXN",), "card_id", "count", 10,
     flt=lambda e: isinstance(e.get("amount"), int) and e["amount"] <= 100)
_add("f.tr_max_60m", ("TRANSFER",), "account_id", "max", 60, field="amount")

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def compute_feature(spec, ev, t, sess):
    kv = getp(ev, spec["key"])
    if kv is None:
        return None
    key = sk(kv)
    types, flt, W, agg, field = spec["types"], spec["flt"], spec["window"], spec["agg"], spec["field"]
    cands = []
    for ty in types:
        for (seq, te, e) in sess.by_type.get(ty, ()):
            v = getp(e, spec["key"])
            if v is None or sk(v) != key:
                continue
            if W is not None and not (t - W * 60 <= te <= t):
                continue
            if flt is not None and not flt(e):
                continue
            cands.append((seq, te, e))
    cands.sort(key=lambda x: x[0])
    cur = spec["incl"] and ev["type"] in types and (flt is None or flt(ev))
    if agg == "count":
        return len(cands)
    if agg == "sum":
        vals = [getp(e, field) for _, _, e in cands]
        if cur:
            vals.append(getp(ev, field))
        return sum(v for v in vals if isinstance(v, int) and not isinstance(v, bool))
    if agg == "max":
        vals = [getp(e, field) for _, _, e in cands]
        if cur:
            vals.append(getp(ev, field))
        vals = [v for v in vals if isinstance(v, int) and not isinstance(v, bool)]
        return max(vals) if vals else None
    if agg == "distinct":
        vals = [getp(e, field) for _, _, e in cands]
        if cur:
            vals.append(getp(ev, field))
        return len({sk(v) for v in vals if v is not None})
    if agg == "latest":
        return getp(cands[-1][2], field) if cands else None
    if agg == "mins":
        return (t - cands[-1][1]) // 60 if cands else None
    return None


class Ctx:
    """Lazy, cached fact lookup for one event."""

    def __init__(self, sess, ev, t):
        self.s, self.ev, self.t, self.cache = sess, ev, t, {}

    def get(self, name):
        if name in self.cache:
            return self.cache[name]
        v = self._get(name)
        self.cache[name] = v
        return v

    def _get(self, name):
        ev, s, t = self.ev, self.s, self.t
        if name.startswith("event."):
            return getp(ev, name[6:])
        if name.startswith("f."):
            spec = FEATURES.get(name)
            return compute_feature(spec, ev, t, s) if spec else None
        out = ev["type"] in OUT_TYPES
        if name == "account.balance":
            return s.balance.get(ev["account_id"]) if out else None
        if name == "txn.hour":
            return dhaka(t).hour if out else None
        if name == "txn.geo_is_home":
            if out and ev.get("geo") is not None:
                return ev["geo"] == getp(ev, "customer.home_geo")
            return None
        if name == "txn.amount_pct_of_monthly_avg":
            return ev["amount"] * 100 // max(1, ev["customer"]["avg_monthly_out"]) if out else None
        if ev["type"] != "TRANSFER":
            return None
        cp = ev["counterparty"]
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            try:
                return (dhaka(t).date() - datetime.strptime(fs, "%Y-%m-%d").date()).days
            except ValueError:
                return None
        if name == "counterparty.confirmed_fraud":
            return cp["account_id"] in s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            for (_, te, e) in reversed(s.by_type.get("BENEFICIARY_ADD", [])):
                if getp(e, "customer.id") == ev["customer"]["id"] and \
                        getp(e, "beneficiary.account_id") == cp["account_id"]:
                    return (t - te) // 60
            return None
        return None


# --------------------------------------------------------------------------- rule evaluation
def _same(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    return type(a) is type(b) and a == b


def _num(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _nfc(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fact, op, value, get):
    v = get(fact)
    if op == "is_missing":
        return v is None
    if v is None:
        return False
    if op == "eq":
        return _same(v, value)
    if op == "neq":
        return sk(v)[0] == sk(value)[0] and v != value
    if op in ("gt", "gte", "lt", "lte"):
        if not (_num(v) and _num(value)):
            return False
        return {"gt": v > value, "gte": v >= value, "lt": v < value, "lte": v <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_same(v, e) for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(v, str) or not isinstance(value, list):
            return False
        nv = _nfc(v)
        return any(isinstance(e, str) and _nfc(e) in nv for e in value)
    return False


def eval_cond(c, get):
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return eval_leaf(c["fact"], c["op"], c.get("value"), get)


def combine(matched, default):
    """ASSUMPTION (verify against the hidden-night behaviour / Night 0 once more data is known):
    final decision = most severe among matched rules; reason_codes = reasons of the matched
    rules that carry that final decision, de-duplicated, in evaluation order."""
    if not matched:
        return default["decision"], [default["reason"]]
    final = max((r["then"]["decision"] for r in matched), key=lambda d: SEV[d])
    reasons = []
    for r in matched:
        if r["then"]["decision"] == final and r["then"]["reason"] not in reasons:
            reasons.append(r["then"]["reason"])
    real = [x for x in reasons if x != "NONE"]
    return final, (real or ["NONE"])


def _fmt(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return "null" if v is None else str(v)


def _explain(decision, reasons, ids, facts):
    """Compact, reference-style text: 'HOLD by R-1 (ACCOUNT_TAKEOVER); facts: a=1, b=true.'"""
    by = f" by {', '.join(ids)}" if ids else ""
    head = f"{decision}{by} ({', '.join(reasons)})"
    if not ids:
        head += "; no rule matched"
    if facts:
        return f"{head}; facts: {', '.join(f'{k}={_fmt(v)}' for k, v in facts.items())}."
    return head + "."


# --------------------------------------------------------------------------- session
class Session:
    def __init__(self, sid, cfg):
        self.id = sid
        self.cfg = cfg
        self.gap = max(0.05, cfg["gap_timeout_ms"] / 1000.0)
        self.cap = cfg["hold_capacity_per_hour"]
        self.balance = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.ruleset = {"default": cfg["rules"]["default"], "rules": [], "reads": []}
        self.by_type: dict[str, list] = {}
        self.meta: dict[int, dict] = {}
        self.holds: dict[int, dict] = {}
        self.fraud_payees: set[str] = set()
        self.hold_used: dict[tuple, int] = {}
        # sequencing / idempotency
        self.stored: dict[int, tuple] = {}       # seq -> (canon_payload, status, body)
        self.inflight: dict[int, tuple] = {}     # seq -> (canon_payload, future)
        self.next_seq = 1
        self.waiting: set[int] = set()
        self.cond = asyncio.Condition()

    # ---- main entry: called strictly in seq order
    def process(self, ev, compiled):
        typ, t = ev["type"], epoch(ev["ts"])
        status, body = 200, ACK
        if typ == "SESSION_START":
            if compiled is None:
                status, body = 422, {"error": "COMPILATION_FAILED"}
            else:
                self.ruleset = compiled
        elif typ == "RULES_UPDATE":
            if compiled is None:
                status, body = 422, {"error": "COMPILATION_FAILED"}
            else:
                self.ruleset = compiled
        elif typ == "ANALYST_VERDICT":
            self._verdict(ev)
        elif typ in IN_TYPES:
            body = self._money_in(ev)
        elif typ in OUT_TYPES:
            body = self._money_out(ev, t)
        self.by_type.setdefault(typ, []).append((ev["seq"], t, ev))
        self.meta[ev["seq"]] = {"type": typ, "ev": ev, "t": t}
        return status, dict(body) if status == 200 else body

    # ---- money
    def _money_in(self, ev):
        a = ev["account_id"]
        self.balance[a] += ev["amount"]
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                "balance_after": self.balance[a],
                "explanation": f"Incoming {ev['type']} of {ev['amount']} credited."}

    def _sys(self, ev, code, why):
        return {"decision": "DECLINE", "reason_codes": [code], "matched_rules": [], "actions": [],
                "balance_after": self.balance[ev["account_id"]], "explanation": why}

    def _money_out(self, ev, t):
        a, amt = ev["account_id"], ev["amount"]
        if a in self.frozen:
            return self._sys(ev, "ACCOUNT_FROZEN", "Account is frozen.")
        if self.balance[a] < amt:
            return self._sys(ev, "INSUFFICIENT_FUNDS", "Available balance is lower than the amount.")
        rs = self.ruleset
        ctx = Ctx(self, ev, t)
        matched = []
        for r in rs["rules"]:
            if eval_cond(r["when"], ctx.get):
                matched.append(r)
                if r["stop"]:
                    break
        facts = {k: ctx.get(k) for k in rs["reads"] if k in FEATURES or k in BUILTINS}
        decision, reasons = combine(matched, rs["default"])
        # step 5: hold capacity
        slot = None
        if decision == "HOLD":
            d = dhaka(t)
            slot = (d.date().isoformat(), d.hour)
            if self.hold_used.get(slot, 0) >= self.cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[slot] = self.hold_used.get(slot, 0) + 1
        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze")
                                         for r in matched):
            actions = [{"type": "FREEZE", "account_id": a}]
            self.frozen.add(a)
        # step 7: apply
        if decision == "APPROVE":
            self.balance[a] -= amt
            if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
                self.balance[ev["counterparty"]["account_id"]] += amt
        elif decision == "HOLD":
            self.balance[a] -= amt
            self.holds[ev["seq"]] = {"open": True, "account": a, "amount": amt,
                                     "internal_to": ev["counterparty"]["account_id"]
                                     if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" else None}
        ids = [r["id"] for r in matched]
        return {"decision": decision, "reason_codes": reasons, "matched_rules": ids, "actions": actions,
                "balance_after": self.balance[a], "facts": facts,
                "explanation": _explain(decision, reasons, ids, facts)}

    # ---- analyst verdicts
    def _verdict(self, ev):
        m = self.meta.get(ev["ref_seq"])
        if m is None:
            return
        if ev["verdict"] == "FRAUD" and m["type"] == "TRANSFER":
            self.fraud_payees.add(m["ev"]["counterparty"]["account_id"])
        h = self.holds.get(ev["ref_seq"])
        if not h or not h["open"]:
            return
        h["open"] = False
        if ev["verdict"] == "FRAUD":
            self.balance[h["account"]] += h["amount"]
        elif h["internal_to"]:
            self.balance[h["internal_to"]] += h["amount"]
