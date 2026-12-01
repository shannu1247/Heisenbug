# Flaky Zoo evaluation: pilot

| Metric | Result |
|---|---|
| **Diagnosis accuracy** (flaky cases) | 2/2 = 100% (95% CI 34–100%) |
| Wrong diagnoses (confirmed a false cause) | 0 |
| Controls left alone (true negatives) | 1/1 = 100% (95% CI 21–100%) |
| Forensics proposed the right category | 2/2 = 100% (95% CI 34–100%) |
| Reproduced (reproducible cases) | 2/2 = 100% (95% CI 34–100%) |
| ... of which deterministic | 2/2 = 100% (95% CI 34–100%) |
| Polluter isolated (order cases) | 1/1 = 100% (95% CI 21–100%) |
| Fix verified | n/a |
| Cases with LLM failures (rate limits) | 0 |
| Errors | 0 |
| Cost | 22 LLM calls (7.3/case), 180 sandbox runs, 3.6 min |

## By category

| Category | Cases | Good | Right hypothesis proposed | Reproduced |
|---|---|---|---|---|
| NONE | 1 | 1 | 0 | 0 |
| ORDER_POLLUTION | 1 | 1 | 1 | 1 |
| TIMEZONE_LOCALE | 1 | 1 | 1 | 1 |

## Every case

| Case | Expected | Verdict | Outcome | Confirmed | Proposed | LLM | Runs |
|---|---|---|---|---|---|---|---|
| order_cache | ORDER_POLLUTION | ✅ correct | root_cause_found | ORDER_POLLUTION | ORDER_POLLUTION | 9 | 60 |
| tz_epoch_format | TIMEZONE_LOCALE | ✅ correct | root_cause_found | TIMEZONE_LOCALE | TIMEZONE_LOCALE | 5 | 60 |
| control_sorted_set | NONE | ✅ true_negative | inconclusive | – | UNKNOWN | 8 | 60 |
