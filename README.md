# Night Watch - starter (Python / FastAPI)

## Run
    pip install -r requirements.txt
    uvicorn app:app --port 8000 --workers 1      # ONE worker: state is in memory
    python tests/replay.py tests/night0.json     # replay Night 0 in-process (or pass a base URL)
    python tests/test_pipeline.py                # dup / stale / gap / freeze / capacity / validation
    python tests/test_compiler.py                # rule-text phrasings

Deploy: any host that runs the Dockerfile or Procfile (Render, Railway, Fly). Keep it always-on for the 48h window.
No LLM anywhere: rule texts are compiled by the deterministic parser only. Unparseable text -> 422 COMPILATION_FAILED (logged), never a guess.

## Layout
- app.py            /health, /decide (MALFORMED_JSON handled here)
- core.py           validation -> dedupe/mismatch/stale -> wait-for-turn with gap timeout -> process
- engine.py         session state, 49 features, built-in facts, rule eval, pipeline steps 2-7, holds/verdicts/freeze
- rules_compiler.py English -> compiled rule (outcome extraction, structure parser, atom catalog)
- validation.py     400 error codes

## ASSUMPTIONS TO VERIFY (not defined in the text you pasted)
1. Several rules match: final decision = most severe (DECLINE > HOLD > APPROVE); reason_codes = reasons of matched
   rules carrying that decision, de-duplicated, in evaluation order. See engine.combine() - one function to change.
2. Unknown subject in a rule text -> fact "unknown.*" (reads as missing), per Rule Language 1.6 item 5.
3. A given-up slot is decided when the lowest waiting event's gap timer expires.
4. Frozen/insufficient-funds declines return balance_after = current available balance.

## Known weak spots (extend rules_compiler.py when you see new wording)
- The subject catalog (resolve_subject / EVENT_FIELDS) is regex-based; unseen phrasings fall to "unknown.fact".
- Nested spoken lists ("all of these:" inside "any one of these:") are greedy.
