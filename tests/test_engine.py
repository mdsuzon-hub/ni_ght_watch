"""Unit tests for the evaluator (Rule Language 1.3-1.4) and feature windows (1.6). Pure, no HTTP."""
import os
import sys
import unicodedata

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from engine import Ctx, Session, combine, epoch, eval_cond, eval_leaf  # noqa: E402

FAILS = []


def check(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  got={got!r} want={want!r}"))
    if not ok:
        FAILS.append(name)


def leaf(v, op, value):
    return eval_leaf("x", op, value, lambda _f: v)


# ------------------------------------------------------------------ item 12: operator semantics
MISSING = None
for op, val in [("eq", 1), ("neq", 1), ("gt", 1), ("gte", 1), ("lt", 1), ("lte", 1),
                ("in", [1]), ("not_in", [1]), ("contains_any", ["a"])]:
    check(f"missing fact -> false for {op}", leaf(MISSING, op, val), False)
check("is_missing true on null", leaf(None, "is_missing", None), True)
check("is_missing false on present falsy 0", leaf(0, "is_missing", None), False)
check("is_missing false on empty string", leaf("", "is_missing", None), False)

check("not flips missing-false to true", eval_cond({"not": {"fact": "x", "op": "neq", "value": 1}}, lambda _f: None), True)
check("not_in on missing is false", leaf(None, "not_in", ["BD"]), False)
check("empty all is true", eval_cond({"all": []}, lambda _f: None), True)
check("empty any is false", eval_cond({"any": []}, lambda _f: None), False)

# booleans are not numbers, strings are not numbers
check("eq true vs 1", leaf(True, "eq", 1), False)
check("eq 1 vs true", leaf(1, "eq", True), False)
check("eq 1 vs '1'", leaf(1, "eq", "1"), False)
check("eq '7000' vs 7000", leaf("7000", "eq", 7000), False)
check("gt on bool fact", leaf(True, "gt", 0), False)
check("gte on str fact", leaf("5", "gte", 1), False)
check("gte value is bool", leaf(5, "gte", True), False)
check("neq different type -> false", leaf(1, "neq", "1"), False)
check("neq same type differs -> true", leaf(1, "neq", 2), True)
check("neq same value -> false", leaf("a", "neq", "a"), False)

# strings: exact, case-sensitive, no trimming
check("eq case-sensitive", leaf("Dhaka", "eq", "dhaka"), False)
check("eq no trimming", leaf("Dhaka ", "eq", "Dhaka"), False)
check("eq exact", leaf("Dhaka", "eq", "Dhaka"), True)

# in / not_in strict types
check("in strict type (int vs '1')", leaf(1, "in", ["1"]), False)
check("in bool vs int", leaf(True, "in", [1]), False)
check("in match", leaf("BD", "in", ["IN", "BD"]), True)
check("in empty list false", leaf("BD", "in", []), False)
check("not_in empty list true", leaf("BD", "not_in", []), True)
check("not_in different-typed element never equals -> true", leaf(1, "not_in", ["1"]), True)
check("not_in hit -> false", leaf("BD", "not_in", ["BD"]), False)
check("in with non-array value false", leaf("BD", "in", "BD"), False)

# contains_any: NFC + lower-case both sides
nfd = unicodedata.normalize("NFD", "Caf\u00e9 ZAKAT")
check("contains_any NFC+lower", leaf(nfd, "contains_any", ["caf\u00e9", "x"]), True)
check("contains_any lower both sides", leaf("Paid ZAKAT", "contains_any", ["Zakat"]), True)
check("contains_any non-string fact", leaf(5, "contains_any", ["5"]), False)
check("contains_any empty array false", leaf("abc", "contains_any", []), False)
check("contains_any '' matches any present string", leaf("abc", "contains_any", [""]), True)
check("contains_any '' on empty present string", leaf("", "contains_any", [""]), True)
check("contains_any ignores non-string elements", leaf("a5", "contains_any", [5]), False)
check("big integers (>32 bit)", leaf(5000000000000, "gte", 4999999999999), True)


# ------------------------------------------------------------------ item 13: feature windows
def cust(i="C-1"):
    return {"id": i, "segment": "GENERAL", "age_band": "26-35", "account_age_days": 9, "last_active_days": 1,
            "avg_monthly_out": 30000, "home_geo": "Dhaka"}


def ts(minute, sec=0):
    return f"2026-12-10T22:{minute:02d}:{sec:02d}+06:00"


def sess():
    cfg = {"hold_capacity_per_hour": 5, "gap_timeout_ms": 1500, "accounts": [
        {"account_id": "A-1", "customer_id": "C-1", "balance": 10 ** 9},
        {"account_id": "A-2", "customer_id": "C-2", "balance": 10 ** 9}],
        "rules": {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}
    return Session("S", cfg)


def transfer(seq, minute, sec=0, amt=100, acct="A-1", cp="X-1", cid="C-1", device="D-1", memo=None):
    ev = {"session_id": "S", "seq": seq, "type": "TRANSFER", "ts": ts(minute, sec), "received_at": ts(minute, sec),
          "customer": cust(cid), "account_id": acct, "amount": amt, "rail": "NPSB", "device_id": device, "geo": "Dhaka",
          "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": None}}
    if memo is not None:
        ev["memo"] = memo
    return ev


def feat(s, name, ev):
    return Ctx(s, ev, epoch(ev["ts"])).get(name)


s = sess()
s.process(transfer(1, 0), None)        # t = 22:00:00
s.process(transfer(2, 30), None)       # 22:30:00
cur = transfer(3, 59, 59)              # 22:59:59 -> window start 21:59:59
check("60m window: both events inside", feat(s, "f.out_cnt_60m", cur), 2)

cur = transfer(3, 0)                   # same instant as seq1 (ts equality edge)
check("window upper bound t is included", feat(s, "f.out_cnt_60m", cur), 1)   # seq1 at exactly t counts; seq2 later excluded

s = sess()
s.process(transfer(1, 0), None)                                   # 22:00:00
cur_edge = transfer(2, 10, 0)                                     # 22:10:00 -> window [22:00:00, 22:10:00] for 10m
check("lower bound t-W is included (10m)", feat(s, "f.out_count_10m", cur_edge), 1)
cur_out = transfer(2, 10, 1)                                      # 22:10:01 -> window starts 22:00:01
check("one second outside window excluded", feat(s, "f.out_count_10m", cur_out), 0)

# current event counts only where the table says so
s = sess()
s.process(transfer(1, 0, cp="X-9", acct="A-1"), None)
s.process(transfer(2, 1, cp="X-9", acct="A-2", cid="C-2"), None)
cur = transfer(3, 2, cp="X-9", acct="A-1")
check("f.payers_60m excludes current (distinct earlier senders)", feat(s, "f.payers_60m", cur), 2)
check("f.senders_to_cp_60m includes current (A-1 already counted)", feat(s, "f.senders_to_cp_60m", cur), 2)
cur2 = transfer(3, 2, cp="X-9", acct="A-1")
s2 = sess()
s2.process(transfer(1, 0, cp="X-9", acct="A-2", cid="C-2"), None)
check("f.payers_60m excludes current", feat(s2, "f.payers_60m", cur2), 1)
check("f.senders_to_cp_60m includes current", feat(s2, "f.senders_to_cp_60m", cur2), 2)
check("f.senders_15m includes current", feat(s2, "f.senders_15m", cur2), 2)
check("f.cp_senders_30m includes current", feat(s2, "f.cp_senders_30m", cur2), 2)
check("f.out_count_10m excludes current", feat(s2, "f.out_count_10m", cur2), 0)   # A-2's transfer is another account

# minutes-since floors; missing when none; missing key -> missing feature
s = sess()
sim = {"session_id": "S", "seq": 1, "type": "SIM_SWAP", "ts": ts(0), "received_at": ts(0), "customer": cust()}
s.process(sim, None)
check("mins_since floors 59s -> 0", feat(s, "f.mins_since_sim_swap", transfer(2, 0, 59)), 0)
check("mins_since floors 61s -> 1", feat(s, "f.mins_since_sim_swap", transfer(2, 1, 1)), 1)
check("mins_since floors 119s -> 1", feat(s, "f.mins_since_sim_swap", transfer(2, 1, 59)), 1)
check("mins_since missing for other customer", feat(s, "f.mins_since_sim_swap", transfer(2, 5, cid="C-2", acct="A-2")), None)
ev_nokey = transfer(2, 5)
del ev_nokey["account_id"]
check("missing key -> missing feature", feat(s, "f.out_count_10m", ev_nokey), None)
check("count with key but no history -> 0", feat(s, "f.out_count_10m", transfer(2, 5)), 0)

# max / latest-memo missing semantics
s = sess()
check("f.tr_max_60m missing when none", feat(s, "f.tr_max_60m", transfer(1, 5)), None)
s.process(transfer(1, 0, amt=700, memo="hello"), None)
s.process(transfer(2, 1, amt=900), None)    # latest transfer has no memo
check("f.tr_max_60m largest earlier", feat(s, "f.tr_max_60m", transfer(3, 5)), 900)
check("f.last_memo missing when latest has no memo", feat(s, "f.last_memo", transfer(3, 5)), None)

# combine(): defaults, severity
check("combine no match -> default", combine([], {"decision": "APPROVE", "reason": "NONE"}), ("APPROVE", ["NONE"]))

print("\nproblems:", len(FAILS))
sys.exit(1 if FAILS else 0)
