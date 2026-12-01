# Phase 12 — Evaluation on the Flaky Zoo (in simple words)

## 1. What was built

| File | What it is |
|---|---|
| `backend/heisenbug/eval/cases.py` | Loads the answer key (`flaky_zoo/cases.yaml`): 34 flaky cases in 10 categories + 8 stable controls |
| `backend/heisenbug/eval/score.py` | Compares ONE finished investigation with the answer key (pure functions) |
| `backend/heisenbug/eval/runner.py` | Runs one case through the REAL graph with no human: fixed answers for the approval gates |
| `backend/heisenbug/eval/report.py` | Metrics with 95% Wilson intervals + a Markdown report |
| `scripts/run_eval.py` | Runs the cases, saves each result at once, can resume, stops at the daily LLM limit |

The answer key is used **only for scoring**. The agents never see it.

## 2. How a case is scored

| Verdict | Meaning | Good? |
|---|---|---|
| `correct` | The expected category is confirmed, nothing else | ✅ |
| `correct_plus_extra` | The expected one is confirmed, plus another | ✅ |
| `wrong` | Only OTHER categories were confirmed: **a false diagnosis, the worst result** | ❌ |
| `missed` | Nothing confirmed | ❌ |
| `honest_unknown` | A case nobody can reproduce (`random_uuid`), and nothing was confirmed | ✅ |
| `true_negative` / `false_positive` | A stable control test left alone / wrongly called flaky | ✅ / ❌ |
| `error` | The case crashed | ❌ |

Extra signals show **which part** failed: did Forensics propose the right category
(*hypothesis recall*)? Did an experiment reproduce it? Was the polluter isolated? Did any LLM
call fail (*degraded*)?

Automatic gate answers: network → approve, more budget → approve,
**apply patch → always reject** (the zoo is the benchmark and must not change).

## 3. Running it

```bash
python scripts/run_eval.py                         # all 42 cases, diagnosis only
python scripts/run_eval.py --cases TIME,controls   # a subset (ids, categories, "controls")
python scripts/run_eval.py --rerun-degraded        # redo cases hit by rate limits
python scripts/run_eval.py --fix                   # also propose and verify fixes
python scripts/run_eval.py --no-history            # cheaper: skip the History agent
python scripts/run_eval.py --offline --name ablation   # no code tools, 5 generic hypotheses
python scripts/run_eval.py --report-only           # rebuild REPORT.md from saved results
```

Results: `eval/results/<name>/cases/<id>.json`, `summary.json`, `REPORT.md`.

**The LLM limit.** The Groq free plan allows 1000 requests per day per model. One case costs
about 5–40 LLM calls. When **every** model hits its daily limit, the run stops and does not save
that case. Run the same command again later: finished cases are skipped.

## 4. First run (`eval/results/main`): 24 of 42 cases, then the daily limit

| Metric | Result |
|---|---|
| Diagnosis accuracy, all 23 flaky cases run | 13/23 = 56% (95% CI 37–74%) |
| **... on the 10 cases where every LLM call worked** | **8/10 = 80% (95% CI 49–94%)** |
| Wrong diagnoses | 1 |
| Forensics proposed the right category | 16/23 |
| Reproduced, and deterministic when reproduced | 11/22, 10/11 |
| Polluter isolated (order cases) | 4/5 |

**13 cases are not fair results.** About halfway through, the main model ran out of its daily
requests. The fallback model (`qwen3.8-27b`) has small per-minute limits (7000 input and 1000
output tokens), so Forensics or the Designer failed in those cases. The HASH_ORDER,
RANDOMNESS and most ASYNC_TIMING "misses" are these quota failures. They need a rerun, not a
code change.

## 5. What the clean cases taught us (all fixed)

| Case | What happened | Fix |
|---|---|---|
| `time_weekend_price` | **The eval ran on a Saturday.** The test failed 30/30 at baseline, so it was called "broken" and nobody looked further | A test that fails EVERY run is no longer given up. The loop looks for a change that makes it **pass** (direction "decrease", Designer goal "pass"). It is "broken" only if nothing helps. This also fixes the network cases (the sandbox has no network) |
| `order_registry` | Forensics found the real polluter, but the **Designer never saw that evidence** and guessed an unrelated test. One wrong guess then **refuted** ORDER_POLLUTION | The Designer now gets each hypothesis's code evidence. A guessed `preceding` that does not fail is *inconclusive*, not *refuted*, so `find_polluter` can still run |
| `tz_new_year_label` | The Designer set `TZ` through the generic `env` kind. The sandbox refused, and the error **crashed the whole case** | The `env` schema forbids protected names (`propertyNames`), so the Designer's check catches it and the LLM fixes it. A refused experiment becomes *inconclusive*, never a crash |
| `timing_ttl` (wrong) | The reasoning was right ("a CPU-starved machine makes the TTL expire"; `cpu_limit` confirmed it 27/30), but the label was **TIME** instead of **ASYNC_TIMING** | The Forensics prompt now defines every category in one line (TIME = the clock's *value*, ASYNC_TIMING = *speed*) |

## 6. Tests (172 without Docker + 10 with Docker)

New: `test_eval.py` (answer key, every verdict, the summary, the daily-limit detector,
diagnosis-only runs, "verified but never applied", a crashing case becomes an `error`).
`test_graph.py`: always-failing tests (broken vs network), a wrong polluter guess does not
refute. `test_agents.py`: `env` cannot set `TZ`.

## 7. Next

1. **A fresh full run** with today's code once the daily limit resets:
   `python scripts/run_eval.py --name v2`. Do not mix it with `main`: those cases ran with the
   old code.
2. Then the ablation (`--offline`): how much do the MCP code tools actually help?
3. Then `--fix` on the cases that were diagnosed correctly.
