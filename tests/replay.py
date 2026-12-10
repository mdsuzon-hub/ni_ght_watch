"""Replay a Night file (same format as Night_Watch_Night_0.json) against the app in-process
(default) or a deployed URL:  python tests/replay.py path/to/night.json [https://base-url]"""
import asyncio, json, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx

FIELDS = ["decision", "reason_codes", "matched_rules", "actions", "balance_after"]

async def main(path, base):
    night = json.load(open(path))
    if base:
        client = httpx.AsyncClient(base_url=base, timeout=10)
    else:
        from app import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)
    dl = night["deliveries"]
    ooo = night.get("waves", [{}])[0].get("order") if night.get("waves") else None
    async def send(d):
        r = await client.post("/decide", json=d["event"])
        return d, r
    i, bad, total = 0, 0, 0
    results = []
    while i < len(dl):
        if dl[i].get("wave") == "ooo":
            blk = [d for d in dl if d.get("wave") == "ooo"]
            order = ooo or [d["event"]["seq"] for d in blk]
            by = {d["event"]["seq"]: d for d in blk}
            async def delayed(s, k):
                await asyncio.sleep(0.05 * k); return await send(by[s])
            results += await asyncio.gather(*[delayed(s, k) for k, s in enumerate(order)])
            i += len(blk)
        else:
            results.append(await send(dl[i])); i += 1
    for d, r in sorted(results, key=lambda x: x[0]["event"]["seq"]):
        exp, got = d["body"], r.json()
        errs, notes = [], []
        if r.status_code != d["status"]: errs.append(f"status {r.status_code}!={d['status']}")
        for f, ev in exp.items():          # every expected field, exact equality (facts: whole object)
            if f == "explanation":
                if got.get(f) != ev: notes.append(f"explanation differs (unscored): {got.get(f)!r} != {ev!r}")
            elif got.get(f) != ev:
                errs.append(f"{f}: {got.get(f)} != {ev}")
        for f in got:
            if f not in exp and f not in ("explanation",): notes.append(f"extra field {f}={got[f]!r}")
        total += 1
        print(("OK  " if not errs else "FAIL"), "seq", d["event"]["seq"], d["event"]["type"], errs or "", *(["| " + n for n in notes]))
        bad += bool(errs)
    print(f"\n{total-bad}/{total} deliveries match")
    sys.exit(1 if bad else 0)

asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
