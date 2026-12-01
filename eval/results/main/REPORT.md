# Flaky Zoo evaluation: main

| Metric | Result |
|---|---|
| **Diagnosis accuracy** (flaky cases) | 13/23 = 56% (95% CI 37–74%) |
| ... on cases without LLM failures | 8/10 = 80% (95% CI 49–94%) |
| Wrong diagnoses (confirmed a false cause) | 1 |
| Controls left alone (true negatives) | n/a |
| Forensics proposed the right category | 16/23 = 70% (95% CI 49–84%) |
| Reproduced (reproducible cases) | 11/22 = 50% (95% CI 31–69%) |
| ... of which deterministic | 10/11 = 91% (95% CI 62–98%) |
| Polluter isolated (order cases) | 4/5 = 80% (95% CI 38–96%) |
| Fix verified | n/a |
| Cases with LLM failures (rate limits) | 13 |
| Errors | 1 |
| Cost | 572 LLM calls (24.9/case), 1424 sandbox runs, 60.9 min |

## By category

| Category | Cases | Good | Right hypothesis proposed | Reproduced |
|---|---|---|---|---|
| ASYNC_TIMING | 4 | 2 | 2 | 1 |
| HASH_ORDER | 3 | 0 | 0 | 0 |
| ORDER_POLLUTION | 5 | 4 | 5 | 4 |
| PARALLEL_CONFLICT | 1 | 1 | 1 | 1 |
| RANDOMNESS | 4 | 1 | 2 | 0 |
| TIME | 4 | 3 | 4 | 3 |
| TIMEZONE_LOCALE | 2 | 2 | 2 | 2 |

## Every case

| Case | Expected | Verdict | Outcome | Confirmed | Proposed | LLM | Runs |
|---|---|---|---|---|---|---|---|
| order_cache | ORDER_POLLUTION | ✅ correct | root_cause_found | ORDER_POLLUTION | ORDER_POLLUTION | 20 | 60 |
| order_config | ORDER_POLLUTION | ✅ correct | root_cause_found | ORDER_POLLUTION | ORDER_POLLUTION | 22 ⚠ | 60 |
| order_registry | ORDER_POLLUTION | ❌ missed | inconclusive | – | ORDER_POLLUTION | 19 | 60 |
| order_counter | ORDER_POLLUTION | ✅ correct | root_cause_found | ORDER_POLLUTION | ORDER_POLLUTION | 20 | 60 |
| order_env_var | ORDER_POLLUTION | ✅ correct | root_cause_found | ORDER_POLLUTION | ENVIRONMENT, ORDER_POLLUTION | 19 | 144 |
| time_month_end | TIME | ✅ correct | root_cause_found | TIME | TIME, TIMEZONE_LOCALE | 14 | 60 |
| time_late_greeting | TIME | ✅ correct | root_cause_found | TIME | TIME | 14 | 60 |
| time_session_midnight | TIME | ✅ correct | root_cause_found | TIME | TIME, TIMEZONE_LOCALE | 16 | 90 |
| time_weekend_price | TIME | ❌ missed | broken_not_flaky | – | TIME | 10 | 30 |
| tz_date_vs_utc | TIMEZONE_LOCALE | ✅ correct | root_cause_found | TIMEZONE_LOCALE | TIME, TIMEZONE_LOCALE | 16 | 90 |
| tz_epoch_format | TIMEZONE_LOCALE | ✅ correct | root_cause_found | TIMEZONE_LOCALE | TIMEZONE_LOCALE | 13 | 60 |
| tz_new_year_label | TIMEZONE_LOCALE | ❌ error | error | – | – | 0 | 0 |
| random_code | RANDOMNESS | ❌ missed | inconclusive | – | RANDOMNESS | 30 ⚠ | 110 |
| random_backoff | RANDOMNESS | ❌ missed | inconclusive | – | RANDOMNESS | 47 ⚠ | 60 |
| random_server | RANDOMNESS | ❌ missed | no_hypotheses | – | – | 13 ⚠ | 30 |
| random_uuid | RANDOMNESS | ✅ honest_unknown | no_hypotheses | – | – | 23 ⚠ | 30 |
| hash_first_tag | HASH_ORDER | ❌ missed | no_hypotheses | – | – | 33 ⚠ | 30 |
| hash_names_csv | HASH_ORDER | ❌ missed | no_hypotheses | – | – | 33 ⚠ | 30 |
| hash_dedupe | HASH_ORDER | ❌ missed | no_hypotheses | – | – | 29 ⚠ | 30 |
| timing_thread | ASYNC_TIMING | ✅ correct_plus_extra | root_cause_found | ASYNC_TIMING, ENVIRONMENT | ASYNC_TIMING, ENVIRONMENT | 33 ⚠ | 90 |
| timing_asyncio | ASYNC_TIMING | ✅ correct | root_cause_found | ASYNC_TIMING | ASYNC_TIMING, ENVIRONMENT | 36 ⚠ | 60 |
| timing_render | ASYNC_TIMING | ❌ missed | no_hypotheses | – | – | 31 ⚠ | 30 |
| timing_ttl | ASYNC_TIMING | ❌ wrong | root_cause_found | TIME | ENVIRONMENT, TIME | 39 ⚠ | 60 |
| parallel_file | PARALLEL_CONFLICT | ✅ correct_plus_extra | root_cause_found | ASYNC_TIMING, PARALLEL_CONFLICT | ASYNC_TIMING, PARALLEL_CONFLICT | 42 ⚠ | 90 |

## What went wrong

- **order_registry** (missed): Baseline: 0/30 failures normally.
- **time_weekend_price** (missed): Baseline: 30/30 failures normally.
- **tz_new_year_label** (error): ValueError: env: TZ cannot be set here (use its own perturbation)
- **random_code** (missed): Designer failed: designer: LLM call failed: BadRequestError: Error code: 400 - {'error': {'message': "Failed to generate JSON. Please adjust your prompt. See 'failed_generation' for more details.", 'type': 'invalid_request_error', 'code': 'json_validate_failed', 'failed_generation': 'max completion tokens reached before generating a valid document'}}; Supervisor LLM failed (supervisor: every model
- **random_backoff** (missed): Designer failed: designer: every model is rate limited (rate limited on qwen/qwen3.8-27b: Error code: 429 - {'error': {'message': "Request too large for model `qwen/qwen3.8-27b` in organization `org_01m8bc1ss4et89hwkj0b2590pq` service tier `on_demand` on output tokens per minute (OTPM): Limit 1000, Requested 1377. The request's expected output tokens exceed the enforced limit; reduce max_tokens (o
- **random_server** (missed): Forensics agent failed: forensics: every model is rate limited (rate limited on qwen/qwen3.8-27b: Error code: 429 - {'error': {'message': "Request too large for model `qwen/qwen3.8-27b` in organization `org_01m8bc1ss4et89hwkj0b2590pq` service tier `on_demand` on output tokens per minute (OTPM): Limit 1000, Requested 1377. The request's expected output tokens exceed the enforced limit; reduce max_t
- **hash_first_tag** (missed): Forensics agent failed: forensics: every model is rate limited (rate limited on qwen/qwen3.8-27b: Error code: 429 - {'error': {'message': 'Rate limit reached for model `qwen/qwen3.8-27b` in organization `org_01m8bc1ss4et89hwkj0b2590pq` service tier `on_demand` on input tokens per minute (ITPM): Limit 7000, Used 6130, Requested 2321. Please try again in 12.437142857s. Need more tokens? Upgrade to D
- **hash_names_csv** (missed): Forensics agent failed: forensics: every model is rate limited (rate limited on qwen/qwen3.8-27b: Error code: 429 - {'error': {'message': 'Rate limit reached for model `qwen/qwen3.8-27b` in organization `org_01m8bc1ss4et89hwkj0b2590pq` service tier `on_demand` on input tokens per minute (ITPM): Limit 7000, Used 6944, Requested 2303. Please try again in 19.26s. Need more tokens? Upgrade to Dev Tier
- **hash_dedupe** (missed): Forensics agent failed: forensics: every model is rate limited (rate limited on qwen/qwen3.8-27b: Error code: 429 - {'error': {'message': 'Rate limit reached for model `qwen/qwen3.8-27b` in organization `org_01m8bc1ss4et89hwkj0b2590pq` service tier `on_demand` on input tokens per minute (ITPM): Limit 7000, Used 6034, Requested 2410. Please try again in 12.377142857s. Need more tokens? Upgrade to D
- **timing_render** (missed): Forensics agent failed: forensics: every model is rate limited (rate limited on qwen/qwen3.8-27b: Error code: 429 - {'error': {'message': 'Rate limit reached for model `qwen/qwen3.8-27b` in organization `org_01m8bc1ss4et89hwkj0b2590pq` service tier `on_demand` on input tokens per minute (ITPM): Limit 7000, Used 6847, Requested 2689. Please try again in 21.737142857s. Need more tokens? Upgrade to D
- **timing_ttl** (wrong): Baseline: 0/30 failures normally.
