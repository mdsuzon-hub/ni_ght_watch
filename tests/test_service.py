"""End-to-end service tests over the real ASGI app (items 3-11 and 15). Run: python tests/test_service.py"""
import asyncio
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx  # noqa: E402

import core  # noqa: E402
from app import app  # noqa: E402

logging.disable(logging.CRITICAL)
FAILS = []
T0 = "2026-12-10T22:00:00+06:00"


def check(name, cond, info=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   {info}"))
    if not cond:
        FAILS.append(name)


def cust(i):
    return {"id": f"C-{i}", "segment": "GENERAL", "age_band": "26-35", "avg_monthly_out": 30000,
            "home_geo": "Dhaka", "account_age_days": 900, "last_active_days": 1}


def rule(rid, prio, text, enabled=True):
    return {"id": rid, "priority": prio, "enabled": enabled, "text": text}


def ts(minute, hour=22, sec=0):
    return f"2026-12-10T{hour:02d}:{minute:02d}:{sec:02d}+06:00"


HOLD_BIG = "If the amount is 10000 Taka or more, hold it for the analysts as an account takeover, and keep checking the rest."
DECL_FREEZE = ("If the amount is 40000 Taka or more, decline it as mule activity, freeze the account, "
               "and don't check any further rules.")
FRAUDSTER = "If the payee has been confirmed as a fraudster, decline it as mule activity, and keep checking the rest."
BAD_TEXT = "Gibberish that no desk would ever say."


def ruleset(rules, default=("APPROVE", "NONE"), version="R"):
    return {"version": version, "default": {"decision": default[0], "reason": default[1]}, "rules": rules}


def start(sid, rules, cap=5, gap=1500, balances=(("A-1", "C-1", 100000), ("A-2", "C-2", 50000)), default=("APPROVE", "NONE")):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": T0, "received_at": T0,
            "config": {"night_start": T0, "night_end": "2026-12-11T04:00:00+06:00", "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": gap,
                       "accounts": [{"account_id": a, "customer_id": c, "balance": b} for a, c, b in balances],
                       "rules": ruleset(rules, default)}}


def update(sid, seq, minute, rules, default=("APPROVE", "NONE"), hour=22):
    return {"session_id": sid, "seq": seq, "type": "RULES_UPDATE", "ts": ts(minute, hour), "received_at": ts(minute, hour),
            "rules": ruleset(rules, default, version=f"R{seq}")}


def transfer(sid, seq, minute, amt, acct="A-1", cp="X-9", rail="NPSB", hour=22, first_seen=None, device="D-1"):
    n = acct[-1]
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(minute, hour), "received_at": ts(minute, hour),
            "customer": cust(n), "account_id": acct, "amount": amt, "rail": rail, "device_id": device, "geo": "Dhaka",
            "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}}


def simple(sid, seq, minute, typ, hour=22, **k):
    return {"session_id": sid, "seq": seq, "type": typ, "ts": ts(minute, hour), "received_at": ts(minute, hour), **k}


def salary(sid, seq, minute, amt, acct="A-1"):
    return simple(sid, seq, minute, "SALARY_CREDIT", customer=cust(acct[-1]), account_id=acct, amount=amt, source="Corp")


async def main():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=30)

    async def call(ev):
        r = await c.post("/decide", json=ev)
        return r.status_code, r.json(), r.content

    async def raw(content):
        r = await c.post("/decide", content=content, headers={"content-type": "application/json"})
        return r.status_code, r.json()

    # ---------------------------------------------------------------- health
    r = await c.get("/health")
    check("GET /health -> 200 {status: ok}", (r.status_code, r.json()) == (200, {"status": "ok"}))

    # ---------------------------------------------------------------- 3. HOLD reduces balance_after
    s = "T3"
    await call(start(s, [rule("H", 10, HOLD_BIG)], balances=(("A-1", "C-1", 80000),)))
    st, b, _ = await call(transfer(s, 2, 1, 20000))
    check("3. opening 80000, HOLD 20000 -> balance_after 60000", (st, b["decision"], b["balance_after"]) == (200, "HOLD", 60000), b)
    st, b, _ = await call(transfer(s, 3, 2, 5000))
    check("3. next approve debits from the reduced balance (55000)", b["decision"] == "APPROVE" and b["balance_after"] == 55000, b)
    st, b, _ = await call(salary(s, 4, 3, 1000))
    check("3. credit adds (56000)", b["decision"] == "APPROVE" and b["balance_after"] == 56000, b)
    st, b, _ = await call(transfer(s, 5, 4, 56001))
    check("3. funds check uses available (post-hold) balance", b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["balance_after"] == 56000, b)

    # ---------------------------------------------------------------- 4. facts = enabled-rule reads, null if missing, no event.*
    s = "T4"
    F_OUT = ("If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the "
             "same account in the 10 minutes before this one is 99 or more, hold it as mule activity and keep checking the rest.")
    F_SIM = "If the customer's SIM was swapped 60 minutes ago or less, approve it with no fraud reason and keep checking the rest."
    F_AMT = "If the amount is 99999 Taka or more, approve it with no fraud reason and keep checking the rest."
    F_NEW = ("If it's a transfer to a payee they have never paid before, approve it with no fraud reason "
             "and keep checking the rest.")
    F_DIS = ("If the largest amount among earlier MFS cash-outs of the same account in the 45 minutes before this event "
             "is 1 or more, hold it as mule activity and keep checking the rest.")
    F_TR = ("If the largest amount among earlier transfers of the same account in the 60 minutes before this event is 5 or more, "
            "approve it with no fraud reason and keep checking the rest.")
    await call(start(s, [rule("R1", 1, F_OUT), rule("R2", 2, F_SIM), rule("R3", 3, F_AMT), rule("R4", 4, F_NEW),
                         rule("R5", 5, F_DIS, enabled=False), rule("R6", 6, F_TR)]))
    st, b, _ = await call(transfer(s, 2, 1, 100))
    want = {"f.out_count_10m": 0, "f.mins_since_sim_swap": None, "counterparty.is_new": True, "f.tr_max_60m": None}
    check("4. facts = enabled reads only; null when missing; no event.*; disabled excluded", b["facts"] == want, b["facts"])
    check("4. no event.* key in facts", not any(k.startswith("event.") for k in b["facts"]))
    st, b, _ = await call(update(s, 3, 2, [rule("R1", 1, F_DIS), rule("R2", 2, F_SIM, enabled=False)]))
    check("4. RULES_UPDATE acks", (st, b["decision"]) == (200, "ACK"), b)
    st, b, _ = await call(transfer(s, 4, 3, 100))
    check("4. facts recomputed after RULES_UPDATE (new set only)", b["facts"] == {"f.cash_max_45m": None}, b["facts"])
    st, b, _ = await call(update(s, 5, 4, [rule("R1", 1, F_TR)]))
    st, b, _ = await call(transfer(s, 6, 5, 100))
    check("4. new feature sees history from before the update", b["facts"] == {"f.tr_max_60m": 100}, b["facts"])
    st, b, _ = await call(update(s, 7, 6, [rule("R1", 1, BAD_TEXT)]))
    check("4. failed RULES_UPDATE -> 422", (st, b) == (422, {"error": "COMPILATION_FAILED"}), (st, b))
    st, b, _ = await call(transfer(s, 8, 7, 100))
    check("4. after failed update the previous ruleset (and its facts) stay", b["facts"] == {"f.tr_max_60m": 100}, b["facts"])

    # ---------------------------------------------------------------- 5. idempotency
    s = "T5"
    await call(start(s, [rule("H", 10, HOLD_BIG)]))
    st1, b1, raw1 = await call(transfer(s, 2, 1, 12000))
    await call(update(s, 3, 2, [rule("D", 10, DECL_FREEZE)]))          # rules change; same seq 2 must still replay
    st2, b2, raw2 = await call(transfer(s, 2, 1, 12000))
    check("5. duplicate after RULES_UPDATE is byte-identical", raw1 == raw2 and st2 == 200, (raw1, raw2))
    st, b, _ = await call(transfer(s, 2, 1, 12001))
    check("5. same seq, different payload -> 409 PAYLOAD_MISMATCH", (st, b) == (409, {"error": "PAYLOAD_MISMATCH"}), (st, b))
    st, b, raw_u = await call(update(s, 3, 2, [rule("D", 10, DECL_FREEZE)]))
    check("5. duplicate RULES_UPDATE replays its ACK", (st, b["decision"]) == (200, "ACK"))
    st, b, _ = await call(start(s, [rule("H", 10, HOLD_BIG)]))
    check("5. duplicate SESSION_START replays its ACK", (st, b["decision"]) == (200, "ACK"))

    # ---------------------------------------------------------------- 6. sequencer
    s = "T6"
    await call(start(s, [], gap=400))
    t0 = time.time()
    r4 = asyncio.create_task(call(salary(s, 4, 3, 40)))
    await asyncio.sleep(0.05)
    r3 = asyncio.create_task(call(salary(s, 3, 2, 30)))
    await asyncio.sleep(0.05)
    r2 = asyncio.create_task(call(salary(s, 2, 1, 20)))
    (_, b4, _), (_, b3, _), (_, b2, _) = await asyncio.gather(r4, r3, r2)
    check("6. out-of-order buffered and processed in seq order (balances 100020/100050/100090)",
          (b2["balance_after"], b3["balance_after"], b4["balance_after"]) == (100020, 100050, 100090),
          (b2["balance_after"], b3["balance_after"], b4["balance_after"]))
    check("6. no gap timeout wasted when nothing is missing", time.time() - t0 < 0.3, time.time() - t0)
    t0 = time.time()
    st, b, _ = await call(salary(s, 6, 5, 60))          # seq 5 lost
    el = time.time() - t0
    check("6. lost slot given up after gap_timeout_ms (~0.4s), event then processed",
          st == 200 and 0.3 < el < 1.5 and b["balance_after"] == 100150, (st, b, el))
    st, b, _ = await call(salary(s, 5, 4, 50))
    check("6. late copy of the given-up seq -> 409 STALE_SEQ", (st, b) == (409, {"error": "STALE_SEQ"}), (st, b))
    st, b, _ = await call(salary(s, 6, 5, 60))
    check("6. duplicate of processed seq after gap replays (not STALE)", st == 200 and b["balance_after"] == 100150, (st, b))

    # ---------------------------------------------------------------- 7. matched_rules order
    s = "T7"
    all_match = "If the amount is 1 Taka or more, hold it as mule activity and keep checking the rest."
    await call(start(s, [rule("B", 5, all_match), rule("A", 5, all_match), rule("C", 1, all_match), rule("D", 9, all_match, enabled=False)],
                     cap=99))
    st, b, _ = await call(transfer(s, 2, 1, 10))
    check("7. all matches in priority order, ties by id; disabled skipped", b["matched_rules"] == ["C", "A", "B"], b["matched_rules"])
    s = "T7b"
    await call(start(s, [rule("Z", 1, DECL_FREEZE), rule("Y", 2, all_match)], cap=99))
    st, b, _ = await call(transfer(s, 2, 1, 50000))
    check("7. stop rule ends evaluation", b["matched_rules"] == ["Z"], b["matched_rules"])

    # ---------------------------------------------------------------- 8. hold capacity per Dhaka hour
    s = "T8"
    await call(start(s, [rule("H", 10, HOLD_BIG)], cap=1, balances=(("A-1", "C-1", 1000000),)))
    st, b1_, _ = await call(transfer(s, 2, 10, 10000))
    st, b2_, _ = await call(transfer(s, 3, 20, 10000))
    st, b3_, _ = await call(transfer(s, 4, 59, 10000, hour=22))
    st, b4_, _ = await call(transfer(s, 5, 0, 10000, hour=23))
    check("8. first HOLD in hour uses capacity", b1_["decision"] == "HOLD")
    check("8. second in same Dhaka hour -> APPROVE + HOLD_CAPACITY_EXCEEDED, matched_rules kept",
          (b2_["decision"], b2_["reason_codes"], b2_["matched_rules"]) == ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["H"]), b2_)
    check("8. HOLD->APPROVE did not consume (still exceeded, 22:59)", b3_["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], b3_)
    check("8. new Dhaka hour has fresh capacity", b4_["decision"] == "HOLD", b4_)
    check("8. only final HOLDs consumed capacity", core.SESSIONS[s].hold_used == {("2026-12-10", 22): 1, ("2026-12-10", 23): 1},
          core.SESSIONS[s].hold_used)
    await call(simple(s, 6, 1, "ANALYST_VERDICT", hour=23, ref_seq=2, verdict="FRAUD"))
    st, b, _ = await call(transfer(s, 7, 2, 10000, hour=23))
    check("8. capacity never comes back when an analyst resolves a hold", b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], b)

    # ---------------------------------------------------------------- 9. verdicts
    s = "T9"
    await call(start(s, [rule("H", 10, HOLD_BIG), rule("F", 20, FRAUDSTER)], cap=10))
    st, b, _ = await call(transfer(s, 2, 1, 20000, cp="A-2", rail="INTERNAL"))
    check("9. internal HOLD reserves, no credit to A-2 yet", (b["decision"], b["balance_after"]) == ("HOLD", 80000), b)
    st, b, _ = await call(salary(s, 3, 2, 0 + 1, acct="A-2"))
    check("9. receiver not yet credited (50000+1)", b["balance_after"] == 50001, b)
    st, b, _ = await call(simple(s, 4, 3, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
    check("9. LEGIT acks", b["decision"] == "ACK")
    st, b, _ = await call(salary(s, 5, 4, 1, acct="A-2"))
    check("9. LEGIT credits the internal receiver (50001+20000+1)", b["balance_after"] == 70002, b)
    st, b, _ = await call(salary(s, 6, 5, 1))
    check("9. LEGIT captures: sender stays debited (80000+1)", b["balance_after"] == 80001, b)
    st, b, _ = await call(simple(s, 7, 6, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
    st, b, _ = await call(salary(s, 8, 7, 1))
    check("9. already-resolved hold: later verdict has no money effect", b["balance_after"] == 80002, b)

    st, b, _ = await call(transfer(s, 9, 8, 15000, cp="X-77"))              # HOLD on external payee
    check("9. external HOLD", (b["decision"], b["balance_after"]) == ("HOLD", 65002), b)
    st, b, _ = await call(simple(s, 10, 9, "ANALYST_VERDICT", ref_seq=9, verdict="FRAUD"))
    st, b, _ = await call(salary(s, 11, 10, 1))
    check("9. FRAUD releases the reservation (65002+15000+1)", b["balance_after"] == 80003, b)
    st, b, _ = await call(simple(s, 12, 11, "ANALYST_VERDICT", ref_seq=9, verdict="FRAUD"))
    st, b, _ = await call(salary(s, 13, 12, 1))
    check("9. repeated verdict changes nothing more", b["balance_after"] == 80004, b)
    st, b, _ = await call(transfer(s, 14, 13, 100, cp="X-77"))
    check("9. FRAUD on a TRANSFER marks payee confirmed_fraud -> rule declines later transfers",
          (b["decision"], b["reason_codes"], b["matched_rules"], b["facts"]) == ("DECLINE", ["MULE_ACTIVITY"], ["F"], {"counterparty.confirmed_fraud": True}), b)
    st, b, _ = await call(transfer(s, 15, 14, 100, cp="X-5"))               # approved transfer to another payee
    st, b, _ = await call(simple(s, 16, 15, "ANALYST_VERDICT", ref_seq=15, verdict="FRAUD"))
    st, b, _ = await call(transfer(s, 17, 16, 100, cp="X-5"))
    check("9. FRAUD verdict on an APPROVED transfer still flags the payee", b["decision"] == "DECLINE" and b["matched_rules"] == ["F"], b)
    st, b, _ = await call(simple(s, 18, 17, "ANALYST_VERDICT", ref_seq=999, verdict="FRAUD"))
    check("9. verdict about a never-processed seq is a plain ACK", (st, b["decision"]) == (200, "ACK"), (st, b))
    st, b, _ = await call(simple(s, 19, 18, "ANALYST_VERDICT", ref_seq=3, verdict="FRAUD"))
    st, b, _ = await call(salary(s, 20, 19, 1))
    check("9. verdict about a non-money event has no effect (80000+... exact 79905)", b["balance_after"] == 79905, b)

    # ---------------------------------------------------------------- 10. freeze
    s = "T10"
    await call(start(s, [rule("D", 10, DECL_FREEZE)]))
    st, b, _ = await call(transfer(s, 2, 1, 45000))
    check("10. DECLINE+freeze -> FREEZE action", (b["decision"], b["actions"]) == ("DECLINE", [{"type": "FREEZE", "account_id": "A-1"}]) and b["balance_after"] == 100000, b)
    st, b, _ = await call(transfer(s, 3, 2, 10))
    check("10. later money-out -> ACCOUNT_FROZEN, no rules, no actions",
          (b["decision"], b["reason_codes"], b["matched_rules"], b["actions"], b["balance_after"]) == ("DECLINE", ["ACCOUNT_FROZEN"], [], [], 100000), b)
    st, b, _ = await call(salary(s, 4, 3, 500))
    check("10. money coming in is still credited on a frozen account", (b["decision"], b["balance_after"]) == ("APPROVE", 100500), b)
    st, b, _ = await call(transfer(s, 5, 4, 10, acct="A-2"))
    check("10. other accounts unaffected", b["decision"] == "APPROVE", b)
    st, b, _ = await call(transfer(s, 6, 5, 45000, acct="A-2"))
    check("10. freeze-DECLINE on A-2 freezes A-2", (b["decision"], b["actions"]) == ("DECLINE", [{"type": "FREEZE", "account_id": "A-2"}]), b)
    st, b, _ = await call(transfer(s, 7, 6, 10, acct="A-2"))
    check("10. A-2 is now frozen", b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["balance_after"] == 49990, b)

    # ---------------------------------------------------------------- 11. error codes; invalid events don't consume seq
    s = "T11"
    await call(start(s, [rule("H", 10, HOLD_BIG)], gap=400))
    st, b = await raw(b"{not json")
    check("11. MALFORMED_JSON (garbage)", (st, b) == (400, {"error": "MALFORMED_JSON"}), (st, b))
    st, b = await raw(b"[1,2]")
    check("11. MALFORMED_JSON (not an object)", (st, b) == (400, {"error": "MALFORMED_JSON"}), (st, b))
    ev = transfer(s, 2, 1, 100)
    bad = dict(ev); del bad["rail"]
    check("11. MISSING_FIELD (absent)", (await call(bad))[:2] == (400, {"error": "MISSING_FIELD"}))
    bad = dict(ev); bad["rail"] = None
    check("11. MISSING_FIELD (null)", (await call(bad))[:2] == (400, {"error": "MISSING_FIELD"}))
    bad = dict(ev); bad["counterparty"] = {"account_id": "X", "bank": "B", "name": "N"}
    check("11. MISSING_FIELD (counterparty.first_seen key absent)", (await call(bad))[:2] == (400, {"error": "MISSING_FIELD"}))
    for label, patch in [("amount string", {"amount": "5"}), ("amount zero", {"amount": 0}), ("amount negative", {"amount": -5}),
                         ("amount float", {"amount": 1.5}), ("amount bool", {"amount": True}), ("rail unknown", {"rail": "SWIFT"}),
                         ("ts malformed", {"ts": "2026-12-10 22:01:00"}), ("ts wrong tz", {"ts": "2026-12-10T22:01:00+00:00"}),
                         ("seq zero", {"seq": 0}), ("memo number", {"memo": 5})]:
        bad = dict(ev); bad.update(patch)
        st, b, _ = await call(bad)
        check(f"11. INVALID_FIELD ({label})", (st, b) == (400, {"error": "INVALID_FIELD"}), (st, b))
    bad = dict(ev); bad["type"] = "WIRE"
    check("11. UNKNOWN_TYPE", (await call(bad))[:2] == (400, {"error": "UNKNOWN_TYPE"}))
    bad = dict(ev); bad["session_id"] = "never-started"
    check("11. UNKNOWN_SESSION", (await call(bad))[:2] == (400, {"error": "UNKNOWN_SESSION"}))
    bad = dict(ev); bad["account_id"] = "A-404"
    check("11. UNKNOWN_ACCOUNT (money event)", (await call(bad))[:2] == (400, {"error": "UNKNOWN_ACCOUNT"}))
    bad = transfer(s, 2, 1, 100, rail="INTERNAL", cp="A-404")
    check("11. UNKNOWN_ACCOUNT (INTERNAL counterparty)", (await call(bad))[:2] == (400, {"error": "UNKNOWN_ACCOUNT"}))
    st, b, _ = await call(transfer(s, 2, 1, 100))
    check("11. invalid events did not consume seq 2: valid seq 2 processes at once (no STALE, no mismatch, no gap wait)",
          st == 200 and b["decision"] == "APPROVE", (st, b))
    st, b, _ = await call(transfer(s, 2, 1, 101))
    check("11. PAYLOAD_MISMATCH", (st, b) == (409, {"error": "PAYLOAD_MISMATCH"}))

    # 422 only on SESSION_START / RULES_UPDATE; it takes its seq's turn; duplicate gets same 422
    s = "T11b"
    st, b, raw1 = await call(start(s, [rule("X", 1, BAD_TEXT)], default=("DECLINE", "MULE_ACTIVITY")))
    check("11. failed SESSION_START -> 422 COMPILATION_FAILED", (st, b) == (422, {"error": "COMPILATION_FAILED"}), (st, b))
    st, b, raw2 = await call(start(s, [rule("X", 1, BAD_TEXT)], default=("DECLINE", "MULE_ACTIVITY")))
    check("11. duplicate of the 422 gets the same 422", (st, raw1) == (422, raw2))
    t0 = time.time()
    st, b, _ = await call(transfer(s, 2, 1, 100))
    check("11. 422 took its turn; night exists with no rules: default applies, facts {}",
          (st, b["decision"], b["reason_codes"], b["matched_rules"], b["facts"]) == (200, "DECLINE", ["MULE_ACTIVITY"], [], {}) and time.time() - t0 < 0.5, (st, b))
    st, b, _ = await call(update(s, 3, 2, [rule("H", 10, HOLD_BIG)]))
    check("11. later valid RULES_UPDATE recovers the night", (st, b["decision"]) == (200, "ACK"))
    st, b, _ = await call(transfer(s, 4, 3, 20000))
    check("11. recovered ruleset in force", b["decision"] == "HOLD", b)
    st, b, _ = await call(simple(s, 5, 4, "SIM_SWAP", customer=cust(1)))
    check("11. non-compiling event types are never 422", (st, b["decision"]) == (200, "ACK"))

    # ---------------------------------------------------------------- 15. concurrency, isolation, latency
    s = "T15"
    await call(start(s, [], balances=(("A-1", "C-1", 100),)))
    evs = [transfer(s, k, k % 59, 10) for k in range(2, 32)]          # 30 withdrawals of 10 against 100
    t0 = time.time()
    res = await asyncio.gather(*[call(e) for e in reversed(evs)])
    lat = time.time() - t0
    by_seq = {e["seq"]: r[1] for e, r in zip(reversed(evs), res)}
    approved = [k for k in sorted(by_seq) if by_seq[k]["decision"] == "APPROVE"]
    check("15. rush of 30 (reversed arrival): exactly the 10 lowest seqs approved, no overdraft", approved == list(range(2, 12)), approved)
    check("15. rush answered well under 8s", lat < 4, lat)
    check("15. balances strictly follow seq order", [by_seq[k]["balance_after"] for k in range(2, 12)] == list(range(90, -1, -10)),
          [by_seq[k]["balance_after"] for k in range(2, 12)])
    await call(start("T15x", [], balances=(("A-1", "C-1", 5000),)))
    st, b, _ = await call(transfer("T15x", 2, 1, 4000))
    st2, b2, _ = await call(transfer(s, 99, 5, 1))
    check("15. nights are isolated (same account ids, separate balances)", b["balance_after"] == 1000, b)

    s = "T15L"
    heavy = [rule(f"R{i}", i, t) for i, t in enumerate([F_OUT, F_SIM, F_TR, F_DIS, F_NEW], 1)]
    await call(start(s, heavy, cap=10 ** 6, balances=(("A-1", "C-1", 10 ** 9),)))
    lats = []
    for k in range(2, 1202):
        t0 = time.time()
        await call(transfer(s, k, (k // 60) % 60, 1, hour=22 + (k // 3600)))
        lats.append(time.time() - t0)
    lats.sort()
    check("15. p99 /decide latency with 1200-event history and 5 feature rules < 1s", lats[int(len(lats) * 0.99)] < 1.0, lats[int(len(lats) * 0.99)])

    print(f"\nproblems: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


asyncio.run(main())
